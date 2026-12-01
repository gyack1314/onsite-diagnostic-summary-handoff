"""领域模型。

时间一律为整数秒，区间统一采用左闭右开 ``[start, end)``。
对外材料不包含设备标识，设备标识只留在本地证据中。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class StatKind(StrEnum):
    """对外统计形态。"""

    HISTOGRAM = "histogram"
    SCORE = "score"
    COUNT = "count"  # 合成策略：原始值匿名化后的分桶计数


class RequestStatus(StrEnum):
    """远程取数申请的状态。"""

    SUBMITTED = "submitted"          # 已登记，等待现场许可
    LICENSED = "licensed"            # 现场许可成立，但尚未发出
    PLANNING = "planning"            # 正在评估覆盖与额度
    READY = "ready"                  # 至少一段可交付
    PARTIAL = "partial"              # 只交付了一部分，其余被抑制或留待补取
    DELIVERED = "delivered"          # 可交付部分已全部实收
    SUPPRESSED = "suppressed"        # 没有任何可对外材料
    EXPIRED = "expired"              # 超过申请要求时刻仍未完成
    TRANSFERRED = "transferred"      # 工单已转给另一受领人，原凭据停止使用


class MaterialStatus(StrEnum):
    """单段材料的状态。"""

    PLANNED = "planned"              # 已规划，未进入计算
    LICENSED = "licensed"            # 许可成立，尚未传出
    COMPUTING = "computing"          # 占用计算槽
    READY = "ready"                  # 已生成，等待发送
    SENT = "sent"                    # 已发出，等待受领人实收确认
    RECEIVED = "received"            # 已完成交接
    SUPPRESSED = "suppressed"        # 桶内有效设备不足等，不予发布
    VOID = "void"                    # 授权收窄/安装更正后重判失效
    PURGED = "purged"                # 波形保留期结束，无法再补算
    UPLOAD_FAILED = "upload_failed"  # 断连等导致上传未确认


class Reason(StrEnum):
    """所有拒绝、抑制与缺口的具体原因，维护员可逐条查询。"""

    OUTSIDE_GRANT = "outside_grant"                 # 超出实际授权范围
    GRANT_EXPIRED = "grant_expired"                 # 现场授权已过期
    NO_GRANT_FOR_USE = "no_grant_for_use"           # 用途与授权不匹配
    RETENTION_ENDED = "retention_ended"             # 波形保留窗口结束
    NO_RAW_COVERAGE = "no_raw_coverage"             # 区间内没有原始记录
    PARTIAL_BUCKET = "partial_bucket"               # 桶仅被部分覆盖，缺失不补齐
    PROBE_CHANGE = "probe_change"                   # 换探头，必须分段
    DISCONNECT_GAP = "disconnect_gap"               # 断连缺口，不填成正常
    SAMPLE_PROFILE_CHANGE = "sample_profile_change"  # 采样档变化，必须分段
    GENERATION_NOT_ALLOWED = "generation_not_allowed"  # 转换/采样版本不允许
    UNIT_MISMATCH = "unit_mismatch"                 # 单位认定不一致
    TOO_FEW_DEVICES = "too_few_devices"             # 桶内有效设备少于最小匿名数
    WIDEN_LIMITED_BY_GRANT = "widen_limited_by_grant"  # 扩围被授权边界挡住
    INFERENCE_LAYOUT_CONFLICT = "inference_layout_conflict"  # 相邻/重叠发布可推知受限设备
    CALC_QUOTA_EXCEEDED = "calc_quota_exceeded"     # 计算槽或计算时长超额
    UPLOAD_QUOTA_EXCEEDED = "upload_quota_exceeded"  # 上传额度超额
    UPLOAD_NOT_CONFIRMED = "upload_not_confirmed"   # 发出但没有实收确认
    GRANT_REVOKED = "grant_revoked"                 # 授权被部分收回
    INSTALLATION_CORRECTED = "installation_corrected"  # 安装关系被更正
    REQUEST_EXPIRED = "request_expired"             # 超过申请中的 by 时刻
    REQUESTER_NOT_ALLOWED = "requester_not_allowed"  # 厂商不在该用途的受领名单
    STAT_NOT_ALLOWED = "stat_not_allowed"           # 用途策略不允许该统计形态
    GRANULARITY_TOO_FINE = "granularity_too_fine"   # 粒度细于采样档
    CREDENTIAL_PURPOSE_MISMATCH = "credential_purpose_mismatch"  # 凭据用途/对象不符
    UNKNOWN_EVENT_KIND = "unknown_event_kind"  # 无法识别的消息分类


@dataclass(frozen=True)
class Range:
    """左闭右开的整数秒区间。"""

    start: int
    end: int

    def __post_init__(self) -> None:
        if type(self.start) is not int or type(self.end) is not int:
            raise TypeError("区间端点必须为整数秒")
        if self.start > self.end:
            raise ValueError("区间起点不得晚于终点")

    @property
    def length(self) -> int:
        return self.end - self.start

    def overlaps(self, other: "Range") -> bool:
        return self.start < other.end and other.start < self.end

    def contains(self, other: "Range") -> bool:
        return self.start <= other.start and other.end <= self.end

    def intersection(self, other: "Range") -> "Range | None":
        lo, hi = max(self.start, other.start), min(self.end, other.end)
        return Range(lo, hi) if lo < hi else None

    def as_list(self) -> list[int]:
        return [self.start, self.end]

    @classmethod
    def from_list(cls, value: list[int]) -> "Range":
        return cls(value[0], value[1])


@dataclass(frozen=True)
class SegmentKey:
    """可比较性键：单位、转换版本、探头代次与采样档完全一致才可比较。"""

    units: str
    conversion: str
    probe_generation: str
    sample_profile: str

    def as_dict(self) -> dict[str, str]:
        return {
            "units": self.units,
            "conversion": self.conversion,
            "probe_generation": self.probe_generation,
            "sample_profile": self.sample_profile,
        }


@dataclass
class Revocation:
    """授权收窄：设备 ``device`` 自 ``start`` 起不再属于该授权。"""

    device: str
    start: int
    at: int  # 现场做出收回动作的时刻


@dataclass
class Grant:
    """现场授权。可被多次部分收回，收回只影响尚未传出的材料。"""

    grant_id: str
    use: str
    devices: list[str]
    span: Range
    expires: int
    revocations: list[Revocation] = field(default_factory=list)

    def device_span(self, device: str, at: int) -> Range | None:
        """设备在时刻 ``at`` 视角下仍被授权覆盖的区间（左闭右开）。

        收回起点落在区间内部则截断；落在（或早于）左边界则整段失效。
        """
        if device not in self.devices:
            return None
        span = self.span
        for rev in self.revocations:
            if rev.device != device or rev.at > at:
                continue
            if rev.start <= span.start:
                return None
            if rev.start < span.end:
                span = Range(span.start, min(span.end, rev.start))
        return span if span.length > 0 else None

    def covers(self, device: str, span: Range, at: int) -> bool:
        remaining = self.device_span(device, at)
        return remaining is not None and remaining.contains(span)

    def is_expired(self, at: int) -> bool:
        return at > self.expires


@dataclass
class RawRecord:
    """一条实际捕获的合成波形记录。

    ``captured_generation`` 是记录实际捕获时的采样/转换版本；断连补到的
    原始记录也按它本身的版本认定，而不是按到达网关的时刻。
    """

    record_id: str
    span: Range
    expires_at: int
    devices: list[str]
    generation: str
    probe_generation: dict[str, str]
    values: list  # 与 devices 对齐的快速统计读数；逐秒值在波形资料中
    waveform_id: str
    received_at: int
    backfilled: bool = False

    def retained(self, at: int) -> bool:
        return at < self.expires_at


@dataclass
class DataRequest:
    """远程取数申请：设备范围、故障时段、用途、粒度与期望完成时刻。"""

    request_id: str
    requester: str
    use: str
    granularity: int
    span: Range
    by: int
    devices: list[str]
    preferred_stat: StatKind = StatKind.HISTOGRAM
    status: RequestStatus = RequestStatus.SUBMITTED
    grant_id: str | None = None
    created_at: int = 0
    transferred_to: str | None = None
    transfer_effective: int | None = None


@dataclass
class Material:
    """一段可独立交付/抑制的材料（一个发布桶或一段固定摘要）。"""

    material_id: str
    request_id: str
    use: str
    recipient: str
    span: Range
    key: SegmentKey
    stat: StatKind
    status: MaterialStatus
    reason_codes: list[Reason] = field(default_factory=list)
    source_records: list[str] = field(default_factory=list)
    device_count: int = 0
    local_devices: list[str] = field(default_factory=list)  # 仅本地证据
    widened_from: Range | None = None
    payload: dict[str, Any] | None = None
    bytes_cost: int = 0
    calc_seconds: int = 0
    receipt_id: str | None = None
    computed_from_cache: bool = False
    prepared_event: str | None = None
    gap_reasons: list[Reason] = field(default_factory=list)
    comparable_group: str | None = None

    def is_open(self) -> bool:
        return self.status in {
            MaterialStatus.PLANNED,
            MaterialStatus.LICENSED,
            MaterialStatus.COMPUTING,
            MaterialStatus.READY,
            MaterialStatus.SENT,
        }


@dataclass
class Receipt:
    """数据交付凭据：按用途、对象和具体材料绑定，不可跨工单复用。"""

    receipt_id: str
    material_id: str
    request_id: str
    use: str
    recipient: str
    span: Range
    signature: str
    issued_at: int
    payload_hash: str
    session_provenance: list[dict[str, Any]]

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "material_id": self.material_id,
            "request_id": self.request_id,
            "use": self.use,
            "recipient": self.recipient,
            "range": self.span.as_list(),
            "issued_at": self.issued_at,
            "payload_hash": self.payload_hash,
            "signature": self.signature,
            "session_provenance": self.session_provenance,
        }


@dataclass
class AuditEvent:
    """只追加的审计台账条目。"""

    seq: int
    received_at: int
    source: str
    kind: str
    data: dict[str, Any]
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "received": self.received_at,
            "source": self.source,
            "kind": self.kind,
            "data": self.data,
            "note": self.note,
        }
