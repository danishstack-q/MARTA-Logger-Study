# MARTA GTFS-Realtime Logger & Dark-Mode Audit Dashboard

A standalone, plain-Python 24/7 data logger and **offline dark-mode audit dashboard** that archives Metropolitan Atlanta Rapid Transit Authority (MARTA) GTFS-Realtime bus feeds and static GTFS schedules for reliability, headway, and bunching research.

> **Not affiliated with MARTA.** This project only downloads MARTA's publicly published GTFS and GTFS-Realtime feeds. Please review MARTA's data terms before redistributing collected archives.

## Features

### 24/7 Data Logger (`logger/marta_logger.py`)
- Polls **Vehicle Positions** and **Trip Updates** GTFS-Realtime feeds every **30 seconds** (timed from poll start to prevent drift).
- Writes raw Protocol Buffer (`.pb`) bytes atomically (`write -> flush -> fsync -> os.replace`) so interruptions never leave corrupt half-written snapshots.
- Organizes snapshots by UTC date under `data/vehicle_positions/YYYY-MM-DD/vp_YYYYMMDDTHHMMSSZ.pb` and `data/trip_updates/YYYY-MM-DD/tu_YYYYMMDDTHHMMSSZ.pb`.
- Downloads the **static GTFS schedule** zip at startup and weekly, saving a new `data/static/gtfs_static_YYYYMMDD.zip` only when its SHA-256 hash changes.
- **Single-instance lock:** holds an OS byte-range lock (`logs/.logger.lock` via `msvcrt.locking` on Windows or `fcntl.flock` elsewhere) so duplicate collectors cannot run concurrently.
- **Verified daily zip archival:** compresses finished UTC day folders (strictly prior to today) in a background thread into `YYYY-MM-DD.zip`, verifies CRC integrity (`testzip()`) and per-file sizes, swaps atomically, re-verifies, and only then removes the unzipped folder.
- **Resilient polling & logging:** 10 s request timeout with retry backoff (`5s`, `15s`, `30s`), `STALE FEED` warnings when `header.timestamp` stops advancing, hourly `HEARTBEAT` summaries, rotating logs (`5 MB × 10`), and low-disk alerts.

### Dark-Mode Audit & Analytics Dashboard (`logger/dashboard.py` + `logger/dashboard_ui/`)
- **100% offline & read-only:** zero external CDNs, fonts, or telemetry; binds strictly to `127.0.0.1`.
- **Plain matte dark-mode UI** (flat muted colors, no gradients, Bahnschrift + Consolas typography) with five interactive views:
  1. **Overview & Audit:** live health verdict, KPI tiles, 7-point verification matrix, consecutive Vehicle Positions movement/hash diff proof, process & persistence check, and interval/entity timelines.
  2. **Cadence & Integrity:** per-feed parse/uniqueness metrics, payload size drift, save-minus-header latency chart, interval jitter histogram, detected gaps (`> 45s`), and SHA-256 snapshot ledger.
  3. **Fleet & Routes:** offline lat/lon live bus plot (colored by speed, delay, or GPS age with hover tooltips), arrival delay distribution, occupancy & GPS freshness breakdown, spatial bunching signal (`< 400m` straight-line), and sortable/searchable per-route metrics joined with static GTFS.
  4. **Snapshot Explorer:** browse saved `.pb` files, inspect headers, full SHA-256, diff vs previous snapshot, parsed entity tables, and raw protobuf preview.
  5. **Logs & Storage:** directory footprint and estimated disk runway, static GTFS archive verification, and searchable/filterable rotating log viewer.
- Optional **native Windows desktop wrapper** (`logger/desktop_app.py`) using Edge WebView2 with a dark window background, dark title bar (Windows 10/11), and single-instance focus handling. Closing the window leaves the background logger running.

## Official MARTA Feed URLs

- **Vehicle Positions (GTFS-RT `.pb`):** `https://gtfs-rt.itsmarta.com/TMGTFSRealTimeWebService/vehicle/vehiclepositions.pb`
- **Trip Updates (GTFS-RT `.pb`):** `https://gtfs-rt.itsmarta.com/TMGTFSRealTimeWebService/tripupdate/tripupdates.pb`
- **Static GTFS Schedule (`.zip`):** `https://itsmarta.com/google_transit_feed/google_transit.zip`

## Repository Layout

```text
MARTA-Logger-Study/
├── status.py                      # Quick CLI health report (counts, gaps, zips, free disk)
├── Launch MARTA Logger.bat        # Convenience launcher for compiled Windows .exe
├── logger/
│   ├── marta_logger.py            # 24/7 polling loop, file lock, daily zip archiver
│   ├── dashboard.py               # Read-only local HTTP API & static UI server
│   ├── desktop_app.py             # Optional WebView2 native Windows wrapper
│   ├── dashboard_ui/              # Dark-mode HTML/CSS/JS frontend (zero external deps)
│   ├── check_status.py            # Detailed legacy status CLI
│   ├── inspect_snapshot.py        # Inspect a single vp_*.pb snapshot
│   ├── config.json                # Feed URLs, intervals, timeouts, paths, thresholds
│   ├── requirements.txt           # Core headless logger + dashboard dependencies
│   ├── requirements-desktop.txt   # Optional pywebview & pyinstaller dependencies
│   └── app_icon.ico               # Generated app icon
├── scripts/
│   ├── launch_logger.ps1          # PowerShell launcher (logger + browser dashboard)
│   └── make_icon.py               # Pure-stdlib generator for logger/app_icon.ico
├── data/                          # Runtime output (gitignored)
└── logs/                          # Rotating logs and lock file (gitignored)
```

