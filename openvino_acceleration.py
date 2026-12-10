import functools
import hashlib
import json
import logging
import platform
import statistics
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from yunet_acceleration import CAMERA_SIZES, COMPACT_CAMERA_SIZES, VGA_CAMERA_SIZES, CpuYuNet

logger = logging.getLogger(__name__)
EXACT = {'INFERENCE_PRECISION_HINT': 'f32', 'PERFORMANCE_HINT': 'LATENCY'}
FACE_SHAPE = (1, 3, 112, 112)
EIGHT_BIT = Path(__file__).resolve().parent / 'models' / 'arcface_w600k_r50-int8.npz'
EIGHT_BIT_MIN_COSINE = .9999


@functools.cache
def runtime():
    if platform.machine().lower() not in ('x86_64', 'amd64'):
        return None
    sys.modules['openvino_telemetry'] = None
    try:
        import openvino
        return openvino.Core()
    except Exception as error:
        logger.info('OpenVINO unavailable: %s', error)
        return None


class Session:
    def __init__(self, compiled, batch=1):
        self.compiled = compiled
        self.batch = batch
        self.inputs = [SimpleNamespace(name=port.get_any_name()) for port in compiled.inputs]
        self.outputs = [SimpleNamespace(name=port.get_any_name()) for port in compiled.outputs]
        self.local = threading.local()

    def get_inputs(self):
        return self.inputs

    def get_outputs(self):
        return self.outputs

    def run(self, names, feed):
        request = getattr(self.local, 'request', None)
        if request is None:
            request = self.local.request = self.compiled.create_infer_request()
        results = request.infer(feed, share_inputs=True)
        return [np.array(results[self.compiled.output(name)])
                for name in names or [output.name for output in self.outputs]]


def _unit(vector):
    vector = np.asarray(vector, dtype=np.float64).ravel()
    return vector / np.linalg.norm(vector)


def _probes():
    count = int(np.prod(FACE_SHAPE))
    return (np.linspace(-1, 1, count, dtype=np.float32).reshape(FACE_SHAPE),
            np.random.default_rng(112).uniform(-1, 1, FACE_SHAPE).astype(np.float32))


def _median_ms(session, probe, runs=7):
    feed = {session.get_inputs()[0].name: probe}
    for _ in range(2):
        session.run(None, feed)
    timings = []
    for _ in range(runs):
        started = time.perf_counter()
        session.run(None, feed)
        timings.append(time.perf_counter() - started)
    return 1000 * statistics.median(timings)


def eight_bit(core, model_path, recipe=EIGHT_BIT):
    import openvino.opset13 as ops
    with np.load(recipe, allow_pickle=False) as data:
        spec = json.loads(bytes(data['spec']))
        with open(model_path, 'rb') as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != spec['model']:
                raise ValueError('the 8-bit settings were made for a different ArcFace model')
        model = core.read_model(str(model_path))
        nodes = {node.get_friendly_name(): node for node in model.get_ops()}
        for index, step in enumerate(spec['activations']):
            limits = [ops.constant(data[f'a{index}_{part}']) for part in range(1, 5)]
            quantized = ops.fake_quantize(nodes[step['source']].output(step['port']), *limits, step['levels'])
            for name, port in step['targets']:
                nodes[name].input(port).replace_source_output(quantized.output(0))
        for index, name in enumerate(spec['weights']):
            node = nodes[name]
            weights = node.input_value(1).get_node().get_data()
            scale = data[f'w{index}']
            limit = scale * np.float32(127)
            steps = np.clip(np.rint((weights + limit) / (np.float32(2) * limit) * np.float32(254)), 0, 254)
            stored = ops.convert(ops.constant((steps - 127).astype(np.int8)), 'f32')
            node.input(1).replace_source_output(ops.multiply(stored, ops.constant(scale)).output(0))
    model.validate_nodes_and_infer_types()
    return model


def eight_bit_expected(recipe=EIGHT_BIT):
    with np.load(recipe, allow_pickle=False) as data:
        return [_unit(vector) for vector in data['expected']]


