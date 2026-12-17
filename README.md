# MARTA Bus Gap & Bunching Study — 24/7 GTFS-Realtime Data Logger

A standalone, plain-Python 24/7 data logger that archives MARTA's official GTFS-realtime bus feeds and static GTFS schedule on Windows for bus gap and bunching analysis.

## What It Does

- Polls MARTA's **Vehicle Positions** and **Trip Updates** GTFS-realtime feeds every **30 seconds**, timed from the start of each poll so intervals do not drift.
- Saves the raw Protocol Buffer (`.pb`) bytes unaltered via atomic temporary-file writes (`write -> flush -> fsync -> os.replace`) so crashes never leave half-written snapshots.
- Organizes real-time snapshots by UTC date under `data/vehicle_positions/YYYY-MM-DD/vp_YYYYMMDDTHHMMSSZ.pb` and `data/trip_updates/YYYY-MM-DD/tu_YYYYMMDDTHHMMSSZ.pb`.
- Downloads MARTA's static GTFS schedule zip at startup and once a week, saving a new `data/static/gtfs_static_YYYYMMDD.zip` copy only when the SHA-256 hash changes.
- Uses a 10-second HTTP timeout per request and retries failures with exponential-style backoff (`5s`, `15s`, `30s`) before waiting for the next poll.
- Inspects each feed's `header.timestamp` after saving and logs a `STALE FEED` warning if the timestamp remains unchanged for 5 minutes (while continuing to save snapshots).
- Writes rotating logs (`logs/logger.log`, 5 MB per file, keeping 10 backups), an hourly `HEARTBEAT` line (snapshots saved in the last hour, failures, free disk space), and a low-disk warning if free space drops below 5 GB.

## Official MARTA Feed URLs

Discovered from MARTA's official developer page (`https://itsmarta.com/app-developer-resources.aspx`, free, no API key required):

- **Vehicle Positions (GTFS-RT `.pb`)**: `https://gtfs-rt.itsmarta.com/TMGTFSRealTimeWebService/vehicle/vehiclepositions.pb`
- **Trip Updates (GTFS-RT `.pb`)**: `https://gtfs-rt.itsmarta.com/TMGTFSRealTimeWebService/tripupdate/tripupdates.pb`
- **Static GTFS Schedule (`.zip`)**: `https://itsmarta.com/google_transit_feed/google_transit.zip`

## Folder Layout

```text
marta-bus-study/
├── logger/
│   ├── marta_logger.py       # 24/7 polling & archiving script
│   ├── check_status.py       # Status summary (latest snapshot, counts, 24h failures, size)
│   ├── inspect_snapshot.py   # Parses a saved vp_*.pb snapshot with gtfs-realtime-bindings
│   ├── config.json           # Feed URLs, poll interval, timeouts, and paths
│   ├── requirements.txt      # Python dependencies (requests, gtfs-realtime-bindings)
│   └── .venv/                # Isolated Python virtual environment
├── data/
│   ├── vehicle_positions/YYYY-MM-DD/vp_YYYYMMDDTHHMMSSZ.pb
│   ├── trip_updates/YYYY-MM-DD/tu_YYYYMMDDTHHMMSSZ.pb
│   └── static/gtfs_static_YYYYMMDD.zip
├── logs/
│   └── logger.log            # Rotating log (5 MB x 10 backups)
└── README.md
```

## How to Start, Stop, and Check

### Via Windows Task Scheduler (24/7 background mode)

The scheduled task **`MARTA_Bus_Logger`** starts automatically when you log in, runs hidden via `pythonw.exe`, stays running on battery, has no execution time limit (`PT0S`), and restarts after 1 minute on failure.

- **Start the logger:**
  ```powershell
  Start-ScheduledTask -TaskName "MARTA_Bus_Logger"
  ```
- **Stop the logger:**
  ```powershell
  Stop-ScheduledTask -TaskName "MARTA_Bus_Logger"
  ```
- **Check task state:**
  ```powershell
  Get-ScheduledTask -TaskName "MARTA_Bus_Logger" | Select-Object TaskName, State
  ```

### Manual / Foreground Run

```powershell
& ".\logger\.venv\Scripts\python.exe" ".\logger\marta_logger.py"
```

### Check Status & Inspect a Snapshot

- **Check status** (latest snapshot time, today's file count, failures in last 24h, folder size):
  ```powershell
  & ".\logger\.venv\Scripts\python.exe" ".\logger\check_status.py"
  ```
- **Inspect the latest Vehicle Positions snapshot** (bus count and feed timestamp):
  ```powershell
  & ".\logger\.venv\Scripts\python.exe" ".\logger\inspect_snapshot.py"
  ```
- **Tail the live log:**
  ```powershell
  Get-Content ".\logs\logger.log" -Wait -Tail 25
  ```

## Disk Space Usage

Measured during the 10-minute verification run (21 polls per feed, afternoon weekday service):
- `vehicle_positions`: ~14.5 KB average/snapshot (14,276–14,697 bytes) × 2,880 polls/day ≈ **40 MiB/day** (~42 MB/day)
- `trip_updates`: ~870 KB average/snapshot (849,856–889,933 bytes) × 2,880 polls/day ≈ **2.33 GiB/day** (~2.51 GB/day)
- `static`: ~22.8 MiB (~23.9 MB) once per week (only saved when SHA-256 changes)
- `logs`: capped at ~55 MB total (active `logger.log` + 10 × 5 MB backups)

**Estimated total:** roughly **2.37 GiB/day** (~2.55 GB/day) at afternoon service levels (lower overnight when fewer trips are active, roughly **1.8–2.5 GiB/day** overall).

## How to Undo Task Scheduler & Power Changes

### 1. Remove the Scheduled Task

```powershell
Stop-ScheduledTask -TaskName "MARTA_Bus_Logger" -ErrorAction SilentlyContinue
Unregister-ScheduledTask -TaskName "MARTA_Bus_Logger" -Confirm:$false
```

### 2. Restore Windows Power Settings (Plugged-In Sleep)

During setup, on the active **Balanced** power scheme (`381b4222-f694-41f0-9685-ff5bb260df2e`), the following AC (plugged-in) sleep settings were set/verified to `0` (Never):
- `SUB_SLEEP / STANDBYIDLE` (`standby-timeout-ac`): `0`
- `SUB_SLEEP / HIBERNATEIDLE` (`hibernate-timeout-ac`): `0`

To re-enable plugged-in sleep (for example, 30 minutes = 30 for `powercfg /change` minutes, or `0` to keep never):

```powershell
powercfg /change standby-timeout-ac 30
powercfg /change hibernate-timeout-ac 0
```
