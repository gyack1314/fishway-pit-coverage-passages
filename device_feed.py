"""逐条读取本地设备消息，原样转发已校验的事件。"""
import argparse
import json
from pathlib import Path
import socket
import sys


def messages(path):
    previous = -1
    with path.open(encoding="utf-8") as source:
        for line_no, line in enumerate(source, 1):
            item = json.loads(line)
            if not isinstance(item, dict):
                raise ValueError(f"第 {line_no} 行不是消息对象")
            current = item.get("received")
            if (type(current) is not int or current < previous
                    or not all(isinstance(item.get(key), str) and item[key]
                               for key in ("kind", "source"))
                    or not isinstance(item.get("data"), dict)):
                raise ValueError(f"第 {line_no} 行的消息或顺序无效")
            previous = current
            yield line.rstrip("\r\n").encode("utf-8") + b"\n"


def main():
    parser = argparse.ArgumentParser(description="复放合成现场设备消息")
    parser.add_argument("stream", type=Path)
    parser.add_argument("--port", type=int, help="本机接收端口，省略时输出到终端")
    args = parser.parse_args()
    if args.port is None:
        for packet in messages(args.stream):
            sys.stdout.buffer.write(packet)
    else:
        with socket.create_connection(("127.0.0.1", args.port), timeout=5) as receiver:
            for packet in messages(args.stream):
                receiver.sendall(packet)


if __name__ == "__main__":
    main()
