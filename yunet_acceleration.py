"""Run the shipped YuNet model through ONNX Runtime at common webcam resolutions."""
import hashlib
import logging
from statistics import median
from time import perf_counter

import cv2
import numpy as np
import onnxruntime as ort

logger = logging.getLogger(__name__)
MODEL_SHA256 = '8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4'
CAMERA_SIZES = ((960, 544), (1920, 1088))  # 16:9 inputs after YuNet's 32-pixel padding
COMPACT_CAMERA_SIZES = ((512, 288), (640, 384), (864, 480), (1280, 736))
# VGA webcams use both a 512-wide search and the original 640-wide detail pass.
VGA_CAMERA_SIZES = ((512, 384), (640, 480))
STRIDES = (8, 16, 32)
OUTPUTS = [f'{kind}_{stride}' for kind in ('cls', 'obj', 'bbox', 'kps') for stride in STRIDES]


def decode_outputs(outputs, width):
    # YuNet's output layout and box suppression follow OpenCV FaceDetectorYN.
    # https://github.com/opencv/opencv/blob/4.x/modules/objdetect/src/face_detect.cpp
    candidates = []
    for index, stride in enumerate(STRIDES):
        classification = np.clip(outputs[index].reshape(-1), 0, 1)
        objectness = np.clip(outputs[index + 3].reshape(-1), 0, 1)
        scores = np.sqrt(classification * objectness)
        cells = np.flatnonzero(scores >= .75)
        if not cells.size:
            continue
        rows, cols = np.divmod(cells, width // stride)
        origin = np.column_stack((cols, rows)).astype(np.float32)
        boxes = outputs[index + 6][0, cells]
        sizes = np.exp(boxes[:, 2:]) * stride
        positions = (origin + boxes[:, :2]) * stride - sizes / 2
        points = (outputs[index + 9][0, cells].reshape(-1, 5, 2) + origin[:, None]) * stride
        candidates.append(np.column_stack((positions, sizes, points.reshape(-1, 10), scores[cells])))
    if not candidates:
        return np.empty((0, 15), np.float32)
    faces = np.concatenate(candidates)
    if len(faces) < 2:
        return faces
    boxes = faces[:, :4].astype(np.int32).tolist()
    keep = cv2.dnn.NMSBoxes(boxes, faces[:, 14].tolist(), .75, .3, top_k=80)
    return faces[np.asarray(keep, dtype=np.intp)]


class OrtYuNet:
    def __init__(self, model_path):
        self.sessions = {}
        self.model_path = model_path

    def _prepare(self, sizes):
        if not self._can_resize():
            return
        try:
            model = self.model_path.read_bytes()
            if hashlib.sha256(model).hexdigest() != MODEL_SHA256:
                return
        except OSError:
            logger.warning('Could not read YuNet model; OpenCV remains available', exc_info=True)
            return
        for width, height in sizes:
            if (width, height) in self.sessions:
                continue
            try:
                session = self._session(self._resized(model, width, height), width, height)
                outputs = session.run(OUTPUTS, {'input': self._input(np.zeros((height, width, 3), np.uint8))})
                if any(not np.isfinite(output).all() for output in outputs):
                    raise ValueError('Non-finite YuNet startup output')
                if self._use_session(session, width, height):
                    self.sessions[width, height] = session
            except Exception:
                logger.warning('%s initialization failed at %sx%s; using OpenCV',
                               type(self).__name__, width, height, exc_info=True)

    def _can_resize(self):
        try:
            import onnx
        except ImportError:
            return False
        return True

    def _resized(self, model, width, height):
        import onnx
        graph = onnx.load_model_from_string(model)
        # The graph is convolutional. Update the fixed input and output
        # dimensions and let the runtime infer intermediate shapes.
        del graph.graph.value_info[:]
        input_dims = graph.graph.input[0].type.tensor_type.shape.dim
        input_dims[2].dim_value, input_dims[3].dim_value = height, width
        for output in graph.graph.output:
            stride = int(output.name.rsplit('_', 1)[1])
            output.type.tensor_type.shape.dim[1].dim_value = (width // stride) * (height // stride)
        return graph.SerializeToString()

    def _use_session(self, session, width, height):
        return True

    def _input(self, image):
        return cv2.dnn.blobFromImage(image)

    def _detect_with(self, session, image, padded_width, padded_height):
        height, width = image.shape[:2]
        if (width, height) != (padded_width, padded_height):
            image = cv2.copyMakeBorder(image, 0, padded_height - height, 0, padded_width - width, cv2.BORDER_CONSTANT)
        outputs = session.run(OUTPUTS, {'input': self._input(image)})
        if any(not np.isfinite(output).all() for output in outputs):
            raise ValueError('Non-finite YuNet inference output')
        faces = decode_outputs(outputs, padded_width)
        if not np.isfinite(faces).all():
            raise ValueError('Non-finite YuNet face coordinates')
        return faces

    def detect(self, image):
        height, width = image.shape[:2]
        padded_width, padded_height = (width + 31) // 32 * 32, (height + 31) // 32 * 32
        key = (padded_width, padded_height)
        session = self.sessions.get(key)
        if session is None:
            return None
        try:
            return self._detect_with(session, image, padded_width, padded_height)
        except Exception:
            self.sessions.pop(key, None)
            logger.warning('%s failed at %sx%s; using OpenCV', type(self).__name__, *key, exc_info=True)
            return None


class CoreMLYuNet(OrtYuNet):
    def __init__(self, model_path, cache_root):
        super().__init__(model_path)
        self.cache_root = cache_root
        self._prepare(CAMERA_SIZES)

    def warm_compact(self):
        # Prepare adaptive capture sizes and 720p cameras in the background.
        self._prepare(COMPACT_CAMERA_SIZES)

    def _session(self, model, width, height):
        cache = self.cache_root / f'yunet-{MODEL_SHA256}-{ort.__version__}-{width}x{height}'
        cache.mkdir(parents=True, exist_ok=True, mode=0o700)
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        return ort.InferenceSession(model, sess_options=options, providers=[
            ('CoreMLExecutionProvider', {'ModelFormat': 'MLProgram', 'MLComputeUnits': 'ALL',
                                         'ModelCacheDirectory': str(cache)}),
            'CPUExecutionProvider',
        ])


class CpuYuNet(OrtYuNet):
    def __init__(self, model_path, available_cpus):
        super().__init__(model_path)
        self.threads = min(5, available_cpus // 2)

    def warm_compact(self):
        sizes = COMPACT_CAMERA_SIZES[:2] + VGA_CAMERA_SIZES
        if self.threads >= 3:
            sizes += COMPACT_CAMERA_SIZES[2:] + CAMERA_SIZES
        self._prepare(sizes)

    def _session(self, model, width, height):
        options = ort.SessionOptions()
        options.intra_op_num_threads = min(3, self.threads) if width <= 640 else self.threads
        options.inter_op_num_threads = 1
        options.add_session_config_entry('session.intra_op.allow_spinning', '0')
        return ort.InferenceSession(model, sess_options=options, providers=['CPUExecutionProvider'])

    def _use_session(self, session, width, height):
        # Compare the complete detector paths on this CPU. A small or unstable
        # advantage does not justify keeping another resident inference session.
        if (width, height) in VGA_CAMERA_SIZES:
            size = (width, height)
        elif (width, height) == (864, 480):
            size = (853, 480)  # Two-thirds of a 1280×720 capture.
        else:
            size = (width, round(width * 9 / 16))
        ramp = np.linspace(20, 140, size[0], dtype=np.uint8)
        frame = np.tile(ramp[None, :, None], (size[1], 1, 3))
        native = cv2.FaceDetectorYN.create(str(self.model_path), '', size, .75, .3, 80)

        def run_native():
            faces = native.detect(frame)[1]
            return faces if faces is not None else np.empty((0, 15), np.float32)

        def run_ort():
            return self._detect_with(session, frame, width, height)

        native_boxes, ort_boxes = run_native(), run_ort()
        if native_boxes.shape != ort_boxes.shape or not np.allclose(native_boxes, ort_boxes, rtol=0, atol=.001):
            return False
        timings = {run_native: [], run_ort: []}
        for sample in range(4):
            order = (run_native, run_ort) if sample % 2 == 0 else (run_ort, run_native)
            for run in order:
                started = perf_counter()
                run()
                timings[run].append(perf_counter() - started)
        return median(timings[run_ort]) < .95 * median(timings[run_native])
