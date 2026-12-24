"""Local HTTP audit & analytics dashboard for the MARTA GTFS-realtime logger."""

from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import math
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlparse
import zipfile

from google.transit import gtfs_realtime_pb2


DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "config.json"
UI_DIR = Path(__file__).resolve().parent / "dashboard_ui"
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
}
SNAPSHOT_NAME_RE = re.compile(r"^[a-z]+_\d{8}T\d{6}Z\.pb$")
TASK_NAME = "MARTA_Bus_Logger"
MAX_TU_FULL_PARSE = 180
MAX_VP_FULL_PARSE = 360


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def resolve_path(project_root: Path, configured_path: str) -> Path:
    p = Path(configured_path)
    return p if p.is_absolute() else (project_root / p)


def parse_snapshot_utc(filename: str) -> datetime | None:
    stem = Path(filename).stem
    if "_" not in stem:
        return None
    stamp = stem.split("_", 1)[1]
    try:
        return datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6_371_000.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * r * math.asin(min(1.0, math.sqrt(a)))


def percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    idx = (len(ordered) - 1) * (pct / 100.0)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return float(ordered[lo])
    frac = idx - lo
    return float(ordered[lo] * (1.0 - frac) + ordered[hi] * frac)


def enum_name(enum_cls: Any, value: int, fallback: str = "UNKNOWN") -> str:
    try:
        return str(enum_cls.Name(value))
    except Exception:
        return fallback


