"""Install the daily run with the OS's own scheduler: launchd, cron or Task Scheduler."""
from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys

from . import config

LABEL = "io.github.tenbis-credit"
CRON_MARKER = "# tenbis-credit"
WINDOWS_TASK = "tenbis-credit"
LAUNCHD_WEEKDAY = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}


def run_command() -> list[str]:
    """Run through the current interpreter so it works inside pipx/venvs."""
    python = sys.executable
    if sys.platform == "win32":
        pythonw = os.path.join(os.path.dirname(python), "pythonw.exe")
        python = pythonw if os.path.exists(pythonw) else python  # no console window
    return [python, "-m", "tenbis_credit", "run", "--scheduled"]


def install(cfg: dict) -> str:
    if sys.platform == "darwin":
        return _launchd_install(cfg)
    if sys.platform == "win32":
        return _windows_install(cfg)
    return _cron_install(cfg)


def remove() -> str:
    if sys.platform == "darwin":
        return _launchd_remove()
    if sys.platform == "win32":
        return _windows_remove()
    return _cron_remove()


def describe(cfg: dict) -> str:
    text = f"{'/'.join(d.capitalize() for d in cfg['days'])} at {cfg['time']}"
    if cfg.get("wake_minutes_before") and sys.platform == "darwin":
        text += f", waking the Mac {cfg['wake_minutes_before']} min before"
    return text


# ---------- waking the computer (macOS) ----------

PMSET_DAY = {"mon": "M", "tue": "T", "wed": "W", "thu": "R", "fri": "F", "sat": "S", "sun": "U"}
WAKE_LABEL = LABEL + ".wake"


def wake_schedule(cfg: dict) -> tuple[list[str], int, int]:
    """Days, hour and minute of the wake, wake_minutes_before ahead of the run.

    A run just after midnight wakes the previous evening, so its days shift back one.
    """
    hh, mm = (int(x) for x in cfg["time"].split(":"))
    minute = hh * 60 + mm - cfg["wake_minutes_before"]
    days = cfg["days"]
    if minute < 0:
        minute += 24 * 60
        days = [config.DAYS[config.DAYS.index(d) - 1] for d in days]
    return days, minute // 60, minute % 60


def pmset_wake_args(cfg: dict) -> list[str]:
    days, hh, mm = wake_schedule(cfg)
    letters = "".join(PMSET_DAY[d] for d in config.DAYS if d in days)  # pmset order: MTWRFSU
    return ["pmset", "repeat", "wakeorpoweron", letters, f"{hh:02d}:{mm:02d}:00"]


def pmset_repeating_events() -> str:
    """Any repeating power schedule already on this Mac (macOS allows only one)."""
    res = subprocess.run(["pmset", "-g", "sched"], capture_output=True, text=True)
    return parse_repeating_events(res.stdout if res.returncode == 0 else "")


def parse_repeating_events(sched: str) -> str:
    """The indented lines under "Repeating power events:", up to the next heading
    (such as "Scheduled power events:", the one-time wakes macOS sets itself)."""
    events, inside = [], False
    for line in sched.splitlines():
        if not line.startswith(" "):
            inside = line.startswith("Repeating power events")
        elif inside:
            events.append(line.strip())
    return "\n".join(events)


def _sudo(args: list[str]) -> bool:
    """sudo, asking for the password only when there's someone to ask."""
    cmd = ["sudo"] + ([] if sys.stdin.isatty() else ["-n"]) + args
    return subprocess.run(cmd).returncode == 0


def set_wake(cfg: dict) -> tuple[bool, str]:
    args = pmset_wake_args(cfg)
    if _sudo(args):
        days, hh, mm = wake_schedule(cfg)
        return True, f"Mac wakes {'/'.join(d.capitalize() for d in days)} at {hh:02d}:{mm:02d}"
    return False, "could not set the wake. Run it yourself: sudo " + " ".join(args)


def remove_wake() -> str:
    """Note: this clears the Mac's whole repeating power schedule, which macOS keeps as one."""
    if not pmset_repeating_events():
        return "no wake schedule set"
    if _sudo(["pmset", "repeat", "cancel"]):
        return "removed the wake schedule"
    return "could not remove the wake schedule. Run it yourself: sudo pmset repeat cancel"


def keep_awake_plist(cfg: dict) -> bytes:
    """A scheduled wake with nobody at the keyboard can fall back asleep before the run.

    This holds the Mac awake from the wake until a few minutes after the run.
    """
    days, hh, mm = wake_schedule(cfg)
    seconds = (cfg["wake_minutes_before"] + 10) * 60
    return plistlib.dumps({
        "Label": WAKE_LABEL,
        "ProgramArguments": ["/usr/bin/caffeinate", "-i", "-t", str(seconds)],
        "StartCalendarInterval": [{"Weekday": LAUNCHD_WEEKDAY[d], "Hour": hh, "Minute": mm}
                                  for d in days],
    })


