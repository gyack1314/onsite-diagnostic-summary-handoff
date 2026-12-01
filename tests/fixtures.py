"""合成装置构造器：在临时目录生成站点目录、波形与事件，供各测试复用。"""
from __future__ import annotations

import json
from pathlib import Path

from gateway.directory import Directory
from gateway.engine import CoordinationEngine
from gateway.waveforms import WaveformStore


def write_site(base: Path, *, min_repair: int = 3, min_routine: int = 4,
               upload_bytes: int = 300, calc_slots: int = 1) -> Path:
    site = {
        "nodes": {name: {"site": "east", "units": "mV"}
                  for name in ("a", "b", "c", "d")},
        "edge": {"calc_slots": calc_slots, "upload_bytes": upload_bytes},
        "policies": {
            "repair": {"min_devices": min_repair,
                       "allowed": ["histogram", "score"]},
            "routine": {"min_devices": min_routine, "allowed": ["histogram"]},
        },
        "conversion": {"g1": {"gain": 1}, "g2": {"gain": 2}},
        "vendors": {"repair": ["vendorA", "vendorB"], "routine": ["head"]},
        "waveform_format": {"sample_every_s": 1, "axes": ["channel"],
                            "measurement": "合成模拟输入的 mV",
                            "length": "range 的两端差，左闭右开"},
        "probe_initial": {name: "g1" for name in ("a", "b", "c", "d")},
        "aggregation": {
            "calc_seconds_per_bucket": 5,
            "output_examples": {"histogram_bytes": 88, "score_bytes": 55},
            "disclosure_scope": "同一用途、同一受领人的已收记录按原范围保留",
        },
    }
    (base / "site.json").write_text(
        json.dumps(site, ensure_ascii=False), encoding="utf-8")
    return base / "site.json"


def write_waveforms(base: Path, waveforms: dict) -> Path:
    path = base / "waveforms.json"
    path.write_text(json.dumps(waveforms, ensure_ascii=False), encoding="utf-8")
    return path


def flat_wave(value: int, length: int) -> list[int]:
    return [value] * length


def build_engine(site_config: dict | None = None,
                 waveforms: dict | None = None,
                 secret: bytes = b"test-secret") -> CoordinationEngine:
    config = site_config or json.loads(
        (Path(__file__).resolve().parents[1] / "inputs" / "site.json")
        .read_text(encoding="utf-8"))
    directory = Directory(config)
    store = WaveformStore(waveforms if waveforms is not None else {})
    return CoordinationEngine(directory, store, secret=secret)


def replay_fixture(engine: CoordinationEngine, events: list[dict]) -> CoordinationEngine:
    for event in sorted(events, key=lambda item: (item["received"], item.get("_seq", 0))):
        event = {k: v for k, v in event.items() if not k.startswith("_")}
        engine.ingest(event)
    return engine
