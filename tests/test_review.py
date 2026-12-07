"""停钟复核注册表测试：绑定、改道、断档、缺 TLV 的永久失效与复核裁决。"""

import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.ptp import build_announce, parse_announce  # noqa: E402
from app.pathtrace import ReviewRegistry, make_tracker_listener  # noqa: E402
from app.store import PathTracker  # noqa: E402

GM = "00:11:22:33:44:55:66:01"
BC3 = "00:11:22:33:44:55:66:03"
BC4 = "00:11:22:33:44:55:66:04"
SRC_A = "00:11:22:33:44:55:66:11"
SRC_B = "00:11:22:33:44:55:66:12"

PATH_A1 = [GM, BC4, SRC_A]          # 绕开 BC3
PATH_A2 = [GM, BC3, BC4, SRC_A]     # 改道后经过 BC3
PATH_B1 = [GM, BC3, SRC_B]          # 经过 BC3（预检时不参与绑定）
PATH_B2 = [GM, BC4, SRC_B]          # 恢复后绕开，但旧编号不可复用


def _pkt(seq, path, *, gm=GM, src=SRC_A, steps=None):
    return build_announce(
        sequence_id=seq, grandmaster_identity=gm, source_clock_identity=src,
        steps_removed=(len(path) - 1 if steps is None else steps),
        path_trace=path,
    )


