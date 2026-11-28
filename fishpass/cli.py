"""命令行：本地回放、值守服务与按统计时段回查。

示例：

    python3 -m fishpass replay inputs/site.json inputs/device-events.jsonl
    python3 -m fishpass serve  inputs/site.json --port 9101 --snapshot state.json
    python3 -m fishpass query  inputs/site.json inputs/device-events.jsonl --period m1
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .engine import ObservationEngine
from .model import FishStatus, Site
from .server import ObservationServer


def _load_events(path: Path) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as fh:
        for line_no, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            item = json.loads(line)
            if not isinstance(item, dict):
                raise ValueError(f"第 {line_no} 行不是消息对象")
            events.append(item)
    return events


def _replay(site: Site, events: list[dict[str, Any]]) -> ObservationEngine:
    engine = ObservationEngine(site)
    for event in events:
        engine.ingest(event)
    return engine


def _print(payload: Any) -> None:
    json.dump(payload, sys.stdout, ensure_ascii=False, indent=2, sort_keys=True)
    sys.stdout.write("\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="鱼道过鱼观测服务")
    sub = parser.add_subparsers(dest="command", required=True)

    p_replay = sub.add_parser("replay", help="本地合成记录联调回放")
    p_replay.add_argument("site", type=Path)
    p_replay.add_argument("events", type=Path)
    p_replay.add_argument("--snapshot", type=Path, help="回放后写出状态快照")

    p_serve = sub.add_parser("serve", help="持续接入设备的 TCP 值守服务")
    p_serve.add_argument("site", type=Path)
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, required=True)
    p_serve.add_argument("--snapshot", type=Path)
    p_serve.add_argument("--journal", type=Path,
                         help="设备消息事件日志，重启后自动重放恢复")

    p_query = sub.add_parser("query", help="按统计时段回查（基于事件重建）")
    p_query.add_argument("site", type=Path)
    p_query.add_argument("events", type=Path)
    p_query.add_argument("--period", help="观察时段 id，缺省输出全部时段")
    p_query.add_argument("--fish", help="只查单尾标签的逐次记录")
    p_query.add_argument("--status",
                         choices=[s.value for s in FishStatus],
                         help="按判定状态筛选")
    p_query.add_argument("--coverage", nargs=2, metavar=("FROM", "TO"),
                         help="输出指定时间窗的有效/预期覆盖与盲区")
    p_query.add_argument("--orders", action="store_true", help="调档工单台账")
    p_query.add_argument("--plans", action="store_true", help="换档申请评估")
    p_query.add_argument("--corrections", action="store_true",
                         help="签出后的更正记录")
    p_query.add_argument("--snapshot-of", help="取某时段的签出快照")

    args = parser.parse_args(argv)
    site = Site.load(args.site)

    if args.command == "serve":
        server = ObservationServer((args.host, args.port), site,
                                   snapshot_path=args.snapshot,
                                   journal_path=args.journal)
        print(f"值守服务监听 {args.host}:{args.port}", file=sys.stderr)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            server.close()
            server.shutdown()
        return 0

    engine = _replay(site, _load_events(args.events))
    if args.command == "replay":
        payload: Any = {
            "events_ingested": engine.event_count,
            "periods": {pid: engine.period_view(pid)
                        for pid in engine.periods},
            "orders": engine.order_view(),
            "plans": engine.plan_view(),
            "corrections": engine.corrections_view(),
        }
        _print(payload)
        if args.snapshot:
            from .store import atomic_write_json
            atomic_write_json(args.snapshot, engine.state_dict())
        return 0

    # query
    if args.snapshot_of:
        _print(engine.snapshot_view(args.snapshot_of))
        return 0
    if args.fish:
        _print(engine.fish_view(args.fish))
        return 0
    if args.status:
        _print(engine.status_view(FishStatus(args.status)))
        return 0
    if args.coverage:
        lo, hi = (int(x) for x in args.coverage)
        _print(engine.coverage_view(lo, hi))
        return 0
    if args.orders:
        _print(engine.order_view())
        return 0
    if args.plans:
        _print(engine.plan_view())
        return 0
    if args.corrections:
        _print(engine.corrections_view(args.period))
        return 0
    if args.period:
        _print(engine.period_view(args.period))
        return 0
    _print({pid: engine.period_view(pid) for pid in engine.periods})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
