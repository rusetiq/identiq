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


def test_session_keeps_one_request_per_thread_and_returns_requested_outputs():
    compiled = Compiled(lambda value: value + 1)
    session = openvino_acceleration.Session(compiled)
    assert [port.name for port in session.get_inputs()] == ['input']
    assert [port.name for port in session.get_outputs()] == ['first', 'second']
    first, second = session.run(['second', 'first'], {'input': np.ones(2)})
    assert np.array_equal(first, [4, 4]) and np.array_equal(second, [2, 2])
    session.run(None, {'input': np.ones(2)})
    assert len(compiled.requests) == 1
    with ThreadPoolExecutor(max_workers=2) as pool:
        barrier = threading.Barrier(2)
        def run(_):
            barrier.wait(timeout=3)
            return session.run(None, {'input': np.ones(2)})
        list(pool.map(run, range(2)))
    assert len(compiled.requests) == 3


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
    monkeypatch.setattr(openvino_acceleration, '_median_ms', lambda session, probe: 10)
    session = openvino_acceleration.arcface(tmp_path / 'model.onnx', Reference(), tmp_path)
    assert session is not None and list(core.configs) == ['CPU']
    assert core.configs['CPU'] == {'INFERENCE_PRECISION_HINT': 'f32', 'PERFORMANCE_HINT': 'LATENCY'}


def test_arcface_rejects_any_output_change(monkeypatch, tmp_path):
    core = Core(['CPU'], {'CPU': lambda feed: matching(feed) * (1 + 1e-2 * np.sin(np.arange(512)))})
    monkeypatch.setattr(openvino_acceleration, 'runtime', lambda: core)
    monkeypatch.setattr(openvino_acceleration, '_median_ms', lambda session, probe: 10)
    assert openvino_acceleration.arcface(tmp_path / 'model.onnx', Reference(), tmp_path) is None


def test_arcface_takes_face_batches_on_cpu_only(monkeypatch, tmp_path):
    core = Core(['CPU', 'GPU.0'], {'CPU': matching, 'GPU.0': matching})
    monkeypatch.setattr(openvino_acceleration, 'runtime', lambda: core)
    speeds = {'CPU': 10, 'GPU.0': 5}
    monkeypatch.setattr(openvino_acceleration, '_median_ms', lambda session, probe: speeds[session.compiled.device])
    session = openvino_acceleration.arcface(tmp_path / 'model.onnx', Reference(), tmp_path, batch=20)
    assert session.compiled.device == 'CPU' and session.batch == 20
    assert core.shapes == {'CPU': '[1..20,3,112,112]'}
    assert openvino_acceleration.arcface(tmp_path / 'model.onnx', Reference(), tmp_path, gpu=True, batch=20).batch == 1
    assert core.shapes['GPU.0'] == [1, 3, 112, 112]


def test_arcface_rejects_batches_that_change_any_face(monkeypatch, tmp_path):
    def drifting(feed):
        return matching(feed) * (1 + (len(feed) > 1) * 1e-2 * np.sin(np.arange(512)))
    core = Core(['CPU'], {'CPU': drifting})
    monkeypatch.setattr(openvino_acceleration, 'runtime', lambda: core)
    monkeypatch.setattr(openvino_acceleration, '_median_ms', lambda session, probe: 10)
    assert openvino_acceleration.arcface(tmp_path / 'model.onnx', Reference(), tmp_path, batch=20) is None
    assert openvino_acceleration.arcface(tmp_path / 'model.onnx', Reference(), tmp_path) is not None


def batching_engine(recognizer):
    engine = biometrics.FaceEngine.__new__(biometrics.FaceEngine)
    engine.recognizer = recognizer
    engine.recognizer_input, engine.recognizer_output = 'data', 'out'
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

    def run(self, _names, feed):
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


def test_batched_faces_reuse_cached_embeddings():
    recognizer = Batched(20)
    engine = batching_engine(recognizer)
    engine._embedding_cache, engine._embedding_cache_lock = biometrics.OrderedDict(), threading.Lock()
    image = np.random.default_rng(4).integers(0, 255, (160, 160, 3), np.uint8)
    first = engine._arcface_embedding(image, faces(1)[0])
    vectors, _ = engine._embed_faces(image, faces(3))
    assert recognizer.calls == [1, 2] and np.array_equal(vectors[0], first)


