import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

import biometrics


class Session:
    def __init__(self, vector):
        self.vector = np.asarray(vector, dtype=np.float32)
    def get_inputs(self):
        return [SimpleNamespace(name='input')]
    def run(self, outputs, feed):
        return [self.vector.reshape(1, -1)]


def configure_mac(monkeypatch):
    monkeypatch.setattr(biometrics.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(biometrics.platform, 'machine', lambda: 'arm64')
    monkeypatch.setattr(biometrics.ort, 'get_available_providers', lambda: ['CoreMLExecutionProvider', 'CPUExecutionProvider'])
    monkeypatch.delenv('IDENTIQ_INFERENCE_BACKEND', raising=False)


def test_accelerated_backend_must_match_cpu_before_use(tmp_path, monkeypatch):
    configure_mac(monkeypatch)
    model=tmp_path/'model.onnx';model.write_bytes(b'synthetic model')
    cpu=Session(np.arange(1, 513));accelerated=Session(np.arange(1, 513))
    monkeypatch.setattr(biometrics, '_cpu_recognizer', lambda path:cpu)
    observed=[]
    def create(path, sess_options, providers):
        observed.append(providers)
        return accelerated
    monkeypatch.setattr(biometrics.ort, 'InferenceSession', create)
    selected,enabled=biometrics._recognizer_for_device(model,tmp_path/'cache')
    assert selected is accelerated and enabled
    options=observed[0][0][1]
    assert options['ModelFormat']=='MLProgram'
    assert (tmp_path/'cache') in Path(options['ModelCacheDirectory']).parents


def arcface_tail_model(path, *, tail=('Flatten', 'Gemm', 'BatchNormalization')):
    onnx = pytest.importorskip('onnx')
    from onnx import TensorProto, helper, numpy_helper
    rng = np.random.default_rng(7)
    tensors = {
        'conv.weight': rng.normal(size=(3, 2, 1, 1)), 'fc.weight': rng.normal(size=(4, 12)),
        'fc.bias': rng.normal(size=4), 'bn.gamma': rng.uniform(.5, 2, 4), 'bn.beta': rng.normal(size=4),
        'bn.mean': rng.normal(size=4), 'bn.var': rng.uniform(.1, 3, 4),
    }
    nodes = [helper.make_node('Conv', ['input', 'conv.weight'], ['features']),
             helper.make_node('Flatten', ['features'], ['flat'], axis=1),
             helper.make_node('Gemm', ['flat', 'fc.weight', 'fc.bias'], ['linear'], transB=1)]
    output = 'linear'
    if 'BatchNormalization' in tail:
        nodes.append(helper.make_node('BatchNormalization', ['linear', 'bn.gamma', 'bn.beta', 'bn.mean', 'bn.var'],
                                      ['embedding'], epsilon=1e-5, momentum=.9))
        output = 'embedding'
    graph = helper.make_graph(
        nodes, 'arcface-tail',
        [helper.make_tensor_value_info('input', TensorProto.FLOAT, ['None', 2, 2, 2])],
        [helper.make_tensor_value_info(output, TensorProto.FLOAT, [1, 4])],
        [numpy_helper.from_array(value.astype(np.float32), name) for name, value in tensors.items()])
    onnx.save(helper.make_model(graph, opset_imports=[helper.make_opsetid('', 11)], ir_version=6), path)


def test_single_partition_arcface_matches_the_shipped_graph(tmp_path):
    onnx = pytest.importorskip('onnx')
    import onnxruntime as ort
    model = tmp_path / 'model.onnx'
    arcface_tail_model(model)
    fused = biometrics._single_partition_arcface(model, 'a' * 64)
    assert fused is not None
    graph = onnx.load_model_from_string(fused)
    assert [node.op_type for node in graph.graph.node] == ['Conv', 'Reshape', 'Gemm']
    key = {entry.key: entry.value for entry in graph.metadata_props}['COREML_CACHE_KEY']
    assert key.isalnum() and len(key) <= 64 and key.startswith('a' * 48)
    feed = {'input': np.random.default_rng(3).normal(size=(5, 2, 2, 2)).astype(np.float32)}
    shipped = ort.InferenceSession(str(model), providers=['CPUExecutionProvider']).run(None, feed)[0]
    single = ort.InferenceSession(fused, providers=['CPUExecutionProvider']).run(None, feed)[0]
    assert single.shape == shipped.shape == (5, 4)
    np.testing.assert_allclose(single, shipped, rtol=1e-5, atol=1e-5)


def test_single_partition_arcface_leaves_other_graphs_unchanged(tmp_path):
    model = tmp_path / 'model.onnx'
    arcface_tail_model(model, tail=('Flatten', 'Gemm'))
    assert biometrics._single_partition_arcface(model, 'a' * 64) is None
    model.write_bytes(b'synthetic model')
    assert biometrics._single_partition_arcface(model, 'a' * 64) is None


def test_accelerated_backend_uses_single_partition_graph_in_its_own_cache(tmp_path, monkeypatch):
    configure_mac(monkeypatch)
    model = tmp_path / 'model.onnx'; model.write_bytes(b'synthetic model')
    vector = np.arange(1, 513)
    monkeypatch.setattr(biometrics, '_cpu_recognizer', lambda path: Session(vector))
    monkeypatch.setattr(biometrics, '_single_partition_arcface', lambda path, digest: b'single partition')
    observed = []
    def create(source, sess_options, providers):
        observed.append((source, providers[0][1]['ModelCacheDirectory']))
        return Session(vector)
    monkeypatch.setattr(biometrics.ort, 'InferenceSession', create)
    _, enabled = biometrics._recognizer_for_device(model, tmp_path / 'cache')
    assert enabled
    assert observed[0][0] == b'single partition'
    assert observed[0][1].endswith('-single-partition-1')


def fast_mode_sessions(monkeypatch, tmp_path, fast_vector, exact_vector, half=b'half precision'):
    configure_mac(monkeypatch)
    monkeypatch.setenv('IDENTIQ_INFERENCE_BACKEND', 'fast')
    model = tmp_path / 'model.onnx'; model.write_bytes(b'synthetic model')
    cpu = Session(np.arange(1, 513))
    monkeypatch.setattr(biometrics, '_cpu_recognizer', lambda path: cpu)
    monkeypatch.setattr(biometrics, '_single_partition_arcface', lambda path, digest: b'single partition')
    monkeypatch.setattr(biometrics, '_half_precision_arcface', lambda graph, digest: half)
    created = []
    def create(source, sess_options, providers):
        options = providers[0][1]
        vector = fast_vector if source == b'half precision' else exact_vector
        if vector is None:
            raise RuntimeError('Cannot initialize backend')
        created.append((source, options, Session(vector)))
        return created[-1][2]
    monkeypatch.setattr(biometrics.ort, 'InferenceSession', create)
    selected, enabled = biometrics._recognizer_for_device(model, tmp_path / 'cache')
    return cpu, created, selected, enabled


def test_fast_backend_uses_half_precision_after_its_consistency_check(tmp_path, monkeypatch):
    # A half-precision result differs slightly, but must describe the same face.
    close = np.arange(1, 513) * (1 + .01 * np.sin(np.arange(512)))
    _, created, selected, enabled = fast_mode_sessions(monkeypatch, tmp_path, close, np.arange(1, 513))
    assert enabled and len(created) == 1 and selected is created[0][2]
    source, options, _ = created[0]
    assert source == b'half precision'
    assert options['ModelFormat'] == 'MLProgram' and options['MLComputeUnits'] == 'CPUAndNeuralEngine'
    assert options['ModelCacheDirectory'].endswith('-fast-2')


@pytest.mark.parametrize('fast_vector', [None, np.arange(512, 0, -1)])
def test_fast_backend_falls_back_to_full_precision(tmp_path, monkeypatch, fast_vector):
    _, created, selected, enabled = fast_mode_sessions(monkeypatch, tmp_path, fast_vector, np.arange(1, 513))
    assert enabled and selected is created[-1][2]
    source, options, _ = created[-1]
    assert source == b'single partition' and options['MLComputeUnits'] == 'ALL'
    assert not options['ModelCacheDirectory'].endswith('-fast-2')


def test_fast_backend_uses_full_precision_when_half_precision_is_unavailable(tmp_path, monkeypatch):
    _, created, selected, enabled = fast_mode_sessions(monkeypatch, tmp_path, np.arange(1, 513),
                                                       np.arange(1, 513), half=None)
    assert enabled and [source for source, _, _ in created] == [b'single partition']


def test_fast_backend_uses_cpu_when_no_core_ml_model_passes(tmp_path, monkeypatch):
    cpu, created, selected, enabled = fast_mode_sessions(monkeypatch, tmp_path, None, np.arange(512, 0, -1))
    assert selected is cpu and not enabled


def test_half_precision_arcface_keeps_float_input_and_output(tmp_path):
    onnx = pytest.importorskip('onnx')
    import onnxruntime as ort
    from onnx import TensorProto
    model = tmp_path / 'model.onnx'
    arcface_tail_model(model)
    half = biometrics._half_precision_arcface(biometrics._single_partition_arcface(model, 'b' * 64), 'b' * 64)
    graph = onnx.load_model_from_string(half)
    nodes = graph.graph.node
    assert (nodes[0].op_type, nodes[-1].op_type) == ('Cast', 'Cast')
    assert [tensor.data_type for tensor in graph.graph.initializer if tensor.data_type != TensorProto.INT64] == \
        [TensorProto.FLOAT16] * (len(graph.graph.initializer) - 1)
    key = {entry.key: entry.value for entry in graph.metadata_props}['COREML_CACHE_KEY']
    assert key.isalnum() and len(key) <= 64 and key.endswith('fp16v1')
    feed = {'input': np.random.default_rng(4).normal(size=(3, 2, 2, 2)).astype(np.float32)}
    full = ort.InferenceSession(str(model), providers=['CPUExecutionProvider']).run(None, feed)[0]
    reduced = ort.InferenceSession(half, providers=['CPUExecutionProvider']).run(None, feed)[0]
    assert reduced.dtype == np.float32 and reduced.shape == full.shape
    cosine = np.sum(full * reduced, axis=1) / np.linalg.norm(full, axis=1) / np.linalg.norm(reduced, axis=1)
    assert cosine.min() > .999
    assert biometrics._half_precision_arcface(b'not a model', 'b' * 64) is None


def test_default_backend_never_uses_half_precision(tmp_path, monkeypatch):
    configure_mac(monkeypatch)
    model = tmp_path / 'model.onnx'; model.write_bytes(b'synthetic model')
    monkeypatch.setattr(biometrics, '_cpu_recognizer', lambda path: Session(np.arange(1, 513)))
    formats = []
    def create(source, sess_options, providers):
        formats.append(providers[0][1]['ModelFormat'])
        return Session(np.arange(1, 513) * (1 + .01 * np.sin(np.arange(512))))
    monkeypatch.setattr(biometrics.ort, 'InferenceSession', create)
    selected, enabled = biometrics._recognizer_for_device(model, tmp_path / 'cache')
    # Full precision must match the CPU exactly; a merely similar result is refused.
    assert formats == ['MLProgram'] and not enabled


@pytest.mark.parametrize('failure', ['unavailable', 'inconsistent'])
def test_accelerated_backend_falls_back_when_not_usable(tmp_path, monkeypatch, failure):
    configure_mac(monkeypatch)
    model=tmp_path/'model.onnx';model.write_bytes(b'synthetic model')
    cpu=Session(np.arange(1, 513))
    monkeypatch.setattr(biometrics, '_cpu_recognizer', lambda path:cpu)
    def create(*args, **kwargs):
        if failure=='unavailable':raise RuntimeError('Cannot initialize backend')
        return Session(np.arange(512, 0, -1))
    monkeypatch.setattr(biometrics.ort, 'InferenceSession', create)
    selected,enabled=biometrics._recognizer_for_device(model,tmp_path/'cache')
    assert selected is cpu and not enabled


def test_cpu_override_avoids_accelerated_session(tmp_path, monkeypatch):
    configure_mac(monkeypatch)
    monkeypatch.setenv('IDENTIQ_INFERENCE_BACKEND','cpu')
    cpu=Session(np.arange(1, 513))
    monkeypatch.setattr(biometrics, '_cpu_recognizer', lambda path:cpu)
    monkeypatch.setattr(biometrics.ort, 'InferenceSession', lambda *a, **k:pytest.fail('Unexpected accelerated session'))
    assert biometrics._recognizer_for_device(tmp_path/'unused',tmp_path/'cache')==(cpu,False)


@pytest.mark.parametrize('available, threads', [(None, 1), (1, 1), (4, 3), (5, 3), (6, 3), (10, 5), (20, 5)])
def test_cpu_inference_respects_process_cpu_count(monkeypatch, available, threads):
    monkeypatch.setattr(biometrics.os, 'process_cpu_count', lambda: available, raising=False)
    monkeypatch.setattr(biometrics.ort, 'InferenceSession', lambda path, sess_options, providers: sess_options)
    options = biometrics._cpu_recognizer('unused')
    assert options.intra_op_num_threads == threads
    assert options.get_session_config_entry('session.intra_op.allow_spinning') == '0'


def test_cpu_warmup_uses_synthetic_inputs_without_caching_a_face():
    engine = biometrics.FaceEngine.__new__(biometrics.FaceEngine)
    engine._accelerated = False
    engine._embedding_slots = threading.BoundedSemaphore(1)
    engine._embedding_cache = {}
    embeddings, detections = [], []
    engine._run_recognizer = lambda blob: embeddings.append((blob.shape, np.any(blob)))
    engine._detect_at_size = lambda image, size: detections.append((image.shape, size, np.any(image)))
    with ThreadPoolExecutor(max_workers=1) as pool:
        engine._embedding_pool = pool
        engine.warmup()
    assert embeddings == [((1, 3, 112, 112), False)]
    assert detections == [((1080, 1920, 3), size, False) for size in (640, 960, 1920)]
    assert not engine._embedding_cache


def test_wide_detection_skips_only_verified_flat_images():
    engine = biometrics.FaceEngine.__new__(biometrics.FaceEngine)
    detections = []
    engine._detect_at_size = lambda image, size: detections.append(size) or np.empty((0, 15))
    frame = np.empty((1080, 1920, 3), dtype=np.uint8)
    frame[:] = (119, 119, 119)
    assert not engine._detect(frame, max_side=960, far=True).size
    frame[:] = (2, 6, 7)
    assert not engine._detect(frame, max_side=960, far=True).size
    assert not detections

    # Texture can fall between the coarse sample points in a dark scene.
    frame[30:110, 45:125] = (5, 7, 9)
    assert not engine._detect(frame, max_side=960, far=True).size
    assert detections[:2] == [960, 1920]


def test_native_detector_reuses_two_recent_sizes(monkeypatch):
    sizes = []
    def create(_path, _config, size, *_limits):
        sizes.append(size)
        def detect(frame):
            assert size == frame.shape[:2][::-1]
            return None, np.ones((1, 15), dtype=np.float32)
        return SimpleNamespace(detect=detect)
    monkeypatch.setattr(biometrics.cv2, 'FaceDetectorYN', SimpleNamespace(create=create))
    detector = biometrics.NativeYuNet('model.onnx')
    for size in (512, 640, 512, 480, 512, 640):
        frame = np.zeros((288, size, 3), dtype=np.uint8)
        assert detector.detect(frame).shape == (1, 15)
    assert sizes == [(512, 288), (640, 288), (480, 288), (640, 288)]


def test_accelerated_warmup_prepares_compact_yunet_sizes(monkeypatch):
    from yunet_acceleration import CoreMLYuNet

    detector = CoreMLYuNet.__new__(CoreMLYuNet)
    prepared = []
    monkeypatch.setattr(detector, '_prepare', prepared.extend)
    engine = biometrics.FaceEngine.__new__(biometrics.FaceEngine)
    engine._accelerated = True
    engine._accelerated_detector = detector
    engine.warmup()
    assert prepared == [(512, 288), (640, 384), (864, 480), (1280, 736)]


@pytest.mark.parametrize('available, max_width, threads', [(4, 640, 2), (6, 960, 3), (10, 960, 5)])
def test_cpu_yunet_only_prepares_sizes_with_enough_cpu(monkeypatch, available, max_width, threads):
    from yunet_acceleration import CpuYuNet

    detector = CpuYuNet(Path('model.onnx'), available)
    prepared = []
    monkeypatch.setattr(detector, '_prepare', prepared.extend)
    detector.warm_compact()
    expected = [(512, 288), (640, 384), (512, 384), (640, 480)]
    if max_width > 640:
        expected += [(864, 480), (1280, 736), (960, 544), (1920, 1088)]
    assert prepared == expected
    def session(_model, sess_options, providers):
        assert providers == ['CPUExecutionProvider']
        return sess_options
    monkeypatch.setattr(biometrics.ort, 'InferenceSession', session)
    assert detector._session(b'', max_width, 384).intra_op_num_threads == threads


@pytest.mark.parametrize('ort_ms, different_output, uses_ort', [(2, False, True), (4, False, False), (2, True, False)])
def test_cpu_detector_requires_faster_matching_results(monkeypatch, ort_ms, different_output, uses_ort):
    import yunet_acceleration

    detector = yunet_acceleration.CpuYuNet(Path('model.onnx'), 4)
    class Native:
        def detect(self, _frame):
            return None, None
    monkeypatch.setattr(biometrics.cv2, 'FaceDetectorYN', SimpleNamespace(create=lambda *_: Native()))
    boxes = np.zeros((int(different_output), 15), np.float32)
    monkeypatch.setattr(detector, '_detect_with', lambda *_: boxes)
    durations = np.array([4, ort_ms, ort_ms, 4] * 2)
    starts = np.concatenate(([0], np.cumsum(durations[:-1])))
    clock = iter(np.column_stack((starts, starts + durations)).ravel())
    monkeypatch.setattr(yunet_acceleration, 'perf_counter', lambda: int(next(clock)))

    assert detector._use_session(object(), 640, 384) is uses_ort


@pytest.mark.parametrize('padded, actual', [
    ((512, 384), (512, 384)), ((640, 480), (640, 480)),
    ((864, 480), (853, 480)), ((1280, 736), (1280, 720)),
])
def test_laptop_detector_calibration_uses_the_camera_aspect_ratio(monkeypatch, padded, actual):
    from yunet_acceleration import CpuYuNet

    detector = CpuYuNet(Path('model.onnx'), 6)
    def detect(frame):
        assert frame.shape[:2] == actual[::-1]
        return None, None
    def create(_path, _config, size, *_limits):
        assert size == actual
        return SimpleNamespace(detect=detect)
    def infer(_session, frame, width, height):
        assert frame.shape[:2] == actual[::-1]
        assert (width, height) == padded
        return np.empty((0, 15), np.float32)
    monkeypatch.setattr(biometrics.cv2, 'FaceDetectorYN', SimpleNamespace(create=create))
    monkeypatch.setattr(detector, '_detect_with', infer)
    detector._use_session(object(), *padded)


def test_invalid_accelerated_output_is_retried_on_cpu(monkeypatch):
    cpu=Session(np.arange(1, 513))
    monkeypatch.setattr(biometrics, '_cpu_recognizer', lambda path:cpu)
    engine=biometrics.FaceEngine.__new__(biometrics.FaceEngine)
    engine.recognizer=Session(np.zeros(512));engine._accelerated=True
    engine._model_path='model';engine._model_fallback_lock=threading.Lock()
    engine.recognizer_input='input';engine.recognizer_output='output'
    result=engine._run_recognizer(np.zeros((1,3,112,112)))
    assert engine.recognizer is cpu and not engine._accelerated
    assert np.array_equal(result,cpu.vector.reshape(1,-1))


def test_concurrent_runtime_failures_retry_on_one_cpu_session(monkeypatch):
    barrier=threading.Barrier(2)
    class FailingSession:
        def run(self, outputs, feed):
            barrier.wait(timeout=3)
            raise RuntimeError('Acceleration failed')
    cpu=Session(np.arange(1, 513));calls=[]
    monkeypatch.setattr(biometrics, '_cpu_recognizer', lambda path:(calls.append(path) or cpu))
    engine=biometrics.FaceEngine.__new__(biometrics.FaceEngine)
    engine.recognizer=FailingSession();engine._accelerated=True
    engine._model_path='model';engine._model_fallback_lock=threading.Lock()
    engine.recognizer_input='input';engine.recognizer_output='output'
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(engine._run_recognizer, [np.zeros((1,3,112,112))]*2))
    assert len(calls)==1 and engine.recognizer is cpu and not engine._accelerated
    assert all(np.array_equal(result,cpu.vector.reshape(1,-1)) for result in results)


