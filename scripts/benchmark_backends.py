"""Time ArcFace on every inference engine this computer offers, and show which one the app uses.

Run it on the computer that runs Identiq, for example the school PC:

    .venv\\Scripts\\python scripts\\benchmark_backends.py      (Windows)
    .venv/bin/python scripts/benchmark_backends.py           (Mac or Linux)

It uses synthetic inputs and the installed model; it never opens the identity
database or a camera. Every engine is compared with onnxruntime on the CPU,
the reference the app checks against at startup.
"""
import argparse
import json
import logging
import os
from pathlib import Path
import statistics
import sys
import time

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import biometrics  # noqa: E402

GROUP = 6


def timed(run, runs):
    run()
    timings = []
    for _ in range(runs):
        started = time.perf_counter()
        run()
        timings.append((time.perf_counter() - started) * 1000)
    return round(statistics.median(timings), 1)


def measure(label, session, faces, reference, runs):
    name = session.get_inputs()[0].name
    batch = getattr(session, 'batch', 1)

    def embed(rows):
        if batch >= len(rows):
            return session.run(None, {name: rows})[0]
        return np.concatenate([session.run(None, {name: row[None]})[0] for row in rows])

    vectors = np.stack([biometrics.normalize(row) for row in embed(faces)])
    return {'engine': label, 'one_face_ms': timed(lambda: embed(faces[:1]), runs),
            f'{GROUP}_faces_ms': timed(lambda: embed(faces[:GROUP]), max(3, runs // 3)),
            'faces_per_call': batch,
            'largest_difference_from_cpu': float(np.abs(vectors - reference).max())}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--runs', type=int, default=15)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(message)s')
    model = ROOT / 'models' / 'arcface_w600k_r50.onnx'
    if not model.is_file():
        parser.error('Install the models first: python scripts/download_models.py')
    faces = np.random.default_rng(7).uniform(-1, 1, (GROUP, 3, 112, 112)).astype(np.float32)
    cpu = biometrics._cpu_recognizer(model)
    reference = np.stack([biometrics.normalize(cpu.run(None, {cpu.get_inputs()[0].name: face[None]})[0])
                          for face in faces])
    results = [measure('onnxruntime CPU', cpu, faces, reference, args.runs)]
    try:
        import openvino_acceleration
        core = openvino_acceleration.runtime()
    except ImportError:
        core = None
    if core is not None:
        print('OpenVINO devices:', ', '.join(f"{device} ({core.get_property(device, 'FULL_DEVICE_NAME')})"
                                             for device in core.available_devices), flush=True)
        for device in core.available_devices:
            if device != 'CPU' and not device.startswith('GPU'):
                continue
            if device != 'CPU' and not openvino_acceleration._gpus_that_load([device], model, ROOT / 'data'):
                results.append({'engine': f'OpenVINO {device}', 'error': 'could not load the model'})
                continue
            try:
                session = openvino_acceleration._compile(core, model, device,
                                                         biometrics.MAX_FACES if device == 'CPU' else 1, ROOT / 'data')
                results.append(measure(f'OpenVINO {device} (full precision)', session, faces, reference, args.runs))
            except Exception as error:  # report every engine, even one that fails here
                results.append({'engine': f'OpenVINO {device}', 'error': str(error)})
    for result in results:
        print(json.dumps(result), flush=True)
    # What the app itself picks, with its own startup checks.
    started = time.perf_counter()
    session, accelerated = biometrics._recognizer_for_device(model, ROOT / 'data' / 'coreml-cache')
    print(json.dumps({'app_uses': accelerated or 'onnxruntime CPU', 'device': getattr(session, 'device', None),
                      'faces_per_call': getattr(session, 'batch', 1),
                      'IDENTIQ_INFERENCE_BACKEND': os.environ.get('IDENTIQ_INFERENCE_BACKEND', ''),
                      'startup_checks_s': round(time.perf_counter() - started, 1)}))


if __name__ == '__main__':
    main()
