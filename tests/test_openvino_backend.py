import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

import biometrics
import openvino_acceleration

ROOT = Path(__file__).resolve().parents[1]


GPUS_THAT_LOAD = openvino_acceleration._gpus_that_load


@pytest.fixture(autouse=True)
def graphics_loads_in_child(monkeypatch):
    # Fake GPUs cannot be loaded by a real child process. Tests of the child
    # process call GPUS_THAT_LOAD directly.
    monkeypatch.setattr(openvino_acceleration, '_gpus_that_load', lambda devices, *args: list(devices))
    # Exactness tests must not depend on how fast this test machine is.
    monkeypatch.setattr(openvino_acceleration, '_reference_ms', lambda reference, probe: float('inf'))


class Port:
    def __init__(self, name):
        self.name = name

    def get_any_name(self):
        return self.name


class Compiled:
    def __init__(self, transform, device='CPU'):
        self.device = device
        self.inputs = [Port('input')]
        self.outputs = [Port('first'), Port('second')]
        self.transform = transform
        self.requests = []

    def output(self, name):
        return name

    def create_infer_request(self):
        compiled = self
        class Request:
            def infer(self, feed, share_inputs=False):
                value = compiled.transform(feed['input'])
                return {'first': value, 'second': value * 2}
        request = Request()
        self.requests.append(request)
        return request


class Reference:
    def get_inputs(self):
        return [SimpleNamespace(name='data')]

    def run(self, _names, feed):
        return [feed['data'].reshape(1, -1)[:, :512] + 2]


class Core:
    def __init__(self, devices, outputs, failing=()):
        self.available_devices = devices
        self.outputs = outputs
        self.failing = failing
        self.configs = {}
        self.shapes = {}

    def read_model(self, _path):
        model = SimpleNamespace()
        model.reshape = lambda shape: setattr(model, 'shape', shape)
        return model

    def compile_model(self, model, device, config):
        if device in self.failing:
            raise RuntimeError('device failed')
        self.configs[device] = config
        self.shapes[device] = model.shape
        return Compiled(self.outputs[device], device)


def matching(feed):
    return feed.reshape(len(feed), -1)[:, :512] + 2


def fixed_timing(monkeypatch, face, group=None):
    face_ms = face if callable(face) else lambda session: face
    group_ms = group if callable(group) else (lambda session: group) if group is not None else face_ms
    monkeypatch.setattr(openvino_acceleration, '_face_ms', lambda session, probe: face_ms(session))
    monkeypatch.setattr(openvino_acceleration, '_group_ms', lambda session, probes: group_ms(session))


def test_session_shares_idle_requests_between_threads_and_returns_requested_outputs():
    compiled = Compiled(lambda value: value + 1)
    session = openvino_acceleration.Session(compiled)
    assert [port.name for port in session.get_inputs()] == ['input']
    assert [port.name for port in session.get_outputs()] == ['first', 'second']
    first, second = session.run(['second', 'first'], {'input': np.ones(2)})
    assert np.array_equal(first, [4, 4]) and np.array_equal(second, [2, 2])
    session.run(None, {'input': np.ones(2)})
    assert len(compiled.requests) == 1
    # Two requests at once need two infer requests ...
    barrier = threading.Barrier(2)
    original = compiled.transform
    def wait_then_transform(value):
        barrier.wait(timeout=3)
        return original(value)
    compiled.transform = wait_then_transform
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: session.run(None, {'input': np.ones(2)}), range(2)))
    assert len(compiled.requests) == 2
    # ... and later threads, like new server threads, reuse them.
    compiled.transform = original
    for _ in range(3):
        thread = threading.Thread(target=session.run, args=(None, {'input': np.ones(2)}))
        thread.start()
        thread.join()
    assert len(compiled.requests) == 2


def test_session_returns_its_request_after_a_failure():
    compiled = Compiled(lambda value: 1 / 0)
    session = openvino_acceleration.Session(compiled)
    for _ in range(2):
        with pytest.raises(ZeroDivisionError):
            session.run(None, {'input': np.ones(2)})
    assert len(compiled.requests) == 1


