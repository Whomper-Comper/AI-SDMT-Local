"""Start the local GUI:  python -m discord_ai_trainer.gui  [--port 8765] [--no-open] [--browser]"""
from __future__ import annotations

import argparse
import os
import shutil
import socket
import subprocess
import threading
import urllib.request
import webbrowser
from pathlib import Path


def find_app_browser() -> str | None:
    candidates = [
        os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%LocalAppData%\Google\Chrome\Application\chrome.exe"),
    ]
    for path in candidates:
        if Path(path).is_file():
            return path
    return shutil.which("msedge") or shutil.which("chrome") or shutil.which("google-chrome")


def open_window(url: str, app_window: bool) -> None:
    exe = find_app_browser() if app_window else None
    if exe:
        subprocess.Popen([exe, f"--app={url}", "--window-size=1500,900"])
    else:
        webbrowser.open(url)


def port_in_use(host: str, port: int) -> bool:
    with socket.socket() as sock:
        sock.settimeout(0.4)
        return sock.connect_ex((host, port)) == 0


def is_ours(url: str) -> bool:
    try:
        with urllib.request.urlopen(url + "/api/health", timeout=2) as resp:
            return b"discord-ai-trainer" in resp.read()
    except Exception:
        return False


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Discord AI Trainer: local chat browser")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-open", action="store_true", help="do not open a window")
    parser.add_argument("--browser", action="store_true", help="use the default browser instead of an app window")
    parser.add_argument("--root", type=Path, help="project root (defaults to the folder containing data/)")
    args = parser.parse_args(argv)
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        parser.error("For safety the GUI only binds to loopback addresses")
    url = f"http://{args.host}:{args.port}"
    if port_in_use(args.host, args.port):
        if is_ours(url):
            print(f"Already running at {url}")
            if not args.no_open:
                open_window(url, not args.browser)
            return
        parser.error(f"Port {args.port} is busy with another program; pass --port")
    import uvicorn
    from .app import create_app

    if not args.no_open:
        threading.Timer(1.2, open_window, args=(url, not args.browser)).start()
    print(f"Discord AI Trainer GUI: {url}  (Ctrl+C to stop)")
    uvicorn.run(create_app(args.root), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
