"""Authenticated hospital portal file/DICOM/report downloader (`plugins/browser`).

Supports:
  1. Pure-stdlib same-origin CDP `fetch()` (`download_via_cdp`) — zero external packages,
     chunked transfer for large DICOM ZIPs, zero Cookie export to disk
  2. Optional Playwright `connect_over_cdp` (`download_via_playwright`) when `playwright` is installed
  3. Atomic `O_NOFOLLOW` writes strictly into `<case>/inbox` or `<case>/raw[/<subdir>]` with SHA-256 manifest
  4. `agent_browser_hints`: safe `--session ... --cdp ... --pin-tab tab new` invocation helper for `agent-browser` v0.45.1
"""
from __future__ import annotations

import asyncio, base64, concurrent.futures, contextlib, datetime, hashlib, importlib.util, json, os, re, secrets, stat, urllib.parse
from pathlib import Path
from . import cdp, session as sess_mod

VALID_DESTS = frozenset({"inbox", "raw"})
VALID_BACKENDS = frozenset({"auto", "cdp", "playwright"})
SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
CONTENT_DISP_FILENAME_RE = re.compile(r"""filename\*?=(?:UTF-8''|["']?)([^"';\r\n]+)""", re.IGNORECASE)

AGENT_BROWSER_PINNED_VERSION = "v0.45.1"
AGENT_BROWSER_LINUX_X64_SHA256 = "02a8212b11c45807eea77cee4dd3cd394f5b7574106d3b7f9d289fc23b934603"
CHUNK_RAW_BYTES = 3 * 1024 * 1024  # 3 MiB raw -> 4 MiB base64 per RPC slice


def validate_dest_and_subdir(dest: str, subdir: str = "") -> tuple[str, list[str]]:
    d = (dest or "").strip().lower()
    if d not in VALID_DESTS:
        raise ValueError(f"invalid --dest {dest!r}; must be 'inbox' or 'raw'")
    raw_sub = (subdir or "").strip()
    if not raw_sub:
        return d, []
    if raw_sub.startswith("/") or "\\" in raw_sub or any(ord(c) < 32 or ord(c) == 127 for c in raw_sub):
        raise ValueError(f"unsafe --subdir path forbidden: {subdir!r}")
    parts = [p for p in raw_sub.split("/") if p]
    if not parts or len(parts) > 6:
        raise ValueError(f"invalid --subdir depth: {subdir!r}")
    for seg in parts:
        if seg in (".", "..") or not SAFE_SEGMENT_RE.fullmatch(seg):
            raise ValueError(f"unsafe --subdir segment forbidden: {seg!r}")
    return d, parts


def validate_explicit_filename(filename: str) -> str:
    fn = (filename or "").strip()
    if not fn or "/" in fn or "\\" in fn or ".." in fn or fn.startswith("."):
        raise ValueError(f"unsafe filename path traversal forbidden: {filename!r}")
    if not SAFE_FILENAME_RE.fullmatch(fn):
        raise ValueError(f"invalid filename {filename!r}; must match {SAFE_FILENAME_RE.pattern}")
    return fn


def derive_safe_filename(target_url: str, content_disposition: str = "", content_type: str = "") -> str:
    cand = ""
    if content_disposition:
        m = CONTENT_DISP_FILENAME_RE.search(content_disposition)
        if m:
            cand = urllib.parse.unquote(m.group(1)).strip()
            cand = cand.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    if not cand:
        sp = urllib.parse.urlsplit(target_url)
        tail = urllib.parse.unquote(sp.path.rsplit("/", 1)[-1]).strip()
        if tail:
            cand = tail
    cand = re.sub(r"[^A-Za-z0-9._-]+", "_", cand).lstrip("._-")
    if cand and ".." not in cand and SAFE_FILENAME_RE.fullmatch(cand):
        return cand
    ext_map = {
        "application/pdf": ".pdf",
        "application/dicom": ".dcm",
        "application/zip": ".zip",
        "application/json": ".json",
        "image/png": ".png",
        "image/jpeg": ".jpg",
    }
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    ext = ext_map.get(mime, ".bin")
    digest_short = hashlib.sha256(target_url.encode("utf-8")).hexdigest()[:10]
    return f"portal_artifact_{digest_short}{ext}"


