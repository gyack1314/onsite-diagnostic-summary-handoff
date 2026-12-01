"""服务装配：从合成目录装载、复放事件流、套接字入口与联调报告。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import socket
import socketserver

from .directory import Directory
from .engine import CoordinationEngine
from .waveforms import WaveformStore


def build_service(inputs_dir: str | Path,
                  secret: bytes = b"local-synthetic-secret") -> CoordinationEngine:
    inputs_dir = Path(inputs_dir)
    directory = Directory.load(inputs_dir / "site.json")
    store = WaveformStore.load(inputs_dir / "waveforms.json")
    return CoordinationEngine(directory, store, secret=secret)


def replay(engine: CoordinationEngine, events_path: str | Path) -> CoordinationEngine:
    """按接收顺序复放全部消息；相同接收时刻保持文件先后。"""
    with Path(events_path).open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                engine.ingest(json.loads(line))
    return engine


class _EventHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        engine = self.server.engine  # type: ignore[attr-defined]
        for raw in self.rfile:
            line = raw.strip()
            if not line:
                continue
            try:
                event = json.loads(line.decode("utf-8"))
            except json.JSONDecodeError:
                # 坏帧跳过，监听服务继续处理后续合法消息
                continue
            engine.ingest(event)


class ReplayServer(socketserver.TCPServer):
    allow_reuse_address = True

    def __init__(self, port: int, engine: CoordinationEngine) -> None:
        super().__init__(("127.0.0.1", port), _EventHandler)
        self.engine = engine


def serve(engine: CoordinationEngine, port: int) -> ReplayServer:
    """在本机端口监听 device_feed.py --port 推送的 JSONL 消息。"""
    server = ReplayServer(port, engine)
    return server


# -----------------------------------------------------------------------
# 联调报告
# -----------------------------------------------------------------------
def status_report(engine: CoordinationEngine) -> dict:
    """复放结束后的全量状态报告（合成联调用，含本地证据）。"""
    requests = {}
    for request_id, request in engine.requests.items():
        requests[request_id] = {
            "ticket": engine.ticket_view(request_id),
            "maintainer": engine.maintainer_view(request_id),
        }
    return {
        "now": engine.now,
        "connected": engine.connected,
        "requests": requests,
        "upload": {
            "budget": engine.upload.budget,
            "used": engine.upload.used,
            "reserved": sum(engine.upload.reserved.values()),
            "remaining": engine.upload.remaining,
        },
        "disclosure_layouts": {
            f"{use}|{recipient}": {mid: span.as_list()
                                   for mid, span in spans.items()}
            for (use, recipient), spans in engine.disclosure._layouts.items()
        },
        "violations": [
            {"at": v.at, "kind": v.kind, "reason": str(v.reason),
             "detail": v.detail}
            for v in engine.violations
        ],
        "audit_size": len(engine.audit),
    }


def print_report(engine: CoordinationEngine) -> None:
    report = status_report(engine)
    print(f"== 复放结束 t={report['now']} 连接={report['connected']} ==")
    for request_id, bundle in report["requests"].items():
        ticket = bundle["ticket"]["request"]
        print(f"\n[工单 {request_id}] 用途={ticket['use']} "
              f"受领人={ticket['requester']} 状态={ticket['status']}")
        for material in bundle["ticket"]["received_materials"]:
            receipt = material["receipt"]
            print(f"  已实收 {material['material']} 区间={material['range']} "
                  f"凭据={receipt['receipt_id']} 会话数={len(receipt['session_provenance'])}")
        for group, spans in bundle["ticket"]["comparable_evidence"].items():
            print(f"  可比证据 {group}: {spans}")
        if bundle["ticket"]["backfetchable"]:
            print(f"  尚可补取: {bundle['ticket']['backfetchable']}")
        if bundle["ticket"]["too_late"]:
            print(f"  已过保留期: {bundle['ticket']['too_late']}")
        for material in bundle["maintainer"]["materials"]:
            if material["reasons"] or material["status"] != "received":
                print(f"  维护项 {material['material']} 状态={material['status']} "
                      f"原因={material['reasons'] + material['gap_reasons']}")
    upload = report["upload"]
    print(f"\n上传额度: 预算={upload['budget']} 已用={upload['used']} "
          f"预约={upload['reserved']} 剩余={upload['remaining']}")
    for violation in report["violations"]:
        print(f"  违规 t={violation['at']} {violation['kind']}: "
              f"{violation['reason']} {violation['detail']}")


def main() -> None:
    parser = argparse.ArgumentParser(description="现场网关与支持端联调服务")
    parser.add_argument("inputs", type=Path, help="site.json/waveforms.json 所在目录")
    parser.add_argument("--events", type=Path, help="events.jsonl 复放文件")
    parser.add_argument("--port", type=int, help="本机监听端口，配合 device_feed.py")
    args = parser.parse_args()

    engine = build_service(args.inputs)
    if args.port is not None:
        server = serve(engine, args.port)
        print(f"监听 127.0.0.1:{args.port}，等待设备消息……")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
            print_report(engine)
    else:
        events = args.events or (args.inputs / "events.jsonl")
        replay(engine, events)
        print_report(engine)


if __name__ == "__main__":
    main()
