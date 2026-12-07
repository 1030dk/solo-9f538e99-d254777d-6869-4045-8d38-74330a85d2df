"""Path Trace TLV 线格式与停钟预检路径校验的单元测试。"""

import os
import struct
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.ptp import (  # noqa: E402
    ANNOUNCE_WIRE_LENGTH,
    TLV_TYPE_PATH_TRACE,
    build_announce,
    build_path_trace_tlv,
    parse_announce,
    parse_clock_identity,
    parse_tlvs,
)
from app.pathtrace import (  # noqa: E402
    R_DUPLICATE_NODE,
    R_HEAD_MISMATCH,
    R_NO_PATH_TRACE,
    R_STEPS_MISMATCH,
    R_TAIL_MISMATCH,
    R_TLV_ERROR,
    VERDICT_BYPASSES,
    VERDICT_INSUFFICIENT,
    VERDICT_PASSES_THROUGH,
    classify_latest,
    validate_path_trace,
)
from app.store import Record  # noqa: E402

GM = "00:11:22:33:44:55:66:01"
BC2 = "00:11:22:33:44:55:66:02"
BC3 = "00:11:22:33:44:55:66:03"
SRC_A = "00:11:22:33:44:55:66:11"
SRC_B = "00:11:22:33:44:55:66:12"


class PathTraceWireTests(unittest.TestCase):
    def test_build_and_parse_roundtrip(self):
        path = [GM, BC2, SRC_A]
        pkt = build_announce(sequence_id=5, grandmaster_identity=GM,
                             source_clock_identity=SRC_A,
                             steps_removed=2, path_trace=path)
        # 64 主体 + 4 TLV 头 + 3*8 value
        self.assertEqual(len(pkt), 64 + 4 + 24)
        self.assertEqual(struct.unpack_from(">H", pkt, 2)[0], len(pkt))
        self.assertEqual(struct.unpack_from(">H", pkt, 64)[0], TLV_TYPE_PATH_TRACE)
        self.assertEqual(struct.unpack_from(">H", pkt, 66)[0], 24)
        ann = parse_announce(pkt)
        self.assertEqual(ann.message_length, len(pkt))
        self.assertEqual(ann.tlv_count, 1)
        self.assertEqual(list(ann.path_trace), path)
        self.assertIsNone(ann.path_trace_error)

    def test_no_tlv_default_remains_64_bytes(self):
        pkt = build_announce(sequence_id=1)
        self.assertEqual(len(pkt), ANNOUNCE_WIRE_LENGTH)
        ann = parse_announce(pkt)
        self.assertIsNone(ann.path_trace)
        self.assertEqual(ann.tlv_count, 0)

    def test_tlv_helper_layout(self):
        tlv = build_path_trace_tlv([GM, SRC_A])
        self.assertEqual(struct.unpack_from(">HH", tlv, 0), (TLV_TYPE_PATH_TRACE, 16))
        self.assertEqual(tlv[4:12], parse_clock_identity(GM))

    def test_truncated_tlv_flagged_but_body_kept(self):
        good = build_announce(sequence_id=3, grandmaster_identity=GM,
                              source_clock_identity=SRC_A, steps_removed=1,
                              path_trace=[GM, SRC_A])
        # 截断最后 3 字节 -> TLV value 不完整
        truncated = good[:-3]
        ann = parse_announce(truncated)
        self.assertEqual(ann.sequence_id, 3)            # 主体仍解析成功
        self.assertEqual(ann.path_trace_error, "tlv_truncated")
        usable, reason, _ = validate_path_trace(ann)
        self.assertFalse(usable)
        self.assertEqual(reason, R_TLV_ERROR)

    def test_bad_path_trace_length_flagged(self):
        # 手工构造 value 长度 12（非 8 的倍数）的 PATH_TRACE TLV
        body = build_announce(sequence_id=4)
        tlv = struct.pack(">HH", TLV_TYPE_PATH_TRACE, 12) + b"\x00" * 12
        ann = parse_announce(body + tlv)
        self.assertEqual(ann.path_trace_error, "bad_path_trace_length")
        self.assertIsNone(ann.path_trace)

    def test_duplicate_path_trace_tlv_flagged(self):
        path = [GM, SRC_A]
        pkt = build_announce(sequence_id=6, grandmaster_identity=GM,
                             source_clock_identity=SRC_A, steps_removed=1,
                             path_trace=path)
        pkt2 = pkt + build_path_trace_tlv(path)
        ann = parse_announce(pkt2)
        self.assertEqual(ann.tlv_count, 2)
        self.assertEqual(ann.path_trace_error, "duplicate_path_trace_tlv")

    def test_unknown_tlv_type_skipped(self):
        body = build_announce(sequence_id=7, grandmaster_identity=GM,
                              source_clock_identity=SRC_A, steps_removed=1,
                              path_trace=[GM, SRC_A])
        unknown = struct.pack(">HH", 0x0009, 4) + b"\xde\xad\xbe\xef"
        ann = parse_announce(body + unknown)
        self.assertEqual(ann.tlv_count, 2)
        self.assertEqual(list(ann.path_trace), [GM, SRC_A])
        self.assertIsNone(ann.path_trace_error)

    def test_parse_tlvs_empty(self):
        path, err, count = parse_tlvs(b"", 0)
        self.assertIsNone(path)
        self.assertIsNone(err)
        self.assertEqual(count, 0)