def test_returned_arrays_are_independent_copies():
    stored = np.zeros(3)
    compiled = Compiled(lambda value: stored)
    session = openvino_acceleration.Session(compiled)
    result = session.run(['first'], {'input': np.ones(3)})[0]
    result[:] = 9
    assert not stored.any()


def test_arcface_uses_exact_cpu_inference(monkeypatch, tmp_path):
    core = Core(['CPU', 'GPU'], {'CPU': matching, 'GPU': matching})
    monkeypatch.setattr(openvino_acceleration, 'runtime', lambda: core)
    fixed_timing(monkeypatch, 10)
    session = openvino_acceleration.arcface(tmp_path / 'model.onnx', Reference(), tmp_path)
    assert session is not None and list(core.configs) == ['CPU']
    assert core.configs['CPU'] == {'INFERENCE_PRECISION_HINT': 'f32', 'PERFORMANCE_HINT': 'LATENCY'}


def test_arcface_rejects_any_output_change(monkeypatch, tmp_path):
    core = Core(['CPU'], {'CPU': lambda feed: matching(feed) * (1 + 1e-2 * np.sin(np.arange(512)))})
    monkeypatch.setattr(openvino_acceleration, 'runtime', lambda: core)
    fixed_timing(monkeypatch, 10)
    assert openvino_acceleration.arcface(tmp_path / 'model.onnx', Reference(), tmp_path) is None


def test_arcface_takes_face_batches_on_cpu_only(monkeypatch, tmp_path):
    core = Core(['CPU', 'GPU.0'], {'CPU': matching, 'GPU.0': matching})
    monkeypatch.setattr(openvino_acceleration, 'runtime', lambda: core)
    fixed_timing(monkeypatch, lambda session: {'CPU': 10, 'GPU.0': 5}[session.compiled.device])
    session = openvino_acceleration.arcface(tmp_path / 'model.onnx', Reference(), tmp_path, batch=20)
    assert session.compiled.device == 'CPU' and session.batch == 20
    assert core.shapes == {'CPU': '[1..20,3,112,112]'}
    assert openvino_acceleration.arcface(tmp_path / 'model.onnx', Reference(), tmp_path, gpu=True, batch=20).batch == 1
    assert core.shapes['GPU.0'] == [1, 3, 112, 112]


@pytest.mark.parametrize('drifts_from', [2, 3, 20])
def test_arcface_keeps_single_faces_when_any_batch_size_changes_a_face(monkeypatch, tmp_path, drifts_from):
    def drifting(feed):
        return matching(feed) * (1 + (len(feed) >= drifts_from) * 1e-2 * np.sin(np.arange(512)))
    core = Core(['CPU'], {'CPU': drifting})
    monkeypatch.setattr(openvino_acceleration, 'runtime', lambda: core)
    fixed_timing(monkeypatch, 10)
    session = openvino_acceleration.arcface(tmp_path / 'model.onnx', Reference(), tmp_path, batch=20)
    assert session is not None and session.batch == 1 and core.shapes['CPU'] == [1, 3, 112, 112]


def test_arcface_checks_every_face_of_the_largest_batch(monkeypatch, tmp_path):
    seen = []
    def recording(feed):
        seen.append(len(feed))
        return matching(feed)
    core = Core(['CPU'], {'CPU': recording})
    monkeypatch.setattr(openvino_acceleration, 'runtime', lambda: core)
    fixed_timing(monkeypatch, 10)
    assert openvino_acceleration.arcface(tmp_path / 'model.onnx', Reference(), tmp_path, batch=20).batch == 20
    assert seen == [1, 1, 2, 20]


def test_gpu_must_also_be_faster_for_a_group(monkeypatch, tmp_path):
    core = Core(['CPU', 'GPU.0'], {'CPU': matching, 'GPU.0': matching})
    monkeypatch.setattr(openvino_acceleration, 'runtime', lambda: core)
    fixed_timing(monkeypatch, lambda session: {'CPU': 10, 'GPU.0': 5}[session.compiled.device],
                 lambda session: {'CPU': 60, 'GPU.0': 55}[session.compiled.device])
    session = openvino_acceleration.arcface(tmp_path / 'model.onnx', Reference(), tmp_path, gpu=True, batch=20)
    assert session.compiled.device == 'CPU' and session.batch == 20