def parse_iso_utc(ts_str: str) -> datetime | None:
    try:
        return datetime.strptime(ts_str, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


@dataclass
class CachedSnapshotMeta:
    size_bytes: int
    mtime_ns: int
    sha256: str
    parse_ok: bool
    error: str | None
    header_ts: int | None
    gtfs_version: str | None
    incrementality: str | None
    entity_count: int


@dataclass
class CachedStaticMeta:
    path: str
    size_bytes: int
    mtime_ns: int
    sha256: str
    valid_zip: bool
    routes: dict[str, dict[str, str]]
    stops: dict[str, dict[str, str]]
    entries: list[dict[str, Any]]
    error: str | None


def disk_status(days):
    if days is None:
        return "warn"
    return "fail" if days < 3 else "warn" if days < 10 else "pass"


def cadence_status(feeds, interval):
    # Count only consecutive late intervals ending at the latest poll.
    late = 0
    for feed in feeds:
        if len(feed) < 2:
            return "warn"
        for prev, curr in zip(reversed(feed[:-1]), reversed(feed)):
            if (curr[1] - prev[1]).total_seconds() <= interval * 1.5:
                break
            late += 1
    return "fail" if late > 3 else "warn" if late else "pass"


def overnight_idle(diff, hour):
    return 1 <= hour < 5 and diff["prev_count"] == diff["curr_count"] == 0


class DashboardAnalyzer:
    """Thread-safe incremental analyzer over the MARTA logger data and logs."""

    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path.resolve()
        with self.config_path.open("r", encoding="utf-8") as f:
            self.cfg: dict[str, Any] = json.load(f)
        self.project_root = self.config_path.parent.parent
        self.feeds_cfg: dict[str, dict[str, Any]] = self.cfg["feeds"]
        self.static_cfg: dict[str, Any] = self.cfg["static_gtfs"]
        self.log_file = resolve_path(self.project_root, self.cfg["log_file"])
        self.poll_interval = float(self.cfg.get("poll_interval_seconds", 30))
        self.stale_threshold = float(self.cfg.get("stale_feed_threshold_seconds", 300))
        self.low_disk_warning_gb = float(self.cfg.get("low_disk_warning_gb", 5.0))

        self._lock = threading.Lock()
        self._meta_cache: dict[str, CachedSnapshotMeta] = {}
        self._static_cache: dict[str, CachedStaticMeta] = {}
        self._proc_cache: tuple[float, dict[str, Any]] = (0.0, {})
        self._task_cache: tuple[float, dict[str, Any]] = (0.0, {})
        self._dir_size_cache: tuple[float, dict[str, int]] = (0.0, {})

    def _get_snapshot_meta(self, path: Path) -> CachedSnapshotMeta:
        stat = path.stat()
        key = str(path)
        with self._lock:
            cached = self._meta_cache.get(key)
            if cached and cached.size_bytes == stat.st_size and cached.mtime_ns == stat.st_mtime_ns:
                return cached

        raw = path.read_bytes()
        sha = hashlib.sha256(raw).hexdigest()
        parse_ok = False
        error: str | None = None
        header_ts: int | None = None
        gtfs_version: str | None = None
        incrementality: str | None = None
        entity_count = 0

        if not raw:
            error = "Empty file (0 bytes)"
        else:
            try:
                feed = gtfs_realtime_pb2.FeedMessage()
                feed.ParseFromString(raw)
                header_ts = int(feed.header.timestamp) if feed.header.HasField("timestamp") else int(feed.header.timestamp)
                gtfs_version = str(feed.header.gtfs_realtime_version or "")
                incrementality = enum_name(
                    gtfs_realtime_pb2.FeedHeader.Incrementality,
                    int(feed.header.incrementality),
                )
                entity_count = len(feed.entity)
                parse_ok = True
            except Exception as exc:
                error = str(exc)

        meta = CachedSnapshotMeta(
            size_bytes=stat.st_size,
            mtime_ns=stat.st_mtime_ns,
            sha256=sha,
            parse_ok=parse_ok,
            error=error,
            header_ts=header_ts,
            gtfs_version=gtfs_version,
            incrementality=incrementality,
            entity_count=entity_count,
        )
        with self._lock:
            self._meta_cache[key] = meta
        return meta

    def _list_feed_files(self, feed_name: str) -> tuple[list[tuple[Path, datetime, int]], int]:
        """Return chronologically sorted (path, ts_utc, size_bytes) and count of .tmp files."""
        feed_dir = resolve_path(self.project_root, self.feeds_cfg[feed_name]["output_dir"])
        if not feed_dir.exists():
            return [], 0

        items: list[tuple[Path, datetime, int]] = []
        tmp_count = 0
        for entry in feed_dir.rglob("*"):
            if not entry.is_file():
                continue
            if entry.name.endswith(".tmp"):
                tmp_count += 1
                continue
            if entry.suffix != ".pb":
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            ts = parse_snapshot_utc(entry.name) or datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
            items.append((entry, ts, st.st_size))

        items.sort(key=lambda row: (row[1], row[0].name))
        return items, tmp_count

    def _load_static_meta(self, zip_path: Path) -> CachedStaticMeta:
        stat = zip_path.stat()
        key = str(zip_path)
        with self._lock:
            cached = self._static_cache.get(key)
            if cached and cached.size_bytes == stat.st_size and cached.mtime_ns == stat.st_mtime_ns:
                return cached

        digest = hashlib.sha256()
        with zip_path.open("rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                digest.update(chunk)
        sha = digest.hexdigest()

        routes: dict[str, dict[str, str]] = {}
        stops: dict[str, dict[str, str]] = {}
        entries: list[dict[str, Any]] = []
        valid_zip = False
        error: str | None = None

        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                valid_zip = True
                for info in zf.infolist():
                    entries.append(
                        {
                            "name": info.filename,
                            "size_bytes": info.file_size,
                            "compress_size": info.compress_size,
                        }
                    )
                names = set(zf.namelist())
                if "routes.txt" in names:
                    with zf.open("routes.txt") as rf:
                        reader = csv.DictReader(io.TextIOWrapper(rf, encoding="utf-8-sig", errors="replace"))
                        for row in reader:
                            rid = (row.get("route_id") or "").strip()
                            if not rid:
                                continue
                            color = (row.get("route_color") or "").strip().lstrip("#")
                            if len(color) != 6:
                                color = "3B6FD8"
                            routes[rid] = {
                                "short_name": (row.get("route_short_name") or rid).strip(),
                                "long_name": (row.get("route_long_name") or "").strip(),
                                "color": f"#{color}",
                                "route_type": (row.get("route_type") or "").strip(),
                            }
                if "stops.txt" in names:
                    with zf.open("stops.txt") as sf:
                        reader = csv.DictReader(io.TextIOWrapper(sf, encoding="utf-8-sig", errors="replace"))
                        for row in reader:
                            sid = (row.get("stop_id") or "").strip()
                            if not sid:
                                continue
                            stops[sid] = {
                                "name": (row.get("stop_name") or sid).strip(),
                                "lat": (row.get("stop_lat") or "").strip(),
                                "lon": (row.get("stop_lon") or "").strip(),
                            }
        except Exception as exc:
            error = str(exc)

        meta = CachedStaticMeta(
            path=str(zip_path),
            size_bytes=stat.st_size,
            mtime_ns=stat.st_mtime_ns,
            sha256=sha,
            valid_zip=valid_zip,
            routes=routes,
            stops=stops,
            entries=entries,
            error=error,
        )
        with self._lock:
            self._static_cache[key] = meta
        return meta

    def _get_static_archives(self) -> tuple[list[dict[str, Any]], CachedStaticMeta | None]:
        static_dir = resolve_path(self.project_root, self.static_cfg["output_dir"])
        if not static_dir.exists():
            return [], None
        zips = sorted(static_dir.glob("gtfs_static_*.zip"))
        out: list[dict[str, Any]] = []
        latest_meta: CachedStaticMeta | None = None
        for zp in zips:
            try:
                meta = self._load_static_meta(zp)
                st = zp.stat()
            except OSError:
                continue
            latest_meta = meta
            out.append(
                {
                    "name": zp.name,
                    "size_bytes": meta.size_bytes,
                    "mtime_utc": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    ),
                    "sha256": meta.sha256,
                    "valid_zip": meta.valid_zip,
                    "error": meta.error,
                    "route_count": len(meta.routes),
                    "stop_count": len(meta.stops),
                    "entries": meta.entries,
                }
            )
        return out, latest_meta

    def _get_process_and_task(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            proc_ts, proc_val = self._proc_cache
            task_ts, task_val = self._task_cache

        if (now - proc_ts) >= 8.0 or not proc_val:
            proc_val = self._probe_processes()
            with self._lock:
                self._proc_cache = (now, proc_val)

        if (now - task_ts) >= 25.0 or not task_val:
            task_val = self._probe_scheduled_task()
            with self._lock:
                self._task_cache = (now, task_val)

        return {
            **proc_val,
            "scheduled_task": task_val,
        }

    def _probe_processes(self) -> dict[str, Any]:
        if sys.platform != "win32":
            return {"available": False, "running": False, "processes": [], "error": "Non-Windows host"}
        ps_cmd = (
            "Get-CimInstance Win32_Process -Filter \"Name like 'python%'\" | "
            "Where-Object { $_.CommandLine -like '*marta_logger.py*' } | "
            "Select-Object ProcessId, ParentProcessId, Name, CreationDate, CommandLine | "
            "ConvertTo-Json -Compress"
        )
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                timeout=4.0,
                creationflags=creation_flags,
            )
            if proc.returncode != 0:
                msg = (proc.stderr or proc.stdout or "Query failed").strip().splitlines()[0]
                return {"available": False, "running": None, "processes": [], "error": msg}
            raw_out = proc.stdout.strip()
            if not raw_out:
                return {"available": True, "running": False, "processes": [], "error": None}
            parsed = json.loads(raw_out)
            if isinstance(parsed, dict):
                parsed = [parsed]
            processes: list[dict[str, Any]] = []
            for row in parsed:
                created_raw = row.get("CreationDate")
                created_str = str(created_raw) if created_raw is not None else None
                if created_str and created_str.startswith("/Date(") and created_str.endswith(")/"):
                    try:
                        ms = int(created_str[6:-2].split("+")[0].split("-")[0])
                        created_dt = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
                        created_str = created_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
                    except Exception:
                        pass
                processes.append(
                    {
                        "pid": row.get("ProcessId"),
                        "ppid": row.get("ParentProcessId"),
                        "name": row.get("Name"),
                        "started_at": created_str,
                        "command_line": row.get("CommandLine"),
                    }
                )
            return {
                "available": True,
                "running": len(processes) > 0,
                "processes": processes,
                "error": None,
            }
        except Exception as exc:
            return {"available": False, "running": None, "processes": [], "error": str(exc)}

    def _probe_scheduled_task(self) -> dict[str, Any]:
        if sys.platform != "win32":
            return {"queried": False, "registered": None, "state": "Unavailable", "detail": "Non-Windows host"}
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                ["schtasks", "/Query", "/TN", TASK_NAME, "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                timeout=4.0,
                creationflags=creation_flags,
            )
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or "").strip()
                if "cannot find the file specified" in err.lower():
                    return {
                        "queried": True,
                        "registered": False,
                        "state": "Not registered",
                        "detail": f"Task '{TASK_NAME}' does not exist in Task Scheduler",
                    }
                return {
                    "queried": False,
                    "registered": None,
                    "state": "Unavailable",
                    "detail": err.splitlines()[0] if err else "Access denied",
                }
            line = proc.stdout.strip().splitlines()[0] if proc.stdout.strip() else ""
            cols = next(csv.reader([line])) if line else []
            state = cols[2] if len(cols) >= 3 else "Registered"
            return {
                "queried": True,
                "registered": True,
                "state": state,
                "detail": line,
            }
        except Exception as exc:
            return {"queried": False, "registered": None, "state": "Unavailable", "detail": str(exc)}

    def _get_dir_sizes(self) -> dict[str, int]:
        now = time.monotonic()
        with self._lock:
            ts, cached = self._dir_size_cache
        if (now - ts) < 15.0 and cached:
            return cached

        def dir_bytes(path: Path) -> int:
            if not path.exists():
                return 0
            total = 0
            for item in path.rglob("*"):
                if item.is_file():
                    try:
                        total += item.stat().st_size
                    except OSError:
                        pass
            return total

        sizes = {
            "vehicle_positions": dir_bytes(resolve_path(self.project_root, self.feeds_cfg["vehicle_positions"]["output_dir"])),
            "trip_updates": dir_bytes(resolve_path(self.project_root, self.feeds_cfg["trip_updates"]["output_dir"])),
            "static": dir_bytes(resolve_path(self.project_root, self.static_cfg["output_dir"])),
            "logs": dir_bytes(self.log_file.parent),
        }
        sizes["data_total"] = sizes["vehicle_positions"] + sizes["trip_updates"] + sizes["static"]
        sizes["project_total"] = dir_bytes(self.project_root)

        with self._lock:
            self._dir_size_cache = (now, sizes)
        return sizes

    def parse_logs(self, level_filter: str = "ALL", query: str = "", limit: int = 200) -> dict[str, Any]:
        now_utc = utc_now()
        cutoff_24h = now_utc - timedelta(hours=24)
        counts_24h = {"INFO": 0, "WARNING": 0, "ERROR": 0}
        heartbeat_24h = 0
        stale_24h = 0
        retry_24h = 0
        last_heartbeat: str | None = None
        all_entries: list[dict[str, str]] = []
        total_lines = 0

        if self.log_file.parent.exists():
            log_files = sorted(
                (p for p in self.log_file.parent.glob(f"{self.log_file.name}*") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
            )
            for path in log_files:
                try:
                    with path.open("r", encoding="utf-8", errors="replace") as f:
                        for raw_line in f:
                            line = raw_line.rstrip("\r\n")
                            if not line:
                                continue
                            total_lines += 1
                            parts = line.split(" | ", 2)
                            if len(parts) == 3:
                                ts_str, level, message = parts[0].strip(), parts[1].strip(), parts[2]
                            else:
                                ts_str, level, message = "", "INFO", line
                            ts_dt = parse_iso_utc(ts_str)
                            if ts_dt and ts_dt >= cutoff_24h:
                                if level in counts_24h:
                                    counts_24h[level] += 1
                                if "HEARTBEAT" in message:
                                    heartbeat_24h += 1
                                    last_heartbeat = line
                                if "STALE FEED" in message:
                                    stale_24h += 1
                                if message.startswith("RETRY ["):
                                    retry_24h += 1
                            elif "HEARTBEAT" in message:
                                last_heartbeat = line
                            all_entries.append(
                                {
                                    "ts": ts_str,
                                    "level": level,
                                    "message": message,
                                    "source": path.name,
                                }
                            )
                except OSError:
                    continue

        level_up = level_filter.upper()
        q = query.strip().lower()
        filtered: list[dict[str, str]] = []
        for entry in reversed(all_entries):
            if level_up != "ALL" and entry["level"] != level_up:
                continue
            if q and q not in entry["message"].lower() and q not in entry["ts"].lower() and q not in entry["level"].lower():
                continue
            filtered.append(entry)
            if len(filtered) >= limit:
                break

        return {
            "log_file": str(self.log_file),
            "total_lines_scanned": total_lines,
            "counts_24h": counts_24h,
            "heartbeat_count_24h": heartbeat_24h,
            "stale_warnings_24h": stale_24h,
            "retry_warnings_24h": retry_24h,
            "last_heartbeat": last_heartbeat,
            "entries": filtered,
        }

    def _analyze_feed(
        self,
        feed_name: str,
        now_utc: datetime,
        window: int,
    ) -> tuple[dict[str, Any], list[tuple[Path, datetime, int]]]:
        items, tmp_count = self._list_feed_files(feed_name)
        today_str = now_utc.strftime("%Y-%m-%d")
        total_files = len(items)
        today_files = sum(1 for p, ts, _ in items if ts.strftime("%Y-%m-%d") == today_str)

        if not items:
            return (
                {
                    "feed_name": feed_name,
                    "total_files": 0,
                    "today_files": 0,
                    "latest_file": None,
                    "latest_ts_utc": None,
                    "latest_age_sec": None,
                    "latest_size_bytes": 0,
                    "avg_size_bytes": 0,
                    "min_size_bytes": 0,
                    "max_size_bytes": 0,
                    "expected_per_day": int(round(86400.0 / self.poll_interval)),
                    "projected_bytes_per_day": 0,
                    "cadence": {
                        "count": 0,
                        "min_sec": None,
                        "median_sec": None,
                        "mean_sec": None,
                        "max_sec": None,
                        "std_sec": None,
                        "late_count": 0,
                        "gap_threshold_sec": self.poll_interval * 1.5,
                        "gaps": [],
                    },
                    "integrity": {
                        "checked": 0,
                        "parsed_ok": 0,
                        "failed": 0,
                        "empty_files": 0,
                        "tmp_files": tmp_count,
                        "unique_hashes": 0,
                        "header_ts_changes": 0,
                        "max_header_unchanged_sec": 0,
                        "is_stale": False,
                        "failures_sample": [],
                    },
                    "timeline": [],
                },
                [],
            )

        sizes_all = [sz for _, _, sz in items]
        avg_size = sum(sizes_all) / len(sizes_all)
        expected_per_day = int(round(86400.0 / self.poll_interval))

        # Cadence across recent window (and gap scan across all files)
        gap_threshold = self.poll_interval * 1.5
        all_intervals: list[float] = []
        gaps: list[dict[str, Any]] = []
        for idx in range(1, len(items)):
            prev_p, prev_ts, _ = items[idx - 1]
            curr_p, curr_ts, _ = items[idx]
            dt_sec = (curr_ts - prev_ts).total_seconds()
            all_intervals.append(dt_sec)
            if dt_sec > gap_threshold:
                gaps.append(
                    {
                        "from_file": prev_p.name,
                        "to_file": curr_p.name,
                        "from_ts": prev_ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "to_ts": curr_ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "gap_sec": round(dt_sec, 1),
                        "missed_polls_est": max(1, int(round(dt_sec / self.poll_interval)) - 1),
                    }
                )

        max_parse = MAX_VP_FULL_PARSE if feed_name == "vehicle_positions" else MAX_TU_FULL_PARSE
        parse_count = min(max(10, window), max_parse, len(items))
        slice_items = items[-parse_count:]

        timeline: list[dict[str, Any]] = []
        parsed_ok = 0
        failed = 0
        empty_files = 0
        unique_hashes: set[str] = set()
        failures_sample: list[dict[str, str]] = []

        header_changes = 0
        prev_header_ts: int | None = None
        last_change_ts: datetime | None = None
        max_unchanged_sec = 0.0
        current_unchanged_sec = 0.0

        prev_item_ts: datetime | None = None
        if len(items) > parse_count:
            prev_item_ts = items[-parse_count - 1][1]

        for p, ts, sz in slice_items:
            if sz == 0:
                empty_files += 1
            meta = self._get_snapshot_meta(p)
            if meta.parse_ok:
                parsed_ok += 1
            else:
                failed += 1
                if len(failures_sample) < 10:
                    failures_sample.append({"file": p.name, "error": meta.error or "Parse failed"})

            unique_hashes.add(meta.sha256)
            interval_sec = round((ts - prev_item_ts).total_seconds(), 2) if prev_item_ts else None
            prev_item_ts = ts

            latency_sec: float | None = None
            if meta.header_ts and meta.header_ts > 0:
                latency_sec = round(ts.timestamp() - meta.header_ts, 2)
                if prev_header_ts is None:
                    last_change_ts = ts
                elif meta.header_ts != prev_header_ts:
                    current_unchanged_sec = 0.0
                    header_changes += 1
                    last_change_ts = ts
                else:
                    if last_change_ts is not None:
                        dur = (ts - last_change_ts).total_seconds()
                        max_unchanged_sec = max(max_unchanged_sec, dur)
                        current_unchanged_sec = dur
                prev_header_ts = meta.header_ts

            timeline.append(
                {
                    "file": p.name,
                    "rel_dir": p.parent.name,
                    "ts_utc": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "ts_epoch": ts.timestamp(),
                    "size_bytes": sz,
                    "interval_sec": interval_sec,
                    "header_ts": meta.header_ts,
                    "latency_sec": latency_sec,
                    "entity_count": meta.entity_count,
                    "sha256_short": meta.sha256[:12],
                    "sha256": meta.sha256,
                    "parse_ok": meta.parse_ok,
                    "error": meta.error,
                }
            )

        latest_p, latest_ts, latest_sz = items[-1]
        latest_age_sec = (now_utc - latest_ts).total_seconds()

        summary = {
            "feed_name": feed_name,
            "url": self.feeds_cfg[feed_name]["url"],
            "total_files": total_files,
            "today_files": today_files,
            "latest_file": latest_p.name,
            "latest_ts_utc": latest_ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "latest_age_sec": round(latest_age_sec, 1),
            "latest_size_bytes": latest_sz,
            "avg_size_bytes": round(avg_size, 1),
            "min_size_bytes": min(sizes_all),
            "max_size_bytes": max(sizes_all),
            "expected_per_day": expected_per_day,
            "projected_bytes_per_day": int(round(avg_size * expected_per_day)),
            "cadence": {
                "count": len(all_intervals),
                "min_sec": round(min(all_intervals), 2) if all_intervals else None,
                "median_sec": round(statistics.median(all_intervals), 2) if all_intervals else None,
                "mean_sec": round(statistics.mean(all_intervals), 2) if all_intervals else None,
                "max_sec": round(max(all_intervals), 2) if all_intervals else None,
                "std_sec": round(statistics.pstdev(all_intervals), 2) if len(all_intervals) >= 2 else 0.0,
                "late_count": len(gaps),
                "gap_threshold_sec": gap_threshold,
                "gaps": list(reversed(gaps[-30:])),
                "intervals_window": [
                    round(r["interval_sec"], 2) for r in timeline if r["interval_sec"] is not None
                ],
            },
            "integrity": {
                "checked": len(slice_items),
                "parsed_ok": parsed_ok,
                "failed": failed,
                "empty_files": empty_files,
                "tmp_files": tmp_count,
                "unique_hashes": len(unique_hashes),
                "duplicate_hashes": len(slice_items) - len(unique_hashes),
                "header_ts_changes": header_changes,
                "max_header_unchanged_sec": round(max_unchanged_sec, 1),
                "current_header_unchanged_sec": round(current_unchanged_sec, 1),
                "is_stale": current_unchanged_sec >= self.stale_threshold,
                "failures_sample": failures_sample,
            },
            "timeline": timeline,
        }
        return summary, items

    def _compute_vp_diff(
        self,
        prev_path: Path,
        curr_path: Path,
        static_routes: dict[str, dict[str, str]],
    ) -> dict[str, Any]:
        prev_raw = prev_path.read_bytes()
        curr_raw = curr_path.read_bytes()
        prev_sha = hashlib.sha256(prev_raw).hexdigest()
        curr_sha = hashlib.sha256(curr_raw).hexdigest()

        prev_feed = gtfs_realtime_pb2.FeedMessage()
        curr_feed = gtfs_realtime_pb2.FeedMessage()
        prev_feed.ParseFromString(prev_raw)
        curr_feed.ParseFromString(curr_raw)

        def extract_map(feed: gtfs_realtime_pb2.FeedMessage) -> dict[str, dict[str, Any]]:
            out: dict[str, dict[str, Any]] = {}
            for ent in feed.entity:
                if not ent.HasField("vehicle"):
                    continue
                v = ent.vehicle
                vid = v.vehicle.id or v.vehicle.label or ent.id
                out[vid] = {
                    "id": vid,
                    "label": v.vehicle.label or vid,
                    "route_id": v.trip.route_id,
                    "lat": float(v.position.latitude),
                    "lon": float(v.position.longitude),
                    "speed_mph": round(float(v.position.speed) * 2.23694, 1),
                    "timestamp": int(v.timestamp),
                }
            return out

        p_map = extract_map(prev_feed)
        c_map = extract_map(curr_feed)

        p_ids = set(p_map.keys())
        c_ids = set(c_map.keys())
        common = p_ids & c_ids
        added = sorted(c_ids - p_ids)
        dropped = sorted(p_ids - c_ids)

        moved: list[dict[str, Any]] = []
        stationary = 0
        distances: list[float] = []
        ts_changed = 0

        for vid in common:
            a = p_map[vid]
            b = c_map[vid]
            dist = haversine_m(a["lat"], a["lon"], b["lat"], b["lon"])
            distances.append(dist)
            if b["timestamp"] != a["timestamp"]:
                ts_changed += 1
            if dist >= 1.0:
                rinfo = static_routes.get(b["route_id"], {})
                moved.append(
                    {
                        "id": vid,
                        "label": b["label"],
                        "route_short": rinfo.get("short_name", b["route_id"] or "?"),
                        "distance_m": round(dist, 1),
                        "speed_mph": b["speed_mph"],
                        "prev_lat": round(a["lat"], 6),
                        "prev_lon": round(a["lon"], 6),
                        "curr_lat": round(b["lat"], 6),
                        "curr_lon": round(b["lon"], 6),
                        "gps_delta_sec": b["timestamp"] - a["timestamp"],
                    }
                )
            else:
                stationary += 1

        moved.sort(key=lambda row: row["distance_m"], reverse=True)
        prev_ht = int(prev_feed.header.timestamp)
        curr_ht = int(curr_feed.header.timestamp)
        return {
            "prev_file": prev_path.name,
            "curr_file": curr_path.name,
            "prev_sha256": prev_sha,
            "curr_sha256": curr_sha,
            "hashes_identical": prev_sha == curr_sha,
            "prev_header_ts": prev_ht,
            "curr_header_ts": curr_ht,
            "header_delta_sec": curr_ht - prev_ht,
            "bytes_delta": len(curr_raw) - len(prev_raw),
            "prev_count": len(p_map),
            "curr_count": len(c_map),
            "common_vehicles": len(common),
            "moved_vehicles": len(moved),
            "stationary_vehicles": stationary,
            "vehicle_ts_changed": ts_changed,
            "added_vehicles": len(added),
            "dropped_vehicles": len(dropped),
            "median_move_m": round(statistics.median(distances), 1) if distances else 0.0,
            "max_move_m": round(max(distances), 1) if distances else 0.0,
            "sample_movements": moved[:10],
        }

    def _analyze_fleet(
        self,
        vp_path: Path | None,
        tu_path: Path | None,
        static_meta: CachedStaticMeta | None,
    ) -> dict[str, Any]:
        routes_meta = static_meta.routes if static_meta else {}
        stops_meta = static_meta.stops if static_meta else {}

        vp_header: dict[str, Any] = {}
        tu_header: dict[str, Any] = {}
        vehicles: list[dict[str, Any]] = []
        trip_delays: dict[str, int] = {}
        trip_next_stop: dict[str, str] = {}
        tu_route_trips: dict[str, int] = {}
        tu_entity_count = 0
        delay_samples: list[float] = []

        if tu_path and tu_path.exists():
            tu_feed = gtfs_realtime_pb2.FeedMessage()
            tu_feed.ParseFromString(tu_path.read_bytes())
            tu_ts = int(tu_feed.header.timestamp)
            tu_header = {
                "file": tu_path.name,
                "version": str(tu_feed.header.gtfs_realtime_version),
                "incrementality": enum_name(
                    gtfs_realtime_pb2.FeedHeader.Incrementality,
                    int(tu_feed.header.incrementality),
                ),
                "timestamp": tu_ts,
                "timestamp_utc": datetime.fromtimestamp(tu_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                if tu_ts > 0
                else None,
                "entity_count": len(tu_feed.entity),
            }
            tu_entity_count = len(tu_feed.entity)

            for ent in tu_feed.entity:
                if not ent.HasField("trip_update"):
                    continue
                tu = ent.trip_update
                tid = tu.trip.trip_id or ent.id
                rid = tu.trip.route_id
                if rid:
                    tu_route_trips[rid] = tu_route_trips.get(rid, 0) + 1

                # Pick the next upcoming stop_time_update relative to header timestamp
                chosen_delay: int | None = None
                chosen_stop: str | None = None
                fallback_delay: int | None = None
                fallback_stop: str | None = None
                for stu in tu.stop_time_update:
                    arr = stu.arrival if stu.HasField("arrival") else None
                    dep = stu.departure if stu.HasField("departure") else None
                    evt = arr or dep
                    if evt is None:
                        continue
                    d: int | None = None
                    if evt.HasField("delay"):
                        d = int(evt.delay)
                    elif evt.HasField("time") and evt.HasField("scheduled_time"):
                        d = int(evt.time) - int(evt.scheduled_time)
                    if d is None:
                        continue
                    if fallback_delay is None:
                        fallback_delay = d
                        fallback_stop = stu.stop_id or None
                    evt_time = int(evt.time) if evt.HasField("time") else 0
                    if evt_time >= tu_ts - 30:
                        chosen_delay = d
                        chosen_stop = stu.stop_id or None
                        break

                final_delay = chosen_delay if chosen_delay is not None else fallback_delay
                final_stop = chosen_stop if chosen_stop is not None else fallback_stop
                if final_delay is not None:
                    # Clamp obvious bad feed sentinel values only for display chart? No, keep raw!
                    trip_delays[tid] = final_delay
                    delay_samples.append(float(final_delay))
                if final_stop:
                    trip_next_stop[tid] = final_stop

        occupancy_counts: dict[str, int] = {}
        occupancy_pcts: list[float] = []
        speeds_mph: list[float] = []
        gps_ages: list[float] = []
        gps_age_buckets = {"under_30s": 0, "s_30_60": 0, "s_60_120": 0, "over_120s": 0}
        route_groups: dict[str, list[dict[str, Any]]] = {}

        if vp_path and vp_path.exists():
            vp_feed = gtfs_realtime_pb2.FeedMessage()
            vp_feed.ParseFromString(vp_path.read_bytes())
            vp_ts = int(vp_feed.header.timestamp)
            vp_header = {
                "file": vp_path.name,
                "version": str(vp_feed.header.gtfs_realtime_version),
                "incrementality": enum_name(
                    gtfs_realtime_pb2.FeedHeader.Incrementality,
                    int(vp_feed.header.incrementality),
                ),
                "timestamp": vp_ts,
                "timestamp_utc": datetime.fromtimestamp(vp_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                if vp_ts > 0
                else None,
                "entity_count": len(vp_feed.entity),
            }

            for ent in vp_feed.entity:
                if not ent.HasField("vehicle"):
                    continue
                v = ent.vehicle
                rid = v.trip.route_id or "UNASSIGNED"
                tid = v.trip.trip_id or ""
                rinfo = routes_meta.get(rid, {})
                occ_status = (
                    enum_name(gtfs_realtime_pb2.VehiclePosition.OccupancyStatus, int(v.occupancy_status))
                    if v.HasField("occupancy_status")
                    else "NOT_REPORTED"
                )
                occupancy_counts[occ_status] = occupancy_counts.get(occ_status, 0) + 1
                occ_pct = int(v.occupancy_percentage) if v.HasField("occupancy_percentage") else None
                if occ_pct is not None:
                    occupancy_pcts.append(float(occ_pct))

                speed_mps = float(v.position.speed) if v.position.HasField("speed") else 0.0
                speed_mph = round(speed_mps * 2.23694, 1)
                speeds_mph.append(speed_mph)

                v_ts = int(v.timestamp) if v.HasField("timestamp") else 0
                gps_age = max(0, vp_ts - v_ts) if (vp_ts > 0 and v_ts > 0) else None
                if gps_age is not None:
                    gps_ages.append(float(gps_age))
                    if gps_age < 30:
                        gps_age_buckets["under_30s"] += 1
                    elif gps_age < 60:
                        gps_age_buckets["s_30_60"] += 1
                    elif gps_age < 120:
                        gps_age_buckets["s_60_120"] += 1
                    else:
                        gps_age_buckets["over_120s"] += 1

                stop_id = v.stop_id or trip_next_stop.get(tid)
                stop_name = stops_meta.get(stop_id, {}).get("name") if stop_id else None
                delay_sec = trip_delays.get(tid)

                veh_obj = {
                    "entity_id": ent.id,
                    "id": v.vehicle.id or ent.id,
                    "label": v.vehicle.label or v.vehicle.id or ent.id,
                    "route_id": rid,
                    "route_short": rinfo.get("short_name", rid),
                    "route_long": rinfo.get("long_name", ""),
                    "route_color": rinfo.get("color", "#3B6FD8"),
                    "trip_id": tid,
                    "lat": round(float(v.position.latitude), 6),
                    "lon": round(float(v.position.longitude), 6),
                    "bearing": round(float(v.position.bearing), 1) if v.position.HasField("bearing") else None,
                    "speed_mps": round(speed_mps, 2),
                    "speed_mph": speed_mph,
                    "timestamp": v_ts,
                    "gps_age_sec": gps_age,
                    "occupancy_status": occ_status,
                    "occupancy_pct": occ_pct,
                    "stop_id": stop_id,
                    "stop_name": stop_name,
                    "delay_sec": delay_sec,
                }
                vehicles.append(veh_obj)
                route_groups.setdefault(rid, []).append(veh_obj)

        # Route aggregation & straight-line spatial bunching pairs (<400m)
        all_route_ids = sorted(set(route_groups.keys()) | set(tu_route_trips.keys()))
        routes_out: list[dict[str, Any]] = []
        bunching_alerts: list[dict[str, Any]] = []

        for rid in all_route_ids:
            rinfo = routes_meta.get(rid, {})
            grp = route_groups.get(rid, [])
            r_speeds = [v["speed_mph"] for v in grp]
            r_occs = [v["occupancy_pct"] for v in grp if v["occupancy_pct"] is not None]
            r_delays = [v["delay_sec"] for v in grp if v["delay_sec"] is not None]
            r_ages = [v["gps_age_sec"] for v in grp if v["gps_age_sec"] is not None]

            pair_count = 0
            min_pair_m: float | None = None
            if len(grp) >= 2 and rid != "UNASSIGNED":
                for i in range(len(grp)):
                    for j in range(i + 1, len(grp)):
                        d_m = haversine_m(grp[i]["lat"], grp[i]["lon"], grp[j]["lat"], grp[j]["lon"])
                        if min_pair_m is None or d_m < min_pair_m:
                            min_pair_m = d_m
                        if d_m < 400.0:
                            pair_count += 1
                            bunching_alerts.append(
                                {
                                    "route_id": rid,
                                    "route_short": rinfo.get("short_name", rid),
                                    "route_long": rinfo.get("long_name", ""),
                                    "route_color": rinfo.get("color", "#3B6FD8"),
                                    "bus_a": grp[i]["label"],
                                    "bus_b": grp[j]["label"],
                                    "distance_m": round(d_m, 1),
                                    "lat": round((grp[i]["lat"] + grp[j]["lat"]) / 2.0, 5),
                                    "lon": round((grp[i]["lon"] + grp[j]["lon"]) / 2.0, 5),
                                }
                            )

            routes_out.append(
                {
                    "route_id": rid,
                    "route_short": rinfo.get("short_name", rid),
                    "route_long": rinfo.get("long_name", ""),
                    "route_color": rinfo.get("color", "#3B6FD8"),
                    "vp_buses": len(grp),
                    "tu_trips": tu_route_trips.get(rid, 0),
                    "avg_speed_mph": round(statistics.mean(r_speeds), 1) if r_speeds else None,
                    "avg_occupancy_pct": round(statistics.mean(r_occs), 1) if r_occs else None,
                    "median_delay_sec": round(statistics.median(r_delays), 0) if r_delays else None,
                    "max_delay_sec": max(r_delays) if r_delays else None,
                    "delay_samples": len(r_delays),
                    "median_gps_age_sec": round(statistics.median(r_ages), 0) if r_ages else None,
                    "bunching_pairs": pair_count,
                    "min_pair_m": round(min_pair_m, 0) if min_pair_m is not None else None,
                }
            )

        routes_out.sort(key=lambda r: (-(r["vp_buses"]), -(r["tu_trips"]), r["route_short"]))
        bunching_alerts.sort(key=lambda b: b["distance_m"])

        delay_buckets = {
            "early_gt_120": 0,
            "on_time": 0,
            "late_2_5": 0,
            "late_5_15": 0,
            "severe_gt_15": 0,
        }
        for d in delay_samples:
            if d < -120:
                delay_buckets["early_gt_120"] += 1
            elif d <= 120:
                delay_buckets["on_time"] += 1
            elif d <= 300:
                delay_buckets["late_2_5"] += 1
            elif d <= 900:
                delay_buckets["late_5_15"] += 1
            else:
                delay_buckets["severe_gt_15"] += 1

        moving = sum(1 for s in speeds_mph if s >= 1.5)
        stopped = len(speeds_mph) - moving

        return {
            "vp_header": vp_header,
            "tu_header": tu_header,
            "static_loaded": static_meta is not None and static_meta.valid_zip,
            "static_file": Path(static_meta.path).name if static_meta else None,
            "static_route_count": len(routes_meta),
            "static_stop_count": len(stops_meta),
            "summary": {
                "active_buses": len(vehicles),
                "active_trips": tu_entity_count,
                "active_routes_vp": len([k for k in route_groups if route_groups[k]]),
                "active_routes_tu": len(tu_route_trips),
                "avg_speed_mph": round(statistics.mean(speeds_mph), 1) if speeds_mph else 0.0,
                "moving_buses": moving,
                "stopped_buses": stopped,
                "avg_occupancy_pct": round(statistics.mean(occupancy_pcts), 1) if occupancy_pcts else None,
                "median_gps_age_sec": round(statistics.median(gps_ages), 0) if gps_ages else None,
                "max_gps_age_sec": round(max(gps_ages), 0) if gps_ages else None,
                "gps_age_buckets": gps_age_buckets,
                "occupancy_counts": occupancy_counts,
                "bunching_pair_count": len(bunching_alerts),
                "delay_stats": {
                    "count": len(delay_samples),
                    "min_sec": round(min(delay_samples), 0) if delay_samples else None,
                    "p10_sec": round(percentile(delay_samples, 10) or 0, 0) if delay_samples else None,
                    "median_sec": round(statistics.median(delay_samples), 0) if delay_samples else None,
                    "mean_sec": round(statistics.mean(delay_samples), 0) if delay_samples else None,
                    "p90_sec": round(percentile(delay_samples, 90) or 0, 0) if delay_samples else None,
                    "max_sec": round(max(delay_samples), 0) if delay_samples else None,
                    "buckets": delay_buckets,
                },
            },
            "vehicles": vehicles,
            "routes": routes_out,
            "bunching_alerts": bunching_alerts[:40],
        }

    def build_overview(self, window: int = 60) -> dict[str, Any]:
        now_utc = utc_now()
        window = max(10, min(window, 360))

        vp_summary, vp_items = self._analyze_feed("vehicle_positions", now_utc, window)
        tu_summary, tu_items = self._analyze_feed("trip_updates", now_utc, window)
        static_archives, static_meta = self._get_static_archives()
        routes_meta = static_meta.routes if static_meta else {}

        vp_diff = None
        if len(vp_items) >= 2:
            try:
                vp_diff = self._compute_vp_diff(vp_items[-2][0], vp_items[-1][0], routes_meta)
            except Exception as exc:
                vp_diff = {"error": str(exc)}

        fleet = self._analyze_fleet(
            vp_items[-1][0] if vp_items else None,
            tu_items[-1][0] if tu_items else None,
            static_meta,
        )

        proc = self._get_process_and_task()
        logs = self.parse_logs(limit=150)
        sizes = self._get_dir_sizes()

        usage = shutil.disk_usage(self.project_root)
        free_gb = usage.free / (1024 ** 3)
        total_gb = usage.total / (1024 ** 3)
        used_gb = usage.used / (1024 ** 3)

        projected_daily_bytes = (
            vp_summary["projected_bytes_per_day"] + tu_summary["projected_bytes_per_day"]
        )
        runway_days = (
            (usage.free / projected_daily_bytes) if projected_daily_bytes > 0 else None
        )

        # Build strict, verifiable 7-point audit checklist
        checks: list[dict[str, str]] = []

        # 1. Process check
        if proc.get("running") is True:
            pids = ", ".join(str(p.get("pid")) for p in proc.get("processes", []))
            task_state = proc.get("scheduled_task", {}).get("state", "Unknown")
            checks.append(
                {
                    "id": "process",
                    "title": "Logger Process Alive",
                    "status": "pass",
                    "value": f"Running (PID {pids})",
                    "threshold": "At least 1 marta_logger.py process",
                    "detail": f"Task Scheduler '{TASK_NAME}': {task_state}",
                }
            )
        elif proc.get("running") is False:
            checks.append(
                {
                    "id": "process",
                    "title": "Logger Process Alive",
                    "status": "fail",
                    "value": "Not running",
                    "threshold": "At least 1 marta_logger.py process",
                    "detail": f"No active marta_logger.py process detected. Task: {proc.get('scheduled_task', {}).get('state')}",
                }
            )
        else:
            checks.append(
                {
                    "id": "process",
                    "title": "Logger Process Alive",
                    "status": "warn",
                    "value": "Unavailable",
                    "threshold": "At least 1 marta_logger.py process",
                    "detail": proc.get("error") or "Could not query Windows process list",
                }
            )

        # 2. Freshness check (both feeds)
        vp_age = vp_summary["latest_age_sec"]
        tu_age = tu_summary["latest_age_sec"]
        fresh_limit = self.poll_interval * 2.0
        if vp_age is None or tu_age is None:
            fresh_status = "fail"
            fresh_val = "Missing snapshots"
        elif vp_age <= fresh_limit and tu_age <= fresh_limit:
            fresh_status = "pass"
            fresh_val = f"VP {vp_age:.0f}s ago · TU {tu_age:.0f}s ago"
        elif vp_age <= fresh_limit * 2 and tu_age <= fresh_limit * 2:
            fresh_status = "warn"
            fresh_val = f"VP {vp_age:.0f}s ago · TU {tu_age:.0f}s ago"
        else:
            fresh_status = "fail"
            fresh_val = f"VP {vp_age:.0f}s ago · TU {tu_age:.0f}s ago"
        checks.append(
            {
                "id": "freshness",
                "title": "Snapshot Freshness",
                "status": fresh_status,
                "value": fresh_val,
                "threshold": f"Both feeds ≤ {fresh_limit:.0f}s old",
                "detail": f"Latest files: {vp_summary['latest_file'] or 'none'} / {tu_summary['latest_file'] or 'none'}",
            }
        )

        # 3. Cadence / gaps check
        total_gaps = vp_summary["cadence"]["late_count"] + tu_summary["cadence"]["late_count"]
        cad_status = cadence_status((vp_items, tu_items), self.poll_interval)
        cad_val = {"pass": "Latest intervals on time", "warn": "Late or missing interval",
                   "fail": "Repeated late intervals"}[cad_status]
        cad_val += f" · {total_gaps} historical gaps"
        checks.append(
            {
                "id": "cadence",
                "title": "Poll Cadence & Gaps",
                "status": cad_status,
                "value": cad_val,
                "threshold": f"Interval ≈ {self.poll_interval:.0f}s, gap > {self.poll_interval * 1.5:.0f}s",
                "detail": f"Max gap: VP {vp_summary['cadence']['max_sec']}s · TU {tu_summary['cadence']['max_sec']}s",
            }
        )

        # 4. Feed header advancing & hash uniqueness
        vp_int = vp_summary["integrity"]
        tu_int = tu_summary["integrity"]
        if vp_int["checked"] < 2 or tu_int["checked"] < 2:
            adv_status = "warn"
            adv_val = "Need ≥ 2 snapshots"
        elif vp_int["is_stale"] or tu_int["is_stale"]:
            adv_status = "fail"
            adv_val = f"STALE detected (max unchanged VP {vp_int['current_header_unchanged_sec']:.0f}s / TU {tu_int['current_header_unchanged_sec']:.0f}s)"
        elif any(f["timeline"][-1]["sha256"] == f["timeline"][-2]["sha256"]
                 for f in (vp_summary, tu_summary)):
            adv_status = "warn"
            adv_val = "Latest payload repeated"
        elif vp_int["header_ts_changes"] == 0 or tu_int["header_ts_changes"] == 0:
            adv_status = "warn"
            adv_val = f"Header unchanged (VP Δ={vp_int['header_ts_changes']} · TU Δ={tu_int['header_ts_changes']})"
        else:
            adv_status = "pass"
            adv_val = f"VP {vp_int['unique_hashes']}/{vp_int['checked']} unique · TU {tu_int['unique_hashes']}/{tu_int['checked']} unique"
        checks.append(
            {
                "id": "advancing",
                "title": "Live Changes & Uniqueness",
                "status": adv_status,
                "value": adv_val,
                "threshold": f"Unique SHA-256 & header Δ within {self.stale_threshold:.0f}s",
                "detail": f"Header changes observed: VP {vp_int['header_ts_changes']}×, TU {tu_int['header_ts_changes']}×",
            }
        )

        # 5. Protobuf parse integrity & tmp/empty check
        checked_total = vp_int["checked"] + tu_int["checked"]
        ok_total = vp_int["parsed_ok"] + tu_int["parsed_ok"]
        bad_total = vp_int["failed"] + tu_int["failed"]
        empty_total = vp_int["empty_files"] + tu_int["empty_files"]
        tmp_total = vp_int["tmp_files"] + tu_int["tmp_files"]
        if checked_total == 0:
            int_status = "fail"
        elif bad_total > 0 or empty_total > 0:
            int_status = "fail"
        elif tmp_total > 0:
            int_status = "warn"
        else:
            int_status = "pass"
        checks.append(
            {
                "id": "integrity",
                "title": "Protobuf Parse Integrity",
                "status": int_status,
                "value": f"{ok_total}/{checked_total} valid · {bad_total} corrupt · {tmp_total} .tmp",
                "threshold": "100% valid, 0 empty, 0 orphaned .tmp",
                "detail": f"Empty files: {empty_total} · Checked window: VP {vp_int['checked']}, TU {tu_int['checked']}",
            }
        )

        # 6. Coordinate movement proof
        if vp_diff and not vp_diff.get("error"):
            moved = vp_diff["moved_vehicles"]
            common = vp_diff["common_vehicles"]
            if overnight_idle(vp_diff, now_utc.astimezone().hour):
                mov_status = "pass"
                mov_val = "Overnight · no buses reported, movement check skipped"
            elif moved > 0:
                mov_status = "pass"
                mov_val = f"{moved}/{common} buses moved (max {vp_diff['max_move_m']}m)"
            else:
                mov_status = "warn"
                mov_val = f"0/{common} buses moved between last 2 polls"
            mov_detail = f"Header Δ {vp_diff['header_delta_sec']}s · {vp_diff['vehicle_ts_changed']} vehicle GPS timestamps updated"
        else:
            mov_status = "warn"
            mov_val = "Need ≥ 2 VP snapshots"
            mov_detail = vp_diff.get("error", "") if isinstance(vp_diff, dict) else ""
        checks.append(
            {
                "id": "movement",
                "title": "Real Bus Movement Proof",
                "status": mov_status,
                "value": mov_val,
                "threshold": "Vehicles change coordinates across polls",
                "detail": mov_detail,
            }
        )

        # 7. Errors, Disk & Static GTFS
        err_24h = logs["counts_24h"]["ERROR"]
        warn_24h = logs["counts_24h"]["WARNING"]
        has_static = static_meta is not None and static_meta.valid_zip
        storage_status = disk_status(runway_days)
        sys_status = storage_status if has_static else "fail"
        runway_str = f"{runway_days:.2f} days" if runway_days is not None else "unknown"
        checks.append(
            {
                "id": "system",
                "title": "Disk & Static GTFS",
                "status": sys_status,
                "value": f"{free_gb:.1f} GB free · Estimated runway: {runway_str} · Static {'OK' if has_static else 'MISSING'}",
                "threshold": "Warn below 10 days or unknown · Fail below 3 days or invalid schedule",
                "detail": f"24h history: {err_24h} errors · {warn_24h} warnings (see logs)",
            }
        )

        pass_count = sum(1 for c in checks if c["status"] == "pass")
        fail_count = sum(1 for c in checks if c["status"] == "fail")
        warn_count = sum(1 for c in checks if c["status"] == "warn")
        if fail_count > 0:
            v_level, v_label = "critical", "ATTENTION REQUIRED"
            v_summary = f"{fail_count} check(s) failed, {warn_count} warning(s), {pass_count}/{len(checks)} passed."
        elif warn_count > 0:
            v_level, v_label = "warn", "MOSTLY HEALTHY (WARNINGS)"
            v_summary = f"{pass_count}/{len(checks)} checks passed, {warn_count} warning(s) to review."
        else:
            v_level, v_label = "healthy", "VERIFIED & COLLECTING"
            v_summary = f"All {len(checks)}/{len(checks)} live verification checks passed."

        return {
            "generated_at_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "generated_at_local": now_utc.astimezone().strftime("%Y-%m-%d %H:%M:%S %Z"),
            "window": window,
            "config": {
                "project_root": str(self.project_root),
                "poll_interval_seconds": self.poll_interval,
                "stale_feed_threshold_seconds": self.stale_threshold,
                "low_disk_warning_gb": self.low_disk_warning_gb,
                "static_url": self.static_cfg.get("url"),
                "feeds": {k: v["url"] for k, v in self.feeds_cfg.items()},
            },
            "verdict": {
                "level": v_level,
                "label": v_label,
                "summary": v_summary,
                "score_pass": pass_count,
                "score_warn": warn_count,
                "score_fail": fail_count,
                "score_total": len(checks),
            },
            "checks": checks,
            "process": proc,
            "feeds": {
                "vehicle_positions": vp_summary,
                "trip_updates": tu_summary,
            },
            "vp_diff": vp_diff,
            "fleet": fleet,
            "storage": {
                "data_bytes": sizes["data_total"],
                "project_bytes": sizes["project_total"],
                "by_dir": {
                    "vehicle_positions": sizes["vehicle_positions"],
                    "trip_updates": sizes["trip_updates"],
                    "static": sizes["static"],
                    "logs": sizes["logs"],
                },
                "free_gb": round(free_gb, 2),
                "total_gb": round(total_gb, 2),
                "used_gb": round(used_gb, 2),
                "low_disk_warning_gb": self.low_disk_warning_gb,
                "projected_daily_bytes": projected_daily_bytes,
                "projected_weekly_bytes": projected_daily_bytes * 7,
                "projected_monthly_bytes": projected_daily_bytes * 30,
                "disk_status": storage_status,
                "runway_days": round(runway_days, 2) if runway_days is not None else None,
            },
            "logs": logs,
            "static_archives": static_archives,
        }

    def list_snapshots(self, feed_name: str, limit: int = 80) -> dict[str, Any]:
        if feed_name not in self.feeds_cfg:
            raise ValueError(f"Unknown feed: {feed_name}")
        items, _ = self._list_feed_files(feed_name)
        slice_items = list(reversed(items[-max(1, min(limit, 250)):]))
        rows = []
        for p, ts, sz in slice_items:
            meta = self._get_snapshot_meta(p)
            rows.append(
                {
                    "file": p.name,
                    "date_dir": p.parent.name,
                    "ts_utc": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "size_bytes": sz,
                    "sha256_short": meta.sha256[:12],
                    "sha256": meta.sha256,
                    "header_ts": meta.header_ts,
                    "entity_count": meta.entity_count,
                    "parse_ok": meta.parse_ok,
                    "error": meta.error,
                }
            )
        return {"feed": feed_name, "total_available": len(items), "snapshots": rows}

    def inspect_snapshot(self, feed_name: str, filename: str) -> dict[str, Any]:
        if feed_name not in self.feeds_cfg:
            raise ValueError(f"Unknown feed: {feed_name}")
        if not SNAPSHOT_NAME_RE.match(filename):
            raise ValueError("Invalid snapshot filename format")

        feed_dir = resolve_path(self.project_root, self.feeds_cfg[feed_name]["output_dir"]).resolve()
        items, _ = self._list_feed_files(feed_name)
        target_idx: int | None = None
        for idx, (p, _, _) in enumerate(items):
            if p.name == filename:
                target_idx = idx
                break
        if target_idx is None:
            raise FileNotFoundError(f"Snapshot not found: {filename}")

        target_path = items[target_idx][0].resolve()
        if feed_dir not in target_path.parents:
            raise ValueError("Path escapes feed directory")

        _, static_meta = self._get_static_archives()
        routes_meta = static_meta.routes if static_meta else {}
        raw = target_path.read_bytes()
        sha = hashlib.sha256(raw).hexdigest()
        feed = gtfs_realtime_pb2.FeedMessage()
        feed.ParseFromString(raw)

        ht = int(feed.header.timestamp)
        sample_entities: list[dict[str, Any]] = []
        for ent in feed.entity[:50]:
            if ent.HasField("vehicle"):
                v = ent.vehicle
                rid = v.trip.route_id
                rinfo = routes_meta.get(rid, {})
                sample_entities.append(
                    {
                        "type": "vehicle",
                        "entity_id": ent.id,
                        "vehicle_id": v.vehicle.id,
                        "label": v.vehicle.label,
                        "route_id": rid,
                        "route_short": rinfo.get("short_name", rid),
                        "trip_id": v.trip.trip_id,
                        "start_date": v.trip.start_date,
                        "lat": round(float(v.position.latitude), 6),
                        "lon": round(float(v.position.longitude), 6),
                        "bearing": round(float(v.position.bearing), 1),
                        "speed_mph": round(float(v.position.speed) * 2.23694, 1),
                        "timestamp": int(v.timestamp),
                        "gps_age_sec": max(0, ht - int(v.timestamp)) if v.timestamp else None,
                        "occupancy_status": enum_name(
                            gtfs_realtime_pb2.VehiclePosition.OccupancyStatus,
                            int(v.occupancy_status),
                        )
                        if v.HasField("occupancy_status")
                        else "NOT_REPORTED",
                        "occupancy_pct": int(v.occupancy_percentage) if v.HasField("occupancy_percentage") else None,
                    }
                )
            elif ent.HasField("trip_update"):
                tu = ent.trip_update
                rid = tu.trip.route_id
                rinfo = routes_meta.get(rid, {})
                first_stu = tu.stop_time_update[0] if tu.stop_time_update else None
                first_delay = None
                first_stop = None
                if first_stu is not None:
                    first_stop = first_stu.stop_id
                    evt = first_stu.arrival if first_stu.HasField("arrival") else (first_stu.departure if first_stu.HasField("departure") else None)
                    if evt is not None:
                        if evt.HasField("delay"):
                            first_delay = int(evt.delay)
                        elif evt.HasField("time") and evt.HasField("scheduled_time"):
                            first_delay = int(evt.time) - int(evt.scheduled_time)
                sample_entities.append(
                    {
                        "type": "trip_update",
                        "entity_id": ent.id,
                        "trip_id": tu.trip.trip_id,
                        "start_time": tu.trip.start_time,
                        "start_date": tu.trip.start_date,
                        "route_id": rid,
                        "route_short": rinfo.get("short_name", rid),
                        "stop_updates": len(tu.stop_time_update),
                        "first_stop_id": first_stop,
                        "first_delay_sec": first_delay,
                    }
                )

        diff_prev = None
        if target_idx > 0:
            prev_path = items[target_idx - 1][0]
            if feed_name == "vehicle_positions":
                diff_prev = self._compute_vp_diff(prev_path, target_path, routes_meta)
            else:
                prev_raw = prev_path.read_bytes()
                prev_sha = hashlib.sha256(prev_raw).hexdigest()
                prev_feed = gtfs_realtime_pb2.FeedMessage()
                prev_feed.ParseFromString(prev_raw)
                diff_prev = {
                    "prev_file": prev_path.name,
                    "curr_file": target_path.name,
                    "prev_sha256": prev_sha,
                    "curr_sha256": sha,
                    "hashes_identical": prev_sha == sha,
                    "prev_header_ts": int(prev_feed.header.timestamp),
                    "curr_header_ts": ht,
                    "header_delta_sec": ht - int(prev_feed.header.timestamp),
                    "bytes_delta": len(raw) - len(prev_raw),
                    "prev_count": len(prev_feed.entity),
                    "curr_count": len(feed.entity),
                }

        return {
            "feed": feed_name,
            "file": target_path.name,
            "path": str(target_path),
            "size_bytes": len(raw),
            "sha256": sha,
            "header": {
                "gtfs_realtime_version": str(feed.header.gtfs_realtime_version),
                "incrementality": enum_name(
                    gtfs_realtime_pb2.FeedHeader.Incrementality,
                    int(feed.header.incrementality),
                ),
                "timestamp": ht,
                "timestamp_utc": datetime.fromtimestamp(ht, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                if ht > 0
                else None,
            },
            "entity_count": len(feed.entity),
            "sample_entities": sample_entities,
            "raw_preview_text": str(feed.entity[0])[:1800] if feed.entity else "",
            "diff_vs_prev": diff_prev,
        }


def make_handler(analyzer: DashboardAnalyzer) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            # Keep stdout quiet except startup/errors
            return

        def _send_json(self, payload: Any, status: int = 200) -> None:
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_file(self, filename: str, content_type: str) -> None:
            path = (UI_DIR / filename).resolve()
            if UI_DIR.resolve() not in path.parents or not path.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "UI asset missing")
                return
            data = path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path in STATIC_FILES:
                fname, ctype = STATIC_FILES[path]
                self._send_file(fname, ctype)
                return

            try:
                if path == "/api/health":
                    self._send_json({"ok": True, "ts": utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")})
                    return
                if path == "/api/overview":
                    window = int(qs.get("window", ["60"])[0])
                    self._send_json(analyzer.build_overview(window=window))
                    return
                if path == "/api/snapshots":
                    feed = qs.get("feed", ["vehicle_positions"])[0]
                    limit = int(qs.get("limit", ["80"])[0])
                    self._send_json(analyzer.list_snapshots(feed_name=feed, limit=limit))
                    return
                if path == "/api/snapshot":
                    feed = qs.get("feed", ["vehicle_positions"])[0]
                    filename = qs.get("file", [""])[0]
                    self._send_json(analyzer.inspect_snapshot(feed_name=feed, filename=filename))
                    return
                if path == "/api/logs":
                    level = qs.get("level", ["ALL"])[0]
                    q = qs.get("q", [""])[0]
                    limit = int(qs.get("limit", ["200"])[0])
                    self._send_json(analyzer.parse_logs(level_filter=level, query=q, limit=limit))
                    return
                self._send_json({"error": "Not found"}, status=404)
            except FileNotFoundError as exc:
                self._send_json({"error": str(exc)}, status=404)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=400)
            except Exception as exc:
                self._send_json({"error": f"{type(exc).__name__}: {exc}"}, status=500)

    return Handler


def main() -> int:
    parser = argparse.ArgumentParser(description="MARTA GTFS-RT Logger Audit Dashboard")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="Path to config.json")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Bind port (default 8765)")
    args = parser.parse_args()

    # Under pythonw.exe on Windows, stdout/stderr are None; redirect to logs/dashboard.log
    if sys.stdout is None or sys.stderr is None:
        log_dir = args.config.resolve().parent.parent / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        fh = (log_dir / "dashboard.log").open("a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = fh
        if sys.stderr is None:
            sys.stderr = fh

    analyzer = DashboardAnalyzer(args.config)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(analyzer))
    print(f"MARTA Logger Dashboard running at http://{args.host}:{args.port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping dashboard server...", flush=True)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