# ---------- macOS ----------

def launchd_plist_path(label: str = LABEL) -> str:
    return os.path.expanduser(f"~/Library/LaunchAgents/{label}.plist")


def launchd_plist(cfg: dict) -> bytes:
    hh, mm = (int(x) for x in cfg["time"].split(":"))
    return plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": run_command(),
        # launchd runs a missed job on wake; runner.late_run and scheduled_today skip it.
        "StartCalendarInterval": [{"Weekday": LAUNCHD_WEEKDAY[d], "Hour": hh, "Minute": mm}
                                  for d in cfg["days"]],
        "StandardOutPath": os.path.join(config.state_dir(), "scheduler.out.log"),
        "StandardErrorPath": os.path.join(config.state_dir(), "scheduler.err.log"),
    })


def _launchd_install(cfg: dict) -> str:
    os.makedirs(config.state_dir(), exist_ok=True)
    path = launchd_plist_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    _launchd_remove()
    jobs = [(path, launchd_plist(cfg))]
    if cfg.get("wake_minutes_before"):
        jobs.append((launchd_plist_path(WAKE_LABEL), keep_awake_plist(cfg)))
    for job_path, plist in jobs:
        with open(job_path, "wb") as f:
            f.write(plist)
        subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", job_path], check=True)
    return f"launchd job {LABEL}: {describe(cfg)}"


def _launchd_remove() -> str:
    removed = []
    for label in (LABEL, WAKE_LABEL):
        path = launchd_plist_path(label)
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{label}"], capture_output=True)
        if os.path.exists(path):
            os.remove(path)
            removed.append(path)
    return f"removed {', '.join(removed)}" if removed else "no launchd job installed"


# ---------- Linux / other Unix ----------

def cron_line(cfg: dict) -> str:
    hh, mm = (int(x) for x in cfg["time"].split(":"))
    dow = ",".join(str(LAUNCHD_WEEKDAY[d]) for d in cfg["days"])  # cron: 0 = Sunday
    cmd = " ".join(_sh_quote(a) for a in run_command())
    log = _sh_quote(os.path.join(config.state_dir(), "scheduler.log"))
    return f"{mm} {hh} * * {dow} {cmd} >> {log} 2>&1 {CRON_MARKER}"


def _read_crontab() -> list[str]:
    res = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    return res.stdout.splitlines() if res.returncode == 0 else []


def _write_crontab(lines: list[str]):
    subprocess.run(["crontab", "-"], input="\n".join(lines) + "\n", text=True, check=True)


def _cron_install(cfg: dict) -> str:
    if not shutil.which("crontab"):
        raise RuntimeError("crontab not found; schedule `python -m tenbis_credit run` yourself")
    os.makedirs(config.state_dir(), exist_ok=True)
    lines = [l for l in _read_crontab() if CRON_MARKER not in l] + [cron_line(cfg)]
    _write_crontab(lines)
    return f"cron job: {describe(cfg)}"


def _cron_remove() -> str:
    lines = _read_crontab()
    kept = [l for l in lines if CRON_MARKER not in l]
    if len(kept) == len(lines):
        return "no cron job installed"
    _write_crontab(kept)
    return "removed cron job"


def _sh_quote(s: str) -> str:
    return s if all(c.isalnum() or c in "/._-:" for c in s) else "'" + s.replace("'", "'\\''") + "'"


# ---------- Windows ----------

def windows_create_args(cfg: dict) -> list[str]:
    days = ",".join(d.upper() for d in cfg["days"])
    tr = subprocess.list2cmdline(run_command())
    return ["schtasks", "/Create", "/F", "/TN", WINDOWS_TASK, "/SC", "WEEKLY",
            "/D", days, "/ST", cfg["time"], "/TR", tr]


def _windows_install(cfg: dict) -> str:
    subprocess.run(windows_create_args(cfg), check=True, capture_output=True)
    return f"Task Scheduler task {WINDOWS_TASK}: {describe(cfg)}"


def _windows_remove() -> str:
    res = subprocess.run(["schtasks", "/Delete", "/F", "/TN", WINDOWS_TASK], capture_output=True)
    return "removed scheduled task" if res.returncode == 0 else "no scheduled task installed"


def is_installed() -> bool:
    if sys.platform == "darwin":
        return os.path.exists(launchd_plist_path())
    if sys.platform == "win32":
        return subprocess.run(["schtasks", "/Query", "/TN", WINDOWS_TASK], capture_output=True).returncode == 0
    return any(CRON_MARKER in l for l in _read_crontab())
