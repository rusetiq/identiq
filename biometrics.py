"""Local YuNet detection, ArcFace embeddings, and SQLite identity storage."""
import base64
import binascii
import hashlib
import io
import json
import logging
import os
import platform
import sqlite3
import threading
import time
from bisect import bisect_left
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from itertools import groupby
from operator import itemgetter
from pathlib import Path

import cv2
import numpy as np
# pyrefly: ignore[missing-import]
import onnxruntime as ort
from PIL import Image
from attendance_policy import MATCH_THRESHOLD, MATCH_MARGIN, MIN_FACE_PIXELS, quality_issue

SAMPLES = 5
MAX_FACES = 20
EMBEDDING_DIMENSION = 512
IDENTITY_CHANGE_WINDOW = 256
ROSTER_CHANGE_WINDOW = 512
ENROLLMENT_THRESHOLD = 0.45
ENROLLMENT_MARGIN = 0.06
logger = logging.getLogger(__name__)
EXPOSURE_LEVELS = np.arange(256, dtype=np.float32)
SHADOW_WEIGHT = (1 - EXPOSURE_LEVELS / 255) ** 2

# The five-point ArcFace reference landmark locations for a 112 x 112 crop.
ARCFACE_REFERENCE = np.asarray([
    [38.2946, 51.6963], [73.5318, 51.5014], [56.0252, 71.7366],
    [41.5493, 92.3655], [70.7299, 92.2041],
], dtype=np.float32)


class FaceError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def normalize(vector):
    vector = np.asarray(vector, dtype=np.float32).flatten()
    norm = np.linalg.norm(vector)
    if vector.size != EMBEDDING_DIMENSION or not np.isfinite(vector).all() or norm < 1e-8:
        raise FaceError("invalid_embedding", "Could not read a valid face pattern. Try again.")
    return vector / norm


def jpeg_dimensions(raw):
    """Read the dimensions of a JPEG without decoding its pixels."""
    with Image.open(io.BytesIO(raw), formats=('JPEG',)) as header:
        if header.format != 'JPEG':
            raise ValueError('Expected a JPEG camera frame.')
        header.verify()
        return header.size


def decode_frame(value):
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
    elif isinstance(value, str) and value.startswith("data:image/jpeg;base64,"):
        if len(value) > 2_000_000:
            raise FaceError("invalid_image", "Camera frame is too large.")
        try:
            raw = base64.b64decode(value.split(",", 1)[1], validate=True)
        except binascii.Error as error:
            raise FaceError("invalid_image", "Camera frame could not be decoded.") from error
    else:
        raise FaceError("invalid_image", "Send a JPEG camera frame.")
    if not raw or len(raw) > 2_000_000:
        raise FaceError("invalid_image", "Camera frame is too large.")
    try:
        # Read JPEG dimensions before decoding to bound decompression memory.
        width, height = jpeg_dimensions(raw)
        if min(width, height) < 80 or max(width, height) > 1920:
            raise FaceError("invalid_image", "Frame dimensions must be between 80 and 1920 pixels.")
        frame = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            raise ValueError()
    except (ValueError, binascii.Error, OSError, Image.DecompressionBombError) as exc:
        if isinstance(exc, FaceError):
            raise
        raise FaceError("invalid_image", "Camera frame could not be decoded.") from exc
    return frame


def frame_fingerprint(frame):
    # Hash decoded pixels so JPEG metadata cannot make a repeat frame count.
    return hashlib.sha256(memoryview(frame)).hexdigest()


def _lift_shadows(image, sample):
    """Use a small luminance sample and preserve highlights and black levels."""
    luminance = cv2.mean(cv2.cvtColor(sample, cv2.COLOR_BGR2GRAY))[0]
    if luminance >= 65:
        return image
    gain = min(3, 65 / max(luminance, 1) - 1)
    curve = np.rint(EXPOSURE_LEVELS * (1 + gain * SHADOW_WEIGHT)).astype(np.uint8)
    return cv2.LUT(image, curve)


def _merge_face_detections(detail, compact):
    """Merge two YuNet passes, preserving confidence and tie order."""
    faces = np.concatenate((detail, compact))
    if len(faces) < 2:
        return faces
    faces = faces[np.argsort(-faces[:, 14], kind='stable')]
    left, top, width, height = faces[:, :4].T
    right, bottom = left + width, top + height
    overlap_width = np.maximum(0, np.minimum(right[:, None], right) - np.maximum(left[:, None], left))
    overlap_height = np.maximum(0, np.minimum(bottom[:, None], bottom) - np.maximum(top[:, None], top))
    intersections = overlap_width * overlap_height
    area = width * height
    unions = area[:, None] + area - intersections
    iou = np.divide(intersections, unions, out=np.zeros_like(intersections), where=unions > 0)
    overlapping = iou > .45
    removed = np.zeros(len(faces), dtype=bool)
    kept = []
    for index in range(len(faces)):
        if not removed[index]:
            kept.append(index)
            removed |= overlapping[index]
    return faces[kept]


def _available_cpu_count():
    return getattr(os, 'process_cpu_count', os.cpu_count)() or 1