def _record(path, *, gm=GM, src=SRC_A, steps=None, seq=10, tlv_error=None):
    pkt = build_announce(
        sequence_id=seq, grandmaster_identity=gm, source_clock_identity=src,
        steps_removed=(len(path) - 1 if steps is None and path else (steps or 0)),
        path_trace=path,
    )
    ann = parse_announce(pkt)
    if tlv_error:
        object.__setattr__(ann, "path_trace_error", tlv_error)
    return Record(recv_mono=1000.0, recv_wall="w", src_ip="127.0.0.1",
                  src_port=32101, announce=ann)


class PathValidationTests(unittest.TestCase):
    def test_valid_path_usable(self):
        rec = _record([GM, BC2, SRC_A], steps=2)
        ok, reason, path = validate_path_trace(rec.announce)
        self.assertTrue(ok)
        self.assertIsNone(reason)
        self.assertEqual(path, [GM, BC2, SRC_A])

    def test_missing_path_trace(self):
        pkt = build_announce(sequence_id=1, grandmaster_identity=GM,
                             source_clock_identity=SRC_A)
        ann = parse_announce(pkt)
        ok, reason, _ = validate_path_trace(ann)
        self.assertFalse(ok)
        self.assertEqual(reason, R_NO_PATH_TRACE)

    def test_head_must_match_grandmaster(self):
        rec = _record([BC2, GM, SRC_A], steps=2)  # 首节点不是 GM
        ok, reason, _ = validate_path_trace(rec.announce)
        self.assertFalse(ok)
        self.assertEqual(reason, R_HEAD_MISMATCH)

    def test_tail_must_match_source_clock(self):
        rec = _record([GM, BC2, BC3], src=SRC_A, steps=2)  # 尾节点 != 发送钟
        ok, reason, _ = validate_path_trace(rec.announce)
        self.assertFalse(ok)
        self.assertEqual(reason, R_TAIL_MISMATCH)

    def test_node_count_must_equal_steps_removed_plus_one(self):
        rec = _record([GM, BC2, SRC_A], steps=3)  # 3 节点但 stepsRemoved=3
        ok, reason, _ = validate_path_trace(rec.announce)
        self.assertFalse(ok)
        self.assertEqual(reason, R_STEPS_MISMATCH)

    def test_duplicate_node_cannot_testify(self):
        rec = _record([GM, BC2, GM, SRC_A], steps=3)
        ok, reason, _ = validate_path_trace(rec.announce)
        self.assertFalse(ok)
        self.assertEqual(reason, R_DUPLICATE_NODE)


class ClassifyLatestTests(unittest.TestCase):
    def test_bypasses_and_passes_through(self):
        rec_bypass = _record([GM, BC2, SRC_A], steps=2)
        r = classify_latest(rec_bypass, now_mono=1000.5, validity_s=3.0,
                            target_clock=BC3)
        self.assertEqual(r["verdict"], VERDICT_BYPASSES)
        self.assertTrue(r["usable"])

        r2 = classify_latest(rec_bypass, now_mono=1000.5, validity_s=3.0,
                             target_clock=BC2)
        self.assertEqual(r2["verdict"], VERDICT_PASSES_THROUGH)

    def test_expired_announce_is_insufficient(self):
        rec = _record([GM, SRC_A], steps=1)
        r = classify_latest(rec, now_mono=1005.0, validity_s=3.0, target_clock=BC3)
        self.assertEqual(r["verdict"], VERDICT_INSUFFICIENT)
        self.assertEqual(r["reason_code"], "announce_expired")

    def test_no_record_is_insufficient(self):
        r = classify_latest(None, now_mono=1000.0, validity_s=3.0,
                            target_clock=BC3)
        self.assertEqual(r["verdict"], VERDICT_INSUFFICIENT)
        self.assertEqual(r["reason_code"], "no_announce")

    def test_bad_path_is_insufficient_even_if_target_absent(self):
        rec = _record([BC2, SRC_A], steps=1)  # 首节点 != GM
        r = classify_latest(rec, now_mono=1000.1, validity_s=3.0,
                            target_clock=BC3)
        self.assertEqual(r["verdict"], VERDICT_INSUFFICIENT)
        self.assertEqual(r["reason_code"], R_HEAD_MISMATCH)


if __name__ == "__main__":
    unittest.main(verbosity=2)
