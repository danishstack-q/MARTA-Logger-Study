"""Concise unattended health report for the MARTA GTFS-realtime bus logger."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import shutil
import sys
import zipfile


PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "logger" / "config.json"
DATE_ZIP_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.zip$")
GAP_THRESHOLD_SECONDS = 45.0


def resolve_path(project_root: Path, configured_path: str) -> Path:
    p = Path(configured_path)
    return p if p.is_absolute() else (project_root / p)


def parse_snapshot_utc(filename: str) -> datetime | None:
    """Parse UTC timestamp from <prefix>_YYYYMMDDTHHMMSSZ.pb."""
    stem = Path(filename).stem
    if "_" not in stem:
        return None
    stamp = stem.split("_", 1)[1]
    try:
        return datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def collect_feed_snapshots(
    feed_dir: Path,
    cutoff_24h: datetime,
    today_utc_str: str,
) -> tuple[int, list[tuple[datetime, str]], tuple[datetime, str] | None, int]:
    """Scan both unzipped .pb files and YYYY-MM-DD.zip archives for a feed.

    Returns:
        (today_count, recent_24h_sorted, newest_entry, zip_count)
    """
    today_count = 0
    recent: list[tuple[datetime, str]] = []
    newest: tuple[datetime, str] | None = None
    zip_count = 0
    cutoff_date_str = (cutoff_24h - timedelta(days=1)).strftime("%Y-%m-%d")

    if not feed_dir.exists():
        return 0, [], None, 0

    for pb_file in feed_dir.rglob("*.pb"):
        if not pb_file.is_file():
            continue
        ts = parse_snapshot_utc(pb_file.name)
        if ts is None:
            ts = datetime.fromtimestamp(pb_file.stat().st_mtime, tz=timezone.utc)
        if pb_file.parent.name == today_utc_str or ts.strftime("%Y-%m-%d") == today_utc_str:
            today_count += 1
        if newest is None or ts > newest[0]:
            newest = (ts, pb_file.name)
        if ts >= cutoff_24h:
            recent.append((ts, pb_file.name))

    for zpath in sorted(feed_dir.glob("*.zip")):
        m = DATE_ZIP_RE.match(zpath.name)
        if not m:
            continue
        zip_count += 1
        zip_date = m.group(1)
        if zip_date < cutoff_date_str and zip_date != today_utc_str and newest is not None:
            continue
        try:
            with zipfile.ZipFile(zpath, "r") as zf:
                for info in zf.infolist():
                    if info.is_dir() or not info.filename.endswith(".pb"):
                        continue
                    fname = Path(info.filename).name
                    ts = parse_snapshot_utc(fname)
                    if ts is None:
                        continue
                    if zip_date == today_utc_str or ts.strftime("%Y-%m-%d") == today_utc_str:
                        today_count += 1
                    if newest is None or ts > newest[0]:
                        newest = (ts, f"{zpath.name}:{fname}")
                    if ts >= cutoff_24h:
                        recent.append((ts, fname))
        except Exception as exc:
            print(f"WARNING: Could not read archive {zpath}: {exc}", file=sys.stderr)

    # Deduplicate by timestamp + filename in case an archive and folder briefly coexist
    deduped = sorted(set(recent), key=lambda row: (row[0], row[1]))
    return today_count, deduped, newest, zip_count


def find_gaps(entries: list[tuple[datetime, str]], threshold_sec: float) -> list[tuple[datetime, datetime, float]]:
    gaps: list[tuple[datetime, datetime, float]] = []
    for idx in range(1, len(entries)):
        prev_ts = entries[idx - 1][0]
        curr_ts = entries[idx][0]
        diff = (curr_ts - prev_ts).total_seconds()
        if diff > threshold_sec:
            gaps.append((prev_ts, curr_ts, diff))
    return gaps


def fmt_ts(ts: datetime) -> str:
    local_str = ts.astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    return f"{ts.strftime('%Y-%m-%dT%H:%M:%SZ')} ({local_str})"


def main() -> int:
    parser = argparse.ArgumentParser(description="Show MARTA logger status, gaps, and free disk space")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="Path to logger/config.json")
    parser.add_argument(
        "--gap-seconds",
        type=float,
        default=GAP_THRESHOLD_SECONDS,
        help="Gap threshold in seconds (default: 45)",
    )
    args = parser.parse_args()

    cfg_path = args.config.resolve()
    with cfg_path.open("r", encoding="utf-8") as f:
        cfg = json.load(f)

    project_root = cfg_path.parent.parent
    low_disk_gb = float(cfg.get("low_disk_warning_gb", 20.0))
    now_utc = datetime.now(timezone.utc)
    today_utc_str = now_utc.strftime("%Y-%m-%d")
    cutoff_24h = now_utc - timedelta(hours=24)

    today_counts: dict[str, int] = {}
    zip_counts: dict[str, int] = {}
    gaps_by_feed: dict[str, list[tuple[datetime, datetime, float]]] = {}
    overall_newest: tuple[datetime, str] | None = None

    for feed_name, feed_cfg in cfg["feeds"].items():
        feed_dir = resolve_path(project_root, feed_cfg["output_dir"])
        t_count, recent_24h, newest, z_count = collect_feed_snapshots(feed_dir, cutoff_24h, today_utc_str)
        today_counts[feed_name] = t_count
        zip_counts[feed_name] = z_count
        gaps_by_feed[feed_name] = find_gaps(recent_24h, args.gap_seconds)
        if newest is not None and (overall_newest is None or newest[0] > overall_newest[0]):
            overall_newest = newest

    total_today = sum(today_counts.values())
    counts_detail = ", ".join(f"{k}: {v}" for k, v in sorted(today_counts.items()))
    zips_detail = ", ".join(f"{k}: {v}" for k, v in sorted(zip_counts.items()))

    print(f"Snapshots saved today ({today_utc_str} UTC): {total_today} ({counts_detail})")
    if overall_newest is not None:
        age_sec = max(0.0, (now_utc - overall_newest[0]).total_seconds())
        print(f"Newest snapshot      : {fmt_ts(overall_newest[0])} — {age_sec:.0f}s ago [{overall_newest[1]}]")
    else:
        print("Newest snapshot      : none saved yet")

    print(f"Daily archives (.zip): {sum(zip_counts.values())} ({zips_detail})")
    print(f"Gaps > {args.gap_seconds:.0f}s (last 24h):")
    total_gaps = 0
    for feed_name in sorted(gaps_by_feed.keys()):
        gaps = gaps_by_feed[feed_name]
        total_gaps += len(gaps)
        if not gaps:
            print(f"  - {feed_name}: None")
        else:
            print(f"  - {feed_name}: {len(gaps)} gap(s)")
            for start_ts, end_ts, sec in gaps:
                print(
                    f"      {start_ts.strftime('%Y-%m-%dT%H:%M:%SZ')} -> "
                    f"{end_ts.strftime('%Y-%m-%dT%H:%M:%SZ')} ({sec:.0f}s)"
                )
    if total_gaps == 0:
        print("  (All feeds continuous within threshold)")

    usage = shutil.disk_usage(project_root)
    free_gb = usage.free / (1024 ** 3)
    total_gb = usage.total / (1024 ** 3)
    status_note = f"  [WARNING: below {low_disk_gb:.1f} GB threshold!]" if free_gb < low_disk_gb else ""
    print(f"Free disk space      : {free_gb:.2f} GiB free / {total_gb:.2f} GiB total{status_note}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
