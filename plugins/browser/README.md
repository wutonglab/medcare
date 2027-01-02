# MedCare Hospital Portal Browser Plugin (`plugins/browser`)

Optional, **Zero-PHI** plugin providing an isolated single-container **TigerVNC `Xvnc` + `Openbox` + `xrdp` (`CLIPRDR` + `drdynvc`) + headed official Google Chrome + localhost CDP proxy** session per patient case. Patients or family operators complete live hospital identity / SMS OTP / QR sign-in over Microsoft Remote Desktop while the local MedCare Agent inspects accessibility trees, discovers sanitized API schemas, and pulls authorized DICOM studies or PDF reports directly into `<case>/raw/` or `<case>/inbox/`.

- **Pure CPU VM-Core Preserved**: `src/medcare_engine/` remains 100% free of browser drivers (`playwright`, `aiohttp`, `torch`). Core 36 MCP tools require zero plugins; enabling `browser` adds **5 MCP tools** (`browser_session_status`, `browser_session_probe`, `browser_cdp_a11y`, `browser_cdp_capture`, `browser_portal_download`).

---

## 1. Quickstart (Single-Host Deployment)

```bash
# 1. Build the isolated headed-browser container image once:
./bin/medcare portal build

# 2. Initialize a patient case outside this repo & start an isolated portal session:
./bin/medcare up ~/medcare-cases/case-01 --agent devin
./bin/medcare portal start ~/medcare-cases/case-01 \
  --url https://portal.example.org \
  --session default \
  --rdp-bind 127.0.0.1 --rdp-port 13389 \
  --cdp-port 19222

# 3. Verify MS-RDPBCGR X.224 + headed Chrome CDP readiness (zero-write probe):
./bin/medcare portal status --case ~/medcare-cases/case-01
./bin/medcare portal probe --rdp-host 127.0.0.1 --rdp-port 13389 --cdp-url http://127.0.0.1:19222

# 4. Stop session cleanly (flushes SQLite cookies; add --ephemeral to wipe profile & password):
./bin/medcare portal stop ~/medcare-cases/case-01 --session default
```

To expose the 5 MCP tools inside an Agent session:
```bash
./bin/medcare plugin enable ~/medcare-cases/case-01 browser
./bin/medcare probe ~/medcare-cases/case-01
```

---

## 2. Patient / Operator Sign-In via Microsoft Remote Desktop (Mac / Windows / iPhone)