def test_batched_faces_fall_back_to_cpu_together(monkeypatch):
    class Broken(Batched):
        def run(self, names, feed):
            return [np.full((len(feed['data']), 512), np.nan, np.float32)]
    cpu = Batched(1)
    monkeypatch.setattr(biometrics, '_cpu_recognizer', lambda path: cpu)
    engine = batching_engine(Broken(20))
    engine._model_path = 'model.onnx'
    vectors, _ = engine._embed_faces(np.full((160, 160, 3), 90, np.uint8), faces(3))
    assert cpu.calls == [3] and engine.recognizer is cpu and engine._accelerated is False
    assert all(np.isfinite(vector).all() and abs(np.linalg.norm(vector) - 1) < 1e-6 for vector in vectors)


class EightBitCore(Core):
    def __init__(self, eight_bit_output):
        super().__init__(['CPU'], {'CPU': matching})
        self.eight_bit_output = eight_bit_output
        self.compiled = []

    def compile_model(self, model, device, config):
        eight = getattr(model, 'eight', False)
        self.compiled.append((eight, model.shape, config))
        if eight:
            return Compiled(self.eight_bit_output, device)
        return super().compile_model(model, device, config)


def use_eight_bit(monkeypatch, core, failure=None):
    built = []
    def eight_bit(runtime, path):
        built.append(path)
        if failure:
            raise failure
        model = runtime.read_model(path)
        model.eight = True
        return model
    monkeypatch.setattr(openvino_acceleration, 'runtime', lambda: core)
    monkeypatch.setattr(openvino_acceleration, 'eight_bit', eight_bit)
    monkeypatch.setattr(openvino_acceleration, 'eight_bit_expected',
                        lambda: [openvino_acceleration._unit(close(probe)) for probe in openvino_acceleration._probes()])
    monkeypatch.setattr(openvino_acceleration, '_median_ms', lambda session, probe: 10)
    return built


def close(feed):
    return matching(feed) * (1 + .05 * np.sin(np.arange(512)))


def test_fast_mode_uses_the_checked_eight_bit_model(monkeypatch, tmp_path):
    core = EightBitCore(close)
    built = use_eight_bit(monkeypatch, core)
    session = openvino_acceleration.arcface(tmp_path / 'model.onnx', Reference(), tmp_path, batch=20, fast=True)
    assert built == [tmp_path / 'model.onnx'] and session.batch == 20
    assert core.compiled == [(True, '[1..20,3,112,112]', openvino_acceleration.EXACT)]


def test_fast_mode_falls_back_when_this_processor_gives_other_results(monkeypatch, tmp_path):
    core = EightBitCore(lambda feed: close(feed) * (1 + .1 * np.cos(np.arange(512))))
    use_eight_bit(monkeypatch, core)
    session = openvino_acceleration.arcface(tmp_path / 'model.onnx', Reference(), tmp_path, batch=20, fast=True)
    assert session is not None and [eight for eight, _, _ in core.compiled] == [True, False]


def test_fast_mode_falls_back_when_the_settings_do_not_fit(monkeypatch, tmp_path):
    core = EightBitCore(close)
    use_eight_bit(monkeypatch, core, ValueError('different model'))
    session = openvino_acceleration.arcface(tmp_path / 'model.onnx', Reference(), tmp_path, fast=True)
    assert session is not None and [eight for eight, _, _ in core.compiled] == [False]


def test_eight_bit_is_only_tried_in_fast_mode(monkeypatch, tmp_path):
    core = EightBitCore(close)
    built = use_eight_bit(monkeypatch, core)
    assert openvino_acceleration.arcface(tmp_path / 'model.onnx', Reference(), tmp_path, batch=20) is not None
    assert built == []


def test_eight_bit_settings_refuse_another_model(tmp_path):
    if openvino_acceleration.runtime() is None:
        pytest.skip('OpenVINO unavailable')
    other = tmp_path / 'model.onnx'
    other.write_bytes(b'not arcface')
    with pytest.raises(ValueError, match='different ArcFace model'):
        openvino_acceleration.eight_bit(None, other)


def test_eight_bit_settings_hold_only_numbers():
    with np.load(openvino_acceleration.EIGHT_BIT, allow_pickle=False) as data:
        assert all(data[name].dtype in (np.float32, np.uint8) for name in data.files)
        assert data['expected'].shape == (2, 512)


def test_arcface_rejects_non_finite_output(monkeypatch, tmp_path):
    core = Core(['CPU'], {'CPU': lambda feed: np.full((1, 512), np.nan, np.float32)})
    monkeypatch.setattr(openvino_acceleration, 'runtime', lambda: core)
    assert openvino_acceleration.arcface(tmp_path / 'model.onnx', Reference(), tmp_path) is None