def test_group_timing_follows_how_faces_are_run():
    calls = []
    class Timed:
        def __init__(self, batch):
            self.batch = batch
        def get_inputs(self):
            return [SimpleNamespace(name='data')]
        def run(self, _names, feed):
            calls.append(len(feed['data']))
    probes = openvino_acceleration._probes()
    openvino_acceleration._group_ms(Timed(20), probes)
    assert set(calls) == {openvino_acceleration.GROUP_FACES}
    calls.clear()
    openvino_acceleration._group_ms(Timed(1), probes)
    assert set(calls) == {1} and len(calls) % openvino_acceleration.GROUP_FACES == 0


def batching_engine(recognizer):
    engine = biometrics.FaceEngine.__new__(biometrics.FaceEngine)
    engine.recognizer = recognizer
    engine._accelerated = 'openvino'
    engine._model_fallback_lock = threading.Lock()
    engine._embedding_cache = None
    engine._embedding_slots = threading.BoundedSemaphore(3)
    engine._embedding_pool = SimpleNamespace(submit=lambda *args: pytest.fail('faces were embedded one at a time'))
    return engine


class Batched:
    def __init__(self, batch):
        self.batch = batch
        self.calls = []

    def get_inputs(self):
        return [SimpleNamespace(name='data')]

    def run(self, _names, feed):
        assert len(feed['data']) <= self.batch, 'batch larger than the model accepts'
        self.calls.append(len(feed['data']))
        return [np.stack([np.resize(face.astype(np.float32), 512) + 1 for face in feed['data']])]


def faces(count):
    base = np.array([38.3, 51.7, 73.5, 51.5, 56.0, 71.7, 41.5, 92.4, 70.7, 92.2], np.float32)
    return [np.concatenate([[0, 0, 112, 112], base + shift, [.9]]).astype(np.float32) for shift in range(count)]


def test_several_faces_share_batched_recognizer_calls():
    recognizer = Batched(4)
    engine = batching_engine(recognizer)
    image = np.random.default_rng(3).integers(0, 255, (160, 160, 3), np.uint8)
    vectors, frame_id = engine._embed_faces(image, faces(6))
    assert recognizer.calls == [4, 2] and frame_id is None
    singles = [engine._arcface_embedding(image, face) for face in faces(6)]
    assert all(np.array_equal(vector, single) for vector, single in zip(vectors, singles))


def test_group_frame_is_hashed_while_its_batch_is_embedded(monkeypatch):
    started, hashed = threading.Event(), threading.Event()
    class Waiting(Batched):
        def run(self, names, feed):
            started.set()
            assert hashed.wait(5), 'the frame was not hashed during inference'
            return super().run(names, feed)
    def fingerprint(image):
        assert started.wait(5), 'the frame was hashed before inference started'
        hashed.set()
        return 'f' * 64
    monkeypatch.setattr(biometrics, 'frame_fingerprint', fingerprint)
    engine = batching_engine(Waiting(20))
    engine._embedding_pool = ThreadPoolExecutor(1)
    try:
        vectors, frame_id = engine._embed_faces(np.full((160, 160, 3), 90, np.uint8), faces(3), fingerprint=True)
    finally:
        engine._embedding_pool.shutdown()
    assert frame_id == 'f' * 64 and len(vectors) == 3


def test_batched_faces_reuse_cached_embeddings():
    recognizer = Batched(20)
    engine = batching_engine(recognizer)
    engine._embedding_cache, engine._embedding_cache_lock = biometrics.OrderedDict(), threading.Lock()
    image = np.random.default_rng(4).integers(0, 255, (160, 160, 3), np.uint8)
    first = engine._arcface_embedding(image, faces(1)[0])
    vectors, _ = engine._embed_faces(image, faces(3))
    assert recognizer.calls == [1, 2] and np.array_equal(vectors[0], first)


def test_group_keeps_the_batched_model_it_started_with(monkeypatch):
    # Another request's CPU fallback replaces the recognizer mid-frame. This
    # frame keeps its batched model instead of reading the CPU model's size.
    recognizer, cpu = Batched(20), SimpleNamespace(run=lambda *args: pytest.fail('CPU model got a batch'))
    engine = batching_engine(recognizer)
    face_blob = engine._face_blob
    def swap_then_prepare(image, face):
        engine.recognizer = cpu
        return face_blob(image, face)
    engine._face_blob = swap_then_prepare
    vectors, _ = engine._embed_faces(np.full((160, 160, 3), 90, np.uint8), faces(3))
    assert recognizer.calls == [3] and len(vectors) == 3


