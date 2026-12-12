#!/bin/sh
set -eu
export IDENTIQ_RAPID_CAPTURE="${IDENTIQ_RAPID_CAPTURE:-1}"
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv
fi
if ! .venv/bin/python -c 'import flask, cv2, numpy, onnxruntime, PIL, flask_sock, platform
if platform.system() == "Darwin" and platform.machine() == "arm64":
    import onnx
if platform.system() == "Linux" and platform.machine() == "x86_64":
    import openvino' >/dev/null 2>&1; then
  .venv/bin/python -m ensurepip --upgrade
  .venv/bin/python -m pip install -r requirements.txt
fi
.venv/bin/python scripts/download_models.py
echo "When startup completes, open http://localhost:${PORT:-8080}"
echo "Initial staff login: data/staff-login.json (keep this file private)"
exec .venv/bin/python app.py
