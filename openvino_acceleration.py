import functools
import logging
import platform
import statistics
import sys
import threading
import time
from types import SimpleNamespace

import numpy as np

from yunet_acceleration import CAMERA_SIZES, COMPACT_CAMERA_SIZES, VGA_CAMERA_SIZES, CpuYuNet

logger = logging.getLogger(__name__)
EXACT = {'INFERENCE_PRECISION_HINT': 'f32', 'PERFORMANCE_HINT': 'LATENCY'}
FACE_SHAPE = (1, 3, 112, 112)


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


def arcface(model_path, reference, cache_root, gpu=False, batch=1):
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
