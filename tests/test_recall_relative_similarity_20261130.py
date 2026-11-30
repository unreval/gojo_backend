# -*- coding: utf-8 -*-
"""相对本轮候选的向量分，以及放轻后的时间衰减。"""
import math
import os
import sys
import unittest


ROOT = os.path.dirname(os.path.dirname(__file__))
BACKEND = os.path.join(ROOT, 'gojo_backend')
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)

import smart_recall  # noqa: E402


QUERY = [1.0, 0.0]
_NOW = 1_800_000_000.0


def _aligned(sim):
    """2D vector whose cosine with QUERY is sim."""
    value = max(-1.0, min(1.0, float(sim)))
    return [value, math.sqrt(max(0.0, 1.0 - value * value))]


class VectorBaselineTests(unittest.TestCase):
    def test_none_when_query_missing_or_fewer_than_twenty_vectors(self):
        few = [[1.0, 0.0]] * 19
        self.assertIsNone(smart_recall._vector_baseline(None, [[1.0, 0.0]] * 25))
        self.assertIsNone(smart_recall._vector_baseline(QUERY, few))
        self.assertIsNone(smart_recall._vector_baseline(QUERY, few + [None] * 10))

    def test_median_and_p90_match_hand_calculation(self):
        orthogonal = [0.0, 1.0]
        same = [1.0, 0.0]
        embeddings = [orthogonal] * 10 + [same] * 10 + [None] * 5
        baseline = smart_recall._vector_baseline(QUERY, embeddings)
        # 20 valid sims, sorted: ten 0s then ten 1s.
        # median = (sorted[9] + sorted[10]) / 2 = (0 + 1) / 2 = 0.5
        # p90 index = int(20 * 0.9) = 18, sorted[18] = 1
        self.assertEqual(baseline, (0.5, 1.0))


class VectorScoreTests(unittest.TestCase):
    def test_relative_score_zero_at_median_above_p90_and_capped(self):
        same = [1.0, 0.0]
        at_median = smart_recall._vector_score(QUERY, same, baseline=(1.0, 1.4))
        self.assertEqual(at_median, 0.0)

        above_p90 = smart_recall._vector_score(QUERY, same, baseline=(0.0, 0.5))
        self.assertGreater(above_p90, 1.0)
        self.assertEqual(above_p90, 2.0)

        capped = smart_recall._vector_score(QUERY, same, baseline=(0.0, 0.01))
        self.assertEqual(capped, 3.0)
        self.assertEqual(capped, smart_recall.VEC_REL_CAP)

    def test_missing_baseline_matches_absolute_formula(self):
        memories = ([0.6, 0.8], [0.0, 1.0])
        for memory in memories:
            sim = smart_recall._cosine_sim(QUERY, memory)
            if sim > smart_recall.VEC_THRESHOLD:
                expected = (sim - smart_recall.VEC_THRESHOLD) * smart_recall.VEC_SCALE
            else:
                expected = 0.0
            self.assertEqual(smart_recall._vector_score(QUERY, memory), expected)
            self.assertEqual(
                smart_recall._vector_score(QUERY, memory, baseline=None),
                expected,
            )
        self.assertAlmostEqual(
            smart_recall._vector_score(QUERY, [0.6, 0.8], baseline=None),
            (0.6 - 0.35) * 6,
            places=6,
        )


class TimeDecayTests(unittest.TestCase):
    def test_floor_recent_and_year(self):
        self.assertEqual(smart_recall._time_decay(None, _NOW), 0.8)
        self.assertEqual(smart_recall._time_decay(None, _NOW), smart_recall.DECAY_FLOOR)
        self.assertAlmostEqual(smart_recall._time_decay(_NOW, _NOW), 1.0, places=6)
        self.assertGreater(smart_recall._time_decay(_NOW - 30, _NOW), 0.99)
        year = smart_recall._time_decay(_NOW - 365 * 86400, _NOW)
        self.assertGreaterEqual(year, 0.8)


class RelativeRankingTests(unittest.TestCase):
    def test_old_high_similarity_experience_outranks_fresh_identity(self):
        intended = (
            [0.45] * 14
            + [0.50, 0.50]
            + [0.52] * 11
            + [0.55, 0.60, 0.65]
        )
        self.assertEqual(len(intended), 30)
        embeddings = [_aligned(sim) for sim in intended]
        baseline = smart_recall._vector_baseline(QUERY, embeddings)
        self.assertIsNotNone(baseline)

        experience_at = len(intended) - 1
        identity_at = len(intended) - 2
        scores = {}
        for index, embedding in enumerate(embeddings):
            if index == experience_at:
                category = '经历'
                timestamp = _NOW - 120 * 86400
                content = '一百二十天前的海边经历'
            elif index == identity_at:
                category = '身份'
                timestamp = _NOW
                content = '刚刚写下的身份'
            else:
                category = '其他'
                timestamp = _NOW - 10 * 86400
                content = f'普通记忆{index}'
            score = smart_recall._score_legacy_recollection(
                content, category, timestamp, '', _NOW,
                QUERY, embedding, vector_baseline=baseline,
            )
            if category in ('经历', '身份'):
                scores[category] = score
        self.assertGreater(scores['经历'], scores['身份'])


class LegacyQuotaTests(unittest.TestCase):
    def test_legacy_recollection_max_is_five(self):
        self.assertEqual(smart_recall.LEGACY_RECOLLECTION_MAX, 5)


if __name__ == '__main__':
    unittest.main()
