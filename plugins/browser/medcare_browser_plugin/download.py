"""Authenticated hospital portal file/DICOM/report downloader (`plugins/browser`).

Security invariants:
  - Playwright backend connects directly to the verified `ws://` `webSocketDebuggerUrl` (`pinned_ws`)
    and attaches a real CDP session (`context.new_cdp_session(page)`) with
    `Network.setBypassServiceWorker(bypass=True)` + `Fetch.enable` pre-request interception
  - Both CDP and Playwright backends execute `fetch(..., {mode: "same-origin", redirect: "manual"})`
    tagged with a per-hop cryptographic nonce (`X-MedCare-Hop`), correlating `Fetch.requestPaused`
    (`networkId`/`requestId`) to the EXACT download request (stripping `X-MedCare-Hop` before forwarding
    upstream) so concurrent background `302` responses on the page can NEVER hijack `Location`
  - Kernel-atomic zero-overwrite file placement (`os.link` + SHA-256 content deduplication or
    `_1`, `_2`, ... collision-free naming) inside `O_NOFOLLOW` case `inbox/` or `raw/`
  - `fcntl.flock`-serialized `0600` SHA-256 manifest updates
"""
from __future__ import annotations

import asyncio, base64, concurrent.futures, contextlib, datetime, errno, fcntl, hashlib, importlib.util, json, os, re, secrets, stat, urllib.parse
from pathlib import Path
from typing import Any, Sequence
from . import cdp, session as sess_mod

VALID_DESTS = frozenset({"inbox", "raw"})
VALID_BACKENDS = frozenset({"auto", "cdp", "playwright"})
SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
CONTENT_DISP_FILENAME_RE = re.compile(r"""filename\*?=(?:UTF-8''|["']?)([^"';\r\n]+)""", re.IGNORECASE)

AGENT_BROWSER_PINNED_VERSION = "v0.45.1"
AGENT_BROWSER_LINUX_X64_SHA256 = "02a8212b11c45807eea77cee4dd3cd394f5b7574106d3b7f9d289fc23b934603"
CHUNK_RAW_BYTES = 3 * 1024 * 1024  # 3 MiB raw -> 4 MiB base64 per RPC slice
MAX_REDIRECT_HOPS = 5
MANIFEST_LOCK_FILENAME = ".manifest.lock"
HOP_HEADER_NAME = "X-MedCare-Hop"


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


def _split_stem_ext(filename: str) -> tuple[str, str]:
    lower = filename.lower()
    for compound in (".nii.gz", ".tar.gz", ".tar.xz"):
        if lower.endswith(compound) and len(filename) > len(compound):
            return filename[:-len(compound)], filename[-len(compound):]
    p = Path(filename)
    if p.suffix and p.stem:
        return p.stem, p.suffix
    return filename, ""


def _sha256_regular_at_fd(dir_fd: int, filename: str) -> tuple[str, int] | None:
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        ffd = os.open(filename, os.O_RDONLY | o_nofollow, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"symlink forbidden at download destination: {filename}") from exc
        raise
    try:
        st = os.fstat(ffd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"non-regular file forbidden at download destination: {filename}")
        h = hashlib.sha256()
        total = 0
        while True:
            b = os.read(ffd, 262144)
            if not b:
                break
            total += len(b)
            h.update(b)
        return h.hexdigest(), total
    finally:
        os.close(ffd)


@contextlib.contextmanager
def _manifest_flock_at_fd(dl_fd: int):
    """Persistent旁路锁 `.manifest.lock` (never unlinked or replaced) serializing placements & manifest."""
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    lfd = os.open(MANIFEST_LOCK_FILENAME, os.O_RDWR | os.O_CREAT | o_nofollow, 0o600, dir_fd=dl_fd)
    try:
        lst = os.fstat(lfd)
        if not stat.S_ISREG(lst.st_mode):
            raise ValueError("non-regular manifest lock file forbidden")
        os.fchmod(lfd, 0o600)
        fcntl.flock(lfd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lfd, fcntl.LOCK_UN)
    finally:
        os.close(lfd)