1. On loopback (`--rdp-bind 127.0.0.1` or `::1`, the default), connect immediately using **`medcare` / `medcare`** (`7` ASCII chars within TigerVNC `VncAuth`'s `8`-character limit; `browser` username alias remains supported). Custom overrides and `--random-password` (generated as `8` printable ASCII chars via `secrets.choice`) must be **`6–8` printable ASCII non-whitespace characters** (`--rdp-password-file <0600_file>`, `MEDCARE_RDP_PASSWORD`, or `--random-password`; `--reuse-password` retains existing legacy `0600` `rdp-password` files on upgraded workspaces).
2. If connecting from a remote laptop/phone while `--rdp-bind 127.0.0.1` is active (recommended default), open an SSH tunnel:
   ```bash
   ssh -L 13389:127.0.0.1:13389 operator@medcare-host.example.org
   ```
   *(If publishing directly to a trusted Tailnet/LAN IP via `--rdp-bind <host_ip>`, the public `'medcare'` preset is refused fail-closed—you must supply a non-default `6–8` char credential via `--rdp-password-file <0600_file>`, `MEDCARE_RDP_PASSWORD`, or `--random-password`.)*
3. Open **Windows App** (macOS / iOS) or **`mstsc.exe`** (Windows) and connect to `127.0.0.1:13389`:
   - **Dynamic Viewport Resize**: Enable *Fit session to window* + *Update session resolution on resize* (`drdynvc` + RANDR resizes Chrome live without restarting or dropping cookies; initial baseline is `1920x1080` 96 DPI). On macOS Retina displays, uncheck *Optimize for Retina displays* for natural 1x scaling, or zoom Chrome (`Ctrl`+`+` to `150%`).
   - **Bidirectional Unicode Clipboard**: `xrdp-chansrv` (`CLIPRDR` / `CF_UNICODETEXT`) syncs Chinese text and SMS OTP codes natively (`Cmd+C`/`Cmd+V` on Mac <-> `Ctrl+C`/`Ctrl+V` inside Linux Chrome).
4. Complete SMS OTP / QR login and close the RDP window—`Xvnc :99` and Chrome stay running in the background for CDP intake.

---

## 3. L4 -> L2 Hospital Portal Intake Workflow

Follow the **No-More-Than-Twice** rule: use L4 (`a11y` + `capture`) only to understand an unfamiliar portal, then pull files deterministically via L2 same-origin `download` (zero screenshots, zero Cookie export):

```bash
# L4 Step A — Compact interactive accessibility tree (@e1, role, name, value; password fields redacted):
./bin/medcare portal a11y --cdp-url http://127.0.0.1:19222 --interactive-only

# L4 Step B — Zero-PHI XHR/Fetch schema capture (scrubs all raw values, query values & IDs):
./bin/medcare portal capture --cdp-url http://127.0.0.1:19222 \
  --duration 10 --allow-host portal.example.org

# L2 Step C — Same-origin authenticated download into <case>/raw/<subdir>/ or <case>/inbox/ with SHA-256 manifest:
./bin/medcare portal download ~/medcare-cases/case-01 \
  --cdp-url http://127.0.0.1:19222 \
  --target-url https://portal.example.org/api/v1/dicom/archive.zip \
  --dest raw --subdir CT_2026 --filename archive.zip

# Index downloaded DICOMs & extract inbox PDFs offline:
./bin/medcare up ~/medcare-cases/case-01 --agent devin
```

### Optional Interactive Companions
- **Playwright (`connect_over_cdp`)**: Install in an optional client venv (`.venv/bin/pip install -r plugins/browser/requirements-browser-client.txt`) and pass `--backend playwright` when portal downloads require browser download-stream events.
- **`vercel-labs/agent-browser` (pinned `v0.45.1`, Apache-2.0)**: Always isolate into a pinned tab—never run `open` on an active tab:
  ```bash
  NO_PROXY="127.0.0.1" agent-browser --session medcare_recon --cdp http://127.0.0.1:19222 --pin-tab tab new https://portal.example.org --json
  NO_PROXY="127.0.0.1" agent-browser --session medcare_recon --cdp http://127.0.0.1:19222 snapshot -i
  NO_PROXY="127.0.0.1" agent-browser --session medcare_recon --cdp http://127.0.0.1:19222 tab close
  NO_PROXY="127.0.0.1" agent-browser --session medcare_recon --cdp http://127.0.0.1:19222 close
  ```

---

## 4. Security & Medical Privacy Boundaries

- **Localhost-Only & Bridge-Isolated CDP**: `--cdp-bind` defaults to `127.0.0.1` (rejecting `0.0.0.0`/`::`), containers attach to an ICC-disabled bridge (`medcare-browser-isolated`, `enable_icc=false`), `cdp_proxy.py` rejects non-loopback `Host` and cross-origin `Origin` headers (`HTTP 403`), and MCP tools fail closed unless cryptographically bound to the active case/profile/container.
- **Zero-Argv / Zero-Inspect Secret Delivery & Host UID Preservation**: Loopback default `medcare` or custom `6–8` char `0600` RDP passwords (`--rdp-password-file`, `MEDCARE_RDP_PASSWORD` stripped from child Docker CLI environments, or `8`-char `--random-password`; public `'medcare'` preset refused on non-loopback `--rdp-bind`) are mounted read-only at `/run/medcare-browser/rdp-password:ro` (never via `docker run` `-e`, `docker inspect`, or logs), and container `medcare` processes adopt the caller's `HOST_UID:HOST_GID` without altering host `0700` case directory ownership.
- **Strict Case-Scoped Mounts (`O_NOFOLLOW`) & Zero-Overwrite Downloads**: Keeps directory descriptors pinned across `docker run` (`/data/inbox`, `/data/raw`, `/data/profile`), blocks symlink/`..` traversal, deduplicates or suffixes colliding download filenames atomically (`os.link`), and serializes `0600` SHA-256 manifests under `flock`.
- **Pre-Request SSRF & Declarative Schema Allowlist**: Disables control-plane redirects, pins `webSocketDebuggerUrl`, enforces pre-request DNS/IP SSRF + same-origin guards (`Fetch.enable` / `page.route`), and omits raw `page_url` / undeclared keys (`--allow-segment` / `--allow-key`) in `capture`.
