"""网关计算槽与上传额度管理。"""
from __future__ import annotations

from dataclasses import dataclass, field

from .model import Material, Reason


@dataclass
class CalcSlot:
    """单个计算槽：同一时刻只能处理一个材料。"""

    occupied_by: str | None = None
    free_at: int = 0

    def available(self, at: int) -> bool:
        return self.occupied_by is None or at >= self.free_at


class CalcScheduler:
    """计算资源：槽位有限、每个桶的计算时长由站点参数决定。"""

    def __init__(self, slots: int, seconds_per_bucket: int) -> None:
        self.slots = [CalcSlot() for _ in range(max(1, slots))]
        self.seconds_per_bucket = seconds_per_bucket
        self.ledger: list[dict] = []

    def earliest_slot(self, at: int) -> tuple[int, int]:
        """返回最早可用槽位与其空闲时刻。"""
        index, slot = min(enumerate(self.slots), key=lambda item: item[1].free_at)
        return index, max(at, slot.free_at)

    def try_reserve(self, material: Material, at: int,
                    deadline: int) -> tuple[int | None, Reason | None]:
        """尝试预约计算；超过申请期望时刻则拒绝并给出原因。"""
        index, start = self.earliest_slot(at)
        finish = start + material.calc_seconds
        if finish > deadline:
            self.ledger.append({
                "at": at, "material": material.material_id,
                "reason": Reason.CALC_QUOTA_EXCEEDED, "finish": finish,
                "deadline": deadline,
            })
            return None, Reason.CALC_QUOTA_EXCEEDED
        self.slots[index].occupied_by = material.material_id
        self.slots[index].free_at = finish
        self.ledger.append({
            "at": start, "material": material.material_id, "slot": index,
            "finish": finish, "action": "reserve",
        })
        return finish, None

    def explain(self) -> list[dict]:
        return list(self.ledger)


@dataclass
class UploadMeter:
    """现场网关累计上传额度；只对真正完成交接的字节计费。"""

    budget: int
    used: int = 0
    reserved: dict[str, int] = field(default_factory=dict)
    ledger: list[dict] = field(default_factory=list)

    @property
    def remaining(self) -> int:
        return self.budget - self.used - sum(self.reserved.values())

    def reserve(self, material: Material) -> tuple[bool, Reason | None]:
        if material.material_id in self.reserved:
            return True, None
        if self.remaining < material.bytes_cost:
            self.ledger.append({
                "material": material.material_id,
                "reason": Reason.UPLOAD_QUOTA_EXCEEDED,
                "needed": material.bytes_cost, "remaining": self.remaining,
            })
            return False, Reason.UPLOAD_QUOTA_EXCEEDED
        self.reserved[material.material_id] = material.bytes_cost
        self.ledger.append({
            "material": material.material_id, "bytes": material.bytes_cost,
            "action": "reserve",
        })
        return True, None

    def refund(self, material: Material, reason: Reason) -> None:
        """未完成交接（断连、撤回、重判失效）必须退还预约。"""
        cost = self.reserved.pop(material.material_id, 0)
        if cost:
            self.ledger.append({
                "material": material.material_id, "bytes": cost,
                "action": "refund", "reason": str(reason),
            })

    def explain(self) -> list[dict]:
        return list(self.ledger)
