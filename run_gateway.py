#!/usr/bin/env python3
"""现场网关与支持端联调服务启动脚本（可在 `python3 -I` 隔离模式下运行）。

示例：
    python3 -I run_gateway.py inputs
    python3 -I run_gateway.py inputs --port 9100
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gateway.service import build_service, print_report, replay, serve  # noqa: E402


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="现场网关与支持端联调服务")
    parser.add_argument("inputs", type=Path,
                        help="site.json / waveforms.json / events.jsonl 所在目录")
    parser.add_argument("--events", type=Path, help="指定 events.jsonl")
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
        return

    events = args.events or (args.inputs / "events.jsonl")
    replay(engine, events)
    print_report(engine)


if __name__ == "__main__":
    main()