def test_exact_face_input_cache_reuses_only_identical_inputs_and_expires(monkeypatch):
    from collections import OrderedDict
    engine = biometrics.FaceEngine.__new__(biometrics.FaceEngine)
    engine.recognizer = object()
    engine._embedding_cache = OrderedDict()
    engine._embedding_cache_lock = threading.Lock()
    calls = []
    engine._run_recognizer = lambda blob: calls.append(blob.copy()) or np.ones(512, dtype=np.float32)
    now = [100.0]
    monkeypatch.setattr(biometrics.time, 'monotonic', lambda:now[0])
    face = np.array([0, 0, 112, 112, *biometrics.ARCFACE_REFERENCE.flatten(), .99], dtype=np.float32)
    image = np.full((112,112,3), 100, dtype=np.uint8)
    first = engine._arcface_embedding(image, face)
    first[:] = 0  # Callers cannot corrupt another request's cached result.
    assert np.linalg.norm(engine._arcface_embedding(image, face)) == pytest.approx(1)
    assert len(calls) == 1
    changed = image.copy();changed[50,50,0] += 1
    engine._arcface_embedding(changed, face)
    assert len(calls) == 2
    now[0] += 1.51
    engine._arcface_embedding(image, face)
    assert len(calls) == 3
    assert len(engine._embedding_cache) == 1
    for value in range(90):
        engine._arcface_embedding(np.full_like(image,value), face)
    assert len(engine._embedding_cache) == biometrics.MAX_FACES * 4