def test_batched_faces_fall_back_to_cpu_together(monkeypatch):
    class Broken(Batched):
        def run(self, names, feed):
            return [np.full((len(feed['data']), 512), np.nan, np.float32)]
    cpu = Batched(1)
    monkeypatch.setattr(biometrics, '_cpu_recognizer', lambda path: cpu)
    engine = batching_engine(Broken(20))
    engine._model_path = 'model.onnx'
    vectors, _ = engine._embed_faces(np.full((160, 160, 3), 90, np.uint8), faces(3))
    assert cpu.calls == [1, 1, 1] and engine.recognizer is cpu and engine._accelerated is False
    assert all(np.isfinite(vector).all() and abs(np.linalg.norm(vector) - 1) < 1e-6 for vector in vectors)


def test_arcface_rejects_non_finite_output(monkeypatch, tmp_path):
    core = Core(['CPU'], {'CPU': lambda feed: np.full((1, 512), np.nan, np.float32)})
    monkeypatch.setattr(openvino_acceleration, 'runtime', lambda: core)
    assert openvino_acceleration.arcface(tmp_path / 'model.onnx', Reference(), tmp_path) is None


@pytest.mark.parametrize('gpu_ms, chosen', [(7.9, 'GPU'), (8.1, 'CPU'), (None, 'CPU')])
def test_gpu_is_only_used_when_requested_exact_and_clearly_faster(monkeypatch, tmp_path, gpu_ms, chosen):
    core = Core(['CPU', 'GPU.0'], {'CPU': matching, 'GPU.0': matching}, failing=() if gpu_ms else ('GPU.0',))
    monkeypatch.setattr(openvino_acceleration, 'runtime', lambda: core)
    fixed_timing(monkeypatch, lambda session: {'CPU': 10, 'GPU.0': gpu_ms}[session.compiled.device])
    session = openvino_acceleration.arcface(tmp_path / 'model.onnx', Reference(), tmp_path, gpu=True)
    assert session.compiled.device == ('GPU.0' if chosen == 'GPU' else 'CPU')
    if gpu_ms:
        assert core.configs['GPU.0']['INFERENCE_PRECISION_HINT'] == 'f32'
        assert Path(core.configs['GPU.0']['CACHE_DIR']) == tmp_path / 'openvino-cache'


def test_arcface_is_skipped_without_runtime(monkeypatch, tmp_path):
    monkeypatch.setattr(openvino_acceleration, 'runtime', lambda: None)
    assert openvino_acceleration.arcface(tmp_path / 'model.onnx', Reference(), tmp_path) is None


def test_runtime_is_limited_to_x86(monkeypatch):
    openvino_acceleration.runtime.cache_clear()
    monkeypatch.setattr(openvino_acceleration.platform, 'machine', lambda: 'arm64')
    try:
        assert openvino_acceleration.runtime() is None
    finally:
        openvino_acceleration.runtime.cache_clear()


def test_runtime_never_loads_usage_reporting(tmp_path):
    script = (
        'import sys, openvino_acceleration\n'
        'core = openvino_acceleration.runtime()\n'
        'if core is None: print("skip"); raise SystemExit\n'
        'core.read_model(sys.argv[1])\n'
        'print([name for name in sys.modules if name.startswith("openvino_telemetry") and sys.modules[name]])\n'
    )
    model = ROOT / 'models' / 'face_detection_yunet_2023mar.onnx'
    if not model.is_file():
        pytest.skip('Models unavailable')
    result = subprocess.run([sys.executable, '-c', script, str(model)], cwd=ROOT, capture_output=True, text=True,
                            env={**os.environ, 'HOME': str(tmp_path), 'LOCALAPPDATA': str(tmp_path)}, timeout=120)
    assert result.returncode == 0, result.stderr
    if result.stdout.strip() == 'skip':
        pytest.skip('OpenVINO is not used on this computer')
    assert result.stdout.strip() == '[]'
    assert not any(tmp_path.iterdir())


