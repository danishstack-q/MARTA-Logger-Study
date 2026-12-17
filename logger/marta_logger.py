"""Plain Python 24/7 GTFS-realtime and static GTFS data logger for MARTA."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import io
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import shutil
import signal
import sys
import threading
import time
from typing import Any
import zipfile

from google.transit import gtfs_realtime_pb2
import requests


DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "config.json"


@dataclass
class FeedState:
    """Tracks header timestamp staleness for a single GTFS-RT feed."""

    last_header_ts: int | None = None
    last_change_mono: float | None = None
    last_stale_warn_mono: float | None = None
    is_stale: bool = False


class StatsTracker:
    """Thread-safe counters for hourly heartbeat reporting."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.snapshots_by_feed: dict[str, int] = {}
        self.failures: int = 0

    def record_snapshot(self, feed_name: str) -> None:
        with self._lock:
            self.snapshots_by_feed[feed_name] = self.snapshots_by_feed.get(feed_name, 0) + 1

    def record_failure(self) -> None:
        with self._lock:
            self.failures += 1

    def snapshot_and_reset(self) -> tuple[dict[str, int], int]:
        with self._lock:
            snaps = dict(self.snapshots_by_feed)
            fails = self.failures
            self.snapshots_by_feed.clear()
            self.failures = 0
            return snaps, fails


class SafeRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler that tolerates transient Windows file locks during rollover."""

    def doRollover(self) -> None:
        for attempt in range(3):
            try:
                super().doRollover()
                return
            except PermissionError:
                if attempt < 2:
                    time.sleep(0.05)
                else:
                    # Keep writing to current stream if another process briefly locks the log
                    if self.stream is None:
                        self.stream = self._open()
                    return
def load_config(config_path: Path) -> tuple[dict[str, Any], Path]:
    """Load JSON configuration and return (config_dict, project_root_path)."""
    with config_path.open("r", encoding="utf-8") as f:
        cfg = json.load(f)
    # Project root is parent of logger/ directory when config is inside logger/
    project_root = config_path.resolve().parent.parent
    return cfg, project_root


def resolve_path(project_root: Path, configured_path: str) -> Path:
    """Resolve a relative path against project_root or return an absolute Path."""
    p = Path(configured_path)
    return p if p.is_absolute() else (project_root / p)


def setup_logging(log_file: Path, max_bytes: int, backup_count: int) -> logging.Logger:
    """Configure rotating file logger (UTC timestamps) plus stdout handler."""
    log_file.parent.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger("marta_logger")
    logger.setLevel(logging.INFO)
    for existing_handler in list(logger.handlers):
        existing_handler.close()
    logger.handlers.clear()

    formatter = logging.Formatter(
        fmt="%(asctime)sZ | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    formatter.converter = time.gmtime

    file_handler = SafeRotatingFileHandler(
        filename=str(log_file),
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    if sys.stdout is not None:
        stream_handler = logging.StreamHandler(sys.stdout)
        stream_handler.setFormatter(formatter)
        logger.addHandler(stream_handler)

    return logger


def atomic_write_bytes(dest_path: Path, data: bytes) -> None:
    """Write raw bytes to a temp file in the same directory and atomically rename."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_name(f".{dest_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with tmp_path.open("wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(3):
            try:
                os.replace(tmp_path, dest_path)
                break
            except PermissionError:
                if attempt == 2:
                    raise
                time.sleep(0.1)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def sha256_file(path: Path) -> str:
    """Compute SHA-256 hex digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fetch_with_retries(
    session: requests.Session,
    url: str,
    label: str,
    timeout_sec: float,
    backoffs: list[float],
    logger: logging.Logger,
    stop_event: threading.Event,
) -> bytes | None:
    """Fetch URL with timeout and retry backoffs; returns raw bytes or None on failure."""
    total_attempts = 1 + len(backoffs)
    for attempt in range(total_attempts):
        if stop_event.is_set():
            return None
        try:
            resp = session.get(
                url,
                timeout=timeout_sec,
                headers={
                    "Accept-Encoding": "identity",
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/120.0.0.0 Safari/537.36"
                    ),
                },
            )
            resp.raise_for_status()
            if not resp.content:
                raise ValueError("Empty response body")
            return resp.content
        except Exception as exc:
            if attempt < len(backoffs):
                wait_sec = backoffs[attempt]
                logger.warning(
                    "RETRY [%s] attempt %d/%d failed (%s): %s; retrying in %ss",
                    label,
                    attempt + 1,
                    total_attempts,
                    url,
                    exc,
                    wait_sec,
                )
                if stop_event.wait(wait_sec):
                    return None
            else:
                logger.error(
                    "FAILURE [%s] attempt %d/%d failed (%s): %s; waiting for next poll",
                    label,
                    attempt + 1,
                    total_attempts,
                    url,
                    exc,
                )
    return None


def check_feed_staleness(
    feed_name: str,
    raw_bytes: bytes,
    state: FeedState,
    threshold_sec: float,
    logger: logging.Logger,
) -> None:
    """Parse header timestamp from saved bytes and warn if unchanged >= threshold_sec."""
    now_mono = time.monotonic()
    try:
        feed = gtfs_realtime_pb2.FeedMessage()
        feed.ParseFromString(raw_bytes)
        header_ts = int(feed.header.timestamp)
    except Exception as exc:
        logger.warning("Failed to parse GTFS-RT header for [%s]: %s", feed_name, exc)
        return

    if state.last_header_ts is None or header_ts != state.last_header_ts:
        if state.is_stale:
            logger.info(
                "Feed [%s] recovered from stale state; new header timestamp=%d",
                feed_name,
                header_ts,
            )
        state.last_header_ts = header_ts
        state.last_change_mono = now_mono
        state.last_stale_warn_mono = None
        state.is_stale = False
        return

    if state.last_change_mono is None:
        state.last_change_mono = now_mono
        return

    unchanged_sec = now_mono - state.last_change_mono
    if unchanged_sec >= threshold_sec:
        state.is_stale = True
        if (
            state.last_stale_warn_mono is None
            or (now_mono - state.last_stale_warn_mono) >= threshold_sec
        ):
            ts_iso = (
                datetime.fromtimestamp(header_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                if header_ts > 0
                else "0"
            )
            logger.warning(
                "STALE FEED [%s]: header timestamp %d (%s) unchanged for %.0fs",
                feed_name,
                header_ts,
                ts_iso,
                unchanged_sec,
            )
            state.last_stale_warn_mono = now_mono


def poll_realtime_feed(
    feed_name: str,
    feed_cfg: dict[str, Any],
    project_root: Path,
    timeout_sec: float,
    backoffs: list[float],
    stale_threshold_sec: float,
    state: FeedState,
    stats: StatsTracker,
    logger: logging.Logger,
    stop_event: threading.Event,
) -> None:
    """Poll one GTFS-RT feed, save raw bytes atomically, and check header staleness."""
    url = feed_cfg["url"]
    prefix = feed_cfg["prefix"]
    base_dir = resolve_path(project_root, feed_cfg["output_dir"])

    with requests.Session() as session:
        raw_bytes = fetch_with_retries(
            session=session,
            url=url,
            label=feed_name,
            timeout_sec=timeout_sec,
            backoffs=backoffs,
            logger=logger,
            stop_event=stop_event,
        )

    if raw_bytes is None:
        if not stop_event.is_set():
            stats.record_failure()
        return

    now_utc = datetime.now(timezone.utc)
    date_folder = now_utc.strftime("%Y-%m-%d")
    stamp = now_utc.strftime("%Y%m%dT%H%M%SZ")
    dest_path = base_dir / date_folder / f"{prefix}_{stamp}.pb"

    # Save raw bytes unaltered before parsing header timestamp
    atomic_write_bytes(dest_path, raw_bytes)
    stats.record_snapshot(feed_name)

    check_feed_staleness(
        feed_name=feed_name,
        raw_bytes=raw_bytes,
        state=state,
        threshold_sec=stale_threshold_sec,
        logger=logger,
    )


def download_static_gtfs(
    static_cfg: dict[str, Any],
    project_root: Path,
    timeout_sec: float,
    backoffs: list[float],
    stats: StatsTracker,
    logger: logging.Logger,
    stop_event: threading.Event,
) -> None:
    """Download MARTA static GTFS zip and keep a new copy only if contents changed."""
    url = static_cfg["url"]
    static_dir = resolve_path(project_root, static_cfg["output_dir"])
    static_dir.mkdir(parents=True, exist_ok=True)

    with requests.Session() as session:
        raw_bytes = fetch_with_retries(
            session=session,
            url=url,
            label="static_gtfs",
            timeout_sec=timeout_sec,
            backoffs=backoffs,
            logger=logger,
            stop_event=stop_event,
        )

    if raw_bytes is None:
        if not stop_event.is_set():
            stats.record_failure()
        return

    if not zipfile.is_zipfile(io.BytesIO(raw_bytes)):
        logger.error("FAILURE [static_gtfs] downloaded response is not a valid zip archive; skipping save")
        stats.record_failure()
        return

    new_sha = hashlib.sha256(raw_bytes).hexdigest()
    existing_zips = sorted(static_dir.glob("gtfs_static_*.zip"))
    if existing_zips:
        latest_zip = existing_zips[-1]
        if sha256_file(latest_zip) == new_sha:
            logger.info(
                "Static GTFS unchanged compared to %s (sha256=%s); skipping save.",
                latest_zip.name,
                new_sha[:12],
            )
            return

    date_str = datetime.now(timezone.utc).strftime("%Y%m%d")
    dest_path = static_dir / f"gtfs_static_{date_str}.zip"
    if dest_path.exists():
        # Same UTC day had an earlier version with different hash; keep unique suffix
        ts_suffix = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        dest_path = static_dir / f"gtfs_static_{ts_suffix}.zip"

    atomic_write_bytes(dest_path, raw_bytes)
    logger.info(
        "Saved new static GTFS archive %s (%d bytes, sha256=%s)",
        dest_path.name,
        len(raw_bytes),
        new_sha[:12],
    )


def get_free_disk_gb(path: Path) -> float:
    """Return free disk space in GiB for the volume containing path."""
    usage = shutil.disk_usage(path)
    return usage.free / (1024 ** 3)


def run_logger(config_path: Path, max_polls: int | None = None) -> int:
    """Main polling loop."""
    cfg, project_root = load_config(config_path)

    log_file = resolve_path(project_root, cfg["log_file"])
    logger = setup_logging(
        log_file=log_file,
        max_bytes=int(cfg.get("log_max_bytes", 5 * 1024 * 1024)),
        backup_count=int(cfg.get("log_backup_count", 10)),
    )

    poll_interval = float(cfg.get("poll_interval_seconds", 30))
    timeout_sec = float(cfg.get("request_timeout_seconds", 10))
    backoffs = [float(x) for x in cfg.get("retry_backoff_seconds", [5, 15, 30])]
    stale_threshold = float(cfg.get("stale_feed_threshold_seconds", 300))
    heartbeat_interval = float(cfg.get("heartbeat_interval_seconds", 3600))
    low_disk_gb = float(cfg.get("low_disk_warning_gb", 5.0))
    static_cfg = cfg["static_gtfs"]
    static_interval = float(static_cfg.get("refresh_interval_seconds", 604800))
    feeds_cfg: dict[str, dict[str, Any]] = cfg["feeds"]

    stop_event = threading.Event()

    def _handle_signal(signum: int, _frame: Any) -> None:
        logger.info("Received signal %s; shutting down cleanly...", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    stats = StatsTracker()
    feed_states = {name: FeedState() for name in feeds_cfg}

    logger.info(
        "Starting MARTA GTFS-RT logger (project_root=%s, poll_interval=%.0fs, feeds=%s)",
        project_root,
        poll_interval,
        ",".join(feeds_cfg.keys()),
    )

    # Initial static GTFS fetch at startup
    try:
        download_static_gtfs(
            static_cfg=static_cfg,
            project_root=project_root,
            timeout_sec=timeout_sec,
            backoffs=backoffs,
            stats=stats,
            logger=logger,
            stop_event=stop_event,
        )
    except Exception as exc:
        logger.error("FAILURE unexpected startup static GTFS error: %s", exc)
        stats.record_failure()
    last_static_mono = time.monotonic()
    last_heartbeat_mono = time.monotonic()
    last_disk_warn_mono: float | None = None

    next_poll_mono = time.monotonic()
    poll_count = 0

    with ThreadPoolExecutor(max_workers=max(1, len(feeds_cfg))) as executor:
        while not stop_event.is_set():
            now_mono = time.monotonic()

            # Weekly static GTFS refresh
            if (now_mono - last_static_mono) >= static_interval:
                try:
                    download_static_gtfs(
                        static_cfg=static_cfg,
                        project_root=project_root,
                        timeout_sec=timeout_sec,
                        backoffs=backoffs,
                        stats=stats,
                        logger=logger,
                        stop_event=stop_event,
                    )
                except Exception as exc:
                    logger.error("FAILURE unexpected static GTFS refresh error: %s", exc)
                    stats.record_failure()
                last_static_mono = time.monotonic()

            # Poll all configured GTFS-RT feeds concurrently so one retry does not block the other
            futures = [
                executor.submit(
                    poll_realtime_feed,
                    feed_name,
                    feed_cfg,
                    project_root,
                    timeout_sec,
                    backoffs,
                    stale_threshold,
                    feed_states[feed_name],
                    stats,
                    logger,
                    stop_event,
                )
                for feed_name, feed_cfg in feeds_cfg.items()
            ]
            for fut in futures:
                try:
                    fut.result()
                except Exception as exc:
                    logger.error("FAILURE unexpected worker error: %s", exc)
                    stats.record_failure()

            poll_count += 1

            # Check free disk space
            free_gb: float | None = None
            try:
                free_gb = get_free_disk_gb(project_root)
            except Exception as exc:
                logger.warning("Failed to check free disk space: %s", exc)

            now_mono = time.monotonic()
            if free_gb is not None and free_gb < low_disk_gb:
                if last_disk_warn_mono is None or (now_mono - last_disk_warn_mono) >= 300:
                    logger.warning(
                        "LOW DISK SPACE: %.2f GB free (below %.2f GB threshold)",
                        free_gb,
                        low_disk_gb,
                    )
                    last_disk_warn_mono = now_mono

            # Hourly heartbeat
            if (now_mono - last_heartbeat_mono) >= heartbeat_interval:
                snaps, fails = stats.snapshot_and_reset()
                total_snaps = sum(snaps.values())
                breakdown = ", ".join(f"{k}={v}" for k, v in sorted(snaps.items()))
                free_str = f"{free_gb:.2f}" if free_gb is not None else "unknown"
                logger.info(
                    "HEARTBEAT | snapshots_last_hour=%d (%s) | failures_last_hour=%d | free_disk_gb=%s",
                    total_snaps,
                    breakdown or "none",
                    fails,
                    free_str,
                )
                last_heartbeat_mono = now_mono

            if max_polls is not None and poll_count >= max_polls:
                logger.info("Reached max_polls=%d; exiting.", max_polls)
                break

            # Advance schedule from the start of each poll so intervals do not drift
            next_poll_mono += poll_interval
            now_mono = time.monotonic()
            while next_poll_mono <= now_mono:
                next_poll_mono += poll_interval
            sleep_sec = next_poll_mono - now_mono
            if stop_event.wait(sleep_sec):
                break

    logger.info("MARTA GTFS-RT logger stopped cleanly.")
    for handler in list(logger.handlers):
        handler.flush()
        handler.close()
    logger.handlers.clear()
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="MARTA 24/7 GTFS-realtime data logger")
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help="Path to config.json",
    )
    parser.add_argument(
        "--max-polls",
        type=int,
        default=None,
        help="Optional maximum number of poll cycles before exiting (for testing)",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    sys.exit(run_logger(args.config, max_polls=args.max_polls))
