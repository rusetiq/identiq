import functools
import hashlib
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

import numpy as np

from yunet_acceleration import CAMERA_SIZES, COMPACT_CAMERA_SIZES, VGA_CAMERA_SIZES, CpuYuNet

logger = logging.getLogger(__name__)
EXACT = {'INFERENCE_PRECISION_HINT': 'f32', 'PERFORMANCE_HINT': 'LATENCY'}
FACE_SHAPE = (1, 3, 112, 112)
EIGHT_BIT = Path(__file__).resolve().parent / 'models' / 'arcface_w600k_r50-int8.npz'
EIGHT_BIT_MIN_COSINE = .9999
GRAPHICS_TOLERANCE = 3e-5
GRAPHICS_CHECK_SECONDS = 300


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
        self.graphics = None
        self.inputs = [SimpleNamespace(name=port.get_any_name()) for port in compiled.inputs]
        self.outputs = [SimpleNamespace(name=port.get_any_name()) for port in compiled.outputs]
        self.local = threading.local()

    def get_inputs(self):
        return self.inputs

    def get_outputs(self):
        return self.outputs

    def request(self):
        request = getattr(self.local, 'request', None)
        if request is None:
            request = self.local.request = self.compiled.create_infer_request()
        return request

    def outputs_of(self, results, names):
        return [np.array(results[self.compiled.output(name)])
                for name in names or [output.name for output in self.outputs]]

    def run(self, names, feed):
        graphics = self.graphics
        if graphics is not None:
            try:
                return graphics.run(self, names, feed)
            except Exception as error:
                if self.graphics is graphics:
                    self.graphics = None
                    logger.warning('Intel graphics stopped giving usable ArcFace results; using the processor only: %s', error)
        return self.cpu_run(names, feed)

    def cpu_run(self, names, feed):
        return self.outputs_of(self.request().infer(feed, share_inputs=True), names)


class Graphics:
    def __init__(self, session, plan, device):
        self.session = session
        self.plan = plan
        self.device = device

    def run(self, cpu, names, feed):
        (name, blob), = feed.items()
        count = len(blob)
        share = self.plan.get(count, 0)
        if share <= 0:
            return cpu.cpu_run(names, feed)
        if share >= count:
            return self.checked(self.session.cpu_run(names, feed))
        request = self.session.request()
        request.start_async({name: blob[:share]}, share_inputs=True)
        try:
            rest = cpu.cpu_run(names, {name: blob[share:]})
        finally:
            request.wait()
        first = self.checked(self.session.outputs_of(request.results, names))
        return [np.concatenate([head, tail]) for head, tail in zip(first, rest)]

    @staticmethod
    def checked(outputs):
        if not all(np.isfinite(output).all() for output in outputs):
            raise ValueError('Intel graphics returned an unusable face pattern')
        return outputs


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


def _compile(core, model_path, device, batch, cache=None):
    config = dict(EXACT)
    if cache is not None:
        cache.mkdir(parents=True, exist_ok=True, mode=0o700)
        config['CACHE_DIR'] = str(cache)
    model = core.read_model(str(model_path))
    model.reshape(f'[1..{batch},3,112,112]' if batch > 1 else list(FACE_SHAPE))
    return Session(core.compile_model(model, device, config), batch)


def _matches(session, probes, expected, tolerance):
    feed = session.get_inputs()[0].name
    outputs = [session.cpu_run(None, {feed: probe})[0] for probe in probes]
    if session.batch > 1:
        outputs += list(session.cpu_run(None, {feed: np.concatenate(probes)})[0])
    return all(np.allclose(_unit(output), reference, rtol=0, atol=tolerance)
               for output, reference in zip(outputs, expected * 2))


def graphics_check(model_path, cache, batch):
    core = runtime()
    if core is None:
        return []
    working = []
    for device in core.available_devices:
        if not device.startswith('GPU'):
            continue
        try:
            session = _compile(core, model_path, device, batch, cache)
            feed = session.get_inputs()[0].name
            outputs = session.cpu_run(None, {feed: np.concatenate(_probes())})[0]
            if np.isfinite(outputs).all():
                working.append(device)
        except Exception as error:
            logger.info('OpenVINO %s unavailable for ArcFace: %s', device, error)
    return working


