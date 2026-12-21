# Security & Patient Privacy Policy

## 1. Zero-PHI Guarantee for This Repository

`medcare` is a strictly **Zero-PHI** open-source software repository:
- Never include real patient names, medical record numbers, hospital identifiers, raw `.dcm` files, screenshots, RFC1918 private LAN IPs, or SSH/API credentials in Issues, Pull Requests, commit messages, or test fixtures.
- Automated gates (`tests/test_engine.py`, `./bin/medcare reconcile check2`, and `.github/workflows/ci.yml`) scan every file on every push and pull request.

## 2. Reporting a Security or Privacy Vulnerability

Please **do NOT open a public GitHub Issue** for suspected security vulnerabilities, SSH sandbox escapes (`scripts/serve.sh` / `plugins/gpu/medcare_gpu_plugin/worker.py`), or potential PHI exposure bugs:
1. Use **GitHub Private Vulnerability Reporting** (`Security -> Advisories -> Report a vulnerability`) on this repository;
2. Provide reproduction steps using **synthetic data only** (generated via `./bin/medcare demo`).

## 3. Clinical & Regulatory Disclaimer

MedCare is an **open-source clinical informatics and quantitative imaging research aid** provided `"AS IS"` under the Apache-2.0 License. It is **not** a cleared or approved medical device (FDA / NMPA / CE MDR) and must **never** be used as a standalone basis for diagnosis, staging, surgical resectability determination, or prescription modification. All medical decisions rest solely with qualified attending physicians, radiologists, anesthesiologists, and pathologists reviewing primary hospital records and original PACS studies.