class ReviewRegistryTests(unittest.TestCase):
    def setUp(self):
        self.t0 = time.monotonic()
        self.registry = ReviewRegistry()
        self.trackers = {}
        for pid, src in (("A", SRC_A), ("B", SRC_B)):
            tr = PathTracker(pid, "127.0.0.1", 33000 + ord(pid))
            tr.add_record_listener(make_tracker_listener(self.registry, pid))
            self.trackers[pid] = tr
        self._src = {"A": ("127.0.0.1", 32101), "B": ("127.0.0.1", 32102)}
        self._srcid = {"A": SRC_A, "B": SRC_B}

    def _feed(self, pid, seq, path, off, *, steps=None, no_tlv=False):
        tr = self.trackers[pid]
        if no_tlv:
            pkt = build_announce(sequence_id=seq, grandmaster_identity=GM,
                                 source_clock_identity=self._srcid[pid])
        else:
            pkt = _pkt(seq, path, src=self._srcid[pid], steps=steps)
        tr.handle_datagram(pkt, self._src[pid], now_mono=self.t0 + off,
                           now_wall=f"w{off}")

    def _precheck(self, bind_paths, off=1.0, validity=3.0):
        return self.registry.create_review(
            target_clock=BC3, validity_s=validity,
            precheck_mono=self.t0 + off, precheck_snapshot={"demo": True},
            records={pid: self.trackers[pid].last_record for pid in bind_paths},
            bind_paths=bind_paths,
        )

    def test_healthy_binding_allows_verify(self):
        self._feed("A", 1, PATH_A1, 0.5)
        self._feed("A", 2, PATH_A1, 1.0)
        review = self._precheck(["A"])
        self.assertTrue(review.review_id.startswith("RV-"))
        out = self.registry.verify(review.review_id, self.t0 + 2.0)
        self.assertEqual(out["verdict"], "ALLOW_DECOMMISSION")
        self.assertTrue(out["allowed"])
        self.assertEqual(out["healthy_bound_paths"], ["A"])

    def test_reroute_disqualifies_and_recheck_required(self):
        self._feed("A", 1, PATH_A1, 0.5)
        review = self._precheck(["A"])
        # 改道：同一主钟 GM，路径变成经过 BC3
        self._feed("A", 2, PATH_A2, 1.5, steps=3)
        state = review.bound_links["A"]
        self.assertTrue(state.disqualified)
        self.assertEqual(state.disqualify_code, "path_rerouted")
        out = self.registry.verify(review.review_id, self.t0 + 1.8)
        self.assertEqual(out["verdict"], "RECHECK_REQUIRED")
        self.assertFalse(out["allowed"])
        self.assertEqual(out["links"]["A"]["status"], "DISQUALIFIED")

        # 即使改回原路径，旧编号也不能恢复
        self._feed("A", 3, PATH_A1, 2.0)
        out2 = self.registry.verify(review.review_id, self.t0 + 2.2)
        self.assertEqual(out2["verdict"], "RECHECK_REQUIRED")
        self.assertTrue(out2["links"]["A"]["status"] == "DISQUALIFIED")

    def test_announce_gap_disqualifies_even_after_recovery(self):
        self._feed("A", 1, PATH_A1, 0.5)
        review = self._precheck(["A"], validity=2.0)
        # 2.5s 没有新通告 -> 断档（TTL=2s）
        self.registry.sweep_gaps(self.t0 + 3.5)
        self.assertTrue(review.bound_links["A"].disqualified)
        self.assertEqual(review.bound_links["A"].disqualify_code, "announce_gap")
        # 恢复发报
        self._feed("A", 2, PATH_A1, 3.8)
        out = self.registry.verify(review.review_id, self.t0 + 4.0)
        self.assertEqual(out["verdict"], "RECHECK_REQUIRED")

    def test_gap_caught_at_event_arrival_without_sweep(self):
        # 断档后恢复的通告先于任何 sweep 到达：监听器入口即应识别断档并永久失效
        self._feed("A", 1, PATH_A1, 0.5)
        review = self._precheck(["A"], validity=2.0)
        self._feed("A", 2, PATH_A1, 4.0)   # 间隔 3.5s > TTL 2s，期间无 sweep
        self.assertTrue(review.bound_links["A"].disqualified)
        self.assertEqual(review.bound_links["A"].disqualify_code, "announce_gap")
        out = self.registry.verify(review.review_id, self.t0 + 4.2)
        self.assertEqual(out["verdict"], "RECHECK_REQUIRED")
        # 之后的连续通告也不能洗白
        self._feed("A", 3, PATH_A1, 4.5)
        self.assertEqual(
            self.registry.verify(review.review_id, self.t0 + 4.7)["verdict"],
            "RECHECK_REQUIRED")

    def test_new_announce_without_path_trace_disqualifies(self):
        self._feed("A", 1, PATH_A1, 0.5)
        review = self._precheck(["A"])
        self._feed("A", 2, PATH_A1, 1.0, no_tlv=True)
        self.assertTrue(review.bound_links["A"].disqualified)
        self.assertEqual(review.bound_links["A"].disqualify_code,
                         "new_announce_without_path_trace")

    def test_one_bound_link_healthy_still_allows(self):
        # 两路都绕开并绑定；A 改道失效，B 保持 -> 仍放行
        self._feed("A", 1, PATH_A1, 0.5)
        self._feed("B", 1, [GM, BC4, SRC_B], 0.5)
        review = self._precheck(["A", "B"])
        self._feed("A", 2, PATH_A2, 1.2, steps=3)
        out = self.registry.verify(review.review_id, self.t0 + 1.5)
        self.assertEqual(out["verdict"], "ALLOW_DECOMMISSION")
        self.assertEqual(out["healthy_bound_paths"], ["B"])
        self.assertEqual(out["links"]["A"]["status"], "DISQUALIFIED")
        self.assertEqual(out["links"]["B"]["status"], "CONTINUOUS_VALID_UNCHANGED")

    def test_unknown_review_id_raises(self):
        with self.assertRaises(KeyError):
            self.registry.verify("RV-NOPE", self.t0)

    def test_list_and_get_review(self):
        self._feed("A", 1, PATH_A1, 0.5)
        review = self._precheck(["A"])
        listing = self.registry.list_reviews()
        self.assertEqual(len(listing), 1)
        self.assertEqual(listing[0]["review_id"], review.review_id)
        self.assertEqual(self.registry.get(review.review_id).target_clock_identity, BC3)
        self.assertIsNone(self.registry.get("RV-MISSING"))

    def test_path_unchanged_but_new_sequence_keeps_binding_valid(self):
        self._feed("A", 1, PATH_A1, 0.5)
        review = self._precheck(["A"], validity=5.0)
        for seq, off in ((2, 1.0), (3, 1.5), (4, 2.0)):
            self._feed("A", seq, PATH_A1, off)
        out = self.registry.verify(review.review_id, self.t0 + 2.2)
        self.assertEqual(out["verdict"], "ALLOW_DECOMMISSION")
        self.assertEqual(review.bound_links["A"].observed_event_count, 3)
        self.assertEqual(out["links"]["A"]["last_sequence_id"], 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)
