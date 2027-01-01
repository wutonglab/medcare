"""Pluggable Isolated Headed-Browser & Hospital Portal Intake Extension (`plugins/browser`)."""
from __future__ import annotations

import json, os
from . import cdp, download, session as sess_mod

PLUGIN_TOOLS = frozenset({
    "browser_session_status",
    "browser_session_probe",
    "browser_cdp_a11y",
    "browser_cdp_capture",
    "browser_portal_download",
})


def _resolve_session_endpoints(
    case_dir,
    prof: str | None,
    sess_name: str,
    cfg: dict,
    *,
    rdp_host: str = "",
    rdp_port: int = 0,
    cdp_url: str = "",
) -> tuple[str, int, str]:
    eff_session = sess_mod.validate_session_id(sess_name or str(cfg.get("session") or "default"))
    eff_rdp_host = (rdp_host or str(cfg.get("rdp_host") or "")).strip()
    eff_rdp_port = int(rdp_port or cfg.get("rdp_port") or 0)
    eff_cdp_url = (cdp_url or str(cfg.get("cdp_url") or "")).strip()

    try:
        layout = sess_mod.resolve_case_layout(case_dir, profile=prof, create=False)
        with sess_mod.open_pinned_case_dir(layout["state_dir"], create=False) as (st_p, st_fd):
            _, sfd = sess_mod.walk_subdir_nofollow(st_fd, st_p, ["browser-sessions", eff_session], create=False)
            try:
                raw_m = sess_mod.read_regular_at_fd(sfd, "session.json")
            finally:
                os.close(sfd)
        if raw_m:
            meta = json.loads(raw_m.decode("utf-8"))
            if isinstance(meta, dict):
                if not eff_cdp_url and meta.get("cdp_url"):
                    eff_cdp_url = str(meta["cdp_url"])
                if not eff_rdp_port and meta.get("rdp_port"):
                    eff_rdp_port = int(meta["rdp_port"])
                if not eff_rdp_host and meta.get("rdp_bind"):
                    rb = str(meta["rdp_bind"])
                    eff_rdp_host = "127.0.0.1" if rb in ("0.0.0.0", "::") else rb
    except Exception:
        pass

    return (
        eff_rdp_host or "127.0.0.1",
        eff_rdp_port or sess_mod.DEFAULT_RDP_PORT,
        eff_cdp_url or f"http://127.0.0.1:{sess_mod.DEFAULT_CDP_PORT}",
    )


def register_tools(mcp, plugin_cfg: dict | None = None) -> None:
    cfg = dict(plugin_cfg or {})

    @mcp.tool(structured_output=False)
    def browser_session_status(session: str = "") -> dict:
        """[Browser Plugin] List isolated headed-Chrome/RDP container status and local metadata scoped to the active patient workspace."""
        case_dir, prof = sess_mod.resolve_active_workspace_case_dir()
        return sess_mod.status_sessions(case_dir, session=session or None, profile=prof)

    @mcp.tool(structured_output=False)
    def browser_session_probe(
        session: str = "default",
        rdp_host: str = "",
        rdp_port: int = 0,
        cdp_url: str = "",
    ) -> dict:
        """[Browser Plugin] Zero-write protocol healthcheck verifying MS-RDPBCGR X.224 handshake and non-headless desktop Chrome CDP readiness."""
        case_dir, prof = sess_mod.resolve_active_workspace_case_dir()
        rh, rp, cu = _resolve_session_endpoints(
            case_dir, prof, session, cfg, rdp_host=rdp_host, rdp_port=rdp_port, cdp_url=cdp_url
        )
        return sess_mod.probe_session(rh, rp, cu)

    @mcp.tool(structured_output=False)
    def browser_cdp_a11y(
        cdp_url: str = "",
        url: str = "",
        interactive_only: bool = True,
        allow_hosts: list[str] | None = None,
        deny_hosts: list[str] | None = None,
        session: str = "default",
    ) -> dict:
        """[Browser Plugin] Inspect compact accessibility tree (@e1, role, name, value; passwords redacted) on active or isolated pinned portal tab."""
        case_dir, prof = sess_mod.resolve_active_workspace_case_dir()
        _, _, eff_cdp = _resolve_session_endpoints(case_dir, prof, session, cfg, cdp_url=cdp_url)
        res = cdp.cdp_a11y(
            eff_cdp,
            url=url or None,
            interactive_only=interactive_only,
            allow_hosts=allow_hosts,
            deny_hosts=deny_hosts,
        )
        if res.get("page_url", "").startswith(("http://", "https://")):
            res["agent_browser_hints"] = download.agent_browser_hints(eff_cdp, target_url=res["page_url"])
        return res

    @mcp.tool(structured_output=False)
    def browser_cdp_capture(
        cdp_url: str = "",
        url: str = "",
        duration: float = 10.0,
        allow_hosts: list[str] | None = None,
        deny_hosts: list[str] | None = None,
        session: str = "default",
    ) -> dict:
        """[Browser Plugin] Capture allowlisted XHR/Fetch portal endpoints and inferred JSON response schemas with all raw values scrubbed."""
        case_dir, prof = sess_mod.resolve_active_workspace_case_dir()
        _, _, eff_cdp = _resolve_session_endpoints(case_dir, prof, session, cfg, cdp_url=cdp_url)
        return cdp.cdp_capture(
            eff_cdp,
            url=url or None,
            duration=duration,
            allow_hosts=allow_hosts,
            deny_hosts=deny_hosts,
        )

    @mcp.tool(structured_output=False)
    def browser_portal_download(
        target_url: str,
        dest: str = "inbox",
        subdir: str = "",
        filename: str = "",
        cdp_url: str = "",
        backend: str = "auto",
        allow_hosts: list[str] | None = None,
        deny_hosts: list[str] | None = None,
        session: str = "default",
    ) -> dict:
        """[Browser Plugin] Download authorized portal file/DICOM/PDF inside the live authenticated browser session into inbox/ or raw/ with SHA-256 verification."""
        case_dir, prof = sess_mod.resolve_active_workspace_case_dir()
        _, _, eff_cdp = _resolve_session_endpoints(case_dir, prof, session, cfg, cdp_url=cdp_url)
        return download.portal_download(
            case_dir,
            target_url,
            cdp_url=eff_cdp,
            dest=dest,
            subdir=subdir,
            filename=filename,
            backend=backend,
            allow_hosts=allow_hosts,
            deny_hosts=deny_hosts,
            profile=prof,
        )
