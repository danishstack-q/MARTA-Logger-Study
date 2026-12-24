# Contributing

Thanks for helping improve the MARTA GTFS-Realtime Logger & Audit Dashboard!

## Local Setup

```bash
python -m venv logger/.venv
logger/.venv/Scripts/activate        # Windows PowerShell/CMD
# source logger/.venv/bin/activate   # macOS / Linux

pip install -r logger/requirements.txt
# Optional: native desktop app and PyInstaller packaging
pip install -r logger/requirements-desktop.txt
```

## Guidelines

- **Keep data out of Git:** never commit collected `.pb` snapshots, static GTFS `.zip` archives, `data/`, `logs/`, or built binaries (`*.exe`, `build/`, `dist/`).
- **Keep the dashboard offline & local-only:** do not add external CDNs, remote fonts, analytics, or bind to non-loopback addresses by default.
- **Read-only UI:** the dashboard must never mutate, delete, or restart the logger's saved archive.
- **Respect MARTA's feed servers:** keep polling defaults conservative (30 s interval, bounded retry backoff).
- **Cross-platform awareness:** Windows Task Scheduler and WebView2 features are optional enhancements; keep core `marta_logger.py`, `status.py`, and `dashboard.py` guarded with `sys.platform == "win32"` checks where needed.

## Checks Before Opening a PR

```bash
python -m py_compile status.py logger/marta_logger.py logger/dashboard.py logger/desktop_app.py logger/check_status.py logger/inspect_snapshot.py scripts/make_icon.py
python -m json.tool logger/config.json > /dev/null
```

If you change `logger/dashboard_ui/`, verify all five tabs (Overview & Audit, Cadence & Integrity, Fleet & Routes, Snapshot Explorer, Logs & Storage) at both desktop and narrow mobile widths.
