"""Native Windows desktop app for the MARTA GTFS-realtime logger & audit dashboard.

Runs the dashboard analyzer and HTTP API in-process on an OS-assigned localhost port
inside a native WebView2 window (no external browser required, no AI dependency).
Automatically ensures marta_logger.py is running detached in the background.
"""

from __future__ import annotations

import argparse
import ctypes
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from urllib.request import urlopen

# Ensure bundled/sibling modules resolve cleanly both from source and PyInstaller
if getattr(sys, "frozen", False):
    _SCRIPT_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
else:
    _SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import dashboard  # noqa: E402


APP_TITLE = "MARTA Logger Audit & Analytics"
MUTEX_NAME = "Local\\MARTA_Logger_Desktop_App_SingleInstance"
ERROR_ALREADY_EXISTS = 183


def resolve_project_root(config_override: Path | None = None) -> tuple[Path, Path]:
    """Locate (project_root, config_path) whether running frozen or from source."""
    if config_override is not None:
        cfg = config_override.resolve()
        if not cfg.is_file():
            raise FileNotFoundError(f"Config file not found: {cfg}")
        return cfg.parent.parent, cfg

    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.extend([exe_dir, exe_dir.parent, exe_dir.parent.parent])
    else:
        src_dir = Path(__file__).resolve().parent
        candidates.extend([src_dir.parent, src_dir])

    candidates.append(Path.cwd().resolve())

    for root in candidates:
        cfg = root / "logger" / "config.json"
        if cfg.is_file():
            return root, cfg

    raise FileNotFoundError(
        "Could not find logger\\config.json next to this executable. "
        "Keep MARTA_Logger_App.exe in the MARTA-Logger-Study folder or pass --config."
    )


def resolve_ui_dir() -> Path:
    if getattr(sys, "frozen", False):
        meipass = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
        bundled = meipass / "dashboard_ui"
        if bundled.is_dir():
            return bundled
    local = Path(__file__).resolve().parent / "dashboard_ui"
    if local.is_dir():
        return local
    raise FileNotFoundError("Could not locate dashboard_ui assets.")


