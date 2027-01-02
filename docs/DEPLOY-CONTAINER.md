# Unified CPU Container Deployment Guide (`core` & `all-in-one`)

MedCare provides a Zero-PHI, multi-stage Ubuntu 24.04 + Python 3.12 container (`Dockerfile` + `docker-compose.yml`) alongside existing Linux/macOS VM deployment (`scripts/setup.sh` / [`docs/DEPLOY-VM.md`](DEPLOY-VM.md)). One single container image runs the **36 pure-CPU MCP tools**, `:8088` read-only LAN **Report Portal v2** (`/`), local headless Chrome CJK layout/PDF gate (`check-layout --browser-cjk`), and in-container **TigerVNC `Xvnc` + `Openbox` + `xrdp` (`:3389`) + headed official Google Chrome + localhost CDP proxy (`127.0.0.1:9223`)** with **zero `docker.sock` or Docker-in-Docker**.

---

## 1. One-Click Startup (`docker compose` Primary Quickstart)

All patient cases, generated reports, and persistent browser profiles stay on external host volumes (`/data/cases`, `/data/reports`)—never inside the image:

```bash
mkdir -p ~/medcare-data/cases ~/medcare-data/reports
chmod 700 ~/medcare-data/cases ~/medcare-data/reports

# Primary 1-Command Loopback Quickstart: Docker Compose (4 vCPU / 8 GiB RAM / 2 GiB /dev/shm)
# Ready out of the box with medcare / medcare RDP login on 127.0.0.1:13389:
MEDCARE_CASES_HOST_DIR=~/medcare-data/cases \
MEDCARE_REPORTS_HOST_DIR=~/medcare-data/reports \
HOST_UID="$(id -u)" HOST_GID="$(id -g)" \
docker compose up -d --build
```

For raw `docker run` (where Docker host port publication is unmanaged inside the container), mount a `0600` custom `6–8` character printable ASCII secret file at `/run/medcare-browser/rdp-password:ro`:
```bash
docker build -t medcare/all-in-one:latest .
install -m 0600 /dev/null ~/medcare-data/rdp-password
# Write a non-default 6-8 char printable ASCII credential into ~/medcare-data/rdp-password, then:
docker run -d --name medcare \
  --cpus 4 --memory 8g --shm-size 2g --cap-add SYS_ADMIN \
  -p 127.0.0.1:8088:8088 -p 127.0.0.1:13389:3389 \
  -e HOST_UID="$(id -u)" -e HOST_GID="$(id -g)" \
  -v ~/medcare-data/rdp-password:/run/medcare-browser/rdp-password:ro \
  -v ~/medcare-data/cases:/data/cases:rw \
  -v ~/medcare-data/reports:/data/reports:rw \
  medcare/all-in-one:latest
```

Build the lightweight pure-CPU engine-only target (`~250 MB` runtime RSS, no Chrome/xrdp) when browser portal intake is not needed:
```bash
docker build --target core -t medcare/core:latest .
```

---

## 2. Resource-Adaptive Profiles (`MEDCARE_PROFILE=auto|lite|standard|full`)

At startup, `scripts/container-entrypoint.sh` and `medcare runtime` inspect cgroup v2/v1 CPU quota, cgroup/host RAM, `/dev/shm` capacity, image target, and optional remote GPU SSH settings, writing `/run/medcare/runtime-status.json`:

| Profile | Auto-Selection Condition | Active Services | Recommended Host Spec |
|---|---|---|---|
| `lite` | RAM `< 4 GiB`, `/dev/shm < 512 MiB`, or `--target core` | 36 CPU MCP/CLI + `:8088` LAN reports (browser off, prevents OOM) | `2 vCPU / 2–4 GiB RAM` |
| `standard` | RAM `>= 4 GiB` & `/dev/shm >= 512 MiB` on `all-in-one` | 36 CPU MCP/CLI + `:8088` reports + `:3389` RDP + `127.0.0.1:9223` CDP | `4 vCPU / 8 GiB RAM / 2g shm` |
| `full` | `MEDCARE_GPU_HOST` or `MEDCARE_GPU_SSH` configured | `standard` (or `lite` if `< 4 GiB`) + stateless remote GPU SSH probe (+6 GPU tools) | CPU container + remote DGX Spark / GPU node |

