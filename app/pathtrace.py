"""
停钟预检与复核（基于两路最新有效 Announce 的 Path Trace TLV）。

两部分：

1. validate_path_trace —— 单条 Path Trace 证据校验：
   - 路径首尾必须与报文的 grandmasterIdentity（主钟）和 sourceClockIdentity（发送钟）一致；
   - 节点数必须等于 stepsRemoved + 1；
   - 出现重复节点的路径不能作证（环路/伪造痕迹）；
   - TLV 缺失或结构异常同样不能作证。
   校验通过后再按待停 ClockIdentity 给出 PASSES_THROUGH（经过）/ BYPASSES（绕开）裁决。

2. ReviewRegistry —— 复核编号注册表：
   预检绑定的每一路从预检时刻起持续在线跟踪：
     - 通告断档（超过预检时锁定的有效期没有新序号 Announce）；
     - 新通告缺 Path Trace 或 TLV 结构异常；
     - 改道（Path Trace 有序节点序列与绑定时不同）；
   任一发生即把该路永久标记为不可再用于该编号（恢复也不行）。
   复核时只要绑定的路径中仍有一路自预检起连续有效且未变更即放行。
"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .ptp import Announce
from .store import Record, iso_wall

# 逐路裁决
VERDICT_BYPASSES = "BYPASSES"                 # 路径证据有效且不经过待停钟 -> 可绕开
VERDICT_PASSES_THROUGH = "PASSES_THROUGH"     # 路径证据有效且经过待停钟
VERDICT_INSUFFICIENT = "INSUFFICIENT_EVIDENCE"  # 证据不足，不能作证

# 路径不能作证的原因码
R_NO_ANNOUNCE = "no_announce"
R_NOT_VALID = "announce_expired"
R_NO_PATH_TRACE = "missing_path_trace_tlv"
R_TLV_ERROR = "path_trace_tlv_error"
R_HEAD_MISMATCH = "path_head_not_grandmaster"
R_TAIL_MISMATCH = "path_tail_not_source_clock"
R_STEPS_MISMATCH = "path_length_steps_removed_mismatch"
R_DUPLICATE_NODE = "duplicate_node_in_path"


def validate_path_trace(announce: Announce) -> tuple[bool, Optional[str], Optional[list[str]]]:
    """
    校验一条 Announce 携带的 Path Trace 是否可作为证据。

    返回 (usable, reason_code, path_list)：usable 为 True 时 reason_code 为 None。
    """
    if announce.path_trace_error is not None:
        return False, R_TLV_ERROR, None
    path = list(announce.path_trace) if announce.path_trace else None
    if not path:
        return False, R_NO_PATH_TRACE, None
    if path[0] != announce.grandmaster_identity:
        return False, R_HEAD_MISMATCH, path
    if path[-1] != announce.source_clock_identity:
        return False, R_TAIL_MISMATCH, path
    if len(path) != announce.steps_removed + 1:
        return False, R_STEPS_MISMATCH, path
    if len(set(path)) != len(path):
        return False, R_DUPLICATE_NODE, path
    return True, None, path


def classify_latest(
    record: Optional[Record],
    now_mono: float,
    validity_s: float,
    target_clock: str,
) -> dict[str, Any]:
    """对一路“最新通告”做停钟预检裁决（证据不足 / 经过 / 绕开）。"""
    if record is None:
        return {
            "verdict": VERDICT_INSUFFICIENT,
            "usable": False,
            "reason_code": R_NO_ANNOUNCE,
            "reason": "该路从未收到可解析的 PTPv2 Announce",
            "path_trace": None,
        }
    ann = record.announce
    age = now_mono - record.recv_mono
    if age > validity_s:
        return {
            "verdict": VERDICT_INSUFFICIENT,
            "usable": False,
            "reason_code": R_NOT_VALID,
            "reason": f"最新通告已超过有效期 {validity_s:g}s（age={age:.3f}s），不能作为停钟预检证据",
            "path_trace": list(ann.path_trace) if ann.path_trace else None,
            "announce_age_s": round(age, 3),
        }
    usable, reason, path = validate_path_trace(ann)
    base: dict[str, Any] = {
        "announce_age_s": round(age, 3),
        "sequence_id": ann.sequence_id,
        "grandmaster_identity": ann.grandmaster_identity,
        "source_clock_identity": ann.source_clock_identity,
        "steps_removed": ann.steps_removed,
        "path_trace": path or (list(ann.path_trace) if ann.path_trace else None),
        "recv_wall": record.recv_wall,
    }
    if not usable:
        reason_text = {
            R_NO_PATH_TRACE: "最新有效 Announce 未携带 Path Trace TLV，无法还原授时路径",
            R_TLV_ERROR: f"Path Trace TLV 结构异常（{ann.path_trace_error}），不能作证",
            R_HEAD_MISMATCH: (
                f"路径首节点 {path[0] if path else '—'} 与报文主钟 "
                f"{ann.grandmaster_identity} 不一致"
            ),
            R_TAIL_MISMATCH: (
                f"路径尾节点 {path[-1] if path else '—'} 与发送钟 "
                f"{ann.source_clock_identity} 不一致"
            ),
            R_STEPS_MISMATCH: (
                f"路径节点数 {len(path) if path else 0} 不等于 stepsRemoved+1 "
                f"（{ann.steps_removed}+1={ann.steps_removed + 1}）"
            ),
            R_DUPLICATE_NODE: "路径中存在重复节点，疑似环路/重写，按规则不能作证",
        }.get(reason, "路径证据无效")
        return {**base, "verdict": VERDICT_INSUFFICIENT, "usable": False,
                "reason_code": reason, "reason": reason_text}
    assert path is not None
    verdict = VERDICT_PASSES_THROUGH if target_clock in path else VERDICT_BYPASSES
    return {
        **base,
        "verdict": verdict,
        "usable": True,
        "reason_code": None,
        "reason": (
            f"路径证据有效：{len(path)} 个节点，首={path[0]}（主钟），尾={path[-1]}（发送钟），"
            + (f"待停钟 {target_clock} 在路径上" if verdict == VERDICT_PASSES_THROUGH
               else f"待停钟 {target_clock} 不在路径上，存在可绕开的授时路径")
        ),
    }


# ------------------------------------------------------------------ 复核编号

@dataclass
class BoundLinkState:
    """一条被复核编号绑定的链路，自预检时刻起的连续跟踪状态。"""

    path: str
    bound_path_trace: list[str]
    bound_sequence_id: int
    precheck_mono: float
    precheck_wall: str
    last_fresh_mono: float
    last_sequence_id: int
    disqualified: bool = False
    disqualify_reason: Optional[str] = None
    disqualify_code: Optional[str] = None
    disqualify_wall: Optional[str] = None
    observed_event_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "bound_path_trace": list(self.bound_path_trace),
            "bound_sequence_id": self.bound_sequence_id,
            "precheck_wall": self.precheck_wall,
            "last_sequence_id": self.last_sequence_id,
            "observed_event_count_since_precheck": self.observed_event_count,
            "disqualified": self.disqualified,
            "disqualify_reason": self.disqualify_reason,
            "disqualify_code": self.disqualify_code,
            "disqualify_wall": self.disqualify_wall,
        }


@dataclass
class Review:
    review_id: str
    target_clock_identity: str
    validity_s: float
    created_mono: float
    created_wall: str
    bound_links: dict[str, BoundLinkState]
    precheck_snapshot: dict[str, Any]
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "review_id": self.review_id,
            "target_clock_identity": self.target_clock_identity,
            "validity_s_frozen": self.validity_s,
            "created_wall": self.created_wall,
            "bound_paths": sorted(self.bound_links.keys()),
            "bound_links": {pid: s.to_dict() for pid, s in self.bound_links.items()},
            "precheck": self.precheck_snapshot,
            "note": self.note,
        }


class ReviewRegistry:
    """复核编号内存注册表；同时作为 PathTracker 的事件观察者在线跟踪绑定链路。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._reviews: dict[str, Review] = {}

    # ---------------------------------------------------------- 编号生命周期
    def create_review(
        self,
        *,
        target_clock: str,
        validity_s: float,
        precheck_mono: float,
        precheck_snapshot: dict[str, Any],
        records: dict[str, Record],
        bind_paths: list[str],
    ) -> Review:
        review_id = "RV-" + uuid.uuid4().hex[:12].upper()
        bound: dict[str, BoundLinkState] = {}
        for pid in bind_paths:
            rec = records[pid]
            ann = rec.announce
            bound[pid] = BoundLinkState(
                path=pid,
                bound_path_trace=list(ann.path_trace or ()),
                bound_sequence_id=ann.sequence_id,
                precheck_mono=precheck_mono,
                precheck_wall=rec.recv_wall,
                last_fresh_mono=rec.recv_mono,
                last_sequence_id=ann.sequence_id,
                observed_event_count=0,
            )
        review = Review(
            review_id=review_id,
            target_clock_identity=target_clock,
            validity_s=float(validity_s),
            created_mono=precheck_mono,
            created_wall=iso_wall(precheck_mono),
            bound_links=bound,
            precheck_snapshot=precheck_snapshot,
        )
        with self._lock:
            self._reviews[review_id] = review
        return review

    def get(self, review_id: str) -> Optional[Review]:
        with self._lock:
            return self._reviews.get(review_id)

    def list_reviews(self) -> list[dict[str, Any]]:
        with self._lock:
            return [r.to_dict() for r in sorted(
                self._reviews.values(), key=lambda r: r.created_mono, reverse=True)]

    # ---------------------------------------------------------- 在线事件跟踪
    def on_accepted_record(self, path_id: str, record: Record) -> None:
        """PathTracker 接受一条新序号 Announce 后回调（在 tracker 锁外执行）。"""
        ann = record.announce
        with self._lock:
            for review in self._reviews.values():
                state = review.bound_links.get(path_id)
                if state is None or state.disqualified:
                    continue
                # 事件入口先查间隔：即使扫描线程尚未运行，只要相邻新序号通告之间
                # 曾出现超过锁定 TTL 的断档，该路也永久失效（恢复通告不能洗白）。
                gap = record.recv_mono - state.last_fresh_mono
                if gap > review.validity_s:
                    self._disqualify(
                        state, record,
                        code="announce_gap",
                        reason=(
                            f"链路 {path_id} 通告断档：本条 sequenceId={ann.sequence_id} "
                            f"距上一条新序号通告间隔 {gap:.3f}s，超过预检锁定的有效期 "
                            f"{review.validity_s:g}s；即使后续恢复也不能再用于本编号"
                        ),
                    )
                    continue
                state.observed_event_count += 1
                state.last_fresh_mono = record.recv_mono
                state.last_sequence_id = ann.sequence_id
                if ann.path_trace_error is not None or not ann.path_trace:
                    self._disqualify(
                        state, record,
                        code="new_announce_without_path_trace",
                        reason=(
                            f"链路 {path_id} 新通告 sequenceId={ann.sequence_id} "
                            f"缺少可用 Path Trace TLV"
                            + (f"（{ann.path_trace_error}）" if ann.path_trace_error else "")
                        ),
                    )
                elif list(ann.path_trace) != state.bound_path_trace:
                    self._disqualify(
                        state, record,
                        code="path_rerouted",
                        reason=(
                            f"链路 {path_id} 发生改道：新 Path Trace "
                            f"{list(ann.path_trace)} 与预检绑定路径 "
                            f"{state.bound_path_trace} 不一致"
                        ),
                    )

    def sweep_gaps(self, now_mono: float) -> None:
        """检测通告断档：绑定链路超过预检锁定有效期未收到新序号通告即永久失效。"""
        with self._lock:
            for review in self._reviews.values():
                for state in review.bound_links.values():
                    if state.disqualified:
                        continue
                    if now_mono - state.last_fresh_mono > review.validity_s:
                        self._disqualify(
                            state, None,
                            code="announce_gap",
                            reason=(
                                f"链路 {state.path} 通告断档：距上一条新序号通告已 "
                                f"{now_mono - state.last_fresh_mono:.3f}s，"
                                f"超过预检锁定的有效期 {review.validity_s:g}s；"
                                "即使后续恢复也不能再用于本编号"
                            ),
                            at_mono=now_mono,
                        )

    @staticmethod
    def _disqualify(
        state: BoundLinkState,
        record: Optional[Record],
        *,
        code: str,
        reason: str,
        at_mono: Optional[float] = None,
    ) -> None:
        state.disqualified = True
        state.disqualify_code = code
        state.disqualify_reason = reason
        state.disqualify_wall = iso_wall(at_mono if at_mono is not None
                                         else (record.recv_mono if record else None))

    # ---------------------------------------------------------- 复核
    def verify(self, review_id: str, now_mono: float) -> dict[str, Any]:
        self.sweep_gaps(now_mono)
        with self._lock:
            review = self._reviews.get(review_id)
            if review is None:
                raise KeyError(review_id)
            link_results: dict[str, dict[str, Any]] = {}
            healthy: list[str] = []
            for pid, state in review.bound_links.items():
                if not state.disqualified:
                    age = now_mono - state.last_fresh_mono
                    entry = {
                        "path": pid,
                        "status": "CONTINUOUS_VALID_UNCHANGED",
                        "bound_path_trace": list(state.bound_path_trace),
                        "last_sequence_id": state.last_sequence_id,
                        "announce_age_s": round(age, 3),
                        "within_validity": age <= review.validity_s,
                        "observed_event_count_since_precheck": state.observed_event_count,
                    }
                    if age <= review.validity_s:
                        healthy.append(pid)
                    else:
                        # sweep_gaps 应已标记；双保险
                        entry["status"] = "ANNOUNCE_GAP"
                else:
                    entry = {
                        "path": pid,
                        "status": "DISQUALIFIED",
                        "bound_path_trace": list(state.bound_path_trace),
                        "disqualify_code": state.disqualify_code,
                        "disqualify_reason": state.disqualify_reason,
                        "disqualify_wall": state.disqualify_wall,
                    }
                link_results[pid] = entry
            allowed = bool(healthy)
            return {
                "review_id": review.review_id,
                "target_clock_identity": review.target_clock_identity,
                "verified_wall": iso_wall(now_mono),
                "validity_s_frozen": review.validity_s,
                "precheck_wall": review.created_wall,
                "bound_paths": sorted(review.bound_links.keys()),
                "verdict": "ALLOW_DECOMMISSION" if allowed else "RECHECK_REQUIRED",
                "allowed": allowed,
                "healthy_bound_paths": healthy,
                "links": link_results,
                "conclusion": (
                    f"绑定链路 {', '.join(healthy)} 自预检起通告连续有效且 Path Trace 未变更，"
                    "可凭本编号执行停钟检修。"
                    if allowed else
                    "绑定的所有链路均已发生通告断档/缺路径/改道且不可恢复用于本编号，"
                    "请重新发起停钟预检。"
                ),
            }


def make_tracker_listener(registry: ReviewRegistry, path_id: str) -> Callable[[Record], None]:
    """生成给 PathTracker.add_record_listener 使用的回调。"""
    def _listener(record: Record) -> None:
        registry.on_accepted_record(path_id, record)
    return _listener