def _commit_stream_to_case(
    layout: dict,
    *,
    dest: str,
    subdir_parts: list[str],
    filename: str,
    chunks_iter,
    max_bytes: int,
    origin: str,
    path_template: str,
    content_type: str,
    backend_used: str,
) -> dict:
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    with sess_mod.open_pinned_case_dir(layout["profile_dir"], create=False) as (prof_p, prof_fd):
        target_dir_p, target_dir_fd = sess_mod.walk_subdir_nofollow(
            prof_fd, prof_p, [dest, *subdir_parts], create=True, mode=0o700, enforce_private_leaf=True
        )
        try:
            try:
                ex_st = os.stat(filename, dir_fd=target_dir_fd, follow_symlinks=False)
                if not stat.S_ISREG(ex_st.st_mode):
                    raise ValueError(f"symlink or non-regular file at download target: {target_dir_p / filename}")
            except FileNotFoundError:
                pass

            tmp_name = f".{filename}.dl.{os.getpid()}.{secrets.token_hex(6)}"
            h = hashlib.sha256()
            size_bytes = 0
            old_umask = os.umask(0o077)
            tfd = -1
            try:
                tfd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_nofollow, 0o600, dir_fd=target_dir_fd)
                os.fchmod(tfd, 0o600)
                for chunk in chunks_iter:
                    if not chunk:
                        continue
                    size_bytes += len(chunk)
                    if size_bytes > max_bytes:
                        raise ValueError(f"downloaded payload exceeded max_bytes limit ({max_bytes} bytes)")
                    h.update(chunk)
                    mv = memoryview(chunk)
                    while mv:
                        mv = mv[os.write(tfd, mv):]
                os.fsync(tfd)
                os.close(tfd)
                tfd = -1
                os.replace(tmp_name, filename, src_dir_fd=target_dir_fd, dst_dir_fd=target_dir_fd)
                os.fsync(target_dir_fd)
            except BaseException:
                if tfd >= 0:
                    os.close(tfd)
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(tmp_name, dir_fd=target_dir_fd)
                raise
            finally:
                os.umask(old_umask)
        finally:
            os.close(target_dir_fd)

    digest = h.hexdigest()
    saved_path = target_dir_p / filename
    rel_path = saved_path.relative_to(layout["profile_dir"]).as_posix()
    entry = {
        "filename": filename,
        "rel_path": rel_path,
        "sha256": digest,
        "size_bytes": size_bytes,
        "content_type": cdp._normalize_safe_mime(content_type),
        "source_origin": origin,
        "source_path_template": path_template,
        "backend": backend_used,
        "downloaded_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }

    manifest_path: Path
    with sess_mod.open_pinned_case_dir(layout["state_dir"], create=False) as (st_p, st_fd):
        dl_dir, dl_fd = sess_mod.walk_subdir_nofollow(
            st_fd, st_p, ["browser-downloads"], create=True, mode=0o700, enforce_private_leaf=True
        )
        try:
            existing_raw = sess_mod.read_regular_at_fd(dl_fd, "manifest.json", max_bytes=8 * 1024 * 1024)
            manifest_obj = {"schema": "medcare.portal_download_manifest.v1", "items": []}
            if existing_raw:
                with contextlib.suppress(Exception):
                    loaded = json.loads(existing_raw.decode("utf-8"))
                    if isinstance(loaded, dict) and isinstance(loaded.get("items"), list):
                        manifest_obj = loaded
            manifest_obj["items"].append(entry)
            sess_mod.atomic_write_secret_at_fd(
                dl_fd,
                "manifest.json",
                (json.dumps(manifest_obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
                mode=0o600,
            )
            manifest_path = dl_dir / "manifest.json"
        finally:
            os.close(dl_fd)

    return {
        "ok": True,
        "saved_path": str(saved_path),
        "rel_path": rel_path,
        "sha256": digest,
        "size_bytes": size_bytes,
        "content_type": entry["content_type"],
        "backend": backend_used,
        "manifest_path": str(manifest_path),
        "manifest_entry": entry,
    }


def _find_or_open_same_origin_tab(
    base_cdp: str,
    target_origin: str,
    *,
    allow_hosts: list[str] | tuple[str, ...] | None,
    deny_hosts: list[str] | tuple[str, ...] | None,
    timeout: float,
) -> tuple[dict, str | None]:
    tabs = cdp.cdp_http_json(base_cdp, "/json/list", method="GET", timeout=min(timeout, 5.0))
    if isinstance(tabs, list):
        for t in tabs:
            if not isinstance(t, dict) or t.get("type") != "page" or not t.get("webSocketDebuggerUrl"):
                continue
            u = str(t.get("url") or "")
            if not u.startswith(("http://", "https://")):
                continue
            sp = urllib.parse.urlsplit(u)
            if f"{sp.scheme}://{sp.netloc}".lower() == target_origin.lower():
                cdp.validate_navigation_url(u, cdp_url=base_cdp, allow_hosts=allow_hosts, deny_hosts=deny_hosts)
                return t, None

    created = cdp._open_new_blank_tab(base_cdp, timeout=min(timeout, 5.0))
    return created, str(created["id"])


def download_via_cdp(
    case_dir: str | Path,
    target_url: str,
    *,
    cdp_url: str = f"http://127.0.0.1:{sess_mod.DEFAULT_CDP_PORT}",
    dest: str = "inbox",
    subdir: str = "",
    filename: str = "",
    allow_hosts: list[str] | tuple[str, ...] | None = None,
    deny_hosts: list[str] | tuple[str, ...] | None = None,
    profile: str | None = None,
    max_bytes: int = 512 * 1024 * 1024,
    timeout: float = 60.0,
) -> dict:
    base_cdp, _, _ = cdp.validate_cdp_endpoint(cdp_url)
    sp = cdp.validate_navigation_url(target_url, cdp_url=base_cdp, allow_hosts=allow_hosts, deny_hosts=deny_hosts, resolve_dns=True)
    eff_dest, subdir_parts = validate_dest_and_subdir(dest, subdir)
    explicit_fn = validate_explicit_filename(filename) if filename else ""
    layout = sess_mod.resolve_case_layout(case_dir, profile=profile, create=True)

    target_origin = f"{sp.scheme}://{sp.netloc}"
    path_tmpl = cdp.normalize_path_template(sp.path)
    slot_key = f"__mc_dl_{secrets.token_hex(8)}"

    target_tab, created_tab_id = _find_or_open_same_origin_tab(
        base_cdp, target_origin, allow_hosts=allow_hosts, deny_hosts=deny_hosts, timeout=timeout
    )
    blocked_urls: list[str] = []
    try:
        with cdp.CdpWebSocket(str(target_tab["webSocketDebuggerUrl"]), timeout=timeout) as ws:
            if created_tab_id is not None:
                cdp._install_request_guard(
                    ws, cdp_url=base_cdp, allow_hosts=allow_hosts, deny_hosts=deny_hosts, blocked_urls_out=blocked_urls
                )
                cdp._navigate_and_verify_final_url(
                    ws, f"{target_origin}/", cdp_url=base_cdp, allow_hosts=allow_hosts, deny_hosts=deny_hosts, timeout=timeout
                )

            init_js = f"""
            (async () => {{
              const resp = await fetch({json.dumps(target_url)}, {{
                method: "GET",
                credentials: "include",
                redirect: "follow"
              }});
              const finalUrl = String(resp.url || "");
              if (!resp.ok) {{
                return {{ ok: false, status: resp.status, finalUrl }};
              }}
              const ctype = String(resp.headers.get("content-type") || "");
              const cdisp = String(resp.headers.get("content-disposition") || "");
              const reader = resp.body ? resp.body.getReader() : null;
              const maxBytes = {int(max_bytes)};
              const inlineCap = {int(CHUNK_RAW_BYTES)};
              let total = 0;
              const parts = [];
              if (reader) {{
                while (true) {{
                  const {{ done, value }} = await reader.read();
                  if (done) break;
                  if (value && value.byteLength) {{
                    total += value.byteLength;
                    if (total > maxBytes) {{
                      await reader.cancel();
                      return {{ ok: false, error: "max_bytes_exceeded", total }};
                    }}
                    parts.push(value);
                  }}
                }}
              }} else {{
                const ab = new Uint8Array(await resp.arrayBuffer());
                total = ab.byteLength;
                if (total > maxBytes) return {{ ok: false, error: "max_bytes_exceeded", total }};
                parts.push(ab);
              }}
              const merged = new Uint8Array(total);
              let off = 0;
              for (const p of parts) {{ merged.set(p, off); off += p.byteLength; }}
              const toB64 = (u8) => {{
                let s = "";
                const step = 0x8000;
                for (let i = 0; i < u8.length; i += step) {{
                  s += String.fromCharCode.apply(null, u8.subarray(i, i + step));
                }}
                return btoa(s);
              }};
              if (total <= inlineCap) {{
                return {{ ok: true, total, ctype, cdisp, finalUrl, inlineB64: toB64(merged) }};
              }}
              Object.defineProperty(window, {json.dumps(slot_key)}, {{
                value: merged, configurable: true, enumerable: false, writable: false
              }});
              return {{ ok: true, total, ctype, cdisp, finalUrl, inlineB64: null }};
            }})()
            """
            eval_out = ws.call(
                "Runtime.evaluate",
                {"expression": init_js, "awaitPromise": True, "returnByValue": True},
                timeout=timeout,
            )
            if eval_out.get("exceptionDetails"):
                raise RuntimeError(f"CDP same-origin fetch failed: {eval_out['exceptionDetails'].get('text', 'JS exception')}")
            meta = (eval_out.get("result") or {}).get("value")
            if not isinstance(meta, dict) or not meta.get("ok"):
                err_detail = meta if isinstance(meta, dict) else {"error": "empty_response"}
                if err_detail.get("error") == "max_bytes_exceeded":
                    raise ValueError(f"portal response exceeded max_bytes ({max_bytes})")
                raise RuntimeError(f"portal HTTP fetch failed (status={err_detail.get('status')}): {path_tmpl}")

            final_u = str(meta.get("finalUrl") or target_url)
            cdp.validate_navigation_url(final_u, cdp_url=base_cdp, allow_hosts=allow_hosts, deny_hosts=deny_hosts)

            ctype = str(meta.get("ctype") or "")
            cdisp = str(meta.get("cdisp") or "")
            eff_fn = explicit_fn or derive_safe_filename(target_url, cdisp, ctype)
            total_len = int(meta.get("total") or 0)
            inline_b64 = meta.get("inlineB64")

            def _iter_chunks():
                if isinstance(inline_b64, str):
                    yield base64.b64decode(inline_b64)
                    return
                try:
                    offset = 0
                    while offset < total_len:
                        end = min(offset + CHUNK_RAW_BYTES, total_len)
                        slice_js = f"""
                        (() => {{
                          const buf = window[{json.dumps(slot_key)}];
                          if (!buf) return null;
                          const sub = buf.subarray({offset}, {end});
                          let s = "";
                          const step = 0x8000;
                          for (let i = 0; i < sub.length; i += step) {{
                            s += String.fromCharCode.apply(null, sub.subarray(i, i + step));
                          }}
                          return btoa(s);
                        }})()
                        """
                        s_res = ws.call("Runtime.evaluate", {"expression": slice_js, "returnByValue": True}, timeout=timeout)
                        b64_part = (s_res.get("result") or {}).get("value")
                        if not isinstance(b64_part, str):
                            raise RuntimeError("missing chunk buffer during segmented CDP download")
                        yield base64.b64decode(b64_part)
                        offset = end
                finally:
                    with contextlib.suppress(Exception):
                        ws.call("Runtime.evaluate", {"expression": f"delete window[{json.dumps(slot_key)}]; true"}, timeout=3.0)

            return _commit_stream_to_case(
                layout,
                dest=eff_dest,
                subdir_parts=subdir_parts,
                filename=eff_fn,
                chunks_iter=_iter_chunks(),
                max_bytes=max_bytes,
                origin=target_origin,
                path_template=path_tmpl,
                content_type=ctype,
                backend_used="cdp_same_origin_fetch",
            )
    finally:
        if created_tab_id is not None:
            if not cdp._close_tab_confirmed(base_cdp, created_tab_id, timeout=5.0):
                raise RuntimeError(f"unconfirmed_tab_recovery: failed to confirm closure of download tab {created_tab_id}")


def download_via_playwright(
    case_dir: str | Path,
    target_url: str,
    *,
    cdp_url: str = f"http://127.0.0.1:{sess_mod.DEFAULT_CDP_PORT}",
    dest: str = "inbox",
    subdir: str = "",
    filename: str = "",
    allow_hosts: list[str] | tuple[str, ...] | None = None,
    deny_hosts: list[str] | tuple[str, ...] | None = None,
    profile: str | None = None,
    max_bytes: int = 512 * 1024 * 1024,
    timeout: float = 60.0,
) -> dict:
    if importlib.util.find_spec("playwright") is None:
        raise RuntimeError(
            "Playwright client is not installed. Use default `--backend cdp` (zero dependencies) or install optional "
            "Playwright via `.venv/bin/pip install -r plugins/browser/requirements-browser-client.txt`."
        )
    base_cdp, _, _ = cdp.validate_cdp_endpoint(cdp_url)
    sp = cdp.validate_navigation_url(target_url, cdp_url=base_cdp, allow_hosts=allow_hosts, deny_hosts=deny_hosts, resolve_dns=True)
    eff_dest, subdir_parts = validate_dest_and_subdir(dest, subdir)
    explicit_fn = validate_explicit_filename(filename) if filename else ""
    layout = sess_mod.resolve_case_layout(case_dir, profile=profile, create=True)
    target_origin = f"{sp.scheme}://{sp.netloc}"
    path_tmpl = cdp.normalize_path_template(sp.path)

    def _run_sync_pw() -> tuple[bytes, str, str]:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(base_cdp, timeout=int(timeout * 1000))
            if not browser.contexts:
                raise RuntimeError("connected Chrome session has no active browser context")
            ctx = browser.contexts[0]
            resp = ctx.request.get(target_url, timeout=int(timeout * 1000), max_redirects=5)
            cdp.validate_navigation_url(resp.url, cdp_url=base_cdp, allow_hosts=allow_hosts, deny_hosts=deny_hosts)
            if not resp.ok:
                raise RuntimeError(f"Playwright portal GET failed (status={resp.status}): {path_tmpl}")
            body = resp.body()
            if len(body) > max_bytes:
                raise ValueError(f"portal response exceeded max_bytes ({max_bytes})")
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return body, hdrs.get("content-type", ""), hdrs.get("content-disposition", "")

    try:
        asyncio.get_running_loop()
        in_loop = True
    except RuntimeError:
        in_loop = False

    if in_loop:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            raw_bytes, ctype, cdisp = pool.submit(_run_sync_pw).result(timeout=timeout + 5.0)
    else:
        raw_bytes, ctype, cdisp = _run_sync_pw()

    eff_fn = explicit_fn or derive_safe_filename(target_url, cdisp, ctype)
    return _commit_stream_to_case(
        layout,
        dest=eff_dest,
        subdir_parts=subdir_parts,
        filename=eff_fn,
        chunks_iter=[raw_bytes],
        max_bytes=max_bytes,
        origin=target_origin,
        path_template=path_tmpl,
        content_type=ctype,
        backend_used="playwright_connect_over_cdp",
    )


def portal_download(
    case_dir: str | Path,
    target_url: str,
    *,
    cdp_url: str = f"http://127.0.0.1:{sess_mod.DEFAULT_CDP_PORT}",
    dest: str = "inbox",
    subdir: str = "",
    filename: str = "",
    backend: str = "auto",
    allow_hosts: list[str] | tuple[str, ...] | None = None,
    deny_hosts: list[str] | tuple[str, ...] | None = None,
    profile: str | None = None,
    max_bytes: int = 512 * 1024 * 1024,
    timeout: float = 60.0,
) -> dict:
    b = (backend or "auto").strip().lower()
    if b not in VALID_BACKENDS:
        raise ValueError(f"invalid download backend {backend!r}; choose from {sorted(VALID_BACKENDS)}")
    if b == "playwright":
        return download_via_playwright(
            case_dir, target_url, cdp_url=cdp_url, dest=dest, subdir=subdir, filename=filename,
            allow_hosts=allow_hosts, deny_hosts=deny_hosts, profile=profile, max_bytes=max_bytes, timeout=timeout,
        )
    return download_via_cdp(
        case_dir, target_url, cdp_url=cdp_url, dest=dest, subdir=subdir, filename=filename,
        allow_hosts=allow_hosts, deny_hosts=deny_hosts, profile=profile, max_bytes=max_bytes, timeout=timeout,
    )


def agent_browser_hints(
    cdp_url: str,
    session_name: str = "medcare_recon",
    target_url: str = "https://portal.example.org",
) -> dict:
    base_cdp, host, _ = cdp.validate_cdp_endpoint(cdp_url)
    sess = sess_mod.validate_session_id(session_name)
    cdp.validate_navigation_url(target_url, cdp_url=base_cdp)
    return {
        "tool": "vercel-labs/agent-browser",
        "pinned_version": AGENT_BROWSER_PINNED_VERSION,
        "spdx_license": "Apache-2.0",
        "linux_x64_sha256": AGENT_BROWSER_LINUX_X64_SHA256,
        "no_proxy_host": host,
        "open_isolated_pinned_tab": (
            f'NO_PROXY="{host}" agent-browser --session "{sess}" --cdp "{base_cdp}" '
            f'--pin-tab tab new "{target_url}" --json'
        ),
        "snapshot_interactive": f'NO_PROXY="{host}" agent-browser --session "{sess}" --cdp "{base_cdp}" snapshot -i',
        "two_step_close": [
            f'NO_PROXY="{host}" agent-browser --session "{sess}" --cdp "{base_cdp}" tab close',
            f'NO_PROXY="{host}" agent-browser --session "{sess}" --cdp "{base_cdp}" close',
        ],
    }