def _cpu_recognizer(model_path):
    options = ort.SessionOptions()
    # Share a small pool between inference calls and leave capacity for YuNet
    # and concurrent requests. Idle inference workers should yield to them.
    cpus = _available_cpu_count()
    options.intra_op_num_threads = 3 if cpus in (4, 5) else max(1, min(5, cpus // 2))
    options.inter_op_num_threads = 1
    options.add_session_config_entry('session.intra_op.allow_spinning', '0')
    # Each ArcFace invocation receives one aligned crop, including group scans.
    options.add_free_dimension_override_by_name('None', 1)
    return ort.InferenceSession(str(model_path), sess_options=options,
                                providers=['CPUExecutionProvider'])


def _single_partition_arcface(model_path, model_hash):
    """Return ArcFace serialized as one Core ML partition, or None to keep it as shipped.

    The shipped graph ends in Flatten, Gemm and a one-dimensional
    BatchNormalization. Core ML rejects Flatten and that BatchNormalization, so
    every face crossed between Core ML and the CPU twice. Reshape computes the
    same Flatten, and inference-time BatchNormalization is an affine map:
        s * (W x + b - mean) + beta = (s W) x + s (b - mean) + beta,
        s = gamma / sqrt(var + epsilon)
    Any other graph layout is left unchanged.
    """
    try:
        import onnx
        from onnx import helper, numpy_helper
        model = onnx.load_model(str(model_path))
        graph = model.graph
        if len(graph.node) < 3 or len(graph.output) != 1:
            return None
        flatten, gemm, norm = graph.node[-3:]
        attributes = [{item.name: helper.get_attribute_value(item) for item in node.attribute}
                      for node in (flatten, gemm, norm)]
        initializers = {tensor.name: tensor for tensor in graph.initializer}
        consumers = [name for node in graph.node for name in node.input]
        if ((flatten.op_type, gemm.op_type, norm.op_type) != ('Flatten', 'Gemm', 'BatchNormalization')
                or any(node.domain not in ('', 'ai.onnx') for node in (flatten, gemm, norm))
                or attributes[0].get('axis', 1) != 1
                or set(attributes[1]) - {'alpha', 'beta', 'transA', 'transB'}
                or attributes[1].get('alpha', 1.0) != 1.0 or attributes[1].get('beta', 1.0) != 1.0
                or attributes[1].get('transA', 0) != 0 or attributes[1].get('transB', 0) != 1
                or set(attributes[2]) - {'epsilon', 'momentum'}
                or len(gemm.input) != 3 or len(norm.input) != 5 or len(norm.output) != 1
                or gemm.input[0] != flatten.output[0] or norm.input[0] != gemm.output[0]
                or graph.output[0].name != norm.output[0]
                or consumers.count(flatten.output[0]) != 1 or consumers.count(gemm.output[0]) != 1
                or any(name not in initializers or consumers.count(name) != 1
                       or name in {item.name for item in graph.input}
                       for name in (*gemm.input[1:], *norm.input[1:]))):
            return None
        weight, bias = (numpy_helper.to_array(initializers[name]).astype(np.float64) for name in gemm.input[1:])
        gamma, beta, mean, variance = (numpy_helper.to_array(initializers[name]).astype(np.float64)
                                       for name in norm.input[1:])
        outputs = weight.shape[0] if weight.ndim == 2 else -1
        if (outputs < 1 or any(value.shape != (outputs,) for value in (bias, gamma, beta, mean, variance))
                or not all(np.isfinite(value).all() for value in (weight, bias, gamma, beta, mean, variance))):
            return None
        epsilon = np.float64(np.float32(attributes[2].get('epsilon', 1e-5)))
        scale = gamma / np.sqrt(variance + epsilon)
        if not np.isfinite(scale).all():
            return None
        shape_name, weight_name, bias_name = (f'identiq_single_partition_{name}' for name in ('shape', 'weight', 'bias'))
        if {shape_name, weight_name, bias_name} & set(initializers):
            return None
        for name in (*gemm.input[1:], *norm.input[1:]):
            graph.initializer.remove(initializers[name])
        graph.initializer.extend([
            numpy_helper.from_array(np.asarray([-1, weight.shape[1]], dtype=np.int64), shape_name),
            numpy_helper.from_array((weight * scale[:, None]).astype(np.float32), weight_name),
            numpy_helper.from_array((scale * (bias - mean) + beta).astype(np.float32), bias_name),
        ])
        reshape = helper.make_node('Reshape', [flatten.input[0], shape_name], [flatten.output[0]],
                                   name='identiq_single_partition_reshape')
        fused = helper.make_node('Gemm', [flatten.output[0], weight_name, bias_name], [norm.output[0]],
                                 name='identiq_single_partition_gemm', transB=1)
        del graph.node[-3:]
        graph.node.extend([reshape, fused])
        # The runtime keys in-memory Core ML caches by tensor names alone, so
        # bind compiled models to the exact source bytes and this transform.
        for entry in list(model.metadata_props):
            if entry.key == 'COREML_CACHE_KEY':
                model.metadata_props.remove(entry)
        model.metadata_props.add(key='COREML_CACHE_KEY', value=f'{model_hash[:48]}fused1')
        onnx.checker.check_model(model)
        return model.SerializeToString()
    except Exception:
        logger.warning('Could not prepare single-partition ArcFace; using the shipped graph', exc_info=True)
        return None


def _half_precision_arcface(serialized, model_hash):
    """Return a half-precision copy for the Neural Engine, with float32 input and output."""
    try:
        import onnx
        from onnx import TensorProto, helper, numpy_helper
        model = onnx.load_model_from_string(serialized)
        graph = model.graph
        if len(graph.input) != 1 or len(graph.output) != 1:
            return None
        for index, tensor in enumerate(graph.initializer):
            if tensor.data_type == TensorProto.FLOAT:
                value = numpy_helper.to_array(tensor)
                if not np.isfinite(value).all() or np.abs(value).max(initial=0) >= 65504:
                    return None
                graph.initializer[index].CopyFrom(numpy_helper.from_array(value.astype(np.float16), tensor.name))
        source, result = graph.input[0].name, graph.output[0].name
        half_source, half_result = f'{source}_identiq_fp16', f'{result}_identiq_fp16'
        for node in graph.node:
            node.input[:] = [half_source if name == source else name for name in node.input]
            node.output[:] = [half_result if name == result else name for name in node.output]
        graph.node.insert(0, helper.make_node('Cast', [source], [half_source], to=TensorProto.FLOAT16,
                                              name='identiq_fp16_input'))
        graph.node.append(helper.make_node('Cast', [half_result], [result], to=TensorProto.FLOAT,
                                           name='identiq_fp16_output'))
        # Intermediate types are now half precision; let the runtime infer them.
        del graph.value_info[:]
        for entry in list(model.metadata_props):
            if entry.key == 'COREML_CACHE_KEY':
                model.metadata_props.remove(entry)
        model.metadata_props.add(key='COREML_CACHE_KEY', value=f'{model_hash[:48]}fp16v1')
        onnx.checker.check_model(model)
        return model.SerializeToString()
    except Exception:
        logger.warning('Could not prepare half-precision ArcFace', exc_info=True)
        return None


# Opt-in half-precision Core ML must still give the same face pattern. Real
# faces measured 0.9995 or more against the CPU; the synthetic probe about 0.999.
FAST_MIN_COSINE = 0.998


def _recognizer_for_device(model_path, cache_root):
    """Pick the fastest way to run the same ArcFace model, checked against the CPU model.

    Returns (session, accelerated): accelerated is 'coreml' on Apple silicon,
    'openvino' on Intel and AMD PCs, or False for onnxruntime on the CPU.

    On Apple silicon, Core ML runs the model at full precision.
    IDENTIQ_INFERENCE_BACKEND=fast opts into half-precision inference on the
    Neural Engine, about three times faster per face; see PERFORMANCE.md for its
    measured accuracy. If it cannot be prepared or fails its startup check,
    full-precision Core ML is used.

    On Intel and AMD PCs, OpenVINO runs the model at full precision on the
    processor, with every face of a frame in one batch. Intel graphics is tried
    as well and used only if its results match and it is clearly faster;
    IDENTIQ_INFERENCE_BACKEND=no-gpu skips it.

    IDENTIQ_INFERENCE_BACKEND=cpu uses onnxruntime on the CPU everywhere.
    """
    cpu = _cpu_recognizer(model_path)
    backend = os.environ.get('IDENTIQ_INFERENCE_BACKEND', '').strip().lower()
    if backend not in ('', 'cpu', 'fast', 'gpu', 'no-gpu'):
        logger.warning('Unknown IDENTIQ_INFERENCE_BACKEND %r; using the default inference backend', backend)
    use_coreml = (platform.system() == 'Darwin' and platform.machine() == 'arm64'
                  and backend != 'cpu'
                  and 'CoreMLExecutionProvider' in ort.get_available_providers())
    if not use_coreml:
        if backend != 'cpu':
            import openvino_acceleration
            accelerated = openvino_acceleration.arcface(
                model_path, cpu, cache_root.parent, gpu=backend != 'no-gpu', batch=MAX_FACES)
            if accelerated is not None:
                return accelerated, 'openvino'
        return cpu, False
    try:
        # The cache contains compiled model weights, never camera frames or
        # enrolled identities. Partition it by model bytes and runtime version.
        with model_path.open('rb') as model:
            model_hash = hashlib.file_digest(model, 'sha256').hexdigest()
        single_partition = _single_partition_arcface(model_path, model_hash)
        probe = np.linspace(-1, 1, 3*112*112, dtype=np.float32).reshape(1, 3, 112, 112)
        cpu_output = normalize(cpu.run(None, {cpu.get_inputs()[0].name:probe})[0])
    except Exception as error:
        logger.warning('Core ML unavailable; using CPU inference: %s', error)
        return cpu, False
    # Full precision matches the CPU. Fast mode runs a half-precision copy on
    # the Neural Engine, which cannot run full precision.
    modes = []
    if backend == 'fast':
        half = _half_precision_arcface(single_partition, model_hash) if single_partition is not None else None
        if half is not None:
            modes.append(('fast', half, 'CPUAndNeuralEngine'))
        else:
            logger.warning('Half-precision ArcFace unavailable; using full precision')
    modes.append(('exact', single_partition if single_partition is not None else str(model_path), 'ALL'))
    for mode, source, compute_units in modes:
        try:
            cache_dir = cache_root / (f'{model_hash}-{ort.__version__}'
                                      + ('-single-partition-1' if single_partition is not None else '')
                                      + ('-fast-2' if mode == 'fast' else ''))
            cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            options = ort.SessionOptions()
            options.intra_op_num_threads = 1
            options.inter_op_num_threads = 1
            # This model's batch dimension is named 'None'; each request is one face.
            options.add_free_dimension_override_by_name('None', 1)
            accelerated = ort.InferenceSession(source, sess_options=options, providers=[
                ('CoreMLExecutionProvider', {'ModelFormat':'MLProgram', 'MLComputeUnits':compute_units,
                                             'ModelCacheDirectory':str(cache_dir)}),
                'CPUExecutionProvider',
            ])
            accelerated_output = normalize(accelerated.run(None, {accelerated.get_inputs()[0].name:probe})[0])
            if mode == 'exact' and not np.allclose(cpu_output, accelerated_output, rtol=0, atol=1e-5):
                raise ValueError('accelerated model failed the CPU consistency check')
            if mode == 'fast' and not float(cpu_output @ accelerated_output) >= FAST_MIN_COSINE:
                raise ValueError('half-precision model failed the CPU consistency check')
            logger.info('Using %s Core ML for ArcFace inference',
                        'half-precision' if mode == 'fast' else 'full-precision')
            return accelerated, 'coreml'
        except Exception as error:
            logger.warning('%s Core ML unavailable: %s', 'Half-precision' if mode == 'fast' else 'Full-precision', error)
    logger.warning('Core ML unavailable; using CPU inference')
    return cpu, False


class NativeYuNet:
    """Keep two recent input sizes so OpenCV can reuse inference buffers."""

    def __init__(self, model_path):
        self.model_path = str(model_path)
        self.lock = threading.Lock()
        self.detectors = OrderedDict()

    def detect(self, image):
        size = (image.shape[1], image.shape[0])
        with self.lock:
            detector = self.detectors.get(size)
            if detector is None:
                if len(self.detectors) == 2:
                    self.detectors.popitem(last=False)
                detector = cv2.FaceDetectorYN.create(
                    self.model_path, '', size, .75, .3, max(80, MAX_FACES * 4))
                self.detectors[size] = detector
            self.detectors.move_to_end(size)
            _, faces = detector.detect(image)
            return faces.copy() if faces is not None else np.empty((0, 15), dtype=np.float32)


class FaceEngine:
    def __init__(self, model_dir):
        detector_path = model_dir / 'face_detection_yunet_2023mar.onnx'
        # Keep independent OpenCV buffers for compact, wide, and detail
        # inference when adaptive capture alternates between resolutions.
        self._compact_detector = NativeYuNet(detector_path)
        self._wide_detector = NativeYuNet(detector_path)
        self._detail_detector = NativeYuNet(detector_path)
        model_path = model_dir / "arcface_w600k_r50.onnx"
        if not model_path.is_file():
            raise FaceError("models_missing", "Install the research face model: python scripts/download_models.py")
        self._model_path = model_path
        self._model_fallback_lock = threading.Lock()
        self.recognizer, self._accelerated = _recognizer_for_device(
            model_path, model_dir.parent / 'data' / 'coreml-cache')
        available_cpus = _available_cpu_count()
        if self._accelerated == 'coreml':
            from yunet_acceleration import CoreMLYuNet
            self._accelerated_detector = CoreMLYuNet(detector_path, model_dir.parent / 'data' / 'coreml-cache')
        elif self._accelerated == 'openvino':
            from openvino_acceleration import OpenVinoYuNet, runtime
            self._accelerated_detector = OpenVinoYuNet(detector_path, runtime())
        elif available_cpus >= 4:
            from yunet_acceleration import CpuYuNet
            self._accelerated_detector = CpuYuNet(detector_path, available_cpus)
        self._embedding_cache = OrderedDict()
        self._embedding_cache_lock = threading.Lock()
        self.embedding_workers = min(4, available_cpus)
        self._embedding_slots = threading.BoundedSemaphore(3)
        self._embedding_pool = ThreadPoolExecutor(max_workers=self.embedding_workers,
                                                  thread_name_prefix='face-embedding')

    def warmup(self):
        """Prepare common scan sizes without spending camera frames on warmup."""
        detector = getattr(self, '_accelerated_detector', None)
        if detector is not None:
            detector.warm_compact()
        if self._accelerated and self._accelerated != 'openvino':
            return
        probe = np.zeros((1, 3, 112, 112), dtype=np.float32)
        with self._embedding_slots:
            self._embedding_pool.submit(self._run_recognizer, probe).result()
        blank = np.zeros((1080, 1920, 3), dtype=np.uint8)
        for size in (640, 960, 1920):
            self._detect_at_size(blank, size)

    def _arcface_embedding(self, image, face):
        if hasattr(self.recognizer, "alignCrop") and hasattr(self.recognizer, "feature"):
            aligned = self.recognizer.alignCrop(image, face)
            return normalize(self.recognizer.feature(aligned).copy())
        key, cached, blob = self._face_blob(image, face)
        if cached is not None:
            return cached
        vector = normalize(self._run_recognizer(blob))
        self._remember_embedding(key, vector)
        return vector

    def _face_blob(self, image, face):
        landmarks = np.asarray(face[4:14], dtype=np.float32).reshape(5, 2)
        transform, _ = cv2.estimateAffinePartial2D(landmarks, ARCFACE_REFERENCE, method=cv2.LMEDS)
        if transform is None:
            raise FaceError("invalid_embedding", "Could not align facial features. Keep your face toward the camera.")
        aligned = cv2.warpAffine(image, transform, (112, 112), flags=cv2.INTER_LINEAR, borderValue=0)
        # Hash the original crop so exposure correction cannot make two
        # different captures share a cache entry.
        cache = getattr(self, '_embedding_cache', None)
        key = hashlib.sha256(memoryview(aligned)).digest() if cache is not None else None
        if cache is not None:
            with self._embedding_cache_lock:
                now = time.monotonic()
                for old_key, (expires, _) in list(cache.items()):
                    if expires <= now:
                        del cache[old_key]
                if key in cache:
                    return key, cache[key][1].copy(), None
        # Measure the face itself so a bright background does not hide a
        # backlit face. Avoid the alignment padding and most of the hair.
        aligned = _lift_shadows(aligned, aligned[48:96:2, 32:80:2])
        blob = cv2.dnn.blobFromImage(aligned, 1.0 / 127.5, (112, 112),
                                     (127.5, 127.5, 127.5), swapRB=True)
        return key, None, blob

    def _remember_embedding(self, key, vector):
        cache = getattr(self, '_embedding_cache', None)
        if cache is not None:
            with self._embedding_cache_lock:
                cache[key] = (time.monotonic() + 1.5, vector.copy())
                cache.move_to_end(key)
                while len(cache) > MAX_FACES * 4:
                    cache.popitem(last=False)

    def _batched_embeddings(self, image, faces, session):
        prepared = [self._face_blob(image, face) for face in faces]
        vectors = [cached for _, cached, _ in prepared]
        pending = [index for index, vector in enumerate(vectors) if vector is None]
        size = session.batch
        for start in range(0, len(pending), size):
            chunk = pending[start:start + size]
            rows = self._run_recognizer(np.concatenate([prepared[index][2] for index in chunk]), session)
            for index, row in zip(chunk, rows):
                vectors[index] = normalize(row)
                self._remember_embedding(prepared[index][0], vectors[index])
        return vectors

    def _run_recognizer(self, blob, session=None):
        """Embed a batch of aligned faces; retry on the CPU if acceleration fails."""
        session = self.recognizer if session is None else session
        try:
            # Take tensor names from the session itself: after a CPU fallback
            # they can differ from the accelerated model's.
            result = session.run(None, {session.get_inputs()[0].name: blob})[0]
            # An invalid accelerated output must not become a match. Retry it
            # on the CPU just as we do for an execution failure.
            for row in np.asarray(result).reshape(len(blob), -1):
                normalize(row)
            return result
        except Exception:
            if not getattr(self, '_accelerated', False) and session is self.recognizer:
                raise
            with self._model_fallback_lock:
                if self._accelerated and session is self.recognizer:
                    # Intel graphics keeps its verified processor model as a
                    # fallback; anything else falls back to onnxruntime.
                    replacement = getattr(session, 'fallback', None)
                    if replacement is not None:
                        logger.warning('Graphics inference failed; switching to processor inference')
                        self.recognizer = replacement
                    else:
                        logger.warning('Accelerated inference failed; switching to CPU inference')
                        self.recognizer = _cpu_recognizer(self._model_path)
                        self._accelerated = False
                session = self.recognizer
        # The CPU model takes one face per call.
        name = session.get_inputs()[0].name
        if getattr(session, 'batch', 1) >= len(blob):
            return session.run(None, {name: blob})[0]
        return np.concatenate([session.run(None, {name: face[None]})[0] for face in blob])

    def _detect_at_size(self, image, max_side):
        height, width = image.shape[:2]
        scale = min(1.0, max_side / max(width, height))
        detector_image = cv2.resize(image, (round(width * scale), round(height * scale))) if scale < 1 else image
        accelerated = getattr(self, '_accelerated_detector', None)
        if accelerated is not None:
            faces = accelerated.detect(detector_image)
            if faces is not None:
                faces[:, :14] /= scale
                return faces
        if max_side <= 640:
            detector = self._compact_detector
        elif max_side <= 960:
            detector = self._wide_detector
        else:
            detector = self._detail_detector
        faces = detector.detect(detector_image)
        faces[:, :14] /= scale
        return faces

    def _detect(self, image, max_side=640, far=False):
        if far:
            step = max(1, max(image.shape[:2]) // 8)
            # A blank camera frame cannot supply facial detail. Confirm the
            # whole image is flat so a face between sampled points still runs.
            if np.all(image[::step, ::step] == image[0, 0]):
                color = tuple(map(int, image[0, 0]))
                equal_pixels = cv2.inRange(image, color, color)
                if cv2.countNonZero(equal_pixels) == image.shape[0] * image.shape[1]:
                    return np.empty((0, 15), dtype=np.float32)
        faces=self._detect_at_size(image,max_side)
        detailed_size = min(1920, max(image.shape[:2]))
        # A second, larger pass preserves small facial features without upscaling
        # beyond the pixels actually supplied by the device camera.
        if far and max(image.shape[:2])>max_side and (not len(faces) or np.min(faces[:,2:4])<128):
            detailed=self._detect_at_size(image,detailed_size)
            if len(detailed):
                faces = _merge_face_detections(detailed, faces)
        if not len(faces):
            step = max(1, max(image.shape[:2]) // 32)
            sample = image[::step, ::step]
            # A uniform scene has no facial detail to recover. Keep existing
            # boxes and landmarks whenever unadjusted detection succeeds.
            if np.ptp(sample) >= 8:
                lifted = _lift_shadows(image, sample)
                if lifted is not image:
                    faces = self._detect_at_size(lifted, detailed_size if far else max_side)
        return faces

    def _quality(self, image, face, minimum_fraction=.10, attendance=False):
        height, width = image.shape[:2]
        x, y, w, h = face[:4]
        anchors = [[float(face[i] / width), float(face[i+1] / height)] for i in range(4, 14, 2)]
        quality = {"face_size_px": round(float(min(w, h))), "sharpness": 0.0,
                   "brightness": 0.0, "detection_score": round(float(face[14]), 3)}
        details = {"face_count": 1, "box": [float(x / width), float(y / height), float(w / width), float(h / height)], "landmarks": anchors, "quality": quality}
        # Fail fast for faces that are too small before performing crop extraction,
        # color conversion, image resizing, and Laplacian calculations.
        if min(w, h) < 64 or min(w / width, h / height) < minimum_fraction:
            return {**details, "status": "adjust", "code": "too_small", "message": "Face detected. Move closer so your face fills more of the frame."}, face
        left, right = max(0, min(width, int(x))), max(0, min(width, int(x+w)))
        top, bottom = max(0, min(height, int(y))), max(0, min(height, int(y+h)))
        crop = image[top:bottom, left:right]
        if crop.size == 0:
            return {**details, "status": "adjust", "code": "blurry", "message": "Face detected, but details are very soft. Hold still and check camera focus."}, face
        # A detector box can extend beyond the image. Only count pixels that
        # actually exist in the crop when enforcing the face-size safeguards.
        quality['face_size_px'] = min(quality['face_size_px'], *crop.shape[:2])
        if quality['face_size_px'] < 64:
            return {**details, "status": "adjust", "code": "too_small", "message": "Keep your whole face in the camera view and move closer."}, face
        if attendance and quality['face_size_px'] < MIN_FACE_PIXELS:
            return {**details, 'status':'adjust', **quality_issue(quality)}, face
        # Keep resize before grayscale conversion: uint8 rounding changes sharpness
        # near the recognition and attendance cutoffs if these operations are swapped.
        if crop.shape[:2] != (128, 128):
            crop = cv2.resize(crop, (128, 128), interpolation=cv2.INTER_AREA)
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        # The four-neighbor kernel on uint8 fits exactly in signed 16 bits.
        laplacian = cv2.Laplacian(gray, cv2.CV_16S)
        sharpness = float(cv2.meanStdDev(laplacian)[1][0, 0]) ** 2
        brightness = cv2.mean(gray)[0]
        quality["sharpness"] = round(sharpness, 1)
        quality["brightness"] = round(brightness, 1)
        issue = quality_issue(quality) if attendance else None
        if brightness < 40 and (sharpness < 6 or issue):
            return {**details, "status": "adjust", "code": "low_light",
                    "message": "Too little facial detail in this light. Face the camera and add light in front of you."}, face
        if sharpness < 6:
            return {**details, "status": "adjust", "code": "blurry", "message": "Face detected, but details are very soft. Hold still and check camera focus."}, face
        if issue:
            return {**details, 'status':'adjust', **issue}, face
        return {**details, "status": "ready", "message": "Face detected. Ready to capture."}, face

    def _analyze(self, image, attendance=False):
        faces = self._detect(image)
        if len(faces) == 0:
            return {"status": "adjust", "code": "no_face", "face_count": 0,
                    "message": "No face detected. Look toward the camera."}, None
        if len(faces) != 1:
            height, width = image.shape[:2]
            boxes = [[float(f[0]/width),float(f[1]/height),float(f[2]/width),float(f[3]/height)] for f in faces]
            return {"status": "adjust", "code": "multiple_faces", "face_count": len(faces), "boxes": boxes,
                    "message": "More than one face detected. Keep one person in the frame for enrollment or selected-person verification."}, None
        return self._quality(image, faces[0], attendance=attendance)

    def _group(self, image, extract=False, attendance=False):
        # On smaller attendance frames a 96px face still spans at least
        # 64 detector pixels. Quality checks and embeddings use the original.
        search_side = min(960, max(512, (2 * max(image.shape[:2])) // 3)) if attendance else 960
        detected = self._detect(image, max_side=search_side, far=True)
        if len(detected) > MAX_FACES:
            return {"status": "adjust", "code": "too_many_faces", "face_count": len(detected), "faces": [],
                    "message": f"Up to {MAX_FACES} faces can be scanned together. Split into smaller groups."}
        faces, ready_faces = [], []
        for face in detected:
            # Attendance can recognize a small, clear face in a wide scene;
            # enrollment still requires a face that fills enough of the frame.
            analysis, _ = self._quality(image, face,minimum_fraction=0,attendance=attendance)
            if extract and analysis['status'] == 'ready':
                ready_faces.append((analysis, face))
            faces.append(analysis)
        embeddings, frame_id = self._embed_faces(
            image, [face for _, face in ready_faces], fingerprint=attendance and len(ready_faces) == 1)
        for (analysis, _), embedding in zip(ready_faces, embeddings):
            analysis['embedding'] = embedding
        ready = sum(face['status'] == 'ready' for face in faces)
        result = {"status": "ready" if ready else "adjust", "face_count": len(faces), "ready_count": ready, "faces": faces,
                "code": None if ready else "no_face" if not faces else "quality",
                "message": f"{len(faces)} faces detected · {ready} ready to recognize." if faces else "No faces detected. Look toward the camera."}
        if frame_id is not None:
            result['_frame_id'] = frame_id
        return result

    def _embed_faces(self, image, faces, *, fingerprint=False):
        if not faces:
            return [], None
        pool = getattr(self, '_embedding_pool', None)
        if pool is None:
            return [self._arcface_embedding(image, face) for face in faces], None
        # Read the recognizer once: a CPU fallback on another thread can
        # replace it with a model that takes one face at a time.
        session = self.recognizer
        if len(faces) > 1 and getattr(session, 'batch', 1) > 1:
            with self._embedding_slots:
                # Hash the decoded pixels on another thread while the batch
                # runs, as the one-face path does.
                hashed = pool.submit(frame_fingerprint, image) if fingerprint and image.flags.c_contiguous else None
                try:
                    vectors = self._batched_embeddings(image, faces, session)
                finally:
                    if hashed is not None:
                        wait([hashed])
                return vectors, None if hashed is None else hashed.result()
        # Bound outstanding work across requests as well as the worker count.
        # Single-face requests use the same pool as groups.
        with self._embedding_slots:
            futures = [pool.submit(self._arcface_embedding, image, face) for face in faces]
            try:
                # Use the wait for a one-face embedding to hash its decoded pixels.
                frame_id = frame_fingerprint(image) if fingerprint and image.flags.c_contiguous else None
                return [future.result() for future in futures], frame_id
            finally:
                # Keep the batch slot until all its jobs finish, even on error.
                wait(futures)

    def analyze_group(self, image):
        return self._group(image)

    def extract_group(self, image):
        return self._group(image, extract=True)

    def extract_attendance_group(self, image):
        return self._group(image, extract=True, attendance=True)

    def analyze(self, image):
        return self._analyze(image)[0]

    def extract(self, image):
        embedding, analysis = self.extract_with_quality(image)
        return embedding, analysis['box']

    def extract_with_quality(self, image, attendance=False):
        analysis, face = self._analyze(image, attendance=attendance)
        if analysis["status"] != "ready":
            raise FaceError(analysis["code"], analysis["message"])
        embeddings, _ = self._embed_faces(image, [face])
        return embeddings[0], analysis


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.parent.chmod(0o700)
        self.lock = threading.RLock()
        self._identity_snapshot_lock = threading.Lock()
        self._identity_cache = None
        self._index_reader = None
        self._index_file = None
        self._connection_scope = threading.local()
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                PRAGMA foreign_keys = ON;
                CREATE TABLE IF NOT EXISTS people (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
                );
                CREATE TABLE IF NOT EXISTS embeddings (
                    person_id INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
                    vector BLOB NOT NULL,
                    source TEXT NOT NULL DEFAULT 'laptop'
                );
                CREATE TABLE IF NOT EXISTS captures (
                    person_id INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
                    source TEXT NOT NULL,
                    metadata TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS attendance_sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    started_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                    ended_at TEXT,
                    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'closed'))
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_active_attendance_session
                    ON attendance_sessions(status) WHERE status='active';
                CREATE TABLE IF NOT EXISTS attendance_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id INTEGER NOT NULL REFERENCES attendance_sessions(id) ON DELETE CASCADE,
                    person_id INTEGER REFERENCES people(id) ON DELETE SET NULL,
                    name TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'present', 'absent')),
                    first_seen_at TEXT,
                    last_seen_at TEXT,
                    method TEXT,
                    UNIQUE(session_id, person_id)
                );
            """)
            people_columns={row['name'] for row in db.execute('PRAGMA table_info(people)')}
            for column in ('student_id','class_name','grade','section','academic_year','employee_code'):
                if column not in people_columns:db.execute(f"ALTER TABLE people ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
            if 'person_type' not in people_columns:db.execute("ALTER TABLE people ADD COLUMN person_type TEXT NOT NULL DEFAULT 'student'")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS school_student_id ON people(student_id COLLATE NOCASE) WHERE student_id<>''")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS school_employee_code ON people(employee_code COLLATE NOCASE) WHERE employee_code<>''")
            session_columns={row['name'] for row in db.execute('PRAGMA table_info(attendance_sessions)')}
            if 'class_name' not in session_columns:db.execute("ALTER TABLE attendance_sessions ADD COLUMN class_name TEXT NOT NULL DEFAULT ''")
            attendance_columns={row['name'] for row in db.execute('PRAGMA table_info(attendance_records)')}
            for column in ('student_id','class_name','person_type','grade','section','academic_year','employee_code'):
                if column not in attendance_columns:db.execute(f"ALTER TABLE attendance_records ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
            for column in ('checked_in_at','checked_out_at'):
                if column not in attendance_columns: db.execute(f'ALTER TABLE attendance_records ADD COLUMN {column} TEXT')
            if 'campus_state' not in attendance_columns:
                db.execute("ALTER TABLE attendance_records ADD COLUMN campus_state TEXT NOT NULL DEFAULT 'not_arrived' CHECK(campus_state IN ('not_arrived','on_campus','checked_out','unknown'))")
                db.execute("UPDATE attendance_records SET campus_state='unknown' WHERE status='present'")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS attendance_movements (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    record_id INTEGER NOT NULL REFERENCES attendance_records(id) ON DELETE CASCADE,
                    action TEXT NOT NULL CHECK(action IN ('check_in','check_out','correction')),
                    source TEXT NOT NULL CHECK(source IN ('camera','automatic','staff')),
                    occurred_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                    note TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS movements_record ON attendance_movements(record_id,id);
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(embeddings)")}
            if "source" not in columns:
                db.execute("ALTER TABLE embeddings ADD COLUMN source TEXT NOT NULL DEFAULT 'laptop'")
            db.executescript("""
                CREATE INDEX IF NOT EXISTS embeddings_person ON embeddings(person_id);
                -- Performance optimization: covering index for profile reads (samples, compatible_samples, iphone_samples).
                -- Avoids loading 2048-byte BLOB vectors from table storage when aggregating sample counts.
                CREATE INDEX IF NOT EXISTS embeddings_person_stats ON embeddings(person_id, length(vector), source);
                CREATE INDEX IF NOT EXISTS attendance_person_session ON attendance_records(person_id,session_id DESC);
                -- Index session_id on attendance_records to accelerate session detail and movement join queries (~3.9x speedup)
                CREATE INDEX IF NOT EXISTS attendance_session ON attendance_records(session_id);
                CREATE INDEX IF NOT EXISTS attendance_session_status_campus ON attendance_records(session_id,status,campus_state);
                DROP INDEX IF EXISTS attendance_session_status;
                CREATE TABLE IF NOT EXISTS identity_revision (id INTEGER PRIMARY KEY CHECK(id=1), value INTEGER NOT NULL);
                INSERT OR IGNORE INTO identity_revision VALUES(1,0);
                CREATE TABLE IF NOT EXISTS identity_changes (
                    revision INTEGER NOT NULL, person_id INTEGER NOT NULL,
                    PRIMARY KEY (revision, person_id)
                ) WITHOUT ROWID;
            """)
            for table in ('people','embeddings'):
                column = 'id' if table == 'people' else 'person_id'
                for event in ('INSERT', 'UPDATE', 'DELETE'):
                    trigger_event = 'UPDATE OF id, name' if table == 'people' and event == 'UPDATE' else event
                    condition = ('WHEN OLD.id IS NOT NEW.id OR OLD.name IS NOT NEW.name'
                                 if trigger_event == 'UPDATE OF id, name' else '')
                    row = 'OLD' if event == 'DELETE' else 'NEW'
                    log_changes = f"""INSERT INTO identity_changes (revision, person_id)
                        SELECT value, {row}.{column} FROM identity_revision WHERE id=1;"""
                    if event == 'UPDATE':
                        log_changes += f"""INSERT INTO identity_changes (revision, person_id)
                            SELECT value, OLD.{column} FROM identity_revision
                            WHERE id=1 AND OLD.{column} IS NOT NEW.{column};"""
                    suffix = event.lower()
                    db.execute(f"""CREATE TRIGGER IF NOT EXISTS identity_change_{table}_{suffix}
                        AFTER {trigger_event} ON {table} {condition}
                        BEGIN
                            UPDATE identity_revision SET value=value+1 WHERE id=1;
                            {log_changes}
                            DELETE FROM identity_changes
                            WHERE revision <= (SELECT value-{IDENTITY_CHANGE_WINDOW}
                                               FROM identity_revision WHERE id=1);
                        END""")
                    db.execute(f"DROP TRIGGER IF EXISTS revision_{table}_{suffix}")
            db.execute("DROP TRIGGER IF EXISTS revision_people_match_update")
            db.execute("""CREATE TABLE IF NOT EXISTS roster_changes (
                id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER NOT NULL, record_id INTEGER
            )""")
            for event, entries in (
                ('insert', 'SELECT NEW.session_id, NULL'),
                ('delete', 'SELECT OLD.session_id, NULL'),
                ('update', """SELECT NEW.session_id, CASE
                    WHEN OLD.session_id=NEW.session_id AND OLD.id=NEW.id AND OLD.name=NEW.name
                    THEN NEW.id END
                    UNION ALL SELECT OLD.session_id, NULL WHERE OLD.session_id<>NEW.session_id"""),
            ):
                db.execute(f"""CREATE TRIGGER IF NOT EXISTS roster_change_{event}
                    AFTER {event.upper()} ON attendance_records BEGIN
                        INSERT INTO roster_changes(session_id,record_id) {entries};
                        DELETE FROM roster_changes WHERE id<=last_insert_rowid()-{ROSTER_CHANGE_WINDOW};
                    END""")
        self.path.chmod(0o600)

    @contextmanager
    def connect(self):
        scope = self._connection_scope
        db = getattr(scope, 'db', None)
        if db is not None and not scope.busy:
            scope.busy = True
            try:
                with db:
                    yield db
            finally:
                scope.busy = False
            return
        with self._new_connection() as db, db:
            yield db

    @contextmanager
    def _new_connection(self):
        db = sqlite3.connect(self.path, timeout=10)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            yield db
        finally:
            db.close()

    @contextmanager
    def recognition_connection(self):
        """Reuse one connection for successive queries in a camera request."""
        scope = self._connection_scope
        if getattr(scope, 'db', None) is not None:
            yield
            return
        with self._new_connection() as db:
            scope.db, scope.busy = db, False
            try:
                yield
            finally:
                scope.db = None

    def people(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute("""
                SELECT p.*, count(e.person_id) AS samples,
                    coalesce(sum(length(e.vector)=?),0) AS compatible_samples,
                    coalesce(sum(e.source='iphone_truedepth'),0) AS iphone_samples FROM people p
                LEFT JOIN embeddings e ON p.id=e.person_id GROUP BY p.id ORDER BY p.id DESC
            """, (EMBEDDING_DIMENSION * 4,))]

    def status_counts(self):
        """Aggregate total people and profiles requiring re-enrollment in SQL.

        Avoids loading all people, embedding metadata, and instantiating
        thousands of Python dicts when serving the status polling endpoint.
        """
        with self.connect() as db:
            row = db.execute("""
                SELECT
                    (SELECT count(*) FROM people),
                    (SELECT count(DISTINCT person_id) FROM embeddings
                     WHERE person_id NOT IN (
                         SELECT person_id FROM embeddings WHERE length(vector) = ?
                     ))
            """, (EMBEDDING_DIMENSION * 4,)).fetchone()
            return int(row[0]), int(row[1])

    def person(self, person_id):
        # Fetch a single person profile by primary key in O(1) time instead of
        # scanning all people and embeddings across the entire database.
        with self.connect() as db:
            row = db.execute("""
                SELECT p.*, count(e.person_id) AS samples,
                    coalesce(sum(length(e.vector)=?),0) AS compatible_samples,
                    coalesce(sum(e.source='iphone_truedepth'),0) AS iphone_samples FROM people p
                LEFT JOIN embeddings e ON p.id=e.person_id WHERE p.id=? GROUP BY p.id
            """, (EMBEDDING_DIMENSION * 4, person_id)).fetchone()
            return dict(row) if row else None

    def save_profile(self, data, person_id=None):
        fields=('name','person_type','student_id','grade','section','academic_year','employee_code','class_name')
        with self.lock,self.connect() as db:
            previous=dict(db.execute('SELECT * FROM people WHERE id=?',(person_id,)).fetchone() or {}) if person_id else {}
            if person_id and not previous:raise FaceError('person_missing','That school record was not found.')
            values={field:data.get(field,previous.get(field,'')) for field in fields}
            values['person_type']=data.get('person_type',previous.get('person_type','student'))
            if 'admission_number' in data:values['student_id']=data['admission_number']
            for field,value in values.items():
                if not isinstance(value,str) or len(value)>80 or any(ord(c)<32 for c in value):
                    raise FaceError('invalid_profile','Use school details up to 80 characters, without control characters.')
                values[field]=value.strip()
            if values['person_type'] not in ('student','staff'):raise FaceError('invalid_profile','Choose Student or Staff.')
            required=('name','student_id','grade','section','academic_year') if values['person_type']=='student' else ('name','employee_code')
            if any(not values[field] for field in required):raise FaceError('invalid_profile','Complete the required school details.')
            if values['person_type']=='student':
                values['employee_code']=''
                values['class_name']=f"{values['grade']} {values['section']}"
                if len(values['class_name'])>80:raise FaceError('invalid_profile','Grade and section together must fit within 80 characters.')
            else:
                for field in ('student_id','grade','section','academic_year','class_name'):values[field]=''
                has_parent_table=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='parent_access'").fetchone()
                if person_id and has_parent_table and db.execute('SELECT 1 FROM parent_access WHERE person_id=? AND revoked_at IS NULL',(person_id,)).fetchone():
                    raise FaceError('parent_linked','Revoke this student’s parent access before changing them to staff.')
            try:
                if person_id:
                    db.execute('UPDATE people SET '+','.join(field+'=?' for field in fields)+' WHERE id=?',(*[values[f] for f in fields],person_id))
                else:
                    person_id=db.execute('INSERT INTO people('+','.join(fields)+') VALUES('+','.join('?' for _ in fields)+')',[values[f] for f in fields]).lastrowid
            except sqlite3.IntegrityError as error:
                raise FaceError('duplicate_school_id','That admission number or employee code is already assigned.') from error
        return self.person(person_id)

    def update_student_profile(self, person_id, student_id, class_name):
        for value in (student_id,class_name):
            if not isinstance(value,str) or len(value)>80 or any(ord(c)<32 for c in value):
                raise FaceError('invalid_profile','Use student IDs and class names up to 80 characters.')
        with self.lock,self.connect() as db:
            if db.execute('SELECT id FROM people WHERE id=?',(person_id,)).fetchone() is None:
                raise FaceError('person_missing','That student enrollment was not found.')
            try:db.execute('UPDATE people SET student_id=?,class_name=? WHERE id=?',(student_id.strip(),class_name.strip(),person_id))
            except sqlite3.IntegrityError as error:raise FaceError('duplicate_student_id','That student ID is already assigned.') from error
        return self.person(person_id)

    def _matching_rows(self, db, person_ids=None):
        # Read people in ID order and seek their samples, avoiding a sort of all vectors.
        sql = """SELECT p.id,p.name,e.vector FROM people p CROSS JOIN embeddings e ON p.id=e.person_id
                 WHERE length(e.vector)=?"""
        params = (EMBEDDING_DIMENSION * 4,)
        if person_ids is not None:
            sql += ' AND p.id IN (' + ','.join('?' for _ in person_ids) + ')'
            params += tuple(person_ids)
        rows = db.execute(sql + ' ORDER BY p.id, e.rowid', params)
        for person_id, samples in groupby(rows, key=itemgetter(0)):
            first = next(samples)
            mean = np.frombuffer(first[2], dtype=np.float32).copy()
            count = 1
            for count, sample in enumerate(samples, start=2):
                mean += np.frombuffer(sample[2], dtype=np.float32)
            mean /= count
            yield {'id':person_id, 'name':first[1]}, mean

    def _update_matching_index(self, db, old_people, old_matrix, changed_ids):
        replacements = {person['id']:(person, mean) for person, mean in self._matching_rows(db, changed_ids)}
        people, blocks = [], []
        start = 0
        for person_id in sorted(changed_ids):
            index = bisect_left(old_people, person_id, lo=start, key=itemgetter('id'))
            existed = index < len(old_people) and old_people[index]['id'] == person_id
            replacement = replacements.get(person_id)
            if not existed and replacement is None:
                continue
            # Copy unchanged ranges as blocks to avoid visiting each vector in Python.
            if start < index:
                people.extend(old_people[start:index])
                blocks.append(old_matrix[start:index])
            if replacement is not None:
                person, mean = replacement
                people.append(person)
                blocks.append(mean.reshape(1, EMBEDDING_DIMENSION))
            start = index + int(existed)
        if start < len(old_people):
            if start == 0 and not blocks:
                return old_people, old_matrix
            people.extend(old_people[start:])
            blocks.append(old_matrix[start:])
        matrix = np.concatenate(blocks) if blocks else np.empty((0, EMBEDDING_DIMENSION), dtype=np.float32)
        return people, matrix

    @contextmanager
    def _index_transaction(self):
        # Serialize this reader across camera requests and release its WAL snapshot
        # after each lookup so other connections can checkpoint or update the roster.
        with self._identity_snapshot_lock:
            stat = self.path.stat()
            file_id = (stat.st_dev, stat.st_ino)
            if self._index_reader is None or file_id != self._index_file:
                self._close_index_reader_unlocked()
                uri = self.path.resolve().as_uri() + '?mode=ro'
                self._index_reader = sqlite3.connect(uri, uri=True, check_same_thread=False)
                self._index_file = file_id
                self._identity_cache = None
            with self._index_reader as db:
                db.execute('BEGIN')
                yield db

    def _close_index_reader_unlocked(self):
        if self._index_reader is not None:
            self._index_reader.close()
            self._index_reader = None

    def close(self):
        with self._identity_snapshot_lock:
            self._close_index_reader_unlocked()

    def identity_snapshot(self):
        """Return the current revision, identities and scoring matrix."""
        # The WAL read transaction gives the index one consistent revision.
        # Building it should not hold up attendance writes.
        with self._index_transaction() as db:
            revision = db.execute('SELECT value FROM identity_revision WHERE id=1').fetchone()[0]
            cached = self._identity_cache
            if cached is not None and cached[0] == revision:
                return cached
            updated = None
            if cached is not None and 0 < revision - cached[0] <= IDENTITY_CHANGE_WINDOW:
                changes = db.execute('SELECT revision, person_id FROM identity_changes WHERE revision>? AND revision<=?',
                                     (cached[0], revision)).fetchall()
                # A gap can come from an older writer or a restored database.
                if len({change[0] for change in changes}) == revision - cached[0]:
                    changed_ids = {change[1] for change in changes}
                    updated = self._update_matching_index(db, cached[1], cached[2], changed_ids)
            if updated is None:
                people, means = [], []
                for person, mean in self._matching_rows(db):
                    people.append(person)
                    means.append(mean)
                # Unnormalized means preserve the existing average sample similarity.
                matrix = np.asarray(means, dtype=np.float32).reshape((-1, EMBEDDING_DIMENSION))
            else:
                people, matrix = updated
            matrix.setflags(write=False)
            self._identity_cache = (revision, people, matrix)
            return self._identity_cache

    def candidates_batch(self, embeddings, top_two=False):
        """One version-checked snapshot and one matrix multiplication for a frame."""
        if not len(embeddings):
            return []
        _, people, matrix = self.identity_snapshot()
        if not people:
            return [[] for _ in embeddings]
        scores = np.asarray(embeddings,dtype=np.float32) @ matrix.T
        if top_two and len(people) > 2:
            # Score the entire directory, then keep the exact global winner and
            # runner-up. Two stable argmax passes avoid sorting/materializing
            # thousands of candidate dictionaries for every camera face.
            rows = np.arange(len(scores))
            first = np.argmax(scores, axis=1)
            first_scores = scores[rows, first].copy()
            scores[rows, first] = -np.inf
            second = np.argmax(scores, axis=1)
            return [[{**people[a], 'similarity':float(first_scores[i])},
                     {**people[b], 'similarity':float(scores[i,b])}]
                    for i,(a,b) in enumerate(zip(first,second))]
        return [[{**people[index], 'similarity':float(row[index])} for index in np.argsort(-row,kind='stable')] for row in scores]

    def candidates(self, embedding, top_two=False):
        return self.candidates_batch([embedding], top_two=top_two)[0]

    def enroll(self, name, vectors, source="laptop", metadata=None, person_id=None):
        # Serialize duplicate checking and insertion across concurrent enrollments
        with self.lock:
            centroid = normalize(np.mean(vectors, axis=0))
            pairwise = np.asarray(vectors) @ np.asarray(vectors).T
            if float(pairwise.min()) < 0.363:
                raise FaceError("inconsistent_faces", "Samples do not show the same person clearly. Start again.")
            candidates = self.candidates(centroid)
            if person_id is not None:
                with self.connect() as db:
                    registered=db.execute('SELECT name FROM people WHERE id=?',(person_id,)).fetchone()
                if registered is None:raise FaceError('person_missing','That school record no longer exists.')
                existing = next((p for p in candidates if p["id"] == person_id), None)
                if existing is None and candidates and candidates[0]['similarity']>=ENROLLMENT_THRESHOLD:
                    raise FaceError('duplicate_face',f"This face is already enrolled as {candidates[0]['name']}.")
                if existing is not None and (existing["similarity"] < ENROLLMENT_THRESHOLD or candidates[0]["id"] != person_id or
                        (len(candidates) > 1 and candidates[0]["similarity"] - candidates[1]["similarity"] < ENROLLMENT_MARGIN)):
                    raise FaceError("identity_mismatch", "Samples do not clearly match the selected person. No patterns were added.")
            elif candidates and candidates[0]["similarity"] >= ENROLLMENT_THRESHOLD:
                raise FaceError("duplicate_face", f"This face is already enrolled as {candidates[0]['name']}.")
            with self.connect() as db:
                if person_id is None:
                    cursor = db.execute("INSERT INTO people (name) VALUES (?)", (name,))
                    person_id = cursor.lastrowid
                else:
                    name = registered['name']
                    if db.execute("SELECT count(*) FROM embeddings WHERE person_id=? AND source=? AND length(vector)=?", (person_id, source, EMBEDDING_DIMENSION * 4)).fetchone()[0] >= SAMPLES:
                        raise FaceError("phone_already_added", "This person already has phone samples. Remove and enroll again to replace them.")
                db.executemany("INSERT INTO embeddings (person_id, vector, source) VALUES (?, ?, ?)",
                               [(person_id, normalize(vector).tobytes(), source) for vector in vectors])
                if metadata is not None:
                    db.execute("INSERT INTO captures (person_id, source, metadata) VALUES (?, ?, ?)",
                               (person_id, source, json.dumps(metadata, allow_nan=False)))
            return {"id": person_id, "name": name, "samples": len(vectors)}

    def delete(self, person_id):
        with self.lock, self.connect() as db:
            return db.execute("DELETE FROM people WHERE id=?", (person_id,)).rowcount > 0


def identify(store, embedding, claimed_id=None):
    return identify_candidates(store.candidates(embedding, top_two=claimed_id is None), claimed_id)


def identify_candidates(candidates, claimed_id=None):
    if claimed_id is not None and not any(p["id"] == claimed_id for p in candidates):
        raise FaceError("person_missing", "That enrollment no longer exists. Choose another person.")
    if not candidates:
        return {"status": "empty", "message": "Enroll someone to begin recognition."}
    best = candidates[0]
    similarity = round(best["similarity"], 4)
    margin = best['similarity'] - candidates[1]['similarity'] if len(candidates) > 1 else None
    # Safe to log or return to an authenticated staff client: it contains only
    # numerical scores, never embeddings, images, or identity labels.
    diagnostics = {'best_similarity': similarity,
                   'second_similarity': round(candidates[1]['similarity'], 4) if len(candidates) > 1 else None,
                   'margin': round(margin, 4) if margin is not None else None,
                   'candidate_count': len(candidates)}
    evidence = {'similarity': similarity, 'match_margin': margin, 'candidate_count': len(candidates),
                'match_diagnostics': diagnostics}
    if best["similarity"] < MATCH_THRESHOLD:
        return {"status": "unknown", "message": "Face not recognized.", **evidence}
    if margin is not None and margin < MATCH_MARGIN:
        return {"status": "ambiguous", "message": "Match is too close to another enrollment. Try again.", **evidence}
    if claimed_id is not None and best["id"] != claimed_id:
        return {"status": "mismatch", "message": "Face does not match the selected person.", **evidence}
    return {"status": "matched", "person": {"id": best["id"], "name": best["name"]}, **evidence}
