"""覆盖认定、分段、桶内匿名计数、扩围与披露布局控制。

规划阶段只产生决定（发布/抑制/补取/原因码），不直接发数据；
真正的计算、额度扣减与凭据签发在 engine 中按决定执行。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .model import (
    DataRequest,
    Grant,
    Material,
    MaterialStatus,
    Range,
    Reason,
    SegmentKey,
)


@dataclass
class CoveredPiece:
    """一台设备在一段区间内有连续、同版本、同代次的原始覆盖。"""

    span: Range
    key: SegmentKey
    record_ids: list[str]
    generation_recognized: bool


@dataclass
class Gap:
    """覆盖缺口。缺失部分只登记原因，绝不填成正常读数。"""

    span: Range
    reason: Reason


@dataclass
class DeviceCoverage:
    device: str
    authorized_span: Range | None
    pieces: list[CoveredPiece] = field(default_factory=list)
    gaps: list[Gap] = field(default_factory=list)


@dataclass
class BucketDecision:
    span: Range
    key: SegmentKey | None
    eligible_devices: list[str]
    record_ids: list[str]
    status: MaterialStatus
    reasons: list[Reason]
    widened_from: Range | None = None
    fallback_summary_id: str | None = None
    partial: bool = False


@dataclass
class PlanResult:
    decisions: list[BucketDecision]
    coverage: dict[str, DeviceCoverage]
    comparable_groups: dict[str, list[Range]]
    backfetchable: list[Range]
    purged: list[Range]


class DisclosureLedger:
    """同一用途、同一受领人的已发布布局；防止相邻/重叠发布推知受限设备。"""

    def __init__(self) -> None:
        # (use, recipient) -> {material_id: 已进入发布流程的区间}
        self._layouts: dict[tuple[str, str], dict[str, Range]] = {}

    def check(self, use: str, recipient: str, span: Range,
              material_id: str) -> Reason | None:
        """同区间但不同材料的再发布、以及重叠发布都可差分推知受限设备。"""
        for existing_id, existing in self._layouts.get((use, recipient), {}).items():
            if existing_id == material_id and existing == span:
                continue  # 同一材料的幂等重发
            if existing.overlaps(span):
                return Reason.INFERENCE_LAYOUT_CONFLICT
        return None

    def commit(self, use: str, recipient: str, span: Range,
               material_id: str) -> None:
        self._layouts.setdefault((use, recipient), {})[material_id] = span

    def rollback(self, use: str, recipient: str, span: Range,
                 material_id: str | None = None) -> None:
        layouts = self._layouts.get((use, recipient))
        if not layouts:
            return
        for mid, existing in list(layouts.items()):
            if existing == span and (material_id is None or mid == material_id):
                layouts.pop(mid, None)


class Planner:
    def __init__(self, directory, store) -> None:
        self.directory = directory
        self.store = store
        self._at = 0

    # ===================================================================
    # 单设备覆盖认定：授权、保留期、单位、转换版本、换探头/断连/采样档
    # ===================================================================
    def device_coverage(self, device: str, request: DataRequest,
                        grant: Grant, at: int) -> DeviceCoverage:
        authorized = grant.device_span(device, at)
        if authorized is None:
            return DeviceCoverage(device=device, authorized_span=None,
                                  gaps=[Gap(request.span, Reason.GRANT_REVOKED)])
        authorized = authorized.intersection(request.span) or authorized
        coverage = DeviceCoverage(device=device, authorized_span=authorized)
        if authorized is None:
            coverage.gaps.append(Gap(request.span, Reason.OUTSIDE_GRANT))
            return coverage

        # 授权边界之外的部分
        if request.span.start < authorized.start:
            coverage.gaps.append(Gap(
                Range(request.span.start, authorized.start), Reason.OUTSIDE_GRANT))
        if authorized.end < request.span.end:
            coverage.gaps.append(Gap(
                Range(authorized.end, request.span.end), Reason.GRANT_REVOKED))

        # 安装关系变更点（换探头必须分段）
        change_points = self.directory.installation_change_points(device, authorized)

        # 在授权区间内按时间顺序认定全部记录：保留期内的形成覆盖片段，
        # 已过保留期的形成“来不及补取”缺口，没有任何记录的区间只是普通缺口。
        cursor = authorized.start
        all_records = sorted(
            (record for record in self.store.records.values()
             if device in record.devices and record.span.overlaps(authorized)),
            key=lambda item: item.span.start)
        for record in all_records:
            overlap = record.span.intersection(authorized)
            if overlap is None:
                continue
            if overlap.start > cursor:
                self._mark_gap(coverage, Range(cursor, overlap.start),
                               change_points, [])
            if record.retained(at):
                key = self.store.key_of(record, device, overlap.start, self.directory)
                recognized = record.generation in self.directory.conversion
                self._append_piece(coverage, overlap, key,
                                   [record.record_id], recognized)
            else:
                coverage.gaps.append(Gap(overlap, Reason.RETENTION_ENDED))
            cursor = max(cursor, overlap.end)
        if cursor < authorized.end:
            self._mark_gap(coverage, Range(cursor, authorized.end),
                           change_points, [])
        return coverage
    def _mark_gap(self, coverage: DeviceCoverage, span: Range,
                  change_points: list[int], expired: list) -> None:
        """给缺口分类；多原因缺口按原因码分别登记，缺失绝不填成正常。"""
        if span.length <= 0:
            return
        reasons: list[Reason] = []
        if any(span.start <= point < span.end for point in change_points):
            reasons.append(Reason.PROBE_CHANGE)
        if any(record.span.overlaps(span) for record in expired):
            reasons.append(Reason.RETENTION_ENDED)
        if self.store.in_disconnect(span.start) or any(
                disconnect.overlaps(span)
                for disconnect in self.store.disconnects):
            reasons.append(Reason.DISCONNECT_GAP)
        if not reasons:
            reasons.append(Reason.NO_RAW_COVERAGE)
        for reason in reasons:
            coverage.gaps.append(Gap(span, reason))

    @staticmethod
    def _append_piece(coverage: DeviceCoverage, span: Range, key: SegmentKey,
                      record_ids: list[str], recognized: bool) -> None:
        if (coverage.pieces and coverage.pieces[-1].key == key
                and coverage.pieces[-1].span.end == span.start
                and coverage.pieces[-1].generation_recognized == recognized):
            last = coverage.pieces[-1]
            coverage.pieces[-1] = CoveredPiece(
                Range(last.span.start, span.end), key,
                last.record_ids + record_ids, recognized,
            )
        else:
            coverage.pieces.append(
                CoveredPiece(span, key, list(record_ids), recognized))

    # ===================================================================
    # 桶规划：网格、匿名计数阈值、扩围、获准摘要回退
    # ===================================================================
    def plan(self, request: DataRequest, grant: Grant,
             at: int, fixed_summaries: dict[str, Material] | None = None) -> PlanResult:
        fixed_summaries = fixed_summaries or {}
        self._at = at
        if request.granularity < self.directory.sample_every():
            return self._reject_all(request, grant, at, Reason.GRANULARITY_TOO_FINE)
        if not self.directory.stat_allowed(request.use, request.preferred_stat):
            return self._reject_all(request, grant, at, Reason.STAT_NOT_ALLOWED)

        coverages = {
            device: self.device_coverage(device, request, grant, at)
            for device in request.devices
        }
        decisions: list[BucketDecision] = []
        comparable: dict[str, list[Range]] = {}
        min_devices = self.directory.min_devices(request.use)

        for bucket in self._buckets(request.span, request.granularity):
            decision = self._decide_bucket(
                request, grant, bucket, coverages, min_devices, fixed_summaries, at)
            decisions.append(decision)
            if decision.status == MaterialStatus.READY and decision.key is not None:
                group = self._group_id(decision.key)
                comparable.setdefault(group, []).append(decision.span)

        backfetchable, purged = self._backfetch_windows(request, coverages, at)
        return PlanResult(
            decisions=decisions, coverage=coverages,
            comparable_groups=comparable,
            backfetchable=backfetchable, purged=purged,
        )

    def _decide_bucket(self, request: DataRequest, grant: Grant, bucket: Range,
                       coverages: dict[str, DeviceCoverage], min_devices: int,
                       fixed_summaries: dict[str, Material],
                       at: int) -> BucketDecision:
        groups = self._eligible_groups(bucket, coverages)
        partial = self._is_partial_bucket(bucket, coverages)
        if not groups:
            reasons = self._bucket_gap_reasons(bucket, coverages)
            return self._fallback_or_suppress(
                bucket, None, [], reasons, fixed_summaries, request, partial)

        # 每个可比较键分别认定；取满足匿名阈值的最大组发布
        last_widen_reason: Reason | None = None
        for key, members in sorted(groups.items(), key=lambda item: len(item[1]),
                                   reverse=True):
            devices, records = members
            if len(devices) >= min_devices:
                return BucketDecision(
                    span=bucket, key=key, eligible_devices=sorted(devices),
                    record_ids=sorted(records),
                    status=MaterialStatus.READY, reasons=[], partial=partial)
            widened, widen_reason = self._widen(
                request, grant, bucket, key, coverages, min_devices)
            if widened is not None:
                w_devices, w_records, w_span = widened
                return BucketDecision(
                    span=w_span, key=key, eligible_devices=sorted(w_devices),
                    record_ids=sorted(w_records),
                    status=MaterialStatus.READY, reasons=[],
                    widened_from=bucket, partial=partial)
            reasons = [Reason.TOO_FEW_DEVICES]
            if widen_reason is not None:
                reasons.append(widen_reason)
                last_widen_reason = widen_reason
            fallback = self._fallback_or_suppress(
                bucket, key, sorted(devices), reasons,
                fixed_summaries, request, partial)
            if fallback.status == MaterialStatus.READY:
                return fallback
        # 所有组都不足；保留扩围时遇到的授权边界原因
        leaders = max(groups.values(), key=lambda members: len(members[0]))
        final_reasons = [Reason.TOO_FEW_DEVICES]
        if last_widen_reason is not None:
            final_reasons.append(last_widen_reason)
        return self._fallback_or_suppress(
            bucket, None, sorted(leaders[0]),
            final_reasons, fixed_summaries, request, partial)

    @staticmethod
    def _is_partial_bucket(bucket: Range,
                          coverages: dict[str, DeviceCoverage]) -> bool:
        """任一授权设备在桶内只有部分覆盖（有片段相交但不整桶覆盖）。"""
        for coverage in coverages.values():
            if coverage.authorized_span is None:
                continue
            for piece in coverage.pieces:
                overlap = piece.span.intersection(bucket)
                if overlap is not None and overlap != bucket:
                    return True
        return False

    def _eligible_groups(self, bucket: Range,
                         coverages: dict[str, DeviceCoverage]
                         ) -> dict[SegmentKey, tuple[set[str], set[str]]]:
        """整桶被同键片段完整覆盖的设备才计入有效设备。

        只有部分覆盖的设备不计入，也不写进覆盖缺口（避免污染补取窗口）。
        """
        groups: dict[SegmentKey, tuple[set[str], set[str]]] = {}
        for device, coverage in coverages.items():
            if coverage.authorized_span is None:
                continue
            for piece in coverage.pieces:
                if piece.span.intersection(bucket) != bucket:
                    continue
                if not piece.generation_recognized:
                    coverage.gaps.append(Gap(bucket, Reason.GENERATION_NOT_ALLOWED))
                    continue
                devices, records = groups.setdefault(piece.key, (set(), set()))
                devices.add(device)
                records.update(piece.record_ids)
        return groups

    def _widen(self, request: DataRequest, grant: Grant, bucket: Range,
               key: SegmentKey, coverages: dict[str, DeviceCoverage],
               min_devices: int) -> tuple[tuple[list[str], list[str], Range] | None,
                                          Reason | None]:
        """在实际授权内逐步并入相邻桶，直到有效设备数达标。

        匿名计数允许把窗口内任一整桶片段的设备计入（只发布计数，不发布读数）；
        但合并窗口不得越过任何设备当前仍被授权覆盖的区间。
        """
        grid = self._buckets(request.span, request.granularity)
        index = next(i for i, item in enumerate(grid) if item == bucket)
        blocked_by_grant = False
        for radius in range(1, len(grid) + 1):
            lo = max(0, index - radius)
            hi = min(len(grid), index + radius + 1)
            window_parts = grid[lo:hi]
            window = Range(window_parts[0].start, window_parts[-1].end)
            # 扩围不得越过任何设备当前仍被授权覆盖的区间。
            # 这里直接以授权台账为准，而不是已被裁剪的覆盖片段：
            # 凡在窗口内有整桶片段的设备，授权必须完整覆盖整个合并窗口。
            window_blocked = False
            for device, coverage in coverages.items():
                has_piece = any(
                    piece.key == key and piece.generation_recognized
                    and any(piece.span.contains(part) for part in window_parts)
                    for piece in coverage.pieces)
                if not has_piece:
                    continue
                if not grant.covers(device, window, self._at):
                    window_blocked = True
                    blocked_by_grant = True
                    break
            if window_blocked:
                continue
            devices: set[str] = set()
            records: set[str] = set()
            for device, coverage in coverages.items():
                for piece in coverage.pieces:
                    if piece.key != key or not piece.generation_recognized:
                        continue
                    # 该设备在窗口内至少有一个整桶片段即可计入匿名计数
                    if any(piece.span.contains(part) for part in window_parts):
                        devices.add(device)
                        records.update(piece.record_ids)
            if len(devices) >= min_devices:
                return (sorted(devices), sorted(records), window), None
        return None, Reason.WIDEN_LIMITED_BY_GRANT if blocked_by_grant else None

    def _fallback_or_suppress(self, bucket: Range, key: SegmentKey | None,
                              devices: list[str], reasons: list[Reason],
                              fixed_summaries: dict[str, Material],
                              request: DataRequest, partial: bool) -> BucketDecision:
        """桶内有效设备不足时，只允许改用获准摘要，否则抑制。"""
        for summary_id, summary in fixed_summaries.items():
            if summary.request_id != request.request_id:
                continue
            if summary.span.contains(bucket) and summary.use == request.use:
                return BucketDecision(
                    span=bucket, key=key, eligible_devices=devices,
                    record_ids=list(summary.source_records),
                    status=MaterialStatus.READY, reasons=[],
                    fallback_summary_id=summary_id, partial=partial)
        return BucketDecision(
            span=bucket, key=key, eligible_devices=devices, record_ids=[],
            status=MaterialStatus.SUPPRESSED, reasons=reasons, partial=partial)

    # ===================================================================
    # 辅助
    # ===================================================================
    def _buckets(self, span: Range, granularity: int) -> list[Range]:
        buckets = []
        cursor = span.start
        while cursor < span.end:
            nxt = min(cursor + granularity, span.end)
            buckets.append(Range(cursor, nxt))
            cursor = nxt
        return buckets

    @staticmethod
    def _group_id(key: SegmentKey) -> str:
        return "|".join(key.as_dict().values())

    def _bucket_gap_reasons(self, bucket: Range,
                            coverages: dict[str, DeviceCoverage]) -> list[Reason]:
        reasons: list[Reason] = []
        for coverage in coverages.values():
            for gap in coverage.gaps:
                if gap.span.overlaps(bucket) and gap.reason not in reasons:
                    reasons.append(gap.reason)
        return reasons or [Reason.NO_RAW_COVERAGE]

    def _backfetch_windows(self, request: DataRequest,
                           coverages: dict[str, DeviceCoverage],
                           at: int) -> tuple[list[Range], list[Range]]:
        backfetchable: list[Range] = []
        purged: list[Range] = []
        for coverage in coverages.values():
            if coverage.authorized_span is None:
                continue
            for piece in coverage.pieces:
                # 仅当申请期望时刻未到，保留窗口内的覆盖才来得及补取
                if at < request.by:
                    backfetchable.append(piece.span)
            seen: list[Range] = []
            for gap in coverage.gaps:
                if gap.reason != Reason.RETENTION_ENDED:
                    continue
                # 同一缺口可能带多原因，按区间去重后再合并
                if not any(existing.overlaps(gap.span) for existing in seen):
                    seen.append(gap.span)
                    purged.append(gap.span)
        return self.store._merge(backfetchable), self.store._merge(purged)

    def _reject_all(self, request: DataRequest, grant: Grant, at: int,
                    reason: Reason) -> PlanResult:
        coverages = {
            device: DeviceCoverage(
                device=device,
                authorized_span=grant.device_span(device, at),
                gaps=[Gap(request.span, reason)])
            for device in request.devices
        }
        decisions = [
            BucketDecision(span=bucket, key=None, eligible_devices=[],
                           record_ids=[], status=MaterialStatus.SUPPRESSED,
                           reasons=[reason])
            for bucket in self._buckets(request.span, request.granularity)
        ]
        return PlanResult(decisions, coverages, {}, [], [])
