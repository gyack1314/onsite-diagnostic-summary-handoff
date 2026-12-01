"""合成波形库：原始记录、保留期、覆盖区间与统计计算。"""
from __future__ import annotations

import json
from pathlib import Path

from .model import Range, RawRecord, Reason, SegmentKey, StatKind


class WaveformStore:
    """保存现场合成波形；原始波形只留在现场，外部只能拿到统计结果。"""

    def __init__(self, waveforms: dict[str, dict[str, list[int]]]) -> None:
        # 结构：waveform_id -> device -> 每秒采样值
        self.waveforms = waveforms
        self.records: dict[str, RawRecord] = {}
        # 断连区间（左闭右开），断连期间没有新记录可入库
        self.disconnects: list[Range] = []

    @classmethod
    def load(cls, path: str | Path) -> "WaveformStore":
        with Path(path).open(encoding="utf-8") as handle:
            return cls(json.load(handle))

    # ---- 入库 -----------------------------------------------------------
    def add_record(self, record: RawRecord) -> None:
        if record.waveform_id not in self.waveforms:
            raise KeyError(f"波形资料 {record.waveform_id} 不存在")
        self.records[record.record_id] = record

    def mark_disconnect(self, span: Range) -> None:
        self.disconnects.append(span)

    def in_disconnect(self, at: int) -> bool:
        return any(span.start <= at < span.end for span in self.disconnects)

    # ---- 保留期 ---------------------------------------------------------
    def retained_records(self, at: int) -> list[RawRecord]:
        return [record for record in self.records.values() if record.retained(at)]

    def is_retained(self, record_id: str, at: int) -> bool:
        record = self.records.get(record_id)
        return record is not None and record.retained(at)

    # ---- 覆盖查询 -------------------------------------------------------
    def covering_records(self, device: str, span: Range, at: int) -> list[RawRecord]:
        """与区间相交、且波形仍在保留窗口内的记录，按时间排序。"""
        hits = []
        for record in self.retained_records(at):
            if device not in record.devices:
                continue
            if record.span.overlaps(span):
                hits.append(record)
        hits.sort(key=lambda item: item.span.start)
        return hits

    def covered_subspans(self, device: str, span: Range, at: int) -> list[Range]:
        pieces = []
        for record in self.covering_records(device, span, at):
            overlap = record.span.intersection(span)
            if overlap is not None:
                pieces.append(overlap)
        return self._merge(pieces)

    @staticmethod
    def _merge(spans: list[Range]) -> list[Range]:
        if not spans:
            return []
        spans = sorted(spans, key=lambda item: item.start)
        merged = [spans[0]]
        for span in spans[1:]:
            last = merged[-1]
            if span.start <= last.end:
                merged[-1] = Range(last.start, max(last.end, span.end))
            else:
                merged.append(span)
        return merged

    def gap_reason(self, point_start: int, point_end: int) -> Reason:
        """缺口分类：落在断连窗口内即断连缺口，否则按普通采样缺口处理。"""
        for span in self.disconnects:
            if span.start <= point_start and point_end <= span.end:
                return Reason.DISCONNECT_GAP
        return Reason.NO_RAW_COVERAGE

    # ---- 采样值读取 ------------------------------------------------------
    def samples(self, record: RawRecord, device: str, span: Range) -> list[float]:
        """读取记录在指定子区间内的逐秒采样（左闭右开）。"""
        series = self.waveforms[record.waveform_id][device]
        offset = span.start - record.span.start
        length = span.end - span.start
        if offset < 0 or offset + length > len(series):
            raise ValueError("采样区间越出波形记录范围")
        return [float(value) for value in series[offset:offset + length]]

    # ---- 统计计算 --------------------------------------------------------
    def compute(self, record_ids: list[str], devices: list[str], span: Range,
                stat: StatKind, directory, at: int) -> dict:
        """把部分原始值转换为匿名统计；结果中不含设备标识。"""
        normalized: list[float] = []
        provenance: list[dict] = []
        for record_id in record_ids:
            record = self.records[record_id]
            if not record.retained(at):
                raise ValueError(f"记录 {record_id} 已过保留期，禁止补算")
            overlap = record.span.intersection(span)
            if overlap is None:
                continue
            for device in devices:
                if device not in record.devices:
                    continue
                raw_values = self.samples(record, device, overlap)
                converted = [directory.normalize(v, record.generation) for v in raw_values]
                normalized.extend(converted)
                provenance.append({
                    "record": record_id,
                    "device_session": self._session_id(record, device),
                    "captured_generation": record.generation,
                    "probe_generation": record.probe_generation.get(device),
                    "range": overlap.as_list(),
                    "backfilled": record.backfilled,
                })
        if stat in (StatKind.HISTOGRAM, StatKind.COUNT):
            return {"stat": str(stat), "bins": self._histogram(normalized),
                    "device_count": len(devices), "provenance": provenance}
        score = round(sum(normalized) / len(normalized), 4) if normalized else None
        return {"stat": str(stat), "score": score, "device_count": len(devices),
                "provenance": provenance}

    @staticmethod
    def _histogram(values: list[float], bin_width: int = 10) -> dict[str, int]:
        """匿名计数：只发布分桶计数，无法反推任一设备读数。"""
        bins: dict[str, int] = {}
        for value in values:
            idx = int(value // bin_width)
            label = f"[{idx * bin_width},{(idx + 1) * bin_width})"
            bins[label] = bins.get(label, 0) + 1
        return dict(sorted(bins.items()))

    @staticmethod
    def _session_id(record: RawRecord, device: str) -> str:
        """本地设备会话标识：记录号 + 设备 + 实际捕获版本。"""
        return f"{record.record_id}:{device}:{record.generation}"

    def session_provenance(self, record_ids: list[str], devices: list[str],
                           span: Range) -> list[dict]:
        """供支持席识别材料来自哪次设备会话（凭据元数据，非原始值）。"""
        provenance = []
        for record_id in record_ids:
            record = self.records[record_id]
            overlap = record.span.intersection(span)
            if overlap is None:
                continue
            for device in devices:
                if device not in record.devices:
                    continue
                provenance.append({
                    "device_session": self._session_id(record, device),
                    "record": record_id,
                    "captured_generation": record.generation,
                    "probe_generation": record.probe_generation.get(device),
                    "range": overlap.as_list(),
                    "backfilled": record.backfilled,
                })
        return provenance

    def key_of(self, record: RawRecord, device: str, at: int,
               directory) -> SegmentKey:
        return directory.segment_key(
            device, record.generation, at,
            sample_profile=f"s{directory.sample_every()}",
        )
