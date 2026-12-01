"""device_feed.py 通过本机套接字把消息推给网关监听服务的集成校验。"""
import socket
import subprocess
import sys
import threading
import time
import unittest

from _bootstrap import ROOT
from gateway.service import build_service, serve

INPUTS = ROOT / "inputs"


class SocketCoordinationTest(unittest.TestCase):
    def test_feed_pushes_events_into_listening_gateway(self):
        engine = build_service(INPUTS)
        server = serve(engine, 0)  # 由系统分配空闲端口
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            feeder = subprocess.run(
                [sys.executable, str(ROOT / "device_feed.py"),
                 str(INPUTS / "events.jsonl"), "--port", str(port)],
                capture_output=True, check=True, timeout=15)
            self.assertEqual(feeder.returncode, 0)
            # 给服务端一点时间处理最后一帧
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and engine.now < 61:
                time.sleep(0.05)
            self.assertEqual(engine.now, 61)
            self.assertTrue(engine.requests)
            self.assertIn("support", engine.requests)
            # 复放流里的实收事件同样通过套接字完成交接
            self.assertEqual(
                engine.materials["summary-1"].status.value, "received")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_reject_connection_from_bad_payload_without_crash(self):
        engine = build_service(INPUTS)
        server = serve(engine, 0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                # 非法 JSON 不应让监听服务崩溃
                sock.sendall(b"{not valid json\n")
                sock.sendall(b'{"received": 1, "kind": "grant", "source": "site",'
                             b' "data": {"id": "px", "kind": "repair",'
                             b' "devices": ["a"], "range": [0, 5], "expires": 9}}\n')
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and "px" not in engine.directory.grants:
                time.sleep(0.05)
            self.assertIn("px", engine.directory.grants)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
