"""Measure recognition accuracy end to end on LFW and Similar-Looking LFW.

Every LFW photo is placed in a 1280x720 camera-like frame, JPEG-encoded and run
through decode_frame and the app's own detection, alignment and ArcFace, using
the backend selected by IDENTIQ_INFERENCE_BACKEND. It never reads the identity
database or a camera. Public benchmark data is downloaded once to --data,
outside the repository, and verified by checksum.

    python scripts/benchmark_recognition.py --save default.npy
    IDENTIQ_INFERENCE_BACKEND=fast python scripts/benchmark_recognition.py --compare default.npy
"""
import argparse
import hashlib
import json
from pathlib import Path
import statistics
import sys
import tarfile
import time
import urllib.request

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from attendance_policy import MATCH_MARGIN, MATCH_THRESHOLD  # noqa: E402
from biometrics import FaceEngine, decode_frame  # noqa: E402

# The original LFW site is often unavailable; this mirror serves the original
# archive, verified against its published checksum.
DOWNLOADS = {
    'lfw.tgz': ('https://huggingface.co/datasets/DerrickUnleashed/LFW/resolve/main/lfw.tgz',
                '055f7d9c632d7370e6fb4afc7468d40f970c34a80d4c6f50ffec63f5a8d536c0'),
    'pairs.txt': ('https://huggingface.co/datasets/DerrickUnleashed/LFW/resolve/main/pairs.txt',
                  'ea42330c62c92989f9d7c03237ed5d591365e89b3e649747777b70e692dc1592'),
    'pair_SLLFW.txt': ('http://whdeng.cn/SLLFW/pair_SLLFW.txt',
                       'a1f4ffda36cc51f743fcc7a7f159a477b44a87bccf0f073706a518fb5ccd1408'),
}


def fetch(data):
    data.mkdir(parents=True, exist_ok=True)
    for name, (url, checksum) in DOWNLOADS.items():
        path = data / name
        if not path.exists():
            print(f'Downloading {name} …', file=sys.stderr, flush=True)
            temporary = path.with_suffix('.part')
            with urllib.request.urlopen(url, timeout=120) as source, temporary.open('wb') as output:
                while chunk := source.read(1 << 20):
                    output.write(chunk)
            temporary.replace(path)
        with path.open('rb') as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != checksum:
                raise RuntimeError(f'Checksum mismatch for {path}; delete it and try again.')
    if not (data / 'lfw').is_dir():
        with tarfile.open(data / 'lfw.tgz') as archive:
            archive.extractall(data, filter='data')


def pairs(data, names):
    index = {name: i for i, name in enumerate(names)}
    lfw, lfw_same = [], []
    for line in (data / 'pairs.txt').read_text().splitlines()[1:]:
        parts = line.split()
        if len(parts) == 3:
            parts = [parts[0], parts[1], parts[0], parts[2]]
        if len(parts) == 4:
            lfw.append([index[f'{parts[0]}/{parts[0]}_{int(parts[1]):04d}.jpg'],
                        index[f'{parts[2]}/{parts[2]}_{int(parts[3]):04d}.jpg']])
            lfw_same.append(parts[0] == parts[2])
    lines = [line.strip() for line in (data / 'pair_SLLFW.txt').read_text().splitlines() if line.strip()]
    similar = [[index[a], index[b]] for a, b in zip(lines[0::2], lines[1::2])]
    similar_same = [a.split('/')[0] == b.split('/')[0] for a, b in zip(lines[0::2], lines[1::2])]
    return (np.array(lfw), np.array(lfw_same)), (np.array(similar), np.array(similar_same))


