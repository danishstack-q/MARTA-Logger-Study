"""Parse a saved GTFS-realtime Vehicle Positions snapshot and summarize it."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path
import sys

from google.transit import gtfs_realtime_pb2


def find_latest_vp_file(data_dir: Path) -> Path | None:
    files = sorted(data_dir.rglob("vp_*.pb"))
    return files[-1] if files else None


def main() -> int:
    parser = argparse.ArgumentParser(description="Inspect a MARTA Vehicle Positions .pb snapshot")
    parser.add_argument("pb_file", nargs="?", type=Path, help="Path to a vp_*.pb file (defaults to latest)")
    args = parser.parse_args()

    if args.pb_file is not None:
        pb_path = args.pb_file
    else:
        project_root = Path(__file__).resolve().parent.parent
        pb_path = find_latest_vp_file(project_root / "data" / "vehicle_positions")
        if pb_path is None:
            print("No vp_*.pb files found.", file=sys.stderr)
            return 1

    feed = gtfs_realtime_pb2.FeedMessage()
    feed.ParseFromString(pb_path.read_bytes())

    header_ts = int(feed.header.timestamp)
    ts_utc = datetime.fromtimestamp(header_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ts_local = datetime.fromtimestamp(header_ts, tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    vehicle_count = sum(1 for entity in feed.entity if entity.HasField("vehicle"))

    print(f"Snapshot file   : {pb_path}")
    print(f"File size       : {pb_path.stat().st_size} bytes")
    print(f"Feed timestamp  : {header_ts} ({ts_utc} / {ts_local})")
    print(f"Total entities  : {len(feed.entity)}")
    print(f"Buses listed    : {vehicle_count}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
