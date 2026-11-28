"""连续接入场站设备的 TCP 行协议服务。

协议：每行一个 JSON 对象。

* 设备/值守消息（含 ``kind`` 字段，结构与 device_feed 回放一致）直接
  进入引擎。遥测消息默认不回执，避免只发不收的推流端被 TCP 反压阻塞；
  消息带 ``"reply": true`` 时返回处理回执与新增更正。
* 查询消息形如 ``{"cmd": "period", "id": "m1"}``，必有应答。

服务端串行处理同一连接上的消息，多连接由线程接管，引擎内部无共享
写竞争（全部在锁内执行）。每处理一批消息原子落盘一次快照。
"""
from __future__ import annotations

import json
import socketserver
import threading
from pathlib import Path
from typing import Any

from .engine import ObservationEngine
from .journal import EventJournal, replay_journal
from .model import FishStatus, Site
from .store import atomic_write_json


class _Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        server: "ObservationServer" = self.server  # type: ignore[assignment]
        for raw in self.rfile:
            line = raw.strip()
            if not line:
                continue
            try:
                payload = json.loads(line.decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("消息必须是 JSON 对象")
                wants_reply = payload.get("reply") is True or "cmd" in payload
                response = server.dispatch(payload)
            except Exception as exc:  # 单条坏消息不拖垮连接
                wants_reply = True
                response = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            if wants_reply:
                self.wfile.write(
                    (json.dumps(response, ensure_ascii=False) + "\n").encode("utf-8")
                )
                self.wfile.flush()


class ObservationServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address: tuple[str, int], site: Site,
                 snapshot_path: str | Path | None = None,
                 journal_path: str | Path | None = None,
                 snapshot_interval_s: float = 1.0):
        super().__init__(address, _Handler)
        self.engine = ObservationEngine(site)
        self.snapshot_path = Path(snapshot_path) if snapshot_path else None
        self.journal_path = Path(journal_path) if journal_path else None
        self.journal = EventJournal(self.journal_path) if self.journal_path else None
        if self.journal_path:
            for event in replay_journal(self.journal_path):
                self.engine.ingest(event)
        self._lock = threading.Lock()
        self._dirty = False
        # 快照落盘放到后台定时任务，避免每条消息同步全量 fsync 拖住
        # 短连接推流；事件本身仍逐条 fsync 进日志，作为权威恢复来源。
        self._snapshot_interval = snapshot_interval_s
        self._stopping = threading.Event()
        self._flusher: threading.Thread | None = None
        if self.snapshot_path:
            self._flusher = threading.Thread(
                target=self._flush_loop, name="snapshot-flusher", daemon=True)
            self._flusher.start()

    def _flush_loop(self) -> None:
        while not self._stopping.wait(self._snapshot_interval):
            self.flush_snapshot()

    # ------------------------------------------------------------------ 分发
    def dispatch(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if "cmd" in payload:
                return self._query(payload)
            receipt = self.engine.ingest(payload)
            if self.journal is not None:
                self.journal.append(payload)
            self._dirty = True
            return receipt

    def _query(self, payload: dict[str, Any]) -> dict[str, Any]:
        cmd = payload["cmd"]
        engine = self.engine
        if cmd == "ping":
            return {"ok": True, "pong": True,
                    "event_count": engine.event_count}
        if cmd == "state":
            return {"ok": True, "state": engine.state_dict()}
        if cmd == "period":
            return {"ok": True, "view": engine.period_view(payload["id"])}
        if cmd == "snapshot":
            return {"ok": True, "snapshot": engine.snapshot_view(payload["id"])}
        if cmd == "fish":
            return {"ok": True, "fish": engine.fish_view(payload["tag"])}
        if cmd == "status":
            status = FishStatus(payload["status"])
            return {"ok": True, "fish": engine.status_view(status)}
        if cmd == "coverage":
            return {"ok": True,
                    "coverage": engine.coverage_view(
                        int(payload["from"]), int(payload["to"]))}
        if cmd == "orders":
            return {"ok": True, "orders": engine.order_view()}
        if cmd == "plans":
            return {"ok": True, "plans": engine.plan_view()}
        if cmd == "corrections":
            return {"ok": True,
                    "corrections": engine.corrections_view(payload.get("period"))}
        raise ValueError(f"未知查询命令：{cmd}")

    def flush_snapshot(self) -> None:
        with self._lock:
            if self.snapshot_path and self._dirty:
                atomic_write_json(self.snapshot_path, self.engine.state_dict())
                self._dirty = False

    def close(self) -> None:
        self._stopping.set()
        if self._flusher is not None:
            self._flusher.join(timeout=5)
        self.flush_snapshot()
        if self.journal is not None:
            self.journal.close()
