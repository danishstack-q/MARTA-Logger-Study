"""Plain Python 24/7 GTFS-realtime and static GTFS data logger for MARTA."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timezone
import hashlib
import io
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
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
DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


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
                    if self.stream is None:
                        self.stream = self._open()
                    return


class SingleInstanceLock:
    """Cross-session OS-released single-instance lock so two copies cannot run together.

    Uses a byte-range file lock (msvcrt.locking on Windows, fcntl.flock elsewhere) rather
    than a per-session Local\\ mutex so Task Scheduler S4U (Session 0) and interactive runs
    (Session 1) mutually exclude each other. The OS releases the lock automatically on crash.
    """

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._lock_fh: io.BufferedRandom | None = None

    def acquire(self) -> bool:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_RDWR | os.O_CREAT
        try:
            fd = os.open(str(self.lock_path), flags)
            fh = os.fdopen(fd, "r+b", buffering=0)
        except OSError:
            return False

        try:
            if sys.platform == "win32":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._lock_fh = fh
            return True
        except OSError:
            try:
                fh.close()
            except OSError:
                pass
            return False

    def release(self) -> None:
        if self._lock_fh is not None:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    self._lock_fh.seek(0)
                    msvcrt.locking(self._lock_fh.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            try:
                self._lock_fh.close()
            except OSError:
                pass
            self._lock_fh = None


def load_config(config_path: Path) -> tuple[dict[str, Any], Path]:
    """Load JSON configuration and return (config_dict, project_root_path)."""
    with config_path.open("r", encoding="utf-8") as f:
        cfg = json.load(f)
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


def verify_zip_contains_files(
    zip_path: Path,
    expected_files: list[tuple[str, int]],
    full_crc_check: bool = True,
) -> tuple[bool, str]:
    """Verify zip opens cleanly, passes CRC test (if requested), and contains every expected file & size."""
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            if full_crc_check:
                bad_member = zf.testzip()
                if bad_member is not None:
                    return False, f"CRC mismatch on member {bad_member}"
            info_map = {info.filename.replace("\\", "/"): info for info in zf.infolist() if not info.is_dir()}
            for arcname, expected_size in expected_files:
                norm = arcname.replace("\\", "/")
                info = info_map.get(norm)
                if info is None:
                    return False, f"Missing file in zip: {norm}"
                if info.file_size != expected_size:
                    return False, f"Size mismatch for {norm}: zip={info.file_size} disk={expected_size}"
            return True, f"{len(expected_files)} files verified"
    except Exception as exc:
        return False, str(exc)


def archive_day_folder(
    day_dir: Path,
    feed_name: str,
    logger: logging.Logger,
    stop_event: threading.Event,
) -> bool:
    """Zip one finished day folder into YYYY-MM-DD.zip in the same parent, verify, then delete folder."""
    files = sorted(p for p in day_dir.rglob("*") if p.is_file())
    if not files:
        logger.warning("Skipping empty finished-day folder %s/%s", feed_name, day_dir.name)
        return False

    parent_dir = day_dir.parent
    dest_zip = parent_dir / f"{day_dir.name}.zip"
    expected: list[tuple[str, int]] = []
    source_bytes = 0
    for fpath in files:
        arcname = fpath.relative_to(parent_dir).as_posix()
        fsize = fpath.stat().st_size
        expected.append((arcname, fsize))
        source_bytes += fsize

    # If a zip already exists alongside the unzipped folder, check whether it already holds every file cleanly.
    if dest_zip.exists():
        ok, detail = verify_zip_contains_files(dest_zip, expected, full_crc_check=True)
        if ok:
            logger.info(
                "Existing archive %s/%s already verified (%s); removing leftover unzipped folder.",
                feed_name,
                dest_zip.name,
                detail,
            )
            shutil.rmtree(day_dir)
            return True
        logger.warning(
            "Existing archive %s/%s failed verification (%s); rebuilding from disk + existing members.",
            feed_name,
            dest_zip.name,
            detail,
        )

    tmp_zip = parent_dir / f".{day_dir.name}.{os.getpid()}.{threading.get_ident()}.zip.tmp"
    disk_arcnames = {arcname for arcname, _ in expected}
    preserved_existing = 0

    try:
        with tmp_zip.open("wb") as raw_fh:
            with zipfile.ZipFile(raw_fh, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                # Preserve any unique valid entries if rebuilding over an existing partial archive
                if dest_zip.exists():
                    try:
                        with zipfile.ZipFile(dest_zip, "r") as old_zf:
                            for info in old_zf.infolist():
                                if info.is_dir():
                                    continue
                                norm = info.filename.replace("\\", "/")
                                if norm not in disk_arcnames:
                                    zf.writestr(info, old_zf.read(info.filename))
                                    preserved_existing += 1
                    except Exception as exc:
                        logger.warning("Could not read prior entries from %s: %s", dest_zip.name, exc)

                for fpath, (arcname, _) in zip(files, expected):
                    if stop_event.is_set():
                        raise InterruptedError("Shutdown requested during daily zip archival")
                    zf.write(fpath, arcname=arcname)
            raw_fh.flush()
            os.fsync(raw_fh.fileno())

        ok, detail = verify_zip_contains_files(tmp_zip, expected, full_crc_check=True)
        if not ok:
            logger.error(
                "FAILURE [archive:%s/%s] temp zip failed verification (%s); keeping unzipped folder.",
                feed_name,
                day_dir.name,
                detail,
            )
            if tmp_zip.exists():
                tmp_zip.unlink()
            return False

        for attempt in range(3):
            try:
                os.replace(tmp_zip, dest_zip)
                break
            except PermissionError:
                if attempt == 2:
                    raise
                time.sleep(0.2)

        ok_final, detail_final = verify_zip_contains_files(dest_zip, expected, full_crc_check=False)
        if not ok_final:
            logger.error(
                "FAILURE [archive:%s/%s] final zip failed verification (%s); keeping unzipped folder.",
                feed_name,
                day_dir.name,
                detail_final,
            )
            return False

        zip_bytes = dest_zip.stat().st_size
        shutil.rmtree(day_dir)
        extra_note = f", preserved {preserved_existing} prior member(s)" if preserved_existing else ""
        logger.info(
            "Archived finished day %s/%s -> %s (%d files verified%s, %.2f MiB -> %.2f MiB)",
            feed_name,
            day_dir.name,
            dest_zip.name,
            len(expected),
            extra_note,
            source_bytes / (1024 ** 2),
            zip_bytes / (1024 ** 2),
        )
        return True
    except InterruptedError:
        logger.info("Archive of %s/%s interrupted by shutdown; unzipped folder kept intact.", feed_name, day_dir.name)
        if tmp_zip.exists():
            try:
                tmp_zip.unlink()
            except OSError:
                pass
        return False
    except Exception as exc:
        logger.error(
            "FAILURE [archive:%s/%s] unexpected error: %s; keeping unzipped folder.",
            feed_name,
            day_dir.name,
            exc,
        )
        if tmp_zip.exists():
            try:
                tmp_zip.unlink()
            except OSError:
                pass
        return False


def archive_finished_days(
    feeds_cfg: dict[str, dict[str, Any]],
    project_root: Path,
    logger: logging.Logger,
    stop_event: threading.Event,
    today_utc: date | None = None,
) -> int:
    """Archive every UTC YYYY-MM-DD folder strictly before today_utc across all feeds."""
    ref_today = today_utc if today_utc is not None else datetime.now(timezone.utc).date()
    archived_count = 0

    for feed_name, feed_cfg in feeds_cfg.items():
        if stop_event.is_set():
            break
        feed_dir = resolve_path(project_root, feed_cfg["output_dir"])
        if not feed_dir.exists():
            continue
        for entry in sorted(feed_dir.iterdir()):
            if stop_event.is_set():
                break
            if not entry.is_dir() or not DATE_DIR_RE.match(entry.name):
                continue
            try:
                folder_date = datetime.strptime(entry.name, "%Y-%m-%d").date()
            except ValueError:
                continue
            if folder_date >= ref_today:
                continue
            if archive_day_folder(entry, feed_name, logger, stop_event):
                archived_count += 1
    return archived_count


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


def run_logger(config_path: Path, max_polls: int | None = None, archive_now: bool = False) -> int:
    """Main polling loop."""
    cfg, project_root = load_config(config_path)

    log_file = resolve_path(project_root, cfg["log_file"])
    logger = setup_logging(
        log_file=log_file,
        max_bytes=int(cfg.get("log_max_bytes", 5 * 1024 * 1024)),
        backup_count=int(cfg.get("log_backup_count", 10)),
    )

    feeds_cfg: dict[str, dict[str, Any]] = cfg["feeds"]

    if archive_now:
        stop_event = threading.Event()
        count = archive_finished_days(feeds_cfg, project_root, logger, stop_event)
        logger.info("Manual archive pass complete (%d folder(s) archived).", count)
        return 0

    lock = SingleInstanceLock(log_file.parent / ".logger.lock")
    if not lock.acquire():
        logger.info("Another instance of MARTA GTFS-RT logger is already running; exiting cleanly.")
        return 0

    poll_interval = float(cfg.get("poll_interval_seconds", 30))
    timeout_sec = float(cfg.get("request_timeout_seconds", 10))
    backoffs = [float(x) for x in cfg.get("retry_backoff_seconds", [5, 15, 30])]
    stale_threshold = float(cfg.get("stale_feed_threshold_seconds", 300))
    heartbeat_interval = float(cfg.get("heartbeat_interval_seconds", 3600))
    archive_interval = float(cfg.get("archive_interval_seconds", 86400))
    low_disk_gb = float(cfg.get("low_disk_warning_gb", 20.0))
    static_cfg = cfg["static_gtfs"]
    static_interval = float(static_cfg.get("refresh_interval_seconds", 604800))

    stop_event = threading.Event()

    def _handle_signal(signum: int, _frame: Any) -> None:
        logger.info("Received signal %s; shutting down cleanly...", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    stats = StatsTracker()
    feed_states = {name: FeedState() for name in feeds_cfg}
    archive_thread: threading.Thread | None = None

    def _maybe_start_archive_thread() -> None:
        nonlocal archive_thread
        if archive_thread is not None and archive_thread.is_alive():
            return
        archive_thread = threading.Thread(
            target=archive_finished_days,
            args=(feeds_cfg, project_root, logger, stop_event),
            name="daily-archive",
            daemon=True,
        )
        archive_thread.start()

    try:
        logger.info(
            "Starting MARTA GTFS-RT logger (project_root=%s, poll_interval=%.0fs, low_disk_warning_gb=%.1f, feeds=%s)",
            project_root,
            poll_interval,
            low_disk_gb,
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
        last_archive_date = datetime.now(timezone.utc).date()
        last_archive_mono = time.monotonic()
        last_disk_warn_mono: float | None = None

        # Run initial archival pass in background so polling starts immediately with zero gap
        _maybe_start_archive_thread()

        next_poll_mono = time.monotonic()
        poll_count = 0

        with ThreadPoolExecutor(max_workers=max(1, len(feeds_cfg))) as executor:
            while not stop_event.is_set():
                now_mono = time.monotonic()
                today_utc = datetime.now(timezone.utc).date()

                # Daily archive of finished UTC day folders (non-blocking background thread)
                if today_utc != last_archive_date or (now_mono - last_archive_mono) >= archive_interval:
                    _maybe_start_archive_thread()
                    last_archive_date = today_utc
                    last_archive_mono = now_mono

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

        if archive_thread is not None and archive_thread.is_alive():
            archive_thread.join(timeout=5.0)

        logger.info("MARTA GTFS-RT logger stopped cleanly.")
        return 0
    finally:
        for handler in list(logger.handlers):
            handler.flush()
            handler.close()
        logger.handlers.clear()
        lock.release()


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
    parser.add_argument(
        "--archive-now",
        action="store_true",
        help="Archive any finished UTC day folders once and exit",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    sys.exit(run_logger(args.config, max_polls=args.max_polls, archive_now=args.archive_now))