@pytest.mark.parametrize('gpu_ms, chosen', [(7.9, 'GPU'), (8.1, 'CPU'), (None, 'CPU')])
def test_gpu_is_only_used_when_requested_exact_and_clearly_faster(monkeypatch, tmp_path, gpu_ms, chosen):
    core = Core(['CPU', 'GPU.0'], {'CPU': matching, 'GPU.0': matching}, failing=() if gpu_ms else ('GPU.0',))
    monkeypatch.setattr(openvino_acceleration, 'runtime', lambda: core)
    speeds = {'CPU': 10, 'GPU.0': gpu_ms}
    monkeypatch.setattr(openvino_acceleration, '_median_ms', lambda session, probe: speeds[session.compiled.device])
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


@pytest.mark.parametrize('backend, gpu, fast', [(None, False, False), ('fast', False, True), ('gpu', True, False)])
def test_windows_uses_openvino_after_its_check(monkeypatch, tmp_path, backend, gpu, fast):
    configure_windows(monkeypatch, backend)
    cpu, accelerated, calls = object(), object(), []
    monkeypatch.setattr(biometrics, '_cpu_recognizer', lambda path: cpu)
    monkeypatch.setattr(openvino_acceleration, 'arcface',
                        lambda path, reference, root, gpu, batch, fast: calls.append((reference, root, gpu, batch, fast)) or accelerated)
    selected = biometrics._recognizer_for_device(tmp_path / 'model.onnx', tmp_path / 'data' / 'coreml-cache')
    assert selected == (accelerated, 'openvino')
    assert calls == [(cpu, tmp_path / 'data', gpu, biometrics.MAX_FACES, fast)]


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


def rows(values):
    values = np.asarray(values, dtype=np.float32)
    return values / np.linalg.norm(values, axis=1, keepdims=True)


def real_faces(detector_path):
    import cv2
    engine = biometrics.FaceEngine.__new__(biometrics.FaceEngine)
    crops = []
    for name in ('walkby-preview.jpg', 'group-attendance-preview.jpg', 'live-face-preview.jpg'):
        frame = cv2.imread(str(ROOT / name))
        height, width = frame.shape[:2]
        found = cv2.FaceDetectorYN.create(str(detector_path), '', (width, height), .75, .3, 80).detect(frame)[1]
        for face in [] if found is None else found:
            crops.append(engine._face_blob(frame, face)[2])
    return np.concatenate(crops)


def test_eight_bit_arcface_stays_close_on_real_faces():
    detector, arcface = models()
    crops = real_faces(detector)
    assert len(crops) >= 3
    reference = biometrics._cpu_recognizer(arcface)
    core = openvino_acceleration.runtime()
    model = openvino_acceleration.eight_bit(core, arcface)
    model.reshape('[1..20,3,112,112]')
    request = core.compile_model(model, 'CPU', openvino_acceleration.EXACT).create_infer_request()
    probes = np.concatenate(openvino_acceleration._probes())
    if (rows(request.infer({0: probes})[0]) * openvino_acceleration.eight_bit_expected()).sum(axis=1).min() < .9999:
        pytest.skip('This processor gives different 8-bit results, so fast mode stays at full precision here')
    quick = rows(np.array(request.infer({0: crops})[0]))
    exact = np.stack([biometrics.normalize(reference.run(None, {reference.get_inputs()[0].name: crop[None]})[0])
                      for crop in crops])
    assert (quick * exact).sum(axis=1).min() > .97
    session = openvino_acceleration.arcface(arcface, reference, ROOT / 'data', batch=biometrics.MAX_FACES, fast=True)
    name = session.get_inputs()[0].name
    assert np.allclose(rows(session.run(None, {name: crops})[0]), quick, atol=1e-6)


def test_openvino_yunet_finds_the_same_faces_as_opencv():
    import cv2
    detector_path, _ = models()
    detector = openvino_acceleration.OpenVinoYuNet(detector_path, openvino_acceleration.runtime())
    session = detector._session(detector_path.read_bytes(), 1280, 736)
    frame = cv2.imread(str(ROOT / 'walkby-preview.jpg'))
    native = cv2.FaceDetectorYN.create(str(detector_path), '', (1280, 720), .75, .3, 80).detect(frame)[1]
    found = detector._detect_with(session, frame, 1280, 736)
    assert len(native) and found.shape == native.shape and np.allclose(found, native, atol=.001)
