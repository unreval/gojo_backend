# -*- coding: utf-8 -*-
"""numpy 向量不能再把 smart_recall 的语义分打成 0。"""
import os
import sys
import unittest

import numpy as np

ROOT = os.path.dirname(os.path.dirname(__file__))
BACKEND = os.path.join(ROOT, 'gojo_backend')
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)

import smart_recall  # noqa: E402


def _unit(seed, dim=1024):
    rng = np.random.default_rng(seed)
    raw = rng.standard_normal(dim).astype(np.float32)
    return raw / np.linalg.norm(raw)


class RecallCosineNumpyTests(unittest.TestCase):
    def test_normalized_float32_matches_dot_and_is_not_zero(self):
        left = _unit(1)
        right = _unit(2)
        got = smart_recall._cosine_sim(left, right)
        expected = float(np.dot(left, right))
        self.assertIsInstance(got, float)
        self.assertNotEqual(got, 0)
        self.assertAlmostEqual(got, expected, delta=1e-5)

    def test_list_and_ndarray_mix(self):
        left = _unit(3)
        right = _unit(4)
        got = smart_recall._cosine_sim(left.tolist(), right)
        expected = float(np.dot(np.asarray(left.tolist(), dtype=np.float32), right))
        self.assertAlmostEqual(got, expected, delta=1e-5)
        self.assertNotEqual(got, 0)

    def test_none_empty_or_mismatched_length_is_zero(self):
        vec = _unit(5)
        self.assertEqual(smart_recall._cosine_sim(None, vec), 0)
        self.assertEqual(smart_recall._cosine_sim(vec, None), 0)
        self.assertEqual(smart_recall._cosine_sim([], vec), 0)
        self.assertEqual(smart_recall._cosine_sim(vec, np.asarray([], dtype=np.float32)), 0)
        self.assertEqual(smart_recall._cosine_sim(vec, vec[:8]), 0)

    def test_vector_score_above_threshold_is_positive(self):
        vec = _unit(6)
        self.assertGreater(smart_recall._cosine_sim(vec, vec), 0.35)
        self.assertGreater(smart_recall._vector_score(vec, vec), 0)

    def test_score_fact_numpy_without_keyword_hit_is_positive(self):
        vec = _unit(7)
        score = smart_recall.score_fact(
            '完全无关的记忆内容甲乙丙',
            '其他',
            None,
            1,
            None,
            'xyz query',
            query_embedding=vec,
            memory_embedding=vec.copy(),
        )
        self.assertEqual(smart_recall._keyword_hits(
            '完全无关的记忆内容甲乙丙', 'xyz query'), 0)
        self.assertGreater(score, 0)


if __name__ == '__main__':
    unittest.main()