def _eight_bit_session(core, model_path, probes, batch):
    try:
        expected = eight_bit_expected()
        model = eight_bit(core, model_path)
        model.reshape(f'[1..{batch},3,112,112]' if batch > 1 else list(FACE_SHAPE))
        session = Session(core.compile_model(model, 'CPU', EXACT), batch)
        feed = session.get_inputs()[0].name
        outputs = [session.run(None, {feed: probe})[0] for probe in probes]
        if batch > 1:
            outputs += list(session.run(None, {feed: np.concatenate(probes)})[0])
        for output, expected_output in zip(outputs, expected * 2):
            if not float(_unit(output) @ expected_output) >= EIGHT_BIT_MIN_COSINE:
                raise ValueError('this processor does not give the checked 8-bit results')
        elapsed = _median_ms(session, probes[1])
    except Exception as error:
        logger.warning('8-bit ArcFace unavailable, using full precision: %s', error)
        return None
    logger.info('Using OpenVINO 8-bit ArcFace inference (%.1f ms per face)', elapsed)
    return session


def arcface(model_path, reference, cache_root, gpu=False, batch=1, fast=False):
    core = runtime()
    if core is None:
        return None
    probes = _probes()
    try:
        name = reference.get_inputs()[0].name
        expected = [_unit(reference.run(None, {name: probe})[0]) for probe in probes]
        devices = ['CPU'] + ([device for device in core.available_devices if device.startswith('GPU')] if gpu else [])
    except Exception as error:
        logger.warning('OpenVINO could not load ArcFace: %s', error)
        return None
    if fast:
        session = _eight_bit_session(core, model_path, probes, batch)
        if session is not None:
            return session
    chosen = None
    for device in devices:
        try:
            config = dict(EXACT)
            largest = batch if device == 'CPU' else 1
            model = core.read_model(str(model_path))
            model.reshape(f'[1..{largest},3,112,112]' if largest > 1 else list(FACE_SHAPE))
            if device != 'CPU':
                cache = cache_root / 'openvino-cache'
                cache.mkdir(parents=True, exist_ok=True, mode=0o700)
                config['CACHE_DIR'] = str(cache)
            session = Session(core.compile_model(model, device, config), largest)
            feed = session.get_inputs()[0].name
            outputs = [session.run(None, {feed: probe})[0] for probe in probes]
            if largest > 1:
                outputs += list(session.run(None, {feed: np.concatenate(probes)})[0])
            for output, reference_output in zip(outputs, expected * 2):
                if not np.allclose(_unit(output), reference_output, rtol=0, atol=1e-5):
                    raise ValueError('output differs from the reference CPU model')
            elapsed = _median_ms(session, probes[1])
        except Exception as error:
            logger.warning('OpenVINO %s unavailable for ArcFace: %s', device, error)
            continue
        if chosen is None or elapsed < .8 * chosen[1]:
            chosen = (session, elapsed, device)
    if chosen is None:
        return None
    logger.info('Using OpenVINO %s for ArcFace inference (%.1f ms per face)', chosen[2], chosen[1])
    return chosen[0]


class OpenVinoYuNet(CpuYuNet):
    def __init__(self, model_path, core):
        super().__init__(model_path, 1)
        self.core = core

    def warm_compact(self):
        self._prepare(COMPACT_CAMERA_SIZES[:2] + VGA_CAMERA_SIZES + COMPACT_CAMERA_SIZES[2:] + CAMERA_SIZES)

    def _can_resize(self):
        return True

    def _resized(self, model, width, height):
        return model

    def _input(self, image):
        return np.ascontiguousarray(image)[None]

    def _session(self, model, width, height):
        import openvino
        from openvino.preprocess import PrePostProcessor
        graph = self.core.read_model(model, openvino.Tensor(np.empty(0, np.uint8)))
        graph.reshape({'input': [1, 3, height, width]})
        steps = PrePostProcessor(graph)
        steps.input('input').tensor().set_element_type(openvino.Type.u8).set_layout(openvino.Layout('NHWC'))
        steps.input('input').model().set_layout(openvino.Layout('NCHW'))
        steps.input('input').preprocess().convert_element_type(openvino.Type.f32)
        return Session(self.core.compile_model(steps.build(), 'CPU', EXACT))
