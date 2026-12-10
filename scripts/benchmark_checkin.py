"""Time JPEG encoding through an in-process saved check-in using a supplied face photo."""
import argparse
import json
import os
from pathlib import Path
import re
import statistics
import sys
import tempfile
import time
import uuid

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app import create_app
from biometrics import FaceEngine


def benchmark(path, runs, *, max_side=1920, brightness=1.0):
    picture = cv2.imread(str(path))
    if picture is None:
        raise ValueError('Could not read the benchmark image.')
    engine = FaceEngine(ROOT / 'models')
    # Repeated portraits can yield identical aligned pixels. Measure fresh
    # inference on every request, as a walk-by normally requires.
    engine._embedding_cache = None
    engine.warmup()
    height, width = picture.shape[:2]
    scale = min(1.0, max_side / max(width, height))
    camera_size = (round(width * scale), round(height * scale))
    frame = cv2.resize(picture, camera_size, interpolation=cv2.INTER_AREA) if scale < 1 else picture
    frame = cv2.convertScaleAbs(frame, alpha=brightness)
    totals, frame_counts, save_requests = [], [], []
    with tempfile.TemporaryDirectory() as directory:
        app = create_app(Path(directory) / 'benchmark.sqlite', engine, check_startup=False)
        attendance = app.extensions['attendance']
        client = app.test_client()
        login = app.extensions['portal_access'].staff_login_path
        login_reply = client.post('/api/staff/login', json=json.loads(login.read_text()),
                                  headers={'X-Portal-Request': '1'})
        if login_reply.status_code != 200:
            raise RuntimeError('Benchmark staff sign-in failed.')
        token = re.search(r'name="local-token" content="([^"]+)', client.get('/').text)[1]
        vector, _ = engine.extract(picture)
        attendance.store.enroll('Benchmark', [vector] * 5)
        for run in range(runs + 1):
            session = attendance.start('Benchmark')['id']
            scanner = str(uuid.uuid4())
            started = None
            next_capture = time.perf_counter()
            saved = False
            for index in range(10):
                # Move the fixture slightly to produce genuinely different
                # pixels without brightening later frames in a dim test.
                offset = (run + index) % 13 - 6
                moved = cv2.warpAffine(frame, np.float32([[1, 0, offset], [0, 1, 0]]),
                                       camera_size, borderMode=cv2.BORDER_REFLECT_101)
                wait = next_capture - time.perf_counter()
                if wait > 0:
                    time.sleep(wait)
                captured = time.perf_counter()
                if started is None:
                    started = captured
                next_capture = captured + attendance.capture_interval_ms / 1000
                encoded, jpeg = cv2.imencode('.jpg', moved, [cv2.IMWRITE_JPEG_QUALITY, 78])
                if not encoded:
                    raise RuntimeError('Could not encode the benchmark frame.')
                request_started = time.perf_counter()
                metadata = {'attendance_session_id': session, 'scanner_id': scanner,
                            'attendance_action': 'check_in', 'capture_age_ms': 1000 * (request_started - captured)}
                response = client.post('/api/recognize/group', data=jpeg.tobytes(), content_type='image/jpeg',
                                       headers={'X-Local-Token': token, 'X-Identiq-Frame': json.dumps(metadata)})
                finished = time.perf_counter()
                if response.status_code != 200:
                    raise RuntimeError(f'Benchmark recognition failed with HTTP {response.status_code}.')
                if any(face.get('attendance', {}).get('newly_moved') for face in response.json.get('faces', [])):
                    saved = True
                    if run:
                        totals.append(1000 * (finished - started))
                        frame_counts.append(index + 1)
                        save_requests.append(1000 * (finished - request_started))
                    break
            movements = attendance.detail(session)['movements']
            if len(movements) != int(saved) or saved and movements[0]['action'] != 'check_in':
                raise RuntimeError('The saved check-in does not match the recognition response.')
            attendance.finish(session)
    return {'inference': engine._accelerated or 'cpu', 'runs': runs, 'saved': len(totals), 'missed': runs - len(totals),
            'frame_size': list(camera_size), 'brightness': brightness,
            'one_frame_saves': frame_counts.count(1), 'rapid_capture': attendance.rapid_capture,
            'median_ms': round(statistics.median(totals), 1) if totals else None,
            'p95_ms': round(float(np.percentile(totals, 95)), 1) if totals else None,
            'median_saving_request_ms': round(statistics.median(save_requests), 1) if save_requests else None,
            'under_30_ms': sum(value < 30 for value in totals)}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('image', type=Path)
    parser.add_argument('--runs', type=int, default=20)
    parser.add_argument('--max-side', type=int, choices=(640, 960, 1280, 1920), default=1920)
    parser.add_argument('--brightness', type=float, default=1.0, help='Multiply frame brightness by this factor before capture.')
    args = parser.parse_args()
    if not 1 <= args.runs <= 100:
        parser.error('Choose between 1 and 100 runs.')
    if not 0 < args.brightness <= 1:
        parser.error('Choose a brightness factor greater than zero and at most one.')
    os.environ['IDENTIQ_CLOUD_URL'] = ''
    os.environ.setdefault('IDENTIQ_RAPID_CAPTURE', '1')
    print(json.dumps(benchmark(args.image, args.runs, max_side=args.max_side, brightness=args.brightness)))
