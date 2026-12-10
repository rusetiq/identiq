"""Run ArcFace and YuNet on Intel's OpenVINO runtime on Intel and AMD PCs.

Every model is checked against a reference at startup and only used if it
gives the same results. Infer requests are pooled and shared by all threads,
so a new server thread never pays for creating its own.
"""
import functools
import json
import logging
import platform
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np

from yunet_acceleration import CAMERA_SIZES, COMPACT_CAMERA_SIZES, OUTPUTS, VGA_CAMERA_SIZES, CpuYuNet

logger = logging.getLogger(__name__)
EXACT = {'INFERENCE_PRECISION_HINT': 'f32', 'PERFORMANCE_HINT': 'LATENCY'}
FACE_SHAPE = (1, 3, 112, 112)
# A group must still be at least this much faster for a GPU to replace the CPU.
GROUP_FACES = 6
# A first GPU compile can take a minute; a stuck driver must not stall startup.
GPU_PROBE_SECONDS = 240
# Largest raw YuNet output difference accepted against OpenCV on the noise probe.
# Correct runs differ by about 0.00001; a wrong layout or channel order by more than 1.
YUNET_TOLERANCE = 1e-3


@functools.cache
def runtime():
    if platform.machine().lower() not in ('x86_64', 'amd64'):
        return None
    # Block OpenVINO's usage reporting before it can load.
    sys.modules['openvino_telemetry'] = None
    try:
        import openvino
        return openvino.Core()
    except Exception as error:
        logger.info('OpenVINO unavailable: %s', error)
        return None


class Session:
    """An onnxruntime-style wrapper around an OpenVINO compiled model.

    Idle infer requests are kept in a shared pool, so concurrent callers each
    get their own request and later threads reuse them.
    """

    def __init__(self, compiled, batch=1):
        self.compiled = compiled
        self.batch = batch
        self.inputs = [SimpleNamespace(name=port.get_any_name()) for port in compiled.inputs]
        self.outputs = [SimpleNamespace(name=port.get_any_name()) for port in compiled.outputs]
        self._idle = []
        self._lock = threading.Lock()
        self.device = 'CPU'
        self.fallback = None

    def get_inputs(self):
        return self.inputs

    def get_outputs(self):
        return self.outputs

    def run(self, names, feed):
        with self._lock:
            request = self._idle.pop() if self._idle else None
        if request is None:
            request = self.compiled.create_infer_request()
        try:
            results = request.infer(feed, share_inputs=True)
            # Copy before the request, and its output memory, can be reused.
            return [np.array(results[self.compiled.output(name)])
                    for name in names or [output.name for output in self.outputs]]
        finally:
            with self._lock:
                self._idle.append(request)


def _unit(vector):
    vector = np.asarray(vector, dtype=np.float64).ravel()
    return vector / np.linalg.norm(vector)


def _probes():
    count = int(np.prod(FACE_SHAPE))
    return (np.linspace(-1, 1, count, dtype=np.float32).reshape(FACE_SHAPE),
            np.random.default_rng(112).uniform(-1, 1, FACE_SHAPE).astype(np.float32))


def _median_ms(run, runs=7):
    for _ in range(2):
        run()
    timings = []
    for _ in range(runs):
        started = time.perf_counter()
        run()
        timings.append(time.perf_counter() - started)
    return 1000 * statistics.median(timings)


def _face_ms(session, probe):
    feed = {session.get_inputs()[0].name: probe}
    return _median_ms(lambda: session.run(None, feed))


def _reference_ms(reference, probe):
    """Time the onnxruntime model that OpenVINO has to beat."""
    return _face_ms(reference, probe)


def _group_ms(session, probes, faces=GROUP_FACES):
    """Time a group of faces the way FaceEngine runs it on this session."""
    name = session.get_inputs()[0].name
    rows = np.resize(np.concatenate(probes), (faces, *FACE_SHAPE[1:]))
    if session.batch >= faces:
        return _median_ms(lambda: session.run(None, {name: rows}), runs=3)
    return _median_ms(lambda: [session.run(None, {name: row[None]}) for row in rows], runs=3)


def _verify(session, probes, expected, largest):
    """Every face of a single, small-batch and largest-batch run must match the reference."""
    name = session.get_inputs()[0].name
    outputs = [session.run(None, {name: probe})[0] for probe in probes]
    references = list(expected)
    if largest > 1:
        outputs += list(session.run(None, {name: np.concatenate(probes)})[0])
        references += expected
        # Group scans send up to `largest` faces at once; check that size too.
        rows = np.resize(np.concatenate(probes), (largest, *FACE_SHAPE[1:]))
        outputs += list(session.run(None, {name: rows})[0])
        references += [expected[index % len(expected)] for index in range(largest)]
    for output, reference_output in zip(outputs, references, strict=True):
        if not np.allclose(_unit(output), reference_output, rtol=0, atol=1e-5):
            raise ValueError('output differs from the reference CPU model')


def _compile(core, model_path, device, largest, cache_root):
    config = dict(EXACT)
    model = core.read_model(str(model_path))
    model.reshape(f'[1..{largest},3,112,112]' if largest > 1 else list(FACE_SHAPE))
    if device != 'CPU':
        cache = cache_root / 'openvino-cache'
        cache.mkdir(parents=True, exist_ok=True, mode=0o700)
        config['CACHE_DIR'] = str(cache)
    session = Session(core.compile_model(model, device, config), largest)
    session.device = device
    return session


