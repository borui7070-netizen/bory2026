"""Collect a GitHub Top 300 snapshot and publish the selected Chinese reports."""

import argparse
import fcntl
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from collector import collect
from descriptions import load_descriptions
from reports_engine import generate


def main():
    parser = argparse.ArgumentParser(description="GitHub 高星项目 Top 100 追踪")
    run = parser.add_subparsers(dest="command", required=True).add_parser("run", help="采集或复用快照并生成报告")
    run.add_argument("--period", help="已有快照月份或当前月，格式 YYYY-MM")
    run.add_argument("--mode", choices=("both", "monthly", "quarterly"), help="本次报告周期")
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    config = json.loads((root / "tracker_config.json").read_text(encoding="utf-8"))
    zone = ZoneInfo(config["timezone"])
    period = args.period or datetime.now(zone).strftime("%Y-%m")
    mode = args.mode or config["mode"]
    if mode not in ("both", "monthly", "quarterly"):
        parser.error("mode 须为 both、monthly 或 quarterly")
    # Serialise collection and both publications, including concurrent local reruns.
    lock = os.open(root, os.O_RDONLY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        snapshot = collect(root, period, zone.key)
        paths = generate(root, snapshot, mode, load_descriptions(root, snapshot))
        print(f"{period} 已确认 {len(snapshot['repositories'])} 个唯一仓库；快照时间 {snapshot['captured_at']}。")
        for path in paths:
            print(path.relative_to(root))
        if not paths:
            print("本月只保存月初快照，供下次季报使用。")
    finally:
        os.close(lock)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError, OSError) as exc:
        sys.exit(str(exc))