def embed(data, names):
    engine = FaceEngine(ROOT / 'models')
    engine._embedding_cache = None  # every frame runs fresh inference
    engine.warmup()
    background = np.tile(np.linspace(60, 140, 1280, dtype=np.uint8)[None, :, None], (720, 1, 3))
    centre = np.array([639.5, 359.5])
    vectors = np.zeros((len(names), 512), np.float32)
    missed, timings = 0, []
    for index, name in enumerate(names):
        frame = background.copy()
        frame[172:547, 452:827] = cv2.resize(cv2.imread(str(data / 'lfw' / name)), (375, 375))
        jpeg = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 85])[1].tobytes()
        started = time.perf_counter()
        frame = decode_frame(jpeg)
        faces = engine._detect(frame, max_side=min(960, max(512, 2 * 1280 // 3)), far=True)
        if len(faces):
            face = faces[np.argmin(np.linalg.norm(faces[:, :2] + faces[:, 2:4] / 2 - centre, axis=1))]
            vectors[index] = engine._arcface_embedding(frame, face)
        else:
            missed += 1  # a zero vector never matches anyone
        timings.append((time.perf_counter() - started) * 1000)
        if index and index % 2000 == 0:
            print(f'{index} of {len(names)} photos', file=sys.stderr, flush=True)
    return vectors, {'accelerated': engine._accelerated, 'missed_faces': missed,
                     'median_frame_ms': round(statistics.median(timings), 2)}


def ten_fold(scores, same):
    folds = np.arange(len(scores)) * 10 // len(scores)
    accuracy = []
    for fold in range(10):
        train = folds != fold
        threshold = max(np.unique(scores[train]), key=lambda t: np.mean((scores[train] >= t) == same[train]))
        accuracy.append(np.mean((scores[~train] >= threshold) == same[~train]))
    return round(float(np.mean(accuracy)) * 100, 2)


def all_pairs(vectors, label, reference=None):
    """Genuine scores, the top impostor scores, and threshold crossings against a reference run."""
    keep, top, genuine, impostors = 200_000, np.empty(0, np.float32), [], 0
    crossings = {'impostor_up': 0, 'impostor_down': 0, 'genuine_up': 0, 'genuine_down': 0, 'max_score_change': 0.0}
    for start in range(0, len(vectors), 1024):
        rows = np.arange(start, min(len(vectors), start + 1024))
        scores = vectors[rows] @ vectors.T
        upper = np.arange(len(vectors))[None, :] > rows[:, None]
        same = label[rows][:, None] == label[None, :]
        genuine.append(scores[upper & same])
        impostor = scores[upper & ~same]
        impostors += impostor.size
        top = np.concatenate([top, np.partition(impostor, -keep)[-keep:] if impostor.size > keep else impostor])
        top = np.partition(top, -keep)[-keep:] if top.size > keep else top
        if reference is not None:
            # This run's probes against the reference run's enrollments.
            before = reference[rows] @ reference.T
            after = vectors[rows] @ reference.T
            other = np.arange(len(vectors))[None, :] != rows[:, None]
            crossings['max_score_change'] = max(crossings['max_score_change'],
                                                float(np.abs(after - before)[other].max()))
            up = (before < MATCH_THRESHOLD) & (after >= MATCH_THRESHOLD) & other
            down = (before >= MATCH_THRESHOLD) & (after < MATCH_THRESHOLD) & other
            crossings['impostor_up'] += int(np.sum(up & ~same)); crossings['impostor_down'] += int(np.sum(down & ~same))
            crossings['genuine_up'] += int(np.sum(up & same)); crossings['genuine_down'] += int(np.sum(down & same))
    return np.concatenate(genuine), np.sort(top)[::-1], impostors, crossings


def identification(vectors, label):
    """Open-set 1:N with the app's threshold and margin; half of repeat identities are never enrolled."""
    first, repeat = {}, set()
    for i, person in enumerate(label):
        if person in first:
            repeat.add(person)
        first.setdefault(person, i)
    repeat = sorted(repeat)
    unenrolled = set(np.random.default_rng(0).permutation(repeat)[1::2])
    gallery_people = np.array([person for person in first if person not in unenrolled])
    gallery = vectors[[first[person] for person in gallery_people]]
    mated = [i for i, person in enumerate(label) if person not in unenrolled and first[person] != i]
    nonmated = [i for i, person in enumerate(label) if person in unenrolled]

    def decide(rows):
        scores = vectors[rows] @ gallery.T
        best = np.argmax(scores, axis=1)
        best_score = scores[np.arange(len(rows)), best].copy()
        scores[np.arange(len(rows)), best] = -np.inf
        accepted = (best_score >= MATCH_THRESHOLD) & (best_score - scores.max(axis=1) >= MATCH_MARGIN)
        return gallery_people[best], accepted

    person, accepted = decide(mated)
    correct = person == label[mated]
    _, false_alarm = decide(nonmated)
    return {'gallery': len(gallery_people), 'enrolled_probes': len(mated), 'unenrolled_probes': len(nonmated),
            'rank1_%': round(float(correct.mean()) * 100, 3),
            'correct_accepts': int(np.sum(accepted & correct)), 'wrong_person_accepts': int(np.sum(accepted & ~correct)),
            'unenrolled_accepts': int(false_alarm.sum())}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--data', type=Path, default=Path.home() / '.cache' / 'identiq-benchmark',
                        help='Folder for the downloaded public benchmark data (outside the repository).')
    parser.add_argument('--save', type=Path, help='Save this run\'s embeddings (.npy) for a later --compare.')
    parser.add_argument('--compare', type=Path, help='Embeddings from an earlier run to compare against.')
    args = parser.parse_args()
    fetch(args.data)
    names = sorted(str(path.relative_to(args.data / 'lfw')) for path in (args.data / 'lfw').rglob('*.jpg'))
    _, label = np.unique([name.split('/')[0] for name in names], return_inverse=True)
    reference = np.load(args.compare) if args.compare else None
    if reference is not None and reference.shape != (len(names), 512):
        parser.error('--compare must be embeddings saved by this script.')
    vectors, report = embed(args.data, names)
    if args.save:
        np.save(args.save, vectors)
    (lfw, lfw_same), (similar, similar_same) = pairs(args.data, names)
    score = lambda pair: np.sum(vectors[pair[:, 0]] * vectors[pair[:, 1]], axis=1)
    lookalike = score(similar)[~similar_same]
    report.update({'LFW_10fold_%': ten_fold(score(lfw), lfw_same),
                   'SLLFW_10fold_%': ten_fold(score(similar), similar_same),
                   'lookalike_pairs_accepted': f'{int(np.sum(lookalike >= MATCH_THRESHOLD))} of {lookalike.size}',
                   'highest_lookalike_score': round(float(lookalike.max()), 4)})
    genuine, top, impostors, crossings = all_pairs(vectors, label, reference)
    for far in (1e-4, 1e-5):
        report[f'TAR@FAR={far:g}_%'] = round(float(np.mean(genuine > top[int(far * impostors)])) * 100, 3)
    report['genuine_pairs_at_threshold_%'] = round(float(np.mean(genuine >= MATCH_THRESHOLD)) * 100, 3)
    report['impostor_pairs_at_threshold'] = f'{int(np.sum(top >= MATCH_THRESHOLD))} of {impostors}'
    report['1toN'] = identification(vectors, label)
    if reference is not None:
        both = np.any(vectors, axis=1) & np.any(reference, axis=1)
        report['compared_with_reference'] = {
            **crossings, 'max_score_change': round(crossings['max_score_change'], 6),
            'faces_in_both_runs': int(both.sum()),
            'min_cosine': round(float(np.min(np.sum(vectors[both] * reference[both], axis=1))), 6)}
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