def configure_windows(monkeypatch, backend=None):
    monkeypatch.setattr(biometrics.platform, 'system', lambda: 'Windows')
    monkeypatch.setattr(biometrics.platform, 'machine', lambda: 'AMD64')
    if backend is None:
        monkeypatch.delenv('IDENTIQ_INFERENCE_BACKEND', raising=False)
    else:
        monkeypatch.setenv('IDENTIQ_INFERENCE_BACKEND', backend)


@pytest.mark.parametrize('backend, gpu', [(None, True), ('fast', True), ('gpu', True), ('no-gpu', False)])
def test_windows_uses_openvino_after_its_check(monkeypatch, tmp_path, backend, gpu):
    configure_windows(monkeypatch, backend)
    cpu, accelerated, calls = object(), object(), []
    monkeypatch.setattr(biometrics, '_cpu_recognizer', lambda path: cpu)
    monkeypatch.setattr(openvino_acceleration, 'arcface',
                        lambda path, reference, root, gpu, batch: calls.append((reference, root, gpu, batch)) or accelerated)
    selected = biometrics._recognizer_for_device(tmp_path / 'model.onnx', tmp_path / 'data' / 'coreml-cache')
    assert selected == (accelerated, 'openvino')
    assert calls == [(cpu, tmp_path / 'data', gpu, biometrics.MAX_FACES)]


def test_windows_keeps_cpu_when_openvino_is_unusable(monkeypatch, tmp_path):
    configure_windows(monkeypatch)
    cpu = object()
    monkeypatch.setattr(biometrics, '_cpu_recognizer', lambda path: cpu)
    monkeypatch.setattr(openvino_acceleration, 'arcface', lambda *args, **kwargs: None)
    assert biometrics._recognizer_for_device(tmp_path / 'model.onnx', tmp_path / 'cache') == (cpu, False)


def test_cpu_setting_skips_openvino(monkeypatch, tmp_path):
    configure_windows(monkeypatch, 'cpu')
    cpu = object()
    monkeypatch.setattr(biometrics, '_cpu_recognizer', lambda path: cpu)
    monkeypatch.setattr(openvino_acceleration, 'arcface', lambda *args, **kwargs: pytest.fail('OpenVINO was used'))
    assert biometrics._recognizer_for_device(tmp_path / 'model.onnx', tmp_path / 'cache') == (cpu, False)


def test_openvino_warmup_prepares_detector_and_recognizer():
    engine = biometrics.FaceEngine.__new__(biometrics.FaceEngine)
    engine._accelerated = 'openvino'
    prepared, embeddings, detections = [], [], []
    engine._accelerated_detector = SimpleNamespace(warm_compact=lambda: prepared.append(True))
    engine._embedding_slots = threading.BoundedSemaphore(1)
    engine._run_recognizer = lambda blob: embeddings.append(blob.shape)
    engine._detect_at_size = lambda image, size: detections.append(size)
    with ThreadPoolExecutor(max_workers=1) as pool:
        engine._embedding_pool = pool
        engine.warmup()
    assert prepared == [True] and embeddings == [(1, 3, 112, 112)] and detections == [640, 960, 1920]


def test_openvino_detector_prepares_every_scan_size(monkeypatch):
    detector = openvino_acceleration.OpenVinoYuNet(Path('model.onnx'), object())
    prepared = []
    monkeypatch.setattr(detector, '_prepare', prepared.extend)
    detector.warm_compact()
    assert sorted(prepared) == sorted([(512, 288), (640, 384), (864, 480), (1280, 736),
                                       (512, 384), (640, 480), (960, 544), (1920, 1088)])


def models():
    detector = ROOT / 'models' / 'face_detection_yunet_2023mar.onnx'
    arcface = ROOT / 'models' / 'arcface_w600k_r50.onnx'
    if not detector.is_file() or not arcface.is_file() or openvino_acceleration.runtime() is None:
        pytest.skip('Models or OpenVINO unavailable')
    return detector, arcface


