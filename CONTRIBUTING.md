# Contributing to MedCare

Thank you for helping improve MedCare! To keep the project safe, reproducible, and easy for every user and AI Agent to adopt, please follow these guidelines:

## 1. Non-Negotiable Zero-PHI Rule

- **Never commit real patient data**, hospital screenshots, `.dcm` files, private LAN IPs (`10.x`, `172.16-31.x`, `192.168.x`), or credentials.
- Enable the repository pre-commit guard locally after cloning:
  ```bash
  git config core.hooksPath .githooks
  ```
- All unit tests must generate synthetic DICOM / CSV data dynamically in `tempfile.TemporaryDirectory()`.

## 2. Two-Tier Architectural Boundary

1. **Pure VM Core (`src/medcare_engine/`)**: Must have **zero** dependencies on `torch`, `CUDA`, `totalsegmentator`, or GPU-only libraries. Every core feature must run cleanly on a standard CPU virtual machine or laptop.
2. **Optional Stateless GPU Plugin (`plugins/gpu/`)**: Must execute strictly in `/dev/shm` (RAM disk) with zero disk residue, strip all DICOM PHI headers before transmission, and honor the **Zero-Silent-Fallback** gate (never silently return degraded pseudo-results when GPU inference is requested).

## 3. Pre-PR Verification Checklist

Before opening a Pull Request, verify all checks pass locally:

```bash
bash scripts/setup.sh
./bin/medcare demo
PYTHONPATH=src .venv/bin/python tests/loopback.py
PYTHONPATH=src .venv/bin/python -m medcare_engine.cli reconcile check2
PYTHONPATH=src .venv/bin/python -m medcare_engine.cli reconcile check3
```