Explicit overrides: `MEDCARE_ENABLE_REPORTS=auto|1|0` and `MEDCARE_ENABLE_BROWSER=auto|1|0`. Inspect live status anytime with:
```bash
docker exec medcare medcare runtime
```

---

## 3. Loopback Default RDP Credentials (`medcare` / `medcare`) & Zero-Leak Custom Overrides

- **Loopback Compose Out-of-the-Box Login (`127.0.0.1` / `::1`)**: Stock `docker-compose.yml` binds `127.0.0.1:13389:3389` and sets `MEDCARE_RDP_BIND=127.0.0.1` + `MEDCARE_ALLOW_DEFAULT_RDP_PASSWORD=1`. Connect **Microsoft Windows App** (macOS/iOS) or **`mstsc.exe`** (Windows) to `127.0.0.1:13389` (or over an SSH tunnel `ssh -L 13389:127.0.0.1:13389 operator@medcare-host.example.org`) using default username **`medcare`** and default password **`medcare`** (`7` ASCII chars within TigerVNC `VncAuth`'s `8`-character limit; `browser` username alias remains supported). Unmanaged `docker run` without a custom credential or overriding `RDP_BIND` / `MEDCARE_RDP_BIND` to any non-loopback address **refuses** the public `'medcare'` preset and fails closed (`exit 2`) before starting `xrdp`/`Xvnc` (when browser/RDP is disabled in `lite` / `core` / `MEDCARE_ENABLE_BROWSER=0` mode, RDP credential checks are skipped so MCP and `:8088` reports start cleanly).
- **Zero-Argv / Zero-Inspect Custom Credential (`0600` Read-Only Secret Mount, `6–8` Chars)**: TigerVNC `vncpasswd` (`VncAuth`) honors at most **8 characters**, so custom passwords must be **6–8 printable ASCII non-whitespace characters** (`< 6` or `> 8` chars, missing/empty/symlink/group-readable files fail closed before desktop startup). Mount a `0600` file read-only at `/run/medcare-browser/rdp-password:ro`:
  ```bash
  install -m 0600 /dev/null ~/medcare-data/rdp-password
  # Write a non-default 6-8 char printable ASCII credential into ~/medcare-data/rdp-password, then:
  docker run -d --name medcare \
    --cpus 4 --memory 8g --shm-size 2g --cap-add SYS_ADMIN \
    -p 127.0.0.1:8088:8088 -p 127.0.0.1:13389:3389 \
    -e HOST_UID="$(id -u)" -e HOST_GID="$(id -g)" \
    -v ~/medcare-data/rdp-password:/run/medcare-browser/rdp-password:ro \
    -v ~/medcare-data/cases:/data/cases:rw \
    -v ~/medcare-data/reports:/data/reports:rw \
    medcare/all-in-one:latest
  ```
  *(Note: `-e MEDCARE_RDP_PASSWORD=...` is visible in the `docker run` CLI `argv` and in `docker inspect` container metadata even though `container-entrypoint.sh` unsets it before spawning child processes. Always use the `:ro` `0600` secret file mount above for zero-argv/zero-inspect delivery and whenever publishing non-loopback `MEDCARE_RDP_BIND`.)*
- **Strict Localhost CDP**: `cdp_proxy.py` inside the container binds strictly to `127.0.0.1:9223` and rejects non-loopback `Host` or mismatched `Origin` headers with `HTTP 403`.

---

## 4. Running Case Intake, Reports & Headless CJK Layout Checks Inside the Container

Pass `--user "$(id -u):$(id -g)"` (matching `HOST_UID:HOST_GID`) on all case- and report-facing `docker exec` commands so external `/data/cases` and `/data/reports` bind mounts satisfy MedCare's strict directory-ownership guard:

```bash
# Initialize & ingest a patient case on the mounted /data/cases volume as the mapped host UID/GID:
docker exec --user "$(id -u):$(id -g)" medcare medcare up /data/cases/case-01 --agent devin

# Build dual-track Zero-Layer HTML papers into /data/reports, run CJK layout gate, and refresh the :8088/ Report Portal v2:
docker exec --user "$(id -u):$(id -g)" medcare medcare build-papers /data/cases/case-01 --out-dir /data/reports/case-01 --age 70 --sex F
docker exec --user "$(id -u):$(id -g)" medcare medcare check-layout /data/reports/case-01 --zero-layer --browser-cjk
docker exec --user "$(id -u):$(id -g)" medcare medcare build-index --reports-dir /data/reports

# Optional remote GPU worker attach (zero local GPU needed inside container):
docker run -d --name medcare-gpu-linked \
  --cpus 4 --memory 8g --shm-size 2g --cap-add SYS_ADMIN \
  -p 127.0.0.1:8088:8088 -p 127.0.0.1:13389:3389 \
  -e HOST_UID="$(id -u)" -e HOST_GID="$(id -g)" \
  -e MEDCARE_GPU_HOST=dgx-spark.example.org \
  -v ~/medcare-data/rdp-password:/run/medcare-browser/rdp-password:ro \
  -v ~/.ssh/medcare_gpu_ed25519:/run/medcare/gpu_id_ed25519:ro \
  -v ~/medcare-data/cases:/data/cases:rw \
  -v ~/medcare-data/reports:/data/reports:rw \
  medcare/all-in-one:latest
```

### Unified Report Portal v2 (`http://<host>:8088/` & `medcare build-index`)

- **Out-of-the-Box `/` Root Portal & Per-Case Standalone Views**: On startup (when `MEDCARE_ENABLE_REPORTS` is active and `MEDCARE_AUTO_INDEX!=0`), `container-entrypoint.sh` runs `medcare build-index --reports-dir "$MEDCARE_REPORTS_DIR"` as `HOST_UID:HOST_GID` before launching `medcare-lan-reports.py`. Opening `http://127.0.0.1:8088/` (or `http://medcare-host.example.org:8088/` on your private LAN) serves the offline, Zero-PHI v2 portal (`index.html`) plus per-case `<slug>.html` convenience views (`/<slug>.html`) containing only that case's verified deliverables and a case-scoped `localStorage` key. With `--standalone` enabled (default), `<slug>.html` is generated for every manifest patient case and for every explicitly identified auto-discovered case (`<slug>/` folder or `<slug>-*` prefix, including single-case directories); flat unprefixed files in the anonymous `"default"` fallback bucket use root `index.html` without generating `default.html`. *(Note: static `<slug>.html` pages are single-case convenience views over the shared `/data/reports` HTTP root—not cryptographic or server-side access control.)*
- **Manifest Fail-Closed, Read-Only Mounts & Non-Clobber Safety**: Set `MEDCARE_REPORTS_MANIFEST=/data/reports/reports-manifest.json` (or place `reports-manifest.json` inside `/data/reports`) for curated 3-tier + chronological stage manifests (`schema_version` `1` or `2`, enforcing disjoint per-case target ownership across patient cases); if `MEDCARE_REPORTS_MANIFEST` is explicitly set to a missing or invalid file, startup logs a warning and skips portal generation rather than silently falling back to auto-discovery. When no manifest is configured, `medcare build-index` auto-discovers `.html`/`.pdf`/`.ics` deliverables and pairs companion `*-pdf.html`/`.pdf` files. Read-only (`:ro`) `/data/reports` mounts and existing custom `index.html` files (unless `--force` is passed) are left untouched (`MEDCARE_AUTO_INDEX=0` disables startup auto-indexing; if `index.html` is absent or a symlink, `:8088/` falls back to a safe read-only file listing).