def test_openvino_arcface_matches_the_reference_model_on_real_weights():
    _, arcface = models()
    reference = biometrics._cpu_recognizer(arcface)
    session = openvino_acceleration.arcface(arcface, reference, ROOT / 'data')
    assert session is not None
    rng = np.random.default_rng(5)
    for _ in range(3):
        crop = rng.uniform(-1, 1, (1, 3, 112, 112)).astype(np.float32)
        expected = biometrics.normalize(reference.run(None, {reference.get_inputs()[0].name: crop})[0])
        actual = biometrics.normalize(session.run(None, {session.get_inputs()[0].name: crop})[0])
        assert np.abs(expected - actual).max() < 1e-5


def test_openvino_face_batches_match_single_faces_on_real_weights():
    _, arcface = models()
    reference = biometrics._cpu_recognizer(arcface)
    session = openvino_acceleration.arcface(arcface, reference, ROOT / 'data', batch=biometrics.MAX_FACES)
    assert session is not None and session.batch == biometrics.MAX_FACES
    crops = np.random.default_rng(6).uniform(-1, 1, (7, 3, 112, 112)).astype(np.float32)
    name = session.get_inputs()[0].name
    batched = session.run(None, {name: crops})[0]
    for crop, row in zip(crops, batched):
        expected = biometrics.normalize(reference.run(None, {reference.get_inputs()[0].name: crop[None]})[0])
        assert np.abs(expected - biometrics.normalize(row)).max() < 1e-5


def test_openvino_yunet_rejects_a_colour_order_mistake(monkeypatch):
    from yunet_acceleration import CpuYuNet
    detector_path, _ = models()
    monkeypatch.setattr(CpuYuNet, '_use_session', lambda self, session, width, height: True)
    detector = openvino_acceleration.OpenVinoYuNet(detector_path, openvino_acceleration.runtime())
    session = detector._session(detector_path.read_bytes(), 640, 384)
    assert detector._use_session(session, 640, 384)
    monkeypatch.setattr(detector, '_input', lambda image: np.ascontiguousarray(image[:, :, ::-1])[None])
    assert not detector._use_session(session, 640, 384)


def test_openvino_yunet_check_accepts_the_real_model_at_every_size(monkeypatch):
    # Rosetta 2 runs OpenVINO's multithreaded x86 detector kernels with small
    # run-to-run differences that Intel processors do not show (PERFORMANCE.md),
    # so one thread keeps this test about the check rather than the machine.
    monkeypatch.setitem(openvino_acceleration.EXACT, 'INFERENCE_NUM_THREADS', 1)
    from yunet_acceleration import CpuYuNet
    monkeypatch.setattr(CpuYuNet, '_use_session', lambda self, session, width, height: True)
    detector_path, _ = models()
    detector = openvino_acceleration.OpenVinoYuNet(detector_path, openvino_acceleration.runtime())
    detector.warm_compact()
    assert len(detector.sessions) == 8


def test_openvino_yunet_finds_the_same_faces_as_opencv():
    import cv2
    detector_path, _ = models()
    detector = openvino_acceleration.OpenVinoYuNet(detector_path, openvino_acceleration.runtime())
    session = detector._session(detector_path.read_bytes(), 1280, 736)
    frame = cv2.imread(str(ROOT / 'walkby-preview.jpg'))
    native = cv2.FaceDetectorYN.create(str(detector_path), '', (1280, 720), .75, .3, 80).detect(frame)[1]
    found = detector._detect_with(session, frame, 1280, 736)
    assert len(native) and found.shape == native.shape and np.allclose(found, native, atol=.001)


@pytest.mark.parametrize('returncode, stdout, loaded', [
    (0, '{"GPU.0": true, "GPU.1": "driver error"}\n', ['GPU.0']),
    (0, 'some driver noise\n{"GPU.0": true}\n', ['GPU.0']),
    (-11, '', []),                     # the driver crashed the child
    (0, 'not json', []),
])
def test_graphics_is_loaded_in_a_child_process_first(monkeypatch, tmp_path, returncode, stdout, loaded):
    calls = []
    def run(command, **options):
        calls.append((command, options))
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr='')
    monkeypatch.setattr(openvino_acceleration.subprocess, 'run', run)
    assert GPUS_THAT_LOAD(['GPU.0', 'GPU.1'], tmp_path / 'm.onnx', tmp_path) == loaded
    (command, options), = calls
    assert command[0] == sys.executable and command[-2:] == ['GPU.0', 'GPU.1']
    assert options['timeout'] == openvino_acceleration.GPU_PROBE_SECONDS


