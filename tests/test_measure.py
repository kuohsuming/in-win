"""JDG-07：最佳點修正的判定公式（measure.best_offset／correct 與修正後判定）。"""

import unittest

from helpers import ROOT  # noqa: F401  路徑設定

from flatness import measure
from flatness.config import Standard


class BestOffsetTest(unittest.TestCase):
    def test_closest_to_zero(self):
        self.assertEqual(measure.best_offset([2.0, -3.0, 2.5]), 2.0)      # |2| 最小
        self.assertEqual(measure.best_offset([5.0, 5.3, 5.1]), 5.0)       # 整片墊高

    def test_tie_takes_smaller(self):  # 並列取較小（較負）者，結果可重現
        self.assertEqual(measure.best_offset([2.0, -2.0]), -2.0)
        self.assertEqual(measure.best_offset([-2.0, 2.0]), -2.0)

    def test_ignores_none_and_empty(self):
        self.assertEqual(measure.best_offset([None, 1.0, None]), 1.0)
        self.assertIsNone(measure.best_offset([]))
        self.assertIsNone(measure.best_offset([None, None]))

    def test_correct_subtracts_best(self):
        self.assertAlmostEqual(measure.correct(2.5, 2.0), 0.5)
        self.assertAlmostEqual(measure.correct(-3.0, 2.0), -5.0)
        self.assertIsNone(measure.correct(None, 2.0))
        self.assertAlmostEqual(measure.correct(2.5, None), 2.5)           # 無最佳點不修正


class CorrectedJudgeTest(unittest.TestCase):
    std = Standard(0.0, -0.2, 0.2)

    def judged(self, values):
        best = measure.best_offset(values)
        states = [measure.judge(measure.correct(v, best), self.std) for v in values]
        return best, states, measure.overall(states)

    def test_defect_relative_to_best_fails(self):  # +2.0、−3.0、+2.5 → 最佳 +2.0
        best, states, verdict = self.judged([2.0, -3.0, 2.5])
        self.assertEqual(best, 2.0)
        self.assertEqual(states, [measure.OK, measure.LO, measure.HI])
        self.assertEqual(verdict, "fail")

    def test_common_offset_passes(self):  # 整片同墊高，只有超標的點偏高（舊版會整片偏高）
        best, states, verdict = self.judged([5.0, 5.05, 5.1, 5.35])
        self.assertEqual(best, 5.0)
        self.assertEqual(states, [measure.OK, measure.OK, measure.OK, measure.HI])
        self.assertEqual(verdict, "fail")

    def test_flat_plate_all_pass(self):  # 整片相對最佳點都在 ±0.2 內
        _best, states, verdict = self.judged([5.0, 5.08, 4.96, 5.05])
        self.assertEqual(states, [measure.OK] * 4)
        self.assertEqual(verdict, "pass")

    def test_single_point_zeroed(self):  # 只有一個有效點 → 修正為 0 → 合格
        _best, states, verdict = self.judged([7.3])
        self.assertEqual(states, [measure.OK])
        self.assertEqual(verdict, "pass")


class DemoPassTest(unittest.TestCase):
    """示範模式 force="pass" 產生的片子必須真的判定合格（JDG-07 看整片跨距，非單點偏差）。"""

    def _defn(self, npts=12):
        probes = [{"id": i, "description": f"p{i}", "enabled": True,
                   "row": (i - 1) // 4 + 1, "point": (i - 1) % 4 + 1} for i in range(1, npts + 1)]
        return {"version": 1, "dl_en1": [{"key": "row-1", "ipv4": "192.168.10.11", "probes": probes}]}

    def test_forced_pass_always_passes(self):
        defn = self._defn()
        std = {"row-1": {p["id"]: Standard(0.0, -0.2, 0.2) for p in defn["dl_en1"][0]["probes"]}}
        for seed in range(30):                       # 多個亂數種子：不可有任何一片被判 fail
            s = measure.DemoStation(defn, std, seed=seed, delay=0)
            s.force = "pass"
            out = s.read()
            vals = [r.value for r in out if r.value is not None]
            best = measure.best_offset(vals)
            states = [measure.judge(measure.correct(v, best), std["row-1"][1]) for v in vals]
            self.assertEqual(set(states), {measure.OK}, f"seed={seed} 跨距 {max(vals) - min(vals):.4f}")


if __name__ == "__main__":
    unittest.main()