def _extract_location_header(headers: Any) -> str:
    if isinstance(headers, dict):
        for k, v in headers.items():
            if str(k).lower() == "location" and v:
                return str(v).splitlines()[0].strip()
    elif isinstance(headers, list):
        for item in headers:
            if isinstance(item, dict) and str(item.get("name") or "").lower() == "location" and item.get("value"):
                return str(item["value"]).splitlines()[0].strip()
    return ""


def _match_and_strip_hop_header(req_headers: Any, expected_nonce: str) -> list[dict[str, str]] | None:
    """If `req_headers` carries `X-MedCare-Hop == expected_nonce`, return stripped header list for `Fetch.continueRequest`."""
    if not expected_nonce or not isinstance(req_headers, dict):
        return None
    matched = False
    cleaned: list[dict[str, str]] = []
    for k, v in req_headers.items():
        ks = str(k)
        vs = "" if v is None else str(v)
        if ks.lower() == HOP_HEADER_NAME.lower():
            if vs.strip() == expected_nonce:
                matched = True
            continue
        cleaned.append({"name": ks, "value": vs})
    return cleaned if matched else None


def _headers_have_hop_nonce(req_headers: Any, expected_nonce: str) -> bool:
    if not expected_nonce or not isinstance(req_headers, dict):
        return False
    for k, v in req_headers.items():
        if str(k).lower() == HOP_HEADER_NAME.lower() and str(v or "").strip() == expected_nonce:
            return True
    return False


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
    with (
        sess_mod.open_pinned_case_dir(layout["profile_dir"], create=False) as (prof_p, prof_fd),
        sess_mod.open_pinned_case_dir(layout["state_dir"], create=False) as (st_p, st_fd),
    ):
        target_dir_p, target_dir_fd = sess_mod.walk_subdir_nofollow(
            prof_fd, prof_p, [dest, *subdir_parts], create=True, mode=0o700, enforce_private_leaf=True
        )
        dl_dir, dl_fd = sess_mod.walk_subdir_nofollow(
            st_fd, st_p, ["browser-downloads"], create=True, mode=0o700, enforce_private_leaf=True
        )
        try:
            tmp_name = f".{filename}.dl.{os.getpid()}.{secrets.token_hex(6)}"
            h = hashlib.sha256()
            size_bytes = 0
            old_umask = os.umask(0o077)
            tfd = -1
            tmp_exists = False
            try:
                tfd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_nofollow, 0o600, dir_fd=target_dir_fd)
                tmp_exists = True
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

                digest = h.hexdigest()
                stem, ext = _split_stem_ext(filename)
                final_filename = ""
                deduplicated = False

                with _manifest_flock_at_fd(dl_fd):
                    for idx in range(0, 10000):
                        cand = filename if idx == 0 else f"{stem}_{idx}{ext}"
                        if len(cand) > 128 or not SAFE_FILENAME_RE.fullmatch(cand):
                            cand = f"{stem[:80]}_{idx}{ext[:24]}"
                        existing_info = _sha256_regular_at_fd(target_dir_fd, cand)
                        if existing_info is not None:
                            ex_sha, ex_size = existing_info
                            if ex_sha == digest and ex_size == size_bytes:
                                os.unlink(tmp_name, dir_fd=target_dir_fd)
                                tmp_exists = False
                                final_filename = cand
                                deduplicated = True
                                break
                            continue
                        try:
                            os.link(tmp_name, cand, src_dir_fd=target_dir_fd, dst_dir_fd=target_dir_fd, follow_symlinks=False)
                        except FileExistsError:
                            continue
                        os.unlink(tmp_name, dir_fd=target_dir_fd)
                        tmp_exists = False
                        os.fsync(target_dir_fd)
                        final_filename = cand
                        break

                    if not final_filename:
                        raise RuntimeError(f"unable to allocate non-colliding filename for {filename!r}")

                    saved_path = target_dir_p / final_filename
                    rel_path = saved_path.relative_to(prof_p).as_posix()
                    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
                    entry = {
                        "filename": final_filename,
                        "requested_filename": filename,
                        "rel_path": rel_path,
                        "sha256": digest,
                        "size_bytes": size_bytes,
                        "deduplicated": deduplicated,
                        "content_type": cdp._normalize_safe_mime(content_type),
                        "source_origin": origin,
                        "source_path_template": path_template,
                        "backend": backend_used,
                        "downloaded_at": now_iso,
                    }

                    existing_raw = sess_mod.read_regular_at_fd(dl_fd, "manifest.json", max_bytes=8 * 1024 * 1024)
                    manifest_obj: dict = {"schema": "medcare.portal_download_manifest.v1", "items": []}
                    if existing_raw:
                        loaded = json.loads(existing_raw.decode("utf-8"))
                        if not isinstance(loaded, dict) or not isinstance(loaded.get("items"), list):
                            raise ValueError("corrupt browser-downloads/manifest.json structure")
                        manifest_obj = loaded

                    items_list: list[dict] = [x for x in manifest_obj["items"] if isinstance(x, dict)]
                    existing_idx = next((i for i, x in enumerate(items_list) if x.get("rel_path") == rel_path), None)
                    if existing_idx is not None:
                        if items_list[existing_idx].get("sha256") != digest:
                            raise RuntimeError(f"manifest integrity conflict at {rel_path}")
                        items_list[existing_idx]["last_verified_at"] = now_iso
                    else:
                        items_list.append(entry)
                    manifest_obj["items"] = items_list

                    sess_mod.atomic_write_secret_at_fd(
                        dl_fd,
                        "manifest.json",
                        (json.dumps(manifest_obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
                        mode=0o600,
                    )
                    manifest_path = dl_dir / "manifest.json"
            except BaseException:
                if tfd >= 0:
                    os.close(tfd)
                if tmp_exists:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(tmp_name, dir_fd=target_dir_fd)
                raise
            finally:
                os.umask(old_umask)
        finally:
            os.close(dl_fd)
            os.close(target_dir_fd)

    return {
        "ok": True,
        "saved_path": str(saved_path),
        "filename": final_filename,
        "rel_path": rel_path,
        "sha256": digest,
        "size_bytes": size_bytes,
        "deduplicated": deduplicated,
        "content_type": entry["content_type"],
        "backend": backend_used,
        "manifest_path": str(manifest_path),
        "manifest_entry": entry,
    }


def _find_or_open_same_origin_tab(
    base_cdp: str,
    target_origin: str,
    *,
    allow_hosts: Sequence[str] | None,
    deny_hosts: Sequence[str] | None,
    allow_private_network: bool = False,
    timeout: float,
) -> tuple[dict, str | None]:
    _, cdp_host, cdp_port = cdp.validate_cdp_endpoint(base_cdp)
    cdp_scheme = "https" if base_cdp.startswith("https://") else "http"
    tabs = cdp.cdp_http_json(base_cdp, "/json/list", method="GET", timeout=min(timeout, 5.0))
    if isinstance(tabs, list):
        for t in tabs:
            if not isinstance(t, dict) or t.get("type") != "page" or not t.get("webSocketDebuggerUrl"):
                continue
            u = str(t.get("url") or "")
            if not u.startswith(("http://", "https://")):
                continue
            if cdp.canonical_origin(u) == target_origin:
                cdp.validate_navigation_url(
                    u,
                    cdp_url=base_cdp,
                    allow_hosts=allow_hosts,
                    deny_hosts=deny_hosts,
                    same_origin=target_origin,
                    resolve_dns=True,
                    allow_private_network=allow_private_network,
                )
                pinned_ws = cdp.verify_ws_bound_to_cdp(
                    str(t["webSocketDebuggerUrl"]), cdp_scheme=cdp_scheme, cdp_host=cdp_host, cdp_port=cdp_port
                )
                return dict(t, webSocketDebuggerUrl=pinned_ws), None

    created = cdp._open_new_blank_tab(base_cdp, timeout=min(timeout, 5.0))
    return created, str(created["id"])


def _build_manual_hop_fetch_js(
    hop_url: str,
    *,
    hop_nonce: str,
    max_bytes: int,
    inline_cap: int,
    slot_key: str,
) -> str:
    return f"""
    (async () => {{
      const resp = await fetch({json.dumps(hop_url)}, {{
        method: "GET",
        mode: "same-origin",
        credentials: "include",
        redirect: "manual",
        headers: {{ {json.dumps(HOP_HEADER_NAME)}: {json.dumps(hop_nonce)} }}
      }});
      if (resp.type === "opaqueredirect" || (resp.status >= 300 && resp.status < 400)) {{
        return {{
          ok: false,
          isRedirect: true,
          status: resp.status || 302,
          redirectLocation: String(resp.headers.get("location") || "")
        }};
      }}
      const finalUrl = String(resp.url || {json.dumps(hop_url)});
      if (!resp.ok) {{
        return {{ ok: false, isRedirect: false, status: resp.status, finalUrl }};
      }}
      const ctype = String(resp.headers.get("content-type") || "");
      const cdisp = String(resp.headers.get("content-disposition") || "");
      const reader = resp.body ? resp.body.getReader() : null;
      const maxBytes = {int(max_bytes)};
      const inlineCap = {int(inline_cap)};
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


def download_via_cdp(
    case_dir: str | Path,
    target_url: str,
    *,
    cdp_url: str = f"http://127.0.0.1:{sess_mod.DEFAULT_CDP_PORT}",
    dest: str = "inbox",
    subdir: str = "",
    filename: str = "",
    allow_hosts: Sequence[str] | None = None,
    deny_hosts: Sequence[str] | None = None,
    allow_private_network: bool = False,
    profile: str | None = None,
    max_bytes: int = 512 * 1024 * 1024,
    timeout: float = 60.0,
) -> dict:
    base_cdp, _, _ = cdp.validate_cdp_endpoint(cdp_url)
    sp = cdp.validate_navigation_url(
        target_url,
        cdp_url=base_cdp,
        allow_hosts=allow_hosts,
        deny_hosts=deny_hosts,
        resolve_dns=True,
        allow_private_network=allow_private_network,
    )
    eff_dest, subdir_parts = validate_dest_and_subdir(dest, subdir)
    explicit_fn = validate_explicit_filename(filename) if filename else ""
    layout = sess_mod.resolve_case_layout(case_dir, profile=profile, create=True)

    target_origin = cdp.canonical_origin(sp)
    path_tmpl = cdp.normalize_path_template(sp.path)
    slot_key = f"__mc_dl_{secrets.token_hex(8)}"

    target_tab, created_tab_id = _find_or_open_same_origin_tab(
        base_cdp,
        target_origin,
        allow_hosts=allow_hosts,
        deny_hosts=deny_hosts,
        allow_private_network=allow_private_network,
        timeout=timeout,
    )
    blocked_urls: list[str] = []
    hop_state: dict[str, Any] = {"nonce": "", "net_ids": set(), "location": ""}
    ws_ref: cdp.CdpWebSocket | None = None
    guard_hook = None

    def _on_paused_allowed(params: dict) -> list[dict[str, str]] | None:
        nonce = str(hop_state["nonce"])
        req_hdrs = (params.get("request") or {}).get("headers")
        cleaned = _match_and_strip_hop_header(req_hdrs, nonce)
        if cleaned is not None:
            nid = str(params.get("networkId") or "")
            rid = str(params.get("requestId") or "")
            if nid:
                hop_state["net_ids"].add(nid)
            if rid:
                hop_state["net_ids"].add(rid)
        return cleaned

    def _on_redirect_evt(evt: dict) -> None:
        m = evt.get("method")
        params = evt.get("params") or {}
        if m == "Network.requestWillBeSent":
            req_hdrs = (params.get("request") or {}).get("headers")
            if _headers_have_hop_nonce(req_hdrs, str(hop_state["nonce"])):
                rid = str(params.get("requestId") or "")
                if rid:
                    hop_state["net_ids"].add(rid)
        elif m == "Network.responseReceivedExtraInfo":
            rid = str(params.get("requestId") or "")
            if not rid or rid not in hop_state["net_ids"]:
                return
            sc = int(params.get("statusCode") or 0)
            if 300 <= sc < 400:
                loc = _extract_location_header(params.get("headers"))
                if loc:
                    hop_state["location"] = loc
        elif m == "Network.responseReceived":
            rid = str(params.get("requestId") or "")
            if not rid or rid not in hop_state["net_ids"]:
                return
            resp = params.get("response") or {}
            sc = int(resp.get("status") or 0)
            if 300 <= sc < 400:
                loc = _extract_location_header(resp.get("headers"))
                if loc:
                    hop_state["location"] = loc

    try:
        ws_ref = cdp.CdpWebSocket(str(target_tab["webSocketDebuggerUrl"]), timeout=timeout)
        ws_ref.add_event_hook(_on_redirect_evt)
        guard_hook = cdp._install_request_guard(
            ws_ref,
            cdp_url=base_cdp,
            allow_hosts=allow_hosts,
            deny_hosts=deny_hosts,
            blocked_urls_out=blocked_urls,
            same_origin=target_origin,
            allow_private_network=allow_private_network,
            on_paused_allowed=_on_paused_allowed,
        )
        if created_tab_id is not None:
            cdp._navigate_and_verify_final_url(
                ws_ref,
                f"{target_origin}/",
                cdp_url=base_cdp,
                allow_hosts=allow_hosts,
                deny_hosts=deny_hosts,
                same_origin=target_origin,
                allow_private_network=allow_private_network,
                timeout=timeout,
            )

        cur_url = target_url
        meta: dict | None = None
        for hop in range(MAX_REDIRECT_HOPS + 1):
            cdp.validate_navigation_url(
                cur_url,
                cdp_url=base_cdp,
                allow_hosts=allow_hosts,
                deny_hosts=deny_hosts,
                same_origin=target_origin,
                resolve_dns=True,
                allow_private_network=allow_private_network,
            )
            hop_nonce = secrets.token_hex(12)
            hop_state["nonce"] = hop_nonce
            hop_state["net_ids"] = set()
            hop_state["location"] = ""

            hop_js = _build_manual_hop_fetch_js(
                cur_url,
                hop_nonce=hop_nonce,
                max_bytes=max_bytes,
                inline_cap=CHUNK_RAW_BYTES,
                slot_key=slot_key,
            )
            eval_out = ws_ref.call(
                "Runtime.evaluate",
                {"expression": hop_js, "awaitPromise": True, "returnByValue": True},
                timeout=timeout,
            )
            if blocked_urls:
                raise PermissionError(f"same-origin / SSRF guard blocked download request: {blocked_urls[0]}")
            if eval_out.get("exceptionDetails"):
                raise RuntimeError(f"CDP same-origin fetch failed: {eval_out['exceptionDetails'].get('text', 'JS exception')}")
            cand_meta = (eval_out.get("result") or {}).get("value")
            if not isinstance(cand_meta, dict):
                raise RuntimeError("empty CDP fetch result")

            if cand_meta.get("isRedirect"):
                if hop >= MAX_REDIRECT_HOPS:
                    raise RuntimeError(f"portal download exceeded max_redirects ({MAX_REDIRECT_HOPS})")
                if not cand_meta.get("redirectLocation") and not hop_state["location"]:
                    ws_ref.pump_events(0.05)
                loc = str(cand_meta.get("redirectLocation") or hop_state["location"] or "").strip()
                if not loc:
                    raise PermissionError("portal returned redirect without correlated Location header (fail-closed)")
                cur_url = urllib.parse.urljoin(cur_url, loc)
                continue

            meta = cand_meta
            break

        if meta is None or not meta.get("ok"):
            err_detail = meta if isinstance(meta, dict) else {"error": "empty_response"}
            if err_detail.get("error") == "max_bytes_exceeded":
                raise ValueError(f"portal response exceeded max_bytes ({max_bytes})")
            raise RuntimeError(f"portal HTTP fetch failed (status={err_detail.get('status')}): {path_tmpl}")

        final_u = str(meta.get("finalUrl") or cur_url)
        cdp.validate_navigation_url(
            final_u,
            cdp_url=base_cdp,
            allow_hosts=allow_hosts,
            deny_hosts=deny_hosts,
            same_origin=target_origin,
            resolve_dns=True,
            allow_private_network=allow_private_network,
        )

        ctype = str(meta.get("ctype") or "")
        cdisp = str(meta.get("cdisp") or "")
        eff_fn = explicit_fn or derive_safe_filename(cur_url, cdisp, ctype)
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
                    assert ws_ref is not None
                    s_res = ws_ref.call("Runtime.evaluate", {"expression": slice_js, "returnByValue": True}, timeout=timeout)
                    b64_part = (s_res.get("result") or {}).get("value")
                    if not isinstance(b64_part, str):
                        raise RuntimeError("missing chunk buffer during segmented CDP download")
                    yield base64.b64decode(b64_part)
                    offset = end
            finally:
                if ws_ref is not None:
                    with contextlib.suppress(Exception):
                        ws_ref.call("Runtime.evaluate", {"expression": f"delete window[{json.dumps(slot_key)}]; true"}, timeout=3.0)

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
        try:
            if ws_ref is not None:
                ws_ref.remove_event_hook(_on_redirect_evt)
            if created_tab_id is not None:
                if not cdp._close_tab_confirmed(base_cdp, created_tab_id, ws=ws_ref, timeout=5.0):
                    raise RuntimeError(f"unconfirmed_tab_recovery: failed to confirm closure of download tab {created_tab_id}")
            elif ws_ref is not None:
                if guard_hook is not None:
                    ws_ref.remove_event_hook(guard_hook)
                with contextlib.suppress(Exception):
                    ws_ref.call("Fetch.disable", timeout=2.0)
        finally:
            if ws_ref is not None:
                ws_ref.close()


def download_via_playwright(
    case_dir: str | Path,
    target_url: str,
    *,
    cdp_url: str = f"http://127.0.0.1:{sess_mod.DEFAULT_CDP_PORT}",
    dest: str = "inbox",
    subdir: str = "",
    filename: str = "",
    allow_hosts: Sequence[str] | None = None,
    deny_hosts: Sequence[str] | None = None,
    allow_private_network: bool = False,
    profile: str | None = None,
    max_bytes: int = 512 * 1024 * 1024,
    timeout: float = 60.0,
) -> dict:
    if importlib.util.find_spec("playwright") is None:
        raise RuntimeError(
            "Playwright client is not installed. Use default `--backend cdp` (zero dependencies) or install optional "
            "Playwright via `.venv/bin/pip install -r plugins/browser/requirements-browser-client.txt`."
        )
    base_cdp, cdp_host, cdp_port = cdp.validate_cdp_endpoint(cdp_url)
    cdp_scheme = "https" if base_cdp.startswith("https://") else "http"
    ver = cdp.cdp_http_json(base_cdp, "/json/version", method="GET", timeout=min(timeout, 5.0))
    if not isinstance(ver, dict) or not ver.get("webSocketDebuggerUrl"):
        raise RuntimeError("CDP /json/version missing webSocketDebuggerUrl")
    pinned_ws = cdp.verify_ws_bound_to_cdp(
        str(ver["webSocketDebuggerUrl"]), cdp_scheme=cdp_scheme, cdp_host=cdp_host, cdp_port=cdp_port
    )

    sp = cdp.validate_navigation_url(
        target_url,
        cdp_url=base_cdp,
        allow_hosts=allow_hosts,
        deny_hosts=deny_hosts,
        resolve_dns=True,
        allow_private_network=allow_private_network,
    )
    eff_dest, subdir_parts = validate_dest_and_subdir(dest, subdir)
    explicit_fn = validate_explicit_filename(filename) if filename else ""
    layout = sess_mod.resolve_case_layout(case_dir, profile=profile, create=True)
    target_origin = cdp.canonical_origin(sp)
    path_tmpl = cdp.normalize_path_template(sp.path)
    slot_key = f"__mc_pw_dl_{secrets.token_hex(8)}"

    def _run_sync_pw() -> tuple[bytes, str, str, str]:
        from playwright.sync_api import sync_playwright
        blocked_hops: list[str] = []
        hop_state: dict[str, Any] = {"nonce": "", "net_ids": set(), "location": ""}

        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(pinned_ws, timeout=int(timeout * 1000))
            if not browser.contexts:
                raise RuntimeError("connected Chrome session has no active browser context")
            ctx = browser.contexts[0]
            page = ctx.new_page()
            cdp_sess = ctx.new_cdp_session(page)
            try:
                cdp_sess.send("Network.enable")
                cdp_sess.send("Network.setBypassServiceWorker", {"bypass": True})
                cdp_sess.send(
                    "Network.setBlockedURLs",
                    {
                        "urls": [
                            "http://169.254.169.254/*",
                            "https://169.254.169.254/*",
                            "http://metadata.google.internal/*",
                            "https://metadata.google.internal/*",
                            "file://*",
                        ]
                    },
                )

                def _on_req_will_send(params: dict) -> None:
                    req_hdrs = (params.get("request") or {}).get("headers")
                    if _headers_have_hop_nonce(req_hdrs, str(hop_state["nonce"])):
                        rid = str(params.get("requestId") or "")
                        if rid:
                            hop_state["net_ids"].add(rid)

                def _on_paused(params: dict) -> None:
                    req_id = params.get("requestId")
                    req_obj = params.get("request") or {}
                    r_url = str(req_obj.get("url") or "")
                    if not req_id:
                        return
                    if r_url == "" or r_url.startswith("about:blank"):
                        cdp_sess.send("Fetch.continueRequest", {"requestId": req_id})
                        return
                    try:
                        cdp.validate_navigation_url(
                            r_url,
                            cdp_url=base_cdp,
                            allow_hosts=allow_hosts,
                            deny_hosts=deny_hosts,
                            same_origin=target_origin,
                            resolve_dns=True,
                            allow_private_network=allow_private_network,
                        )
                    except (PermissionError, ValueError):
                        blocked_hops.append(r_url)
                        cdp_sess.send("Fetch.failRequest", {"requestId": req_id, "errorReason": "BlockedByClient"})
                    else:
                        cleaned = _match_and_strip_hop_header(req_obj.get("headers"), str(hop_state["nonce"]))
                        cont_args: dict[str, Any] = {"requestId": req_id}
                        if cleaned is not None:
                            nid = str(params.get("networkId") or "")
                            if nid:
                                hop_state["net_ids"].add(nid)
                            hop_state["net_ids"].add(str(req_id))
                            cont_args["headers"] = cleaned
                        cdp_sess.send("Fetch.continueRequest", cont_args)

                def _on_extra_resp(params: dict) -> None:
                    rid = str(params.get("requestId") or "")
                    if not rid or rid not in hop_state["net_ids"]:
                        return
                    sc = int(params.get("statusCode") or 0)
                    if 300 <= sc < 400:
                        loc = _extract_location_header(params.get("headers"))
                        if loc:
                            hop_state["location"] = loc

                def _on_resp(params: dict) -> None:
                    rid = str(params.get("requestId") or "")
                    if not rid or rid not in hop_state["net_ids"]:
                        return
                    resp = params.get("response") or {}
                    sc = int(resp.get("status") or 0)
                    if 300 <= sc < 400:
                        loc = _extract_location_header(resp.get("headers"))
                        if loc:
                            hop_state["location"] = loc

                cdp_sess.on("Network.requestWillBeSent", _on_req_will_send)
                cdp_sess.on("Fetch.requestPaused", _on_paused)
                cdp_sess.on("Network.responseReceivedExtraInfo", _on_extra_resp)
                cdp_sess.on("Network.responseReceived", _on_resp)
                cdp_sess.send("Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]})

                page.goto(f"{target_origin}/", wait_until="domcontentloaded", timeout=int(min(timeout, 15.0) * 1000))
                if blocked_hops:
                    raise PermissionError(f"Playwright CDP Fetch guard blocked {blocked_hops[0]}")

                cur_url = target_url
                meta: dict | None = None
                for hop in range(MAX_REDIRECT_HOPS + 1):
                    cdp.validate_navigation_url(
                        cur_url,
                        cdp_url=base_cdp,
                        allow_hosts=allow_hosts,
                        deny_hosts=deny_hosts,
                        same_origin=target_origin,
                        resolve_dns=True,
                        allow_private_network=allow_private_network,
                    )
                    hop_nonce = secrets.token_hex(12)
                    hop_state["nonce"] = hop_nonce
                    hop_state["net_ids"] = set()
                    hop_state["location"] = ""

                    hop_js = _build_manual_hop_fetch_js(
                        cur_url,
                        hop_nonce=hop_nonce,
                        max_bytes=max_bytes,
                        inline_cap=max_bytes,
                        slot_key=slot_key,
                    )
                    res_obj = page.evaluate(f"() => {hop_js}")
                    if blocked_hops:
                        raise PermissionError(f"Playwright CDP Fetch guard blocked {blocked_hops[0]}")
                    if not isinstance(res_obj, dict):
                        raise RuntimeError("Playwright manual fetch returned non-object payload")
                    if res_obj.get("isRedirect"):
                        if hop >= MAX_REDIRECT_HOPS:
                            raise RuntimeError(f"Playwright download exceeded max_redirects ({MAX_REDIRECT_HOPS})")
                        loc = str(res_obj.get("redirectLocation") or hop_state["location"] or "").strip()
                        if not loc:
                            raise PermissionError("Playwright portal returned redirect without correlated Location header (fail-closed)")
                        cur_url = urllib.parse.urljoin(cur_url, loc)
                        continue
                    meta = res_obj
                    break

                if meta is None or not meta.get("ok"):
                    if isinstance(meta, dict) and meta.get("error") == "max_bytes_exceeded":
                        raise ValueError(f"portal response exceeded max_bytes ({max_bytes})")
                    st_code = meta.get("status") if isinstance(meta, dict) else None
                    raise RuntimeError(f"Playwright same-origin portal GET failed (status={st_code}): {path_tmpl}")

                final_u = str(meta.get("finalUrl") or cur_url)
                cdp.validate_navigation_url(
                    final_u,
                    cdp_url=base_cdp,
                    allow_hosts=allow_hosts,
                    deny_hosts=deny_hosts,
                    same_origin=target_origin,
                    resolve_dns=True,
                    allow_private_network=allow_private_network,
                )
                return (
                    base64.b64decode(str(meta["inlineB64"])),
                    str(meta.get("ctype") or ""),
                    str(meta.get("cdisp") or ""),
                    cur_url,
                )
            finally:
                with contextlib.suppress(Exception):
                    cdp_sess.detach()
                with contextlib.suppress(Exception):
                    page.close()

    try:
        asyncio.get_running_loop()
        in_loop = True
    except RuntimeError:
        in_loop = False

    if in_loop:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            raw_bytes, ctype, cdisp, resolved_url = pool.submit(_run_sync_pw).result(timeout=timeout + 5.0)
    else:
        raw_bytes, ctype, cdisp, resolved_url = _run_sync_pw()

    eff_fn = explicit_fn or derive_safe_filename(resolved_url, cdisp, ctype)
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
    allow_hosts: Sequence[str] | None = None,
    deny_hosts: Sequence[str] | None = None,
    allow_private_network: bool = False,
    profile: str | None = None,
    max_bytes: int = 512 * 1024 * 1024,
    timeout: float = 60.0,
) -> dict:
    b = (backend or "auto").strip().lower()
    if b not in VALID_BACKENDS:
        raise ValueError(f"invalid download backend {backend!r}; choose from {sorted(VALID_BACKENDS)}")
    if b == "playwright":
        return download_via_playwright(
            case_dir,
            target_url,
            cdp_url=cdp_url,
            dest=dest,
            subdir=subdir,
            filename=filename,
            allow_hosts=allow_hosts,
            deny_hosts=deny_hosts,
            allow_private_network=allow_private_network,
            profile=profile,
            max_bytes=max_bytes,
            timeout=timeout,
        )
    return download_via_cdp(
        case_dir,
        target_url,
        cdp_url=cdp_url,
        dest=dest,
        subdir=subdir,
        filename=filename,
        allow_hosts=allow_hosts,
        deny_hosts=deny_hosts,
        allow_private_network=allow_private_network,
        profile=profile,
        max_bytes=max_bytes,
        timeout=timeout,
    )


def agent_browser_hints(
    cdp_url: str,
    session_name: str = "medcare_recon",
    target_url: str = "https://portal.example.org",
    *,
    allow_private_network: bool = False,
) -> dict:
    base_cdp, host, _ = cdp.validate_cdp_endpoint(cdp_url)
    sess = sess_mod.validate_session_id(session_name)
    cdp.validate_navigation_url(target_url, cdp_url=base_cdp, resolve_dns=False, allow_private_network=allow_private_network)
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