_GPU_PROBE = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import openvino_acceleration as acceleration
core = acceleration.runtime()
loaded = {}
for device in sys.argv[4:]:
    try:
        session = acceleration._compile(core, Path(sys.argv[2]), device, 1, Path(sys.argv[3]))
        session.run(None, {session.get_inputs()[0].name: acceleration._probes()[0]})
        loaded[device] = True
    except Exception as error:
        loaded[device] = str(error)
print(json.dumps(loaded))
"""


def _gpus_that_load(devices, model_path, cache_root):
    """Load ArcFace on each GPU in a child process first.

    A faulty graphics driver can crash or hang the process that loads it. The
    child also fills the compiled model cache, so the server's own load is quick.
    """
    if not devices:
        return []
    try:
        finished = subprocess.run(
            [sys.executable, '-c', _GPU_PROBE, str(Path(__file__).resolve().parent), str(model_path), str(cache_root),
             *devices], capture_output=True, text=True, timeout=GPU_PROBE_SECONDS)
        loaded = json.loads(finished.stdout.strip().splitlines()[-1]) if finished.returncode == 0 else {}
    except (OSError, subprocess.SubprocessError, ValueError, IndexError) as error:
        logger.warning('Intel graphics check did not finish: %s', error)
        return []
    if finished.returncode != 0:
        logger.warning('Intel graphics check stopped with exit code %s; using the processor', finished.returncode)
    for device in devices:
        if loaded.get(device) not in (True, None):
            logger.info('OpenVINO %s cannot run ArcFace: %s', device, loaded[device])
    return [device for device in devices if loaded.get(device) is True]


def arcface(model_path, reference, cache_root, gpu=False, batch=1):
    """Return an exact OpenVINO ArcFace session, or None to keep the reference model.

    The processor is always tried. With gpu=True, Intel graphics is tried too
    and kept only if it gives the same results and is clearly faster; it then
    keeps the processor session as its fallback.
    """
    core = runtime()
    if core is None:
        return None
    probes = _probes()
    try:
        name = reference.get_inputs()[0].name
        expected = [_unit(reference.run(None, {name: probe})[0]) for probe in probes]
        gpus = [device for device in core.available_devices if device.startswith('GPU')] if gpu else []
    except Exception as error:
        logger.warning('OpenVINO could not load ArcFace: %s', error)
        return None
    devices = ['CPU'] + _gpus_that_load(gpus, model_path, cache_root)
    chosen, processor = None, None
    for device in devices:
        # Batches are only used on the CPU. If a batched model cannot be built
        # or checked, keep OpenVINO for one face at a time.
        for largest in dict.fromkeys((batch, 1) if device == 'CPU' else (1,)):
            try:
                session = _compile(core, model_path, device, largest, cache_root)
                _verify(session, probes, expected, largest)
                timing = (_face_ms(session, probes[1]), _group_ms(session, probes))
            except Exception as error:
                logger.warning('OpenVINO %s unavailable for ArcFace in batches of %d: %s', device, largest, error)
                continue
            if device == 'CPU':
                processor = session
            # Another device must be clearly faster for one face and for a group.
            if chosen is None or all(new < .8 * old for new, old in zip(timing, chosen[1])):
                chosen = (session, timing, device)
            break
    if chosen is None:
        return None
    # OpenVINO is normally several times faster. If it is not on this
    # computer, keep the reference model.
    try:
        reference_ms = _reference_ms(reference, probes[1])
    except Exception as error:
        logger.warning('Could not time the CPU model: %s', error)
        reference_ms = float('inf')
    if chosen[1][0] >= reference_ms:
        logger.info('OpenVINO (%.1f ms per face) is not faster than onnxruntime (%.1f ms); using onnxruntime',
                    chosen[1][0], reference_ms)
        return None
    if chosen[0] is not processor:
        chosen[0].fallback = processor
    logger.info('Using OpenVINO %s for ArcFace inference (%.1f ms per face, %.1f ms for %d faces)',
                chosen[2], *chosen[1], GROUP_FACES)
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

    def _use_session(self, session, width, height):
        # The model converts the camera image itself. Compare every raw output
        # with OpenCV's own run of the model on a noise image, where every cell
        # is active, so a layout or colour-order mistake cannot pass unseen.
        # A new OpenCV network for each check, so none stays in memory after
        # warmup.
        reference = cv2.dnn.readNet(str(self.model_path))
        frame = np.random.default_rng(width * height).integers(0, 256, (height, width, 3), np.uint8)
        reference.setInput(cv2.dnn.blobFromImage(frame))
        expected = reference.forward(OUTPUTS)
        actual = session.run(OUTPUTS, {'input': self._input(frame)})
        if any(want.size != got.size or not np.allclose(want.reshape(got.shape), got, rtol=0, atol=YUNET_TOLERANCE)
               for want, got in zip(expected, actual, strict=True)):
            logger.warning('OpenVINO YuNet differs from OpenCV at %sx%s; using OpenCV', width, height)
            return False
        return super()._use_session(session, width, height)
