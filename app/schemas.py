"""FastAPI 请求/响应模型（响应主体多为证据字典，这里只约束入参与关键枚举）。"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from .ptp import parse_clock_identity

EvidenceMode = Literal["auto", "collected", "fresh"]


class AcceptanceRequest(BaseModel):
    """冗余验收请求。

    - stable_duration_s：稳定观察时长 D——两路必须在连续 D 秒窗口内同域、持续有效、
      各自 grandmasterIdentity 不变；
    - wait_timeout_s：等待时限 W——从本次请求（或自动模式转 fresh 的时刻）起，
      最多等待多久凑出合格窗口；
    - mode：
        auto（默认）先用服务启动以来“已采集且延续至今”的证据即时判定；
        不满足再从本次请求起观察；
        collected：只评估当前最近 D 秒的已采集窗口，立即返回；
        fresh：只使用本次请求之后到达的证据，在 W 内等待完整 D 秒稳定窗口。
    """

    stable_duration_s: float = Field(
        5.0, gt=0.0, le=120.0,
        description="稳定观察时长 D（秒）：观察窗长度，要求窗内全程同域/有效/主钟不变",
        examples=[5.0],
    )
    wait_timeout_s: float = Field(
        20.0, gt=0.0, le=300.0,
        description="等待时限 W（秒）：为凑出 D 秒稳定窗口最多等待的时间",
        examples=[20.0],
    )
    mode: EvidenceMode = Field(
        "auto",
        description="证据来源：auto=优先历史已采集证据，否则本次起观察；collected=仅历史；fresh=仅本次起",
    )
    validity_s: Optional[float] = Field(
        None, gt=0.1, le=120.0,
        description="本次验收临时使用的通告有效期（秒）；留空用服务配置 ANNOUNCE_VALIDITY_S / PUT /api/settings",
        examples=[3.0],
    )
    expected_domain: Optional[int] = Field(
        None, ge=0, le=255,
        description="可选：要求两路共同处于的 PTP domainNumber；不填只要求两路彼此同域",
        examples=[0],
    )
    poll_interval_s: float = Field(
        0.2, gt=0.05, le=2.0,
        description="等待期间的轮询间隔（秒）",
    )

    @model_validator(mode="after")
    def _check_duration_fits_timeout(self) -> "AcceptanceRequest":
        if self.mode == "fresh" and self.stable_duration_s > self.wait_timeout_s + 1e-9:
            raise ValueError(
                "fresh 模式下等待时限 wait_timeout_s 必须不小于稳定观察时长 stable_duration_s"
            )
        return self


class SettingsUpdate(BaseModel):
    announce_validity_s: float = Field(
        ..., gt=0.2, le=120.0,
        description="通告有效期（秒）：超过该时长没有更新序号 Announce 即判失效",
        examples=[3.0],
    )


class DemoModeRequest(BaseModel):
    mode: Literal["running", "paused", "holding", "dropping"] = Field(
        ..., description="running=正常周期发报；paused=暂停发报；holding=暂扣(排队不发,可flush)；dropping=丢弃"
    )


class DemoPauseRequest(BaseModel):
    paused: bool = Field(..., description="true=暂停发报；false=恢复")


class DemoGrandmasterRequest(BaseModel):
    identity: Optional[str] = Field(
        None,
        description="新的 grandmasterIdentity，如 00:11:22:33:44:55:66:09；留空则只改质量字段",
        examples=["00:11:22:33:44:55:66:09"],
    )
    priority1: Optional[int] = Field(None, ge=0, le=255)
    priority2: Optional[int] = Field(None, ge=0, le=255)
    clock_class: Optional[int] = Field(None, ge=0, le=255)
    clock_accuracy: Optional[int] = Field(None, ge=0, le=255)
    time_source: Optional[int] = Field(None, ge=0, le=255)


class DemoReplayRequest(BaseModel):
    sequence: Optional[int] = Field(
        None, ge=0, le=65535,
        description="要注入的 sequenceId；默认 1（必然旧于当前序号）。传当前最新序号=同源重发",
        examples=[1],
    )
    delay_s: float = Field(
        0.0, ge=0.0, le=30.0,
        description="延迟多少秒后从同一源端口发出（模拟旧报文晚到）",
    )
    grandmaster_identity: Optional[str] = Field(
        None, description="可选：重放报文携带的 GM（默认沿用当前 GM，以单独验证序号防护）"
    )


# ------------------------------------------------------------------ 停钟预检
def _validate_clock_identity(text: str) -> str:
    """复用线格式解析器校验 ClockIdentity，非法时抛 pydantic 可识别的 ValueError。"""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("ClockIdentity 不能为空")
    try:
        raw = parse_clock_identity(text)
    except ValueError as exc:
        raise ValueError(f"ClockIdentity 非法：{text!r}（{exc}）") from exc
    return ":".join(f"{b:02x}" for b in raw)


class DecommissionPrecheckRequest(BaseModel):
    """停钟预检请求：填写待停边界钟的 ClockIdentity。"""

    target_clock_identity: str = Field(
        ...,
        description="待停用边界钟的 ClockIdentity（8 字节，冒号/十六进制均可）",
        examples=["00:11:22:33:44:55:66:03"],
    )
    bind_paths: Optional[list[Literal["A", "B"]]] = Field(
        None,
        description=(
            "可选：预检通过后要绑定到复核编号的绕开链路；不填则自动绑定全部绕开链路。"
            "只能从裁决为 BYPASSES 的链路中选择，至少一路。"
        ),
        examples=[["A", "B"]],
    )
    validity_s: Optional[float] = Field(
        None, gt=0.1, le=120.0,
        description="本次预检及后续复核锁定的通告有效期（秒）；留空用服务当前配置",
        examples=[3.0],
    )

    @field_validator("target_clock_identity")
    @classmethod
    def _check_target(cls, v: str) -> str:
        return _validate_clock_identity(v)

    @field_validator("bind_paths")
    @classmethod
    def _dedup_bind(cls, v: Optional[list[str]]) -> Optional[list[str]]:
        if v is None:
            return None
        if not v:
            raise ValueError("bind_paths 至少包含一路")
        return sorted(set(v))


class DecommissionVerifyRequest(BaseModel):
    """检修前凭复核编号复核。"""

    review_id: str = Field(
        ..., min_length=3, max_length=64,
        description="停钟预检通过后发放的复核编号（形如 RV-XXXXXXXXXXXX）",
        examples=["RV-1A2B3C4D5E6F"],
    )


class DemoPathTraceRequest(BaseModel):
    """样例端设置 Path Trace（下一条 Announce 立即携带并立即触发）。"""

    path_trace: list[str] = Field(
        ..., min_length=1, max_length=16,
        description=(
            "有序 ClockIdentity 列表（主钟 -> … -> 本发送钟）；"
            "首节点应等于主钟、尾节点应等于发送钟，节点数应等于 stepsRemoved+1"
        ),
        examples=[["00:11:22:33:44:55:66:01",
                   "00:11:22:33:44:55:66:02",
                   "00:11:22:33:44:55:66:11"]],
    )
    steps_removed: Optional[int] = Field(
        None, ge=0, le=65535,
        description="可选：显式指定 stepsRemoved；不填按 len(path_trace)-1 自动设置",
    )

    @field_validator("path_trace")
    @classmethod
    def _check_path(cls, v: list[str]) -> list[str]:
        return [_validate_clock_identity(x) for x in v]


class DemoClearPathTraceRequest(BaseModel):
    """样例端清除 Path Trace（之后发送不带 TLV 的 64 字节 Announce）。"""

    clear: bool = Field(True, description="true=清除 Path Trace TLV")
