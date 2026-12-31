"""Tell the person that an application needs them.

Shows a desktop notification, and also a phone notification if NTFY_TOPIC is set
(see https://ntfy.sh). Notifications are best-effort: failing to show one never
stops an application.
"""

import logging
import os
import platform
import shutil
import subprocess
import sys

import httpx

logger = logging.getLogger(__name__)

# Title and message arrive as environment variables or arguments, never as part of the
# script, because job titles come from websites and could contain code.
_WINDOWS_SCRIPT = """
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
$n = New-Object System.Windows.Forms.NotifyIcon
$n.Icon = [System.Drawing.SystemIcons]::Information
$n.Visible = $true
$n.ShowBalloonTip(15000, $env:AP_TITLE, $env:AP_MESSAGE, 'Info')
Start-Sleep -Seconds 15
$n.Dispose()
"""


def _desktop(title: str, message: str) -> None:
    system = platform.system()
    env = None
    if system == "Darwin":
        cmd = [
            "osascript",
            "-e", "on run argv",
            "-e", 'display notification (item 2 of argv) with title (item 1 of argv) sound name "Glass"',
            "-e", "end run",
            title, message,
        ]
    elif system == "Windows":
        cmd = ["powershell", "-NoProfile", "-NonInteractive", "-Command", _WINDOWS_SCRIPT]
        env = {**os.environ, "AP_TITLE": title, "AP_MESSAGE": message}
    elif shutil.which("notify-send"):
        cmd = ["notify-send", "--app-name=ApplyPilot", "--", title, message]
    else:
        return
    subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _phone(title: str, message: str) -> None:
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        return
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    httpx.post(server, json={"topic": topic, "title": title, "message": message}, timeout=10).raise_for_status()


def notify(title: str, message: str) -> None:
    """Send a notification on every configured channel."""
    if sys.stdout.isatty():
        sys.stdout.write("\a")
    for channel in (_desktop, _phone):
        try:
            channel(title, message)
        except Exception as e:
            logger.warning("Notification failed (%s): %s", channel.__name__.strip("_"), type(e).__name__)