## Quick Start

### 1. Create a virtual environment and install dependencies

**Windows (PowerShell):**
```powershell
python -m venv logger\.venv
.\logger\.venv\Scripts\pip.exe install -r logger\requirements.txt

# Optional: native WebView2 desktop app / EXE packaging
.\logger\.venv\Scripts\pip.exe install -r logger\requirements-desktop.txt
```

**macOS / Linux:**
```bash
python3 -m venv logger/.venv
logger/.venv/bin/pip install -r logger/requirements.txt
```

### 2. Start the logger

```powershell
.\logger\.venv\Scripts\python.exe logger\marta_logger.py
```

Manual catch-up archive pass (zips finished UTC days only):
```powershell
.\logger\.venv\Scripts\python.exe logger\marta_logger.py --archive-now
```

### 3. Open the dark-mode audit dashboard

**In your browser (cross-platform):**
```powershell
.\logger\.venv\Scripts\python.exe logger\dashboard.py --host 127.0.0.1 --port 8765
```
Then visit `http://127.0.0.1:8765/`.

**As a native Windows desktop window (WebView2):**
```powershell
.\logger\.venv\Scripts\python.exe logger\desktop_app.py
```
Pass `--no-start-logger` if you only want to view data without auto-starting `marta_logger.py`.

**One-step PowerShell launcher (Windows):**
```powershell
.\scripts\launch_logger.ps1
```

### 4. Check status from the terminal

```powershell
# Today's UTC count, newest snapshot, >45s gaps (24h), daily zips, free disk
.\logger\.venv\Scripts\python.exe status.py

# Inspect the latest (or a specific) Vehicle Positions snapshot
.\logger\.venv\Scripts\python.exe logger\inspect_snapshot.py

# Tail the logger log
Get-Content logs\logger.log -Wait -Tail 25
```

## Configuration (`logger/config.json`)

| Key | Default | Description |
|---|---|---|
| `feeds.<name>.url` | MARTA GTFS-RT URLs | Public `.pb` endpoint to poll |
| `feeds.<name>.prefix` | `vp` / `tu` | Snapshot filename prefix |
| `feeds.<name>.output_dir` | `data/vehicle_positions` / `data/trip_updates` | Relative (to repo root) or absolute output directory |
| `static_gtfs.url` | MARTA static GTFS URL | Weekly schedule `.zip` source |
| `static_gtfs.refresh_interval_seconds` | `604800` (7 days) | Interval between static GTFS hash checks |
| `poll_interval_seconds` | `30` | Target poll cadence in seconds |
| `request_timeout_seconds` | `10` | Per-request HTTP timeout |
| `retry_backoff_seconds` | `[5, 15, 30]` | Retry delays before waiting for next poll |
| `stale_feed_threshold_seconds` | `300` | Warn if `header.timestamp` stops advancing |
| `heartbeat_interval_seconds` | `3600` | Hourly log summary cadence |
| `archive_interval_seconds` | `86400` | Daily UTC folder zip archival interval |
| `low_disk_warning_gb` | `20.0` | Free-space warning threshold in `logger.log` |
| `log_max_bytes` / `log_backup_count` | `5242880` / `10` | Log rotation settings |

## Building the Standalone Windows App (Optional)

```powershell
.\logger\.venv\Scripts\pyinstaller.exe `
  --onefile --windowed --name MARTA_Logger_App `
  --icon logger\app_icon.ico `
  --paths logger `
  --add-data "logger/dashboard_ui;dashboard_ui" `
  --add-data "logger/app_icon.ico;." `
  --hidden-import dashboard `
  --hidden-import google.transit.gtfs_realtime_pb2 `
  --hidden-import webview.platforms.edgechromium `
  --hidden-import webview.platforms.winforms `
  --collect-submodules webview `
  --collect-all pythonnet `
  --collect-all clr_loader `
  logger\desktop_app.py
```

Place `MARTA_Logger_App.exe` in the repository root alongside `logger\config.json` (or pass `--config <path>`).

## Windows Task Scheduler (Optional Unattended Setup)

To keep the logger running across restarts without an open console window, create a task pointing to:
- **Program:** `<repo-root>\logger\.venv\Scripts\python.exe`
- **Arguments:** `<repo-root>\logger\marta_logger.py`
- **Start in:** `<repo-root>`
- **Settings:** unlimited execution time, `MultipleInstances = IgnoreNew`, run on battery, restart on failure.

To inspect or remove the task later:
```powershell
Get-ScheduledTask -TaskName "MARTA_Bus_Logger" | Select-Object TaskName, State
Stop-ScheduledTask -TaskName "MARTA_Bus_Logger" -ErrorAction SilentlyContinue
Unregister-ScheduledTask -TaskName "MARTA_Bus_Logger" -Confirm:$false
```

## Privacy & Security

- No API keys, credentials, or user accounts are required.
- The dashboard server listens on `127.0.0.1` only and performs read-only analysis of local files.
- See [SECURITY.md](SECURITY.md) for details and [CONTRIBUTING.md](CONTRIBUTING.md) before opening a PR.

## License

Released under the [MIT License](LICENSE).
