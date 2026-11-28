"""设备消息事件日志：追加写、崩溃后按序重放恢复引擎状态。"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Iterator


class EventJournal:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = self.path.open("a", encoding="utf-8")

    def append(self, event: dict[str, Any]) -> None:
        self._fh.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
        self._fh.flush()
        os.fsync(self._fh.fileno())

    def close(self) -> None:
        if not self._fh.closed:
            self._fh.close()

    def __enter__(self) -> "EventJournal":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def replay_journal(path: str | Path) -> Iterator[dict[str, Any]]:
    journal = Path(path)
    if not journal.exists():
        return iter(())
    def gen() -> Iterator[dict[str, Any]]:
        with journal.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    yield json.loads(line)
    return gen()
