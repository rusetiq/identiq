import numpy as np

from scripts import benchmark_recognition as benchmark


def people(count, images, noise=.05, seed=0):
    rng = np.random.default_rng(seed)
    centres = rng.normal(size=(count, 512))
    vectors = np.repeat(centres, images, axis=0) + noise * rng.normal(size=(count * images, 512))
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
    return vectors.astype(np.float32), np.repeat(np.arange(count), images)


def test_ten_fold_uses_held_out_thresholds():
    scores = np.tile(np.r_[np.full(30, .9), np.full(30, .1)], 10)
    same = scores > .5
    assert benchmark.ten_fold(scores, same) == 100.0
    assert benchmark.ten_fold(scores, ~same) < 60


def test_all_pairs_counts_genuine_scores_and_crossings():
    vectors, label = people(4, 3)
    genuine, top, impostors, crossings = benchmark.all_pairs(vectors, label, vectors)
    assert genuine.size == 4 * 3 and impostors == 12 * 11 // 2 - 12
    assert genuine.min() > benchmark.MATCH_THRESHOLD > top.max()
    assert crossings == {'impostor_up': 0, 'impostor_down': 0, 'genuine_up': 0, 'genuine_down': 0,
                         'max_score_change': crossings['max_score_change']}
    assert crossings['max_score_change'] < 1e-6
    # Replacing one photo with another person's face must count as impostor crossings.
    moved = vectors.copy()
    moved[0] = vectors[3]
    _, _, _, crossings = benchmark.all_pairs(moved, label, vectors)
    assert crossings['impostor_up'] == 3 and crossings['genuine_down'] == 2


def test_identification_applies_the_app_rule():
    vectors, label = people(40, 3)
    result = benchmark.identification(vectors, label)
    assert result['gallery'] == 20 and result['unenrolled_probes'] == 60
    assert result['rank1_%'] == 100.0 and result['correct_accepts'] == result['enrolled_probes'] == 40
    assert result['wrong_person_accepts'] == result['unenrolled_accepts'] == 0
