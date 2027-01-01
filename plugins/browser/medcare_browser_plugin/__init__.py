"""Pluggable Isolated Headed-Browser & Hospital Portal Intake Extension (`plugins/browser`).

All MCP tools fail closed unless an active container session is cryptographically bound
to the active patient workspace (`viewer.home()` / `MEDCARE_PATIENT_DIR`), active profile,
and session ID—never falling back to shared default ports.
"""
from __future__ import annotations

import subprocess
from . import cdp, download, session as sess_mod

PLUGIN_TOOLS = frozenset({
    "browser_session_status",
    "browser_session_probe",
    "browser_cdp_a11y",
    "browser_cdp_capture",
    "browser_portal_download",
})


def _resolve_bound_mcp_endpoints(
    sess_name: str,
    cfg: dict,
    *,
    rdp_host: str = "",
    rdp_port: int = 0,
    cdp_url: str = "",
) -> tuple[object, str | None, str, int, str]:
    case_dir, prof = sess_mod.resolve_active_workspace_case_dir()
    eff_session = sess_mod.validate_session_id(sess_name or str(cfg.get("session") or "default"))
    bound = sess_mod.verify_bound_case_session(
        case_dir,
        session=eff_session,
        profile=prof,
        expected_cdp_url=cdp_url or str(cfg.get("cdp_url") or ""),
        expected_rdp_host=rdp_host or str(cfg.get("rdp_host") or ""),
        expected_rdp_port=int(rdp_port or cfg.get("rdp_port") or 0),
    )
    return case_dir, prof, str(bound["rdp_host"]), int(bound["rdp_port"]), str(bound["cdp_url"])


def register_tools(mcp, plugin_cfg: dict | None = None) -> None:
    cfg = dict(plugin_cfg or {})

    @mcp.tool(structured_output=False)
    def browser_session_status(session: str = "") -> dict:
        """[Browser Plugin] List isolated headed-Chrome/RDP container status and verified binding scoped to the active patient workspace."""
        case_dir, prof = sess_mod.resolve_active_workspace_case_dir()
        return sess_mod.status_sessions(case_dir, session=session or None, profile=prof)

    @mcp.tool(structured_output=False)
    def browser_session_probe(
        session: str = "default",
        rdp_host: str = "",
        rdp_port: int = 0,
        cdp_url: str = "",
    ) -> dict:
        """[Browser Plugin] Zero-write protocol healthcheck on the active case's bound browser container (MS-RDPBCGR X.224 + headed Chrome CDP)."""
        _, _, rh, rp, cu = _resolve_bound_mcp_endpoints(
            session, cfg, rdp_host=rdp_host, rdp_port=rdp_port, cdp_url=cdp_url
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
        """[Browser Plugin] Inspect compact accessibility tree (@e1, role, name, value; passwords redacted) on the active case's bound browser session."""
        _, _, _, _, eff_cdp = _resolve_bound_mcp_endpoints(session, cfg, cdp_url=cdp_url)
        res = cdp.cdp_a11y(
            eff_cdp,
            url=url or None,
            interactive_only=interactive_only,
            allow_hosts=allow_hosts,
            deny_hosts=deny_hosts,
        )
        if res.get("page_origin"):
            res["agent_browser_hints"] = download.agent_browser_hints(eff_cdp, target_url=res["page_origin"])
        return res

    @mcp.tool(structured_output=False)
    def browser_cdp_capture(
        cdp_url: str = "",
        url: str = "",
        duration: float = 10.0,
        allow_hosts: list[str] | None = None,
        deny_hosts: list[str] | None = None,
        allow_segments: list[str] | None = None,
        allow_keys: list[str] | None = None,
        session: str = "default",
    ) -> dict:
        """[Browser Plugin] Capture allowlisted XHR/Fetch portal endpoints and declarative JSON schemas (zero raw URL/values) on the bound session."""
        binding_exc: Exception | None = None
        eff_cdp = ""
        try:
            _, _, _, _, eff_cdp = _resolve_bound_mcp_endpoints(session, cfg, cdp_url=cdp_url)
        except PermissionError:
            binding_exc = PermissionError(cdp.CAPTURE_CLOSED_ERROR_MESSAGES["capture_binding_refused"])
        except ValueError:
            binding_exc = ValueError(cdp.CAPTURE_CLOSED_ERROR_MESSAGES["capture_invalid_endpoint"])
        except (TimeoutError, subprocess.TimeoutExpired):
            binding_exc = TimeoutError(cdp.CAPTURE_CLOSED_ERROR_MESSAGES["capture_timeout"])
        except Exception:
            binding_exc = PermissionError(cdp.CAPTURE_CLOSED_ERROR_MESSAGES["capture_binding_refused"])
        if binding_exc is not None:
            raise binding_exc from None

        capture_exc: Exception | None = None
        try:
            return cdp.cdp_capture(
                eff_cdp,
                url=url or None,
                duration=duration,
                allow_hosts=allow_hosts,
                deny_hosts=deny_hosts,
                allow_segments=allow_segments,
                allow_keys=allow_keys,
            )
        except (PermissionError, ValueError, TimeoutError, ConnectionError, RuntimeError) as exc:
            msg = str(exc)
            if msg in cdp.CAPTURE_CLOSED_ERROR_MESSAGES.values():
                capture_exc = type(exc)(msg)
            else:
                capture_exc = RuntimeError(cdp.CAPTURE_CLOSED_ERROR_MESSAGES["capture_navigation_failed"])
        except Exception:
            capture_exc = RuntimeError(cdp.CAPTURE_CLOSED_ERROR_MESSAGES["capture_navigation_failed"])
        raise capture_exc from None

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
        """[Browser Plugin] Download authorized portal file/DICOM/PDF inside the active case's bound browser session into inbox/ or raw/ with SHA-256 verification."""
        case_dir, prof, _, _, eff_cdp = _resolve_bound_mcp_endpoints(session, cfg, cdp_url=cdp_url)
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