def test_a_stuck_graphics_driver_is_skipped(monkeypatch, tmp_path):
    def run(command, **options):
        raise subprocess.TimeoutExpired(command, options['timeout'])
    monkeypatch.setattr(openvino_acceleration.subprocess, 'run', run)
    assert GPUS_THAT_LOAD(['GPU'], tmp_path / 'm.onnx', tmp_path) == []


def test_no_child_process_without_graphics(monkeypatch, tmp_path):
    monkeypatch.setattr(openvino_acceleration.subprocess, 'run', lambda *a, **k: pytest.fail('child started'))
    assert GPUS_THAT_LOAD([], tmp_path / 'm.onnx', tmp_path) == []


def test_graphics_probe_script_runs_in_a_child(tmp_path):
    # The child imports this module and reports devices it could load.
    _, arcface = models()
    loaded = GPUS_THAT_LOAD(['GPU.99'], arcface, tmp_path)
    assert loaded == []


def test_graphics_that_cannot_load_is_never_compiled_in_the_server(monkeypatch, tmp_path):
    core = Core(['CPU', 'GPU.0'], {'CPU': matching, 'GPU.0': matching})
    monkeypatch.setattr(openvino_acceleration, 'runtime', lambda: core)
    monkeypatch.setattr(openvino_acceleration, '_gpus_that_load', lambda devices, *args: [])
    fixed_timing(monkeypatch, lambda session: {'CPU': 10, 'GPU.0': 1}[session.compiled.device])
    session = openvino_acceleration.arcface(tmp_path / 'model.onnx', Reference(), tmp_path, gpu=True, batch=20)
    assert session.compiled.device == 'CPU' and list(core.configs) == ['CPU']


def test_chosen_graphics_keeps_the_verified_processor_model_as_fallback(monkeypatch, tmp_path):
    core = Core(['CPU', 'GPU.0'], {'CPU': matching, 'GPU.0': matching})
    monkeypatch.setattr(openvino_acceleration, 'runtime', lambda: core)
    fixed_timing(monkeypatch, lambda session: {'CPU': 10, 'GPU.0': 5}[session.compiled.device])
    session = openvino_acceleration.arcface(tmp_path / 'model.onnx', Reference(), tmp_path, gpu=True, batch=20)
    assert session.device == 'GPU.0' and session.batch == 1
    assert session.fallback.device == 'CPU' and session.fallback.batch == 20 and session.fallback.fallback is None


def test_graphics_failure_switches_to_the_processor_model_first(monkeypatch):
    class Broken(Batched):
        def run(self, names, feed):
            raise RuntimeError('device lost')
    processor = Batched(20)
    graphics = Broken(1)
    graphics.fallback = processor
    engine = batching_engine(graphics)
    engine._model_path = 'model.onnx'
    monkeypatch.setattr(biometrics, '_cpu_recognizer', lambda path: pytest.fail('left OpenVINO'))
    vector = engine._run_recognizer(np.zeros((1, 3, 112, 112), np.float32))
    assert engine.recognizer is processor and engine._accelerated == 'openvino'
    assert vector.shape == (1, 512) and processor.calls == [1]
    # Later group frames use the processor's batches again.
    vectors, _ = engine._embed_faces(np.full((160, 160, 3), 90, np.uint8), faces(3))
    assert processor.calls == [1, 3] and len(vectors) == 3


def test_openvino_is_skipped_when_it_is_not_faster_than_onnxruntime(monkeypatch, tmp_path):
    core = Core(['CPU'], {'CPU': matching})
    monkeypatch.setattr(openvino_acceleration, 'runtime', lambda: core)
    fixed_timing(monkeypatch, 10)
    monkeypatch.setattr(openvino_acceleration, '_reference_ms', lambda reference, probe: 9)
    assert openvino_acceleration.arcface(tmp_path / 'model.onnx', Reference(), tmp_path, batch=20) is None
    monkeypatch.setattr(openvino_acceleration, '_reference_ms', lambda reference, probe: 11)
    assert openvino_acceleration.arcface(tmp_path / 'model.onnx', Reference(), tmp_path, batch=20) is not None