def setup_stdio_log(project_root: Path) -> None:
    """Under PyInstaller --windowed, stdout/stderr are None; redirect to logs/desktop_app.log."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    log_dir = project_root / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    fh = (log_dir / "desktop_app.log").open("a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = fh
    if sys.stderr is None:
        sys.stderr = fh


def show_message(title: str, message: str, error: bool = False) -> None:
    if sys.platform == "win32":
        icon = 0x10 if error else 0x40  # MB_ICONERROR / MB_ICONINFORMATION
        ctypes.windll.user32.MessageBoxW(None, message, title, icon | 0x0)
    else:
        print(f"{title}: {message}", file=sys.stderr if error else sys.stdout)


def acquire_single_instance_mutex() -> tuple[int | None, bool]:
    """Return (handle, already_running)."""
    if sys.platform != "win32":
        return None, False
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if not handle:
        return None, False
    already = kernel32.GetLastError() == ERROR_ALREADY_EXISTS
    return handle, already


def focus_existing_window(title: str) -> None:
    if sys.platform != "win32":
        return
    user32 = ctypes.windll.user32
    hwnd = user32.FindWindowW(None, title)
    if hwnd:
        SW_RESTORE = 9
        user32.ShowWindow(hwnd, SW_RESTORE)
        user32.SetForegroundWindow(hwnd)


def find_running_logger_pids(logger_script: Path) -> list[int]:
    if sys.platform != "win32":
        return []
    ps_cmd = (
        "Get-CimInstance Win32_Process -Filter \"Name like 'python%'\" | "
        "Where-Object { $_.CommandLine -like '*marta_logger.py*' } | "
        "Select-Object -ExpandProperty ProcessId"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=5.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        pids: list[int] = []
        for line in proc.stdout.splitlines():
            line = line.strip()
            if line.isdigit():
                pids.append(int(line))
        return pids
    except Exception:
        return []


def ensure_logger_running(project_root: Path) -> tuple[bool, str]:
    """Start marta_logger.py detached via pythonw.exe if it is not already running."""
    logger_script = project_root / "logger" / "marta_logger.py"
    pythonw = project_root / "logger" / ".venv" / "Scripts" / "pythonw.exe"
    if not pythonw.is_file():
        pythonw = project_root / "logger" / ".venv" / "Scripts" / "python.exe"
    if not logger_script.is_file() or not pythonw.is_file():
        return False, f"Missing logger script or venv python under {project_root}"

    existing = find_running_logger_pids(logger_script)
    if existing:
        return True, f"Already running (PID {', '.join(map(str, existing))})"

    flags = (
        getattr(subprocess, "DETACHED_PROCESS", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )
    try:
        subprocess.Popen(
            [str(pythonw), str(logger_script)],
            cwd=str(project_root),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
            close_fds=True,
        )
    except Exception as exc:
        return False, f"Failed to start logger: {exc}"

    # Brief wait so the dashboard's first audit sees the live process
    for _ in range(10):
        time.sleep(0.25)
        pids = find_running_logger_pids(logger_script)
        if pids:
            return True, f"Started (PID {', '.join(map(str, pids))})"
    return False, "Logger process did not stay running; check logs\\logger.log"


def start_inprocess_server(config_path: Path, ui_dir: Path) -> tuple[ThreadingHTTPServer, str, threading.Thread]:
    """Bind dashboard HTTP API + UI strictly on 127.0.0.1 with an OS-chosen free port."""
    dashboard.UI_DIR = ui_dir
    analyzer = dashboard.DashboardAnalyzer(config_path)
    server = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.make_handler(analyzer))
    port = int(server.server_address[1])
    url = f"http://127.0.0.1:{port}/"
    thread = threading.Thread(target=server.serve_forever, name="dashboard-http", daemon=True)
    thread.start()
    return server, url, thread


def run_self_test(config_override: Path | None) -> int:
    project_root, config_path = resolve_project_root(config_override)
    ui_dir = resolve_ui_dir()
    server, url, _ = start_inprocess_server(config_path, ui_dir)
    try:
        with urlopen(f"{url}api/health", timeout=5) as r:
            health = json.loads(r.read().decode("utf-8"))
        with urlopen(url, timeout=5) as r:
            html_len = len(r.read())
        with urlopen(f"{url}style.css", timeout=5) as r:
            css_len = len(r.read())
        with urlopen(f"{url}app.js", timeout=5) as r:
            js_len = len(r.read())
        with urlopen(f"{url}api/overview?window=30", timeout=20) as r:
            ov = json.loads(r.read().decode("utf-8"))

        import webview  # noqa: F401

        summary = {
            "ok": bool(health.get("ok")),
            "frozen": bool(getattr(sys, "frozen", False)),
            "project_root": str(project_root),
            "ui_dir": str(ui_dir),
            "url": url,
            "html_bytes": html_len,
            "css_bytes": css_len,
            "js_bytes": js_len,
            "verdict": ov.get("verdict"),
            "active_buses": ov.get("fleet", {}).get("summary", {}).get("active_buses"),
            "vp_total": ov.get("feeds", {}).get("vehicle_positions", {}).get("total_files"),
            "tu_total": ov.get("feeds", {}).get("trip_updates", {}).get("total_files"),
            "webview_version": getattr(webview, "__version__", "unknown"),
        }
        print(json.dumps(summary, indent=2), flush=True)
        return 0 if summary["ok"] and html_len > 0 else 1
    finally:
        server.shutdown()
        server.server_close()


def apply_dark_titlebar(title: str) -> None:
    """Ask Windows DWM to paint the native window frame dark (best effort)."""
    if sys.platform != "win32":
        return
    try:
        hwnd = ctypes.windll.user32.FindWindowW(None, title)
        if not hwnd:
            return
        value = ctypes.c_int(1)
        for attr in (20, 19):  # DWMWA_USE_IMMUTABLE_DARK_MODE (Win11 / Win10 1903+)
            res = ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, attr, ctypes.byref(value), ctypes.sizeof(value)
            )
            if res == 0:
                break
    except Exception:
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description=APP_TITLE)
    parser.add_argument("--config", type=Path, default=None, help="Optional path to logger/config.json")
    parser.add_argument("--self-test", action="store_true", help="Run headless verification and exit")
    parser.add_argument("--no-start-logger", action="store_true", help="Do not auto-start marta_logger.py")
    args = parser.parse_args()

    if args.self_test:
        return run_self_test(args.config)

    try:
        project_root, config_path = resolve_project_root(args.config)
    except Exception as exc:
        show_message(APP_TITLE, str(exc), error=True)
        return 1

    setup_stdio_log(project_root)

    mutex_handle, already_running = acquire_single_instance_mutex()
    if already_running:
        focus_existing_window(APP_TITLE)
        return 0

    try:
        ui_dir = resolve_ui_dir()
    except Exception as exc:
        show_message(APP_TITLE, str(exc), error=True)
        return 1

    if not args.no_start_logger:
        ok, msg = ensure_logger_running(project_root)
        print(f"[{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}] Logger check: ok={ok} ({msg})", flush=True)

    try:
        server, url, _ = start_inprocess_server(config_path, ui_dir)
    except Exception as exc:
        show_message(APP_TITLE, f"Failed to start local dashboard engine:\n{exc}", error=True)
        return 1

    try:
        import webview

        icon_path = None
        for cand in (
            _SCRIPT_DIR / "app_icon.ico",
            project_root / "logger" / "app_icon.ico",
        ):
            if cand.is_file():
                icon_path = str(cand)
                break

        window = webview.create_window(
            title=APP_TITLE,
            url=url,
            width=1420,
            height=880,
            min_size=(920, 620),
            resizable=True,
            background_color="#111317",
            text_select=True,
        )
        window.events.shown += lambda: apply_dark_titlebar(APP_TITLE)
        # Prefer native Edge WebView2 on Windows (preinstalled on Win 10/11)
        start_kwargs: dict[str, object] = {"gui": "edgechromium", "debug": False}
        if icon_path:
            start_kwargs["icon"] = icon_path
        webview.start(**start_kwargs)
    except Exception as exc:
        print(f"[{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}] WebView error: {exc}", flush=True)
        show_message(
            APP_TITLE,
            f"Could not open the native desktop window (Edge WebView2):\n\n{exc}\n\n"
            f"Log written to: {project_root / 'logs' / 'desktop_app.log'}",
            error=True,
        )
        return 1
    finally:
        server.shutdown()
        server.server_close()
        if mutex_handle and sys.platform == "win32":
            ctypes.windll.kernel32.CloseHandle(mutex_handle)
    return 0


if __name__ == "__main__":
    os.environ.setdefault("WEBVIEW2_USER_DATA_FOLDER", str(Path(os.environ.get("LOCALAPPDATA", Path.home())) / "MARTA_Logger_Audit_WebView2"))
    sys.exit(main())
