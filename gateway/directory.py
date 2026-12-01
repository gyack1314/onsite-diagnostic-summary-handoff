"""站点目录：设备、授权、安装关系、转换版本与用途策略。"""
from __future__ import annotations

import json
from pathlib import Path

from .model import Grant, Range, Reason, Revocation, SegmentKey, StatKind


class Directory:
    """从 ``site.json`` 装载的本地授权目录。"""

    def __init__(self, site_config: dict) -> None:
        self.config = site_config
        self.nodes: dict[str, dict] = site_config["nodes"]
        self.edge = site_config["edge"]
        self.policies = site_config["policies"]
        self.conversion: dict[str, dict] = site_config["conversion"]
        self.vendors: dict[str, list[str]] = site_config["vendors"]
        self.aggregation = site_config["aggregation"]
        self.probe_initial: dict[str, str] = site_config["probe_initial"]
        # 安装关系时间线：device -> [(actual, generation)]，按 actual 升序
        self.bind_timeline: dict[str, list[tuple[int, str]]] = {
            device: [(0, generation)] for device, generation in self.probe_initial.items()
        }
        self.grants: dict[str, Grant] = {}

    # ---- 装载 ----------------------------------------------------------
    @classmethod
    def load(cls, path: str | Path) -> "Directory":
        with Path(path).open(encoding="utf-8") as handle:
            return cls(json.load(handle))

    # ---- 安装关系 -------------------------------------------------------
    def apply_bind(self, device: str, generation: str, actual: int) -> None:
        """登记/更正安装关系。同一实际时刻的代次报告视为更正。"""
        timeline = self.bind_timeline.setdefault(device, [])
        timeline = [item for item in timeline if item[0] != actual]
        timeline.append((actual, generation))
        timeline.sort()
        self.bind_timeline[device] = timeline

    def probe_at(self, device: str, at: int) -> str | None:
        """设备在现场时刻 ``at`` 的探头代次（按已收到的更正报告认定）。"""
        timeline = self.bind_timeline.get(device)
        if not timeline:
            return None
        current = None
        for actual, generation in timeline:
            if actual <= at:
                current = generation
            else:
                break
        return current

    def installation_change_points(self, device: str, span: Range) -> list[int]:
        timeline = self.bind_timeline.get(device, [])
        return [actual for actual, _ in timeline if span.start < actual < span.end]

    def units_of(self, device: str) -> str:
        return self.nodes[device]["units"]

    # ---- 授权 -----------------------------------------------------------
    def add_grant(self, grant: Grant) -> None:
        self.grants[grant.grant_id] = grant

    def revoke(self, grant_id: str, device: str, start: int, at: int) -> None:
        grant = self.grants[grant_id]
        grant.revocations.append(Revocation(device=device, start=start, at=at))

    def active_grant(self, use: str, devices: list[str], span: Range,
                     at: int) -> tuple[Grant | None, Reason | None]:
        """找到覆盖申请设备范围与故障时段、且在 ``at`` 仍有效的授权。"""
        candidates = [g for g in self.grants.values() if g.use == use]
        for grant in candidates:
            if grant.is_expired(at):
                continue
            if not all(device in grant.devices for device in devices):
                continue
            if not all(grant.covers(device, span, at) for device in devices):
                continue
            return grant, None
        # 给出最贴切的拒绝原因；没有有效授权时必须返回 None
        if not any(g.use == use for g in self.grants.values()):
            return None, Reason.NO_GRANT_FOR_USE
        for grant in candidates:
            if grant.is_expired(at):
                return None, Reason.GRANT_EXPIRED
        return None, Reason.OUTSIDE_GRANT

    # ---- 用途策略 -------------------------------------------------------
    def policy_for(self, use: str) -> dict:
        return self.policies[use]

    def min_devices(self, use: str) -> int:
        return self.policies[use]["min_devices"]

    def stat_allowed(self, use: str, stat: StatKind) -> bool:
        allowed = set(self.policies[use]["allowed"])
        if stat == StatKind.COUNT:
            # 匿名计数是 histogram 的合成实现形式
            return StatKind.HISTOGRAM in allowed
        return stat in allowed

    def requester_allowed(self, use: str, requester: str) -> bool:
        return requester in self.vendors.get(use, [])

    # ---- 转换版本 -------------------------------------------------------
    def gain(self, generation: str) -> float:
        return float(self.conversion[generation]["gain"])

    def normalize(self, value: float, generation: str) -> float:
        """按记录实际捕获版本做单位/增益认定，统一换算到目录基准单位。"""
        return value / self.gain(generation)

    def segment_key(self, device: str, generation: str, at: int,
                    sample_profile: str) -> SegmentKey:
        return SegmentKey(
            units=self.units_of(device),
            conversion=generation,
            probe_generation=self.probe_at(device, at) or generation,
            sample_profile=sample_profile,
        )
    # ---- 网关参数 -------------------------------------------------------
    @property
    def calc_seconds_per_bucket(self) -> int:
        return int(self.aggregation["calc_seconds_per_bucket"])

    @property
    def upload_budget(self) -> int:
        return int(self.edge["upload_bytes"])

    @property
    def calc_slots(self) -> int:
        return int(self.edge["calc_slots"])

    def byte_cost(self, stat: StatKind) -> int:
        examples = self.aggregation["output_examples"]
        if stat in (StatKind.HISTOGRAM, StatKind.COUNT):
            return int(examples["histogram_bytes"])
        return int(examples["score_bytes"])

    def sample_every(self) -> int:
        return int(self.config["waveform_format"]["sample_every_s"])
