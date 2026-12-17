"""Quick health and storage summary for the MARTA GTFS-realtime logger."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys


DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "config.json"


def resolve_path(project_root: Path, configured_path: str) -> Path:
    p = Path(configured_path)
    return p if p.is_absolute() else (project_root / p)


def format_bytes(num_bytes: int) -> str:
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{value:.2f} {unit}"
        value /= 1024.0
    return f"{num_bytes} B"


def directory_size_bytes(root: Path) -> int:
    if not root.exists():
        return 0
    total = 0
    for item in root.rglob("*"):
        if item.is_file():
            try:
                total += item.stat().st_size
            except OSError:
                pass
    return total


def count_failures_last_24h(log_file: Path, cutoff_utc: datetime) -> int:
    if not log_file.parent.exists():
        return 0
    pattern = f"{log_file.name}*"
    failures = 0
    for path in sorted(log_file.parent.glob(pattern)):
        if not path.is_file():
            continue
        try:
            with path.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    parts = line.split(" | ", 2)
                    if len(parts) < 2:
                        continue
                    ts_str, level = parts[0].strip(), parts[1].strip()
                    if level != "ERROR":
                        continue
                    try:
                        ts = datetime.strptime(ts_str, "%Y-%m-%dT%H:%M:%SZ").replace(
                            tzinfo=timezone.utc
                        )
                    except ValueError:
                        continue
                    if ts >= cutoff_utc:
                        failures += 1
        except OSError:
            continue
    return failures


def parse_snapshot_utc_from_name(filename: str) -> datetime | None:
    # Expected format: <prefix>_YYYYMMDDTHHMMSSZ.pb
    stem = Path(filename).stem
    if "_" not in stem:
        return None
    stamp = stem.split("_", 1)[1]
    try:
        return datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Check MARTA logger status")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="Path to config.json")
    args = parser.parse_args()

    with args.config.open("r", encoding="utf-8") as f:
        cfg = json.load(f)

    project_root = args.config.resolve().parent.parent
    now_utc = datetime.now(timezone.utc)
    today_utc_dir = now_utc.strftime("%Y-%m-%d")
    cutoff_24h = now_utc - timedelta(hours=24)

    latest_ts: datetime | None = None
    latest_file: Path | None = None
    today_counts: dict[str, int] = {}

    for feed_name, feed_cfg in cfg["feeds"].items():
        feed_dir = resolve_path(project_root, feed_cfg["output_dir"])
        today_dir = feed_dir / today_utc_dir
        if today_dir.exists():
            today_counts[feed_name] = sum(1 for p in today_dir.glob("*.pb") if p.is_file())
        else:
            today_counts[feed_name] = 0

        if feed_dir.exists():
            for pb_file in feed_dir.rglob("*.pb"):
                ts = parse_snapshot_utc_from_name(pb_file.name)
                if ts is None:
                    ts = datetime.fromtimestamp(pb_file.stat().st_mtime, tz=timezone.utc)
                if latest_ts is None or ts > latest_ts:
                    latest_ts = ts
                    latest_file = pb_file

    log_file = resolve_path(project_root, cfg["log_file"])
    failures_24h = count_failures_last_24h(log_file, cutoff_24h)
    data_size = directory_size_bytes(project_root / "data")
    total_size = directory_size_bytes(project_root)

    if latest_ts is not None and latest_file is not None:
        age_sec = (now_utc - latest_ts).total_seconds()
        latest_local = latest_ts.astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
        print(
            f"Latest snapshot time : {latest_ts.strftime('%Y-%m-%dT%H:%M:%SZ')} "
            f"({latest_local}, {age_sec:.0f}s ago) [{latest_file.name}]"
        )
    else:
        print("Latest snapshot time : none saved yet")

    total_today = sum(today_counts.values())
    counts_detail = ", ".join(f"{k}: {v}" for k, v in sorted(today_counts.items()))
    print(f"Today's file count   : {total_today} ({counts_detail}) [UTC date {today_utc_dir}]")
    print(f"Failures (last 24h)  : {failures_24h}")
    print(f"Data folder size     : {format_bytes(data_size)}")
    print(f"Project folder size  : {format_bytes(total_size)} (includes .venv & logs)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