def test_dim_aligned_face_is_brightened_without_reprocessing_bright_faces():
    engine = biometrics.FaceEngine.__new__(biometrics.FaceEngine)
    engine.recognizer = object()
    inputs = []
    engine._run_recognizer = lambda blob: inputs.append(blob) or np.ones(512, dtype=np.float32)
    face = np.array([0, 0, 112, 112, *biometrics.ARCFACE_REFERENCE.flatten(), .99], dtype=np.float32)
    bright = np.full((112, 112, 3), 120, dtype=np.uint8)
    backlit = bright.copy()
    backlit[48:96, 32:80] = 20
    engine._arcface_embedding(bright, face)
    engine._arcface_embedding(backlit, face)

    assert inputs[0][0, 0, 70, 55] == pytest.approx(120 / 127.5 - 1)
    assert inputs[1][0, 0, 70, 55] > 20 / 127.5 - 1
    assert backlit[70, 55, 0] == 20


def test_invalid_inference_is_never_cached():
    from collections import OrderedDict
    engine = biometrics.FaceEngine.__new__(biometrics.FaceEngine)
    engine.recognizer = object()
    engine._embedding_cache = OrderedDict()
    engine._embedding_cache_lock = threading.Lock()
    engine._run_recognizer = lambda blob: np.zeros(512, dtype=np.float32)
    face = np.array([0,0,112,112,*biometrics.ARCFACE_REFERENCE.flatten(),.99], dtype=np.float32)
    with pytest.raises(biometrics.FaceError):
        engine._arcface_embedding(np.full((112,112,3),100,dtype=np.uint8),face)
    assert not engine._embedding_cache


