#!/usr/bin/env bash
# BoxMedia pre-deploy gate: lint, tests, dependency audit, image vuln scan.
# Run from the repo root. Any failing stage aborts (set -e).
set -euo pipefail

VENV_PYTHON="${VENV_PYTHON:-.venv/bin/python}"
# Matches docker-compose.dev.yml's tag. Not a version: a versioned default
# names an image nobody has the moment the app is released.
IMAGE="${IMAGE:-boxmedia:dev}"
# Waived 01/12/2026 — soupsieve 2.10. The fixes (3.0.2, 4.0) need Python >= 3.11.5 and the
# distroless runtime ships 3.11.2. Unreachable: BoxMedia never compiles or runs a CSS
# selector, and tests/unit/test_boxoffice.py fails if one appears. .trivyignore holds the
# same waiver under the CVE ids. Drop both when the runtime's Python can take soupsieve 3.
PIP_AUDIT_WAIVERS=(
  --ignore-vuln GHSA-mmhr-3c5m-f64f
  --ignore-vuln GHSA-7g44-g9rc-x53w
  --ignore-vuln GHSA-6655-6qjp-jx7x
)

echo "==> ruff (lint)"
# The whole repo, not just app/: test and script files drifted because the gate never
# looked at them (pyproject's per-file-ignores already relax S101/S105/S106 for tests).
"$VENV_PYTHON" -m ruff check app tests scripts

echo "==> pytest (unit + integration)"
"$VENV_PYTHON" -m pytest -q

echo "==> pip-audit (known CVEs in the SHIPPED runtime dependencies)"
# Audits exactly what the image ships. Needs python3-venv on the host for isolation
# (apt install python3.12-venv). Trivy's image scan below also covers these packages.
"$VENV_PYTHON" -m pip_audit -r requirements-runtime.txt "${PIP_AUDIT_WAIVERS[@]}"

echo "==> trivy (image vulnerability scan; .trivyignore holds documented waivers)"
if command -v trivy >/dev/null 2>&1; then
  # Scans both OS packages and the Python deps inside the image.
  trivy image --severity HIGH,CRITICAL --exit-code 1 --ignore-unfixed --scanners vuln "$IMAGE"
else
  echo "!! trivy not installed — install it, then: trivy image --severity HIGH,CRITICAL --exit-code 1 $IMAGE" >&2
  exit 2
fi

echo "==> all checks passed"