@functools.cache
def graphics_devices(model_path, cache, batch):
    if getattr(sys, 'frozen', False):
        return ()
    try:
        result = subprocess.run([sys.executable, str(Path(__file__).resolve()), str(model_path), str(cache), str(batch)],
                                cwd=Path(__file__).resolve().parent, capture_output=True, text=True,
                                timeout=GRAPHICS_CHECK_SECONDS, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        devices = json.loads(result.stdout.strip().splitlines()[-1]) if result.returncode == 0 and result.stdout.strip() else []
        return tuple(device for device in devices if isinstance(device, str) and device.startswith('GPU'))
    except Exception as error:
        logger.info('Intel graphics check did not finish: %s', error)
        return ()


def _rounds(jobs, rounds=3):
    timings = {key: [] for key in jobs}
    for job in jobs.values():
        job()
    for _ in range(rounds):
        for key, job in jobs.items():
            started = time.perf_counter()
            job()
            timings[key].append(time.perf_counter() - started)
    return {key: 1000 * statistics.median(values) for key, values in timings.items()}


def _plan(cpu, graphics, device):
    batch = cpu.batch
    name = cpu.get_inputs()[0].name
    faces = np.random.default_rng(20).uniform(-1, 1, (batch, *FACE_SHAPE[1:])).astype(np.float32)
    single = {name: faces[:1]}
    jobs = {'cpu 1': lambda: cpu.cpu_run(None, single), 'graphics 1': lambda: graphics.cpu_run(None, single)}
    whole = {name: faces}
    if batch > 1:
        jobs['cpu all'] = lambda: cpu.cpu_run(None, whole)
        jobs['graphics all'] = lambda: graphics.cpu_run(None, whole)
    timings = _rounds(jobs)
    plan = {1: 1} if timings['graphics 1'] < .8 * timings['cpu 1'] else {}
    if batch > 1:
        ideal = timings['cpu all'] / (timings['cpu all'] + timings['graphics all'])
        shares = sorted({round(batch * fraction) for fraction in (.7 * ideal, ideal, min(1, 1.3 * ideal))} - {0})
        trials = {share: Graphics(graphics, {batch: share}, device) for share in shares}
        split = _rounds({share: functools.partial(trial.run, cpu, None, whole) for share, trial in trials.items()})
        best = min(split, key=split.get)
        if split[best] < .85 * timings['cpu all']:
            plan.update({count: min(count, round(count * best / batch)) for count in range(2, batch + 1)})
            logger.info('ArcFace batches of %d faces: %.1f ms on the processor, %.1f ms shared with Intel graphics',
                        batch, timings['cpu all'], split[best])
    return {count: share for count, share in plan.items() if share > 0}


def add_graphics(cpu, model_path, cache, expected):
    try:
        core = runtime()
        probes = _probes()
        for device in graphics_devices(Path(model_path), Path(cache), cpu.batch):
            try:
                session = _compile(core, model_path, device, cpu.batch, Path(cache))
                if not _matches(session, probes, expected, GRAPHICS_TOLERANCE):
                    raise ValueError('output differs from the reference CPU model')
                plan = _plan(cpu, session, device)
                faces = np.concatenate([_probes()[1]] * cpu.batch)
                for share in sorted(set(plan.values())):
                    session.cpu_run(None, {session.get_inputs()[0].name: faces[:share]})
            except Exception as error:
                logger.warning('OpenVINO %s unavailable for ArcFace: %s', device, error)
                continue
            if plan:
                cpu.graphics = Graphics(session, plan, device)
                logger.info('Using Intel graphics (%s) alongside the processor for ArcFace', device)
                return cpu.graphics
    except Exception as error:
        logger.warning('Intel graphics unavailable for ArcFace: %s', error)
    return None


def arcface(model_path, reference, cache_root, gpu=False, batch=1, fast=False):
    core = runtime()
    if core is None:
        return None
    probes = _probes()
    try:
        name = reference.get_inputs()[0].name
        expected = [_unit(reference.run(None, {name: probe})[0]) for probe in probes]
    except Exception as error:
        logger.warning('OpenVINO could not load ArcFace: %s', error)
        return None
    if fast:
        session = _eight_bit_session(core, model_path, probes, batch)
        if session is not None:
            return session
    try:
        session = _compile(core, model_path, 'CPU', batch)
        if not _matches(session, probes, expected, 1e-5):
            raise ValueError('output differs from the reference CPU model')
        elapsed = _median_ms(session, probes[1])
    except Exception as error:
        logger.warning('OpenVINO CPU unavailable for ArcFace: %s', error)
        return None
    logger.info('Using OpenVINO CPU for ArcFace inference (%.1f ms per face)', elapsed)
    if gpu:
        threading.Thread(target=add_graphics, args=(session, model_path, cache_root / 'openvino-cache', expected),
                         name='intel-graphics-check', daemon=True).start()
    return session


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


if __name__ == '__main__':
    print(json.dumps(graphics_check(Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3]))))
