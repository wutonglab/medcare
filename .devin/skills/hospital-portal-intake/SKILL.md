---
name: hospital-portal-intake
description: Patient-authorized hospital web portal intake via isolated headed-Chrome + Microsoft RDP (SMS OTP / QR sign-in) and localhost CDP L4-to-L2 schema discovery & same-origin DICOM/report download.
allowed-tools:
  - read
  - grep
  - glob
  - exec
---

# Hospital Portal Intake Playbook (`plugins/browser` · L4 -> L2)

Use this workflow when a patient or authorized family operator wants to retrieve cloud-film DICOM studies (`CT`, `MR`, `CBCT`, `DR`) or hospital lab/pathology/discharge PDFs from a hospital web portal that requires live identity verification, SMS OTP, or mobile QR login.

## Step 1 — Launch an Isolated Per-Case Browser Session (`medcare portal start`)
1. Always keep patient workspaces **outside** the `medcare` engine repository (e.g. `~/medcare-cases/case-01`).
2. Build the container image once (`./bin/medcare portal build`), then start a case-isolated headed Chrome + `xrdp` session:
   ```bash
   ./bin/medcare portal start ~/medcare-cases/case-01 \
     --url https://portal.example.org \
     --session default \
     --rdp-bind 127.0.0.1 --rdp-port 13389 \
     --cdp-port 19222
   ```
   *(Pass `--ephemeral` when the user wants cookies, profile storage, and the RDP password file wiped automatically on `stop`; pass `--random-password` [8 chars], `--rdp-password-file <0600_file>`, or `MEDCARE_RDP_PASSWORD` [6–8 printable ASCII chars for TigerVNC VncAuth] to override the loopback-only default `medcare` / `medcare` login—required whenever `--rdp-bind` is non-loopback.)*
3. Direct the user to open **Microsoft Windows App** (macOS / iOS) or **`mstsc.exe`** (Windows), tunnel `13389` over SSH if remote (`ssh -L 13389:127.0.0.1:13389 operator@medcare-host.example.org`), sign in with default credentials **`medcare` / `medcare`** (or read `<case>/state/browser-sessions/<session>/rdp-password` if overridden—never echo custom passwords into chat or logs), and complete SMS OTP / QR sign-in. Closing the RDP window leaves `Xvnc :99` and Chrome running.

## Step 2 — Verify Readiness & Explore Structure (`L4` -> `L2`, No-More-Than-Twice Rule)
1. Confirm both MS-RDPBCGR X.224 and non-headless desktop Chrome CDP are healthy:
   ```bash
   ./bin/medcare portal probe --rdp-host 127.0.0.1 --rdp-port 13389 --cdp-url http://127.0.0.1:19222
   ```
2. Inspect the authenticated portal without screenshots or Cookie export:
   - **Accessibility Snapshot (`@eN`)**: `./bin/medcare portal a11y --cdp-url http://127.0.0.1:19222 --interactive-only`
   - **Zero-PHI Endpoint & Schema Capture**: `./bin/medcare portal capture --cdp-url http://127.0.0.1:19222 --duration 10 --allow-host portal.example.org` (scrubs all raw query/JSON values and dynamic path IDs).
   - If using `vercel-labs/agent-browser` (`v0.45.1`), always attach via `--session <id> --cdp http://127.0.0.1:19222 --pin-tab tab new <url>` (never `open <url>` on an active tab) and finish with two-step `tab close` + `close`.

## Step 3 — Pull Authorized DICOMs & Reports (`medcare portal download` -> `medcare up`)
1. Execute same-origin authenticated downloads directly into `<case>/raw/<StudyName>/` or `<case>/inbox/` (`O_NOFOLLOW` traversal guard + SHA-256 manifest at `<case>/state/browser-downloads/manifest.json`):
   ```bash
   ./bin/medcare portal download ~/medcare-cases/case-01 \
     --cdp-url http://127.0.0.1:19222 \
     --target-url https://portal.example.org/api/v1/studies/export.dcm \
     --dest raw --subdir Portal_CT --filename slice_001.dcm
   ```
2. Stop the browser session cleanly (`./bin/medcare portal stop ~/medcare-cases/case-01 --session default` flushes SQLite cookies via `SIGTERM` to root Chrome before container stop), unpack any downloaded `.zip` inside `<case>/raw/<StudyName>/` after checking archive paths, and run `./bin/medcare up ~/medcare-cases/case-01 --agent devin` to index 16-bit DICOMs and extract `inbox/` drafts offline.

## Step 4 — Security & Privacy Redlines
- **Localhost CDP Only**: Never bind `--cdp-bind` to `0.0.0.0` or `::`; keep CDP on `127.0.0.1`.
- **Zero Credential Leakage**: Never pass portal passwords, SMS OTPs, Cookies, or RDP passwords in CLI flags, Docker `-e` env vars, or Git commits.
- **Caller-Side PHI Discipline**: Redact patient identifiers before sending any unredacted `inbox/` text to external cloud models, and preserve strict 4-way clinical evidence separation (`clinical-review`).
