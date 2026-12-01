"""联调引擎：按接收顺序复放事件，驱动现场网关与支持端状态机。"""
from __future__ import annotations

from dataclasses import dataclass, field

from .credentials import CredentialService
from .directory import Directory
from .model import (
    AuditEvent,
    DataRequest,
    Grant,
    Material,
    MaterialStatus,
    Range,
    RawRecord,
    Reason,
    Receipt,
    RequestStatus,
    StatKind,
)
from .planning import DisclosureLedger, Planner
from .quota import CalcScheduler, UploadMeter
from .waveforms import WaveformStore


@dataclass
class Violation:
    """复放消息与规则不符时的记录。"""

    at: int
    kind: str
    reason: Reason
    detail: dict = field(default_factory=dict)


class CoordinationEngine:
    def __init__(self, directory: Directory, store: WaveformStore,
                 secret: bytes = b"local-synthetic-secret") -> None:
        self.directory = directory
        self.store = store
        self.planner = Planner(directory, store)
        self.upload = UploadMeter(directory.upload_budget)
        self.calc = CalcScheduler(directory.calc_slots,
                                  directory.calc_seconds_per_bucket)
        self.credentials = CredentialService(secret)
        self.disclosure = DisclosureLedger()
        self.requests: dict[str, DataRequest] = {}
        self.materials: dict[str, Material] = {}
        self.receipts: dict[str, Receipt] = {}
        self.fixed_summaries: dict[str, Material] = {}
        self.audit: list[AuditEvent] = []
        self.violations: list[Violation] = []
        self._seq = 0
        self.now = 0
        self.connected = True
        self._cache: dict[tuple, dict] = {}

    # ===================================================================
    # 消息入口
    # ===================================================================
    def ingest(self, event: dict) -> None:
        received = event["received"]
        if received < self.now:
            raise ValueError("消息必须按 received 非递减顺序复放")
        self.now = received
        self._seq += 1
        self.audit.append(AuditEvent(
            seq=self._seq, received_at=received,
            source=event["source"], kind=event["kind"], data=event["data"]))
        handler = getattr(self, f"_on_{event['kind']}", None)
        if handler is None:
            self.violations.append(Violation(
                received, event["kind"], Reason.UNKNOWN_EVENT_KIND,
                {"detail": "未知消息分类"}))
            return
        handler(received, event["source"], event["data"])
        self._expire_requests(received)

    # ===================================================================
    # 设备与授权类消息
    # ===================================================================
    def _on_bind(self, at: int, source: str, data: dict) -> None:
        device, generation, actual = data["device"], data["generation"], data["actual"]
        previous = self.directory.probe_at(device, actual)
        self.directory.apply_bind(device, generation, actual)
        if previous is not None and previous != generation:
            # 现场更正安装关系：尚未传出的材料全部重判
            for request in self.requests.values():
                if request.status in (RequestStatus.DELIVERED, RequestStatus.TRANSFERRED,
                                      RequestStatus.EXPIRED, RequestStatus.SUPPRESSED):
                    continue
                self._replan(request, at, reason=Reason.INSTALLATION_CORRECTED)

    def _on_grant(self, at: int, source: str, data: dict) -> None:
        grant = Grant(
            grant_id=data["id"], use=data["kind"],
            devices=list(data["devices"]),
            span=Range.from_list(data["range"]),
            expires=data["expires"],
        )
        self.directory.add_grant(grant)
        # 授权可能让等待中的申请成立
        for request in self.requests.values():
            if request.status == RequestStatus.SUBMITTED:
                self._evaluate_request(request, at)

    def _on_revoke(self, at: int, source: str, data: dict) -> None:
        devices = data["devices"]
        if isinstance(devices, str):
            devices = [devices]
        for device in devices:
            self.directory.revoke(data["grant"], device, data["from"], at)
        # 收回一部分范围：尚未传出的材料重判，已交接记录保留
        for request in self.requests.values():
            if request.status in (RequestStatus.DELIVERED, RequestStatus.TRANSFERRED):
                continue
            if request.grant_id != data["grant"]:
                continue
            self._replan(request, at, reason=Reason.GRANT_REVOKED)

    def _on_raw(self, at: int, source: str, data: dict) -> None:
        record = RawRecord(
            record_id=data["id"], span=Range.from_list(data["range"]),
            expires_at=data["expires"], devices=list(data["devices"]),
            generation=data["generation"], values=list(data["values"]),
            probe_generation=dict(data["probe_generation"]),
            waveform_id=data["waveform"], received_at=at,
            backfilled=at > data["range"][1],
        )
        self.store.add_record(record)
        # 新到原始记录（含断连补到）按其实际捕获版本参与重判
        for request in self.requests.values():
            if request.status in (RequestStatus.DELIVERED, RequestStatus.TRANSFERRED,
                                  RequestStatus.EXPIRED):
                continue
            self._replan(request, at)

    def _on_disconnect(self, at: int, source: str, data: dict) -> None:
        self.connected = False
        # 断连窗口在 resume 时闭合；先登记起点
        self._disconnect_start = at

    def _on_resume(self, at: int, source: str, data: dict) -> None:
        start = getattr(self, "_disconnect_start", at)
        if start < at:
            self.store.mark_disconnect(Range(start, at))
        self.connected = True
        uploaded = set(data.get("uploaded", []))
        # 已发出但未在 uploaded 名单中的材料：上传未确认，退还额度
        for material in self.materials.values():
            if material.status != MaterialStatus.SENT:
                continue
            external_id = material.prepared_event or material.material_id
            if external_id not in uploaded:
                material.status = MaterialStatus.UPLOAD_FAILED
                material.reason_codes.append(Reason.UPLOAD_NOT_CONFIRMED)
                self.upload.refund(material, Reason.UPLOAD_NOT_CONFIRMED)
                self.disclosure.rollback(
                    material.use, material.recipient, material.span,
                    material.material_id)

    # ===================================================================
    # 申请与交接
    # ===================================================================
    def _on_request(self, at: int, source: str, data: dict) -> None:
        request = DataRequest(
            request_id=data["id"], requester=source, use=data["uses"],
            granularity=data["granularity"], span=Range.from_list(data["range"]),
            by=data["by"], devices=self._request_devices(data),
            preferred_stat=StatKind(data.get("stat", "histogram")),
            created_at=at,
        )
        self.requests[request.request_id] = request
        self._evaluate_request(request, at)

    def _request_devices(self, data: dict) -> list[str]:
        if "devices" in data:
            return list(data["devices"])
        # 缺省设备范围取该用途授权中的并集（合成目录全部设备）
        devices = set()
        for grant in self.directory.grants.values():
            if grant.use == data["uses"]:
                devices.update(grant.devices)
        return sorted(devices)

    def _evaluate_request(self, request: DataRequest, at: int) -> None:
        if not self.directory.requester_allowed(request.use, request.requester):
            request.status = RequestStatus.SUPPRESSED
            self._violation(at, "request", Reason.REQUESTER_NOT_ALLOWED,
                            {"request": request.request_id})
            return
        if not self.directory.stat_allowed(request.use, request.preferred_stat):
            request.status = RequestStatus.SUPPRESSED
            self._violation(at, "request", Reason.STAT_NOT_ALLOWED,
                            {"request": request.request_id,
                             "stat": str(request.preferred_stat)})
            return
        grant, reason = self.directory.active_grant(
            request.use, request.devices, request.span, at)
        if grant is None:
            request.status = RequestStatus.SUBMITTED
            return
        request.grant_id = grant.grant_id
        request.status = RequestStatus.LICENSED
        self._replan(request, at)

    def _on_handoff(self, at: int, source: str, data: dict) -> None:
        request = self.requests[data["request"]]
        effective = data["effective"]
        request.transferred_to = data["to"]
        request.transfer_effective = effective
        # 原受领人名下未传出的材料停止沿用，必须按新对象重新成立凭据
        for material in self.materials.values():
            if material.request_id != request.request_id:
                continue
            if material.status == MaterialStatus.RECEIVED:
                continue  # 已完成交接的记录保留
            previous = material.status
            material.status = MaterialStatus.VOID
            material.reason_codes.append(Reason.CREDENTIAL_PURPOSE_MISMATCH)
            self.upload.refund(material, Reason.CREDENTIAL_PURPOSE_MISMATCH)
            # 只有已进入披露布局（已发出/在途）的材料才需要撤销布局
            if previous in (MaterialStatus.READY, MaterialStatus.SENT):
                self.disclosure.rollback(
                    material.use, material.recipient, material.span,
                    material.material_id)
        request.status = RequestStatus.TRANSFERRED
        # 新厂商需以自己的名义重新申请（如 confirm 申请）；旧凭据对其无效，
        # 已实收记录仍由原受领人的凭据佐证，不做删除

    # ===================================================================
    # 现场预制/发送/实收消息（与网关自身决策对齐校验）
    # ===================================================================
    def _on_prepared(self, at: int, source: str, data: dict) -> None:
        request = self.requests[data["request"]]
        part_id = data["part"]
        records = data["raw"]
        if not all(self.store.is_retained(record_id, at) for record_id in records):
            self._violation(at, "prepared", Reason.RETENTION_ENDED,
                            {"part": part_id})
            return
        use = request.use
        stat = StatKind.HISTOGRAM if data["bytes"] == self.directory.byte_cost(
            StatKind.HISTOGRAM) else StatKind.SCORE
        if not self.directory.stat_allowed(use, stat):
            self._violation(at, "prepared", Reason.STAT_NOT_ALLOWED,
                            {"part": part_id, "stat": str(stat)})
            return
        # 以实际用到的记录区间登记一份固定窗口摘要（进入材料台账，
        # 这样后续 sent/received 才能按 part 找到并完成交接）
        spans = [self.store.records[r].span for r in records]
        span = Range(min(s.start for s in spans), max(s.end for s in spans))
        devices = sorted({
            device for record_id in records
            for device in self.store.records[record_id].devices
        })
        material = self._build_material(
            request, span, devices, records, stat,
            status=MaterialStatus.READY, external_id=part_id,
            bytes_cost=data["bytes"])
        if material is None:
            return
        material.prepared_event = part_id
        self.fixed_summaries[part_id] = material
        material.payload = self.store.compute(
            records, devices, span, stat, self.directory, at)

    def _on_sent(self, at: int, source: str, data: dict) -> None:
        material = self._find_by_external(data["request"], data["part"])
        if material is None:
            self._violation(at, "sent", Reason.UPLOAD_NOT_CONFIRMED, data)
            return
        if not self.connected:
            material.status = MaterialStatus.UPLOAD_FAILED
            material.reason_codes.append(Reason.UPLOAD_NOT_CONFIRMED)
            self._violation(at, "sent", Reason.UPLOAD_NOT_CONFIRMED, data)
            return
        ok, reason = self.upload.reserve(material)
        if not ok:
            material.status = MaterialStatus.SUPPRESSED
            material.reason_codes.append(reason)
            self._violation(at, "sent", reason, data)
            return
        conflict = self.disclosure.check(
            material.use, material.recipient, material.span, material.material_id)
        if conflict is not None:
            self.upload.refund(material, conflict)
            material.status = MaterialStatus.SUPPRESSED
            material.reason_codes.append(conflict)
            self._violation(at, "sent", conflict, data)
            return
        self.disclosure.commit(material.use, material.recipient,
                               material.span, material.material_id)
        material.status = MaterialStatus.SENT

    def _on_received(self, at: int, source: str, data: dict) -> None:
        material = self._find_by_external(data["request"], data["part"])
        if material is None:
            self._violation(at, "received", Reason.UPLOAD_NOT_CONFIRMED, data)
            return
        # 复放可能直接给出实收（省略 sent）：先补齐预约与披露登记
        if material.status == MaterialStatus.READY:
            ok, reason = self.upload.reserve(material)
            if not ok:
                material.status = MaterialStatus.SUPPRESSED
                material.reason_codes.append(reason)
                self._violation(at, "received", reason, data)
                return
            conflict = self.disclosure.check(
                material.use, material.recipient, material.span, material.material_id)
            if conflict is not None:
                self.upload.refund(material, conflict)
                material.status = MaterialStatus.SUPPRESSED
                material.reason_codes.append(conflict)
                self._violation(at, "received", conflict, data)
                return
            self.disclosure.commit(material.use, material.recipient,
                                   material.span, material.material_id)
            material.status = MaterialStatus.SENT
        if material.status != MaterialStatus.SENT:
            self._violation(at, "received", Reason.UPLOAD_NOT_CONFIRMED, data)
            return
        self._confirm_delivery(material, at)

    # ===================================================================
    # 规划与重判
    # ===================================================================
    def _replan(self, request: DataRequest, at: int,
                reason: Reason | None = None) -> None:
        grant = self.directory.grants.get(request.grant_id or "")
        if grant is None:
            return
        result = self.planner.plan(request, grant, at, self.fixed_summaries)
        for decision in result.decisions:
            prior = next(
                (m for m in self.materials.values()
                 if m.request_id == request.request_id
                 and m.span == decision.span and m.is_open()), None)
            if decision.status == MaterialStatus.READY:
                if prior is not None:
                    # 保留仍可取的独立部分：已就绪/在途/已交接不重算
                    continue
                self._build_from_decision(request, decision, at)
            else:
                if prior is not None:
                    prior.status = MaterialStatus.SUPPRESSED
                    prior.reason_codes = list(decision.reasons)
                    if reason is not None and reason not in prior.reason_codes:
                        prior.reason_codes.append(reason)
                    self.upload.refund(prior, decision.reasons[0])
                    self.disclosure.rollback(
                        prior.use, prior.recipient, prior.span, prior.material_id)
        # 保留仍可取的独立部分；状态汇总
        self._refresh_request_status(request, at)

    def _build_from_decision(self, request: DataRequest, decision,
                             at: int) -> Material | None:
        material = self._build_material(
            request, decision.span, decision.eligible_devices,
            decision.record_ids, request.preferred_stat,
            status=MaterialStatus.LICENSED, key=decision.key,
            widened_from=decision.widened_from,
            fallback=decision.fallback_summary_id)
        if material is None:
            return None
        material.gap_reasons = list(decision.reasons)
        if decision.partial:
            material.gap_reasons.append(Reason.PARTIAL_BUCKET)
        if decision.key is not None:
            material.comparable_group = "|".join(decision.key.as_dict().values())
        return material

    def _build_material(self, request: DataRequest, span: Range, devices: list[str],
                        record_ids: list[str], stat: StatKind, *,
                        status: MaterialStatus, external_id: str | None = None,
                        bytes_cost: int | None = None, key=None,
                        widened_from: Range | None = None,
                        fallback: str | None = None) -> Material | None:
        material_id = external_id or (
            f"{request.request_id}:{span.start}-{span.end}")
        if material_id in self.materials:
            return self.materials[material_id]
        if key is None and record_ids:
            first = self.store.records[record_ids[0]]
            key = self.store.key_of(first, devices[0], span.start, self.directory)
        material = Material(
            material_id=material_id, request_id=request.request_id,
            use=request.use, recipient=request.requester, span=span,
            key=key, stat=stat, status=status,
            source_records=list(record_ids), device_count=len(devices),
            local_devices=list(devices), widened_from=widened_from,
            bytes_cost=bytes_cost or self.directory.byte_cost(stat),
            calc_seconds=self.directory.calc_seconds_per_bucket,
        )
        if fallback is not None:
            material.prepared_event = fallback
        self.materials[material_id] = material
        self._refresh_request_status(request, at=span.start)
        return material

    # ===================================================================
    # 网关主动动作：计算、发送、实收（也供测试直接驱动）
    # ===================================================================
    def compute(self, request_id: str) -> list[Material]:
        """对许可成立的材料执行计算；两个申请命中同一源区间可共用计算。"""
        request = self.requests[request_id]
        produced = []
        for material in self.materials.values():
            if material.request_id != request_id:
                continue
            if material.status != MaterialStatus.LICENSED:
                continue
            if material.prepared_event is not None:
                # 改用获准摘要：直接复用预制载荷，不重复占用计算槽
                summary = self.fixed_summaries.get(material.prepared_event)
                if summary is not None and summary.payload is not None:
                    material.payload = summary.payload
                    material.computed_from_cache = True
                    material.status = MaterialStatus.READY
                    produced.append(material)
                    continue
            finish, reason = self.calc.try_reserve(
                material, self.now, deadline=request.by)
            if reason is not None:
                material.status = MaterialStatus.SUPPRESSED
                material.reason_codes.append(reason)
                continue
            material.status = MaterialStatus.COMPUTING
            cache_key = self._cache_key(material)
            if cache_key in self._cache:
                material.payload = self._cache[cache_key]
                material.computed_from_cache = True
            else:
                material.payload = self.store.compute(
                    material.source_records, material.local_devices,
                    material.span, material.stat, self.directory, self.now)
                self._cache[cache_key] = material.payload
            material.status = MaterialStatus.READY
            produced.append(material)
        self._refresh_request_status(request, self.now)
        return produced

    def send(self, request_id: str) -> list[Material]:
        request = self.requests[request_id]
        sent = []
        for material in self.materials.values():
            if material.request_id != request_id or material.status != MaterialStatus.READY:
                continue
            ok, reason = self.upload.reserve(material)
            if not ok:
                material.status = MaterialStatus.SUPPRESSED
                material.reason_codes.append(reason)
                continue
            conflict = self.disclosure.check(
                material.use, material.recipient, material.span, material.material_id)
            if conflict is not None:
                self.upload.refund(material, conflict)
                material.status = MaterialStatus.SUPPRESSED
                material.reason_codes.append(conflict)
                continue
            self.disclosure.commit(material.use, material.recipient,
                                   material.span, material.material_id)
            material.status = MaterialStatus.SENT
            sent.append(material)
        self._refresh_request_status(request, self.now)
        return sent

    def acknowledge(self, request_id: str) -> list[Receipt]:
        """受领人实收：签发按用途与对象绑定的凭据，字节正式计费。"""
        receipts = []
        for material in self.materials.values():
            if material.request_id != request_id or material.status != MaterialStatus.SENT:
                continue
            self._confirm_delivery(material, self.now)
            receipts.append(self.receipts[material.receipt_id])
        return receipts

    def _confirm_delivery(self, material: Material, at: int) -> None:
        if material.prepared_event is not None and material.payload is None:
            summary = self.fixed_summaries.get(material.prepared_event)
            if summary is not None:
                material.payload = summary.payload
        if material.payload is None:
            material.payload = self.store.compute(
                material.source_records, material.local_devices,
                material.span, material.stat, self.directory, at)
        provenance = self.store.session_provenance(
            material.source_records, material.local_devices, material.span)
        receipt = self.credentials.issue(material, at, provenance)
        self.receipts[receipt.receipt_id] = receipt
        # 预约转已用；外部复放已计费的部分不重复扣减
        already = self.upload.reserved.pop(material.material_id, 0)
        if already:
            self.upload.used += already
            self.upload.ledger.append({
                "material": material.material_id, "bytes": already,
                "action": "confirm",
            })
        material.status = MaterialStatus.RECEIVED
        request = self.requests[material.request_id]
        self._refresh_request_status(request, at)

    # ===================================================================
    # 状态汇总与到期
    # ===================================================================
    def _refresh_request_status(self, request: DataRequest, at: int) -> None:
        if request.status in (RequestStatus.TRANSFERRED, RequestStatus.EXPIRED):
            return
        mine = [m for m in self.materials.values()
                if m.request_id == request.request_id]
        if not mine:
            if request.status != RequestStatus.SUBMITTED:
                request.status = RequestStatus.LICENSED
            return
        received = [m for m in mine if m.status == MaterialStatus.RECEIVED]
        open_items = [m for m in mine if m.is_open()]
        suppressed = [m for m in mine if m.status in (
            MaterialStatus.SUPPRESSED, MaterialStatus.VOID,
            MaterialStatus.UPLOAD_FAILED, MaterialStatus.PURGED)]
        if received and not open_items:
            request.status = (RequestStatus.PARTIAL if suppressed
                              else RequestStatus.DELIVERED)
        elif received:
            request.status = RequestStatus.PARTIAL
        elif open_items:
            request.status = RequestStatus.READY
        elif suppressed:
            request.status = RequestStatus.SUPPRESSED
        elif request.status == RequestStatus.SUBMITTED:
            return
        else:
            request.status = RequestStatus.LICENSED

    def _expire_requests(self, at: int) -> None:
        for request in self.requests.values():
            if at > request.by and request.status not in (
                    RequestStatus.DELIVERED, RequestStatus.TRANSFERRED,
                    RequestStatus.EXPIRED):
                request.status = RequestStatus.EXPIRED
                for material in self.materials.values():
                    if material.request_id != request.request_id:
                        continue
                    if material.is_open():
                        material.status = MaterialStatus.PURGED
                        material.reason_codes.append(Reason.REQUEST_EXPIRED)
                        self.upload.refund(material, Reason.REQUEST_EXPIRED)
                        self.disclosure.rollback(
                            material.use, material.recipient, material.span,
                            material.material_id)

    # ===================================================================
    # 视图
    # ===================================================================
    def ticket_view(self, request_id: str, at: int | None = None) -> dict:
        """支持席打开工单：已实收 / 可比证据 / 还来得及补取 三段分开。"""
        at = self.now if at is None else at
        request = self.requests[request_id]
        materials = [m for m in self.materials.values()
                     if m.request_id == request_id]
        received = [self._material_public(m) for m in materials
                    if m.status == MaterialStatus.RECEIVED]
        comparable: dict[str, list[list[int]]] = {}
        for material in materials:
            if material.comparable_group and material.status in (
                    MaterialStatus.READY, MaterialStatus.SENT, MaterialStatus.RECEIVED):
                comparable.setdefault(material.comparable_group, []).append(
                    material.span.as_list())
        plan = self._last_plan(request, at)
        backfetchable = plan.backfetchable if plan else []
        purged = plan.purged if plan else []
        return {
            "request": self._request_public(request),
            "received_materials": received,
            "comparable_evidence": comparable,
            "backfetchable": [span.as_list() for span in backfetchable
                              if at < request.by],
            "too_late": [span.as_list() for span in purged],
            "upload_open": self.connected,
        }

    def maintainer_view(self, request_id: str) -> dict:
        """现场维护员：超额度、撤回与采样缺口的具体原因。"""
        request = self.requests[request_id]
        materials = [m for m in self.materials.values()
                     if m.request_id == request_id]
        return {
            "request": request_id,
            "materials": [
                {
                    "material": m.material_id,
                    "range": m.span.as_list(),
                    "status": str(m.status),
                    "reasons": [str(r) for r in m.reason_codes],
                    "gap_reasons": [str(r) for r in m.gap_reasons],
                    "local_devices": m.local_devices,
                    "source_records": m.source_records,
                    "widened_from": m.widened_from.as_list()
                    if m.widened_from else None,
                    "bytes_cost": m.bytes_cost,
                    "calc_seconds": m.calc_seconds,
                    "computed_from_cache": m.computed_from_cache,
                }
                for m in materials
            ],
            "upload_ledger": self.upload.explain(),
            "calc_ledger": self.calc.explain(),
            "violations": [
                {"at": v.at, "kind": v.kind, "reason": str(v.reason),
                 "detail": v.detail}
                for v in self.violations
                if v.detail.get("request") == request_id
                or request_id in str(v.detail)
            ],
        }

    def verify_receipt(self, receipt_id: str) -> dict:
        receipt = self.receipts[receipt_id]
        material = self.materials[receipt.material_id]
        ok, reason = self.credentials.verify(receipt, material)
        return {
            "valid": ok,
            "reason": None if ok else str(reason),
            "receipt": receipt.to_public_dict(),
        }

    # ===================================================================
    # 内部辅助
    # ===================================================================
    def _last_plan(self, request: DataRequest, at: int):
        grant = self.directory.grants.get(request.grant_id or "")
        if grant is None:
            return None
        return self.planner.plan(request, grant, at, self.fixed_summaries)

    def _cache_key(self, material: Material) -> tuple:
        # 共用计算只看源数据与统计形态；用途/受领人不进入缓存，凭据各自成立
        return (tuple(sorted(material.source_records)),
                tuple(sorted(material.local_devices)),
                material.span.start, material.span.end, str(material.stat))

    def _find_by_external(self, request_id: str, part: str) -> Material | None:
        for material in self.materials.values():
            if material.request_id == request_id and (
                    material.material_id == part or material.prepared_event == part):
                return material
        return None

    def _violation(self, at: int, kind: str, reason: Reason,
                   detail: dict) -> None:
        self.violations.append(Violation(at=at, kind=kind, reason=reason, detail=detail))

    @staticmethod
    def _request_public(request: DataRequest) -> dict:
        return {
            "id": request.request_id, "requester": request.requester,
            "use": request.use, "granularity": request.granularity,
            "range": request.span.as_list(), "by": request.by,
            "status": str(request.status), "grant": request.grant_id,
            "transferred_to": request.transferred_to,
        }

    def _material_public(self, material: Material) -> dict:
        receipt = self.receipts.get(material.receipt_id) if material.receipt_id else None
        return {
            "material": material.material_id,
            "range": material.span.as_list(),
            "stat": str(material.stat),
            "device_count": material.device_count,
            "comparable_group": material.comparable_group,
            "receipt": receipt.to_public_dict() if receipt else None,
        }
