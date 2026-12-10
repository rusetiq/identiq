#!/bin/sh
set -eu
export IDENTIQ_RAPID_CAPTURE="${IDENTIQ_RAPID_CAPTURE:-1}"
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv
fi
if ! .venv/bin/python -c 'import flask, cv2, numpy, onnxruntime, PIL, flask_sock, platform
if platform.system() == "Darwin" and platform.machine() == "arm64":
    import onnx' >/dev/null 2>&1; then
  .venv/bin/python -m ensurepip --upgrade
  # OpenVINO only speeds up Intel and AMD PCs. Without a wheel for this
  # system, install everything else and keep the standard CPU path.
  if ! .venv/bin/python -m pip install -r requirements.txt; then
    grep -v '^openvino' requirements.txt > .venv/identiq-core-requirements.txt
    .venv/bin/python -m pip install -r .venv/identiq-core-requirements.txt
  fi
fi
# Offer OpenVINO once to Linux PCs installed before it was a requirement.
if [ "$(uname -s)" = Linux ] && [ "$(uname -m)" = x86_64 ] && [ ! -e .venv/identiq-openvino-checked ] \
    && ! .venv/bin/python -c 'import openvino' >/dev/null 2>&1; then
  .venv/bin/python -m pip install "$(grep '^openvino' requirements.txt | cut -d';' -f1 | tr -d ' ')" \
    || echo "OpenVINO could not be installed; using standard CPU inference."
  touch .venv/identiq-openvino-checked
fi
.venv/bin/python scripts/download_models.py
echo "When startup completes, open http://localhost:${PORT:-8080}"
echo "Initial staff login: data/staff-login.json (keep this file private)"
exec .venv/bin/python app.py