def test_accelerated_yunet_decodes_boxes_landmarks_and_suppresses_duplicates():
    from yunet_acceleration import decode_outputs

    grids = [64, 16, 4]
    outputs = [np.zeros((1, cells, size), np.float32)
               for size in (1, 1, 4, 10) for cells in grids]
    for cell, score in [(17, .81), (18, .76)]:
        outputs[0][0, cell] = score
        outputs[3][0, cell] = 1
        outputs[6][0, cell] = (17-cell, 0, np.log(3), np.log(2))
        outputs[9][0, cell] = np.tile((17-cell + .25, .5), 5)
    faces = decode_outputs(outputs, width=64)
    assert faces.shape == (1, 15)
    np.testing.assert_allclose(faces[0, :4], [-4, 8, 24, 16], atol=1e-5)
    np.testing.assert_allclose(faces[0, 4:14], [10, 20] * 5)
    assert faces[0, 14] == pytest.approx(.90)


def test_failing_yunet_session_disables_only_its_resolution():
    from yunet_acceleration import CoreMLYuNet

    class FailingDetector:
        def run(self, outputs, inputs):
            raise RuntimeError('Detector failed')

    detector = CoreMLYuNet.__new__(CoreMLYuNet)
    other_size = object()
    detector.sessions = {(960, 544): FailingDetector(), (1920, 1088): other_size}
    assert detector.detect(np.zeros((540, 960, 3), np.uint8)) is None
    assert detector.sessions == {(1920, 1088): other_size}
