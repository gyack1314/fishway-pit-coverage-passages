"""核验现场消息的格式、顺序与本机传输。"""
from hashlib import sha256
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest

from device_feed import messages


ROOT = Path(__file__).resolve().parents[1]
INPUT = ROOT / "inputs" / "device-events.jsonl"


class DeviceFeedTest(unittest.TestCase):
    def test_declared_source_files_and_stream(self):
        config = json.loads((ROOT / "inputs" / "site.json").read_text(encoding="utf-8"))
        self.assertTrue(config)
        events = [json.loads(line) for line in messages(INPUT)]
        self.assertGreater(len({item["kind"] for item in events}), 3)
        for name, digest in config.get("media", {}).items():
            self.assertEqual(sha256((ROOT / "inputs" / name).read_bytes()).hexdigest(), digest)
        for item in events:
            if "file" in item["data"]:
                self.assertIn(item["data"]["file"], config["media"])

    def test_rejects_decreasing_receive_time(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "reversed.jsonl"
            original = list(messages(INPUT))
            path.write_bytes(original[-1] + original[0])
            with self.assertRaisesRegex(ValueError, "第 2 行"):
                list(messages(path))

    def test_loopback(self):
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen()
            server.settimeout(10)
            with subprocess.Popen(
                [sys.executable, str(ROOT / "device_feed.py"), str(INPUT),
                 "--port", str(server.getsockname()[1])],
            ) as child:
                receiver, _ = server.accept()
                with receiver, receiver.makefile("rb") as stream:
                    receiver.settimeout(10)
                    actual = list(stream)
                self.assertEqual(child.wait(timeout=10), 0)
        self.assertEqual(actual, list(messages(INPUT)))
