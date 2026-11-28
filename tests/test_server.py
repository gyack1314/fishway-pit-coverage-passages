"""TCP 值守服务端到端测试：回放推流、查询、快照原子落盘。"""
import json
import socket
import tempfile
import unittest
from pathlib import Path

from fishpass.model import Site
from fishpass.server import ObservationServer
from fishpass.store import atomic_write_json, read_json

ROOT = Path(__file__).resolve().parents[1]


def _real_site() -> Site:
    return Site.load(ROOT / "inputs" / "site.json")


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parents[1]
        self.events = [
            json.loads(line)
            for line in (self.root / "inputs" / "device-events.jsonl")
            .read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def _serve(self, snapshot: str | None = None):
        server = ObservationServer(("127.0.0.1", 0), _real_site(),
                                   snapshot_path=snapshot)
        thread = __import__("threading").Thread(
            target=server.serve_forever, daemon=True)
        thread.start()

        def _cleanup():
            server.shutdown()
            server.server_close()

        self.addCleanup(_cleanup)
        return server

    def _client(self, port: int):
        sock = socket.create_connection(("127.0.0.1", port), timeout=10)
        self.addCleanup(sock.close)
        return sock, sock.makefile("rwb", buffering=0)

    def test_ingest_and_query_over_tcp(self):
        server = self._serve()
        sock, stream = self._client(server.server_address[1])
        for event in self.events:
            envelope = dict(event, reply=True)
            stream.write((json.dumps(envelope) + "\n").encode())
            receipt = json.loads(stream.readline())
            self.assertTrue(receipt["ok"], receipt)
        stream.write(b'{"cmd": "status", "status": "proven_passage"}\n')
        reply = json.loads(stream.readline())
        tags = {f["tag"] for f in reply["fish"]}
        self.assertEqual(tags, {"T11", "T17"})
        stream.write(b'{"cmd": "status", "status": "proven_turnback"}\n')
        reply = json.loads(stream.readline())
        self.assertEqual(reply["fish"], [])
        stream.write(b'{"cmd": "status", "status": "unconfirmed"}\n')
        reply = json.loads(stream.readline())
        self.assertEqual([f["tag"] for f in reply["fish"]], ["T12"])
        stream.write(b'{"cmd": "corrections", "period": "m1"}\n')
        reply = json.loads(stream.readline())
        self.assertTrue(any(c["code"] == "fish_status_changed"
                            for c in reply["corrections"]))

    def test_snapshot_is_written_and_reloadable(self):
        with tempfile.TemporaryDirectory() as temp:
            path = str(Path(temp) / "state.json")
            server = self._serve(snapshot=path)
            sock, stream = self._client(server.server_address[1])
            for event in self.events:
                stream.write((json.dumps(dict(event, reply=True)) + "\n").encode())
                self.assertTrue(json.loads(stream.readline())["ok"])
            server.flush_snapshot()
            payload = read_json(path)
            self.assertEqual(payload["event_count"], len(self.events))
            self.assertTrue(payload["corrections"])

    def test_bad_line_does_not_kill_connection(self):
        server = self._serve()
        sock, stream = self._client(server.server_address[1])
        stream.write(b"not-json\n")
        reply = json.loads(stream.readline())
        self.assertFalse(reply["ok"])
        stream.write(b'{"cmd": "ping"}\n')
        reply = json.loads(stream.readline())
        self.assertTrue(reply["ok"])

    def test_atomic_write_replaces_whole_file(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "snap.json"
            atomic_write_json(path, {"v": 1})
            atomic_write_json(path, {"v": 2})
            self.assertEqual(read_json(path), {"v": 2})

    def test_journal_replay_restores_state_after_restart(self):
        with tempfile.TemporaryDirectory() as temp:
            journal = str(Path(temp) / "events.log")
            snapshot = str(Path(temp) / "state.json")
            server = ObservationServer(
                ("127.0.0.1", 0), _real_site(),
                snapshot_path=snapshot, journal_path=journal,
            )
            thread = __import__("threading").Thread(
                target=server.serve_forever, daemon=True)
            thread.start()
            try:
                sock, stream = self._client(server.server_address[1])
                for event in self.events:
                    stream.write((json.dumps(event) + "\n").encode())
                stream.flush()
                # 用一次 ping 同步，确认服务端已处理完所有遥测再关连接，
                # 避免短连接立即关闭导致内核 RST 丢失在途数据。
                stream.write(b'{"cmd": "ping"}\n')
                self.assertEqual(json.loads(stream.readline())["event_count"],
                                 len(self.events))
                sock.close()
            finally:
                server.shutdown()
                server.server_close()
                server.close()
            # 用同一日志起新实例，无需再推流即恢复全部判定。
            restored = ObservationServer(
                ("127.0.0.1", 0), _real_site(), journal_path=journal,
            )
            tags = {
                f["tag"] for f in
                restored.engine.status_view(
                    __import__("fishpass.model", fromlist=["FishStatus"])
                    .FishStatus.PROVEN_PASSAGE)
            }
            self.assertEqual(tags, {"T11", "T17"})
            self.assertEqual(restored.engine.event_count, len(self.events))
            restored.server_close()
            restored.close()


if __name__ == "__main__":
    unittest.main()
