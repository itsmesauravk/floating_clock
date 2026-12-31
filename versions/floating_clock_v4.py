#!/usr/bin/env python3
"""
Floating Clock v4 (TARS) - a small always-on-top clock, developer HUD and RAM early warning.

Start and stop
  floating_clock_v4.py                 Run in this terminal
  floating_clock_v4.py restart         (Re)start in the background
  floating_clock_v4.py quit            Close the clock
  floating_clock_v4.py install         Start at login, and start now
  floating_clock_v4.py update FILE     Replace this script with a newer one (keeps a backup)
  floating_clock_v4.py rollback        Go back to the version before the last update

Memory and crashes
  top                     Show the 8 processes using the most RAM
  crash                   Report on the last unexpected restart

View
  expand                  Keep the full card open / go back to compact
  hide                    Hide / show the clock
  move CORNER             top-left, top-right, bottom-left, bottom-right
  animation NAME          blackhole, solar, pulse, cat, wave, bars, orbit, off
  toggle                  Click-through <-> movable (interactive) mode
  settings                Open settings

Work
  run CMD [ARGS...]       Run a command and watch it
  run --max-ram 6G CMD    Same, but stop it if it uses more RAM than this
  focus [MIN] [BREAK]     Focus timer (default 25 + 5)
  stop                    Stop the focus timer
  remind MINUTES TEXT     Remind me after some minutes
  quiet [MINUTES]         Silence alerts (default 30, 0 = turn back on)
  clear                   Remove finished jobs
  task TEXT | task        Set / clear the current task note
  todo                    List to-dos
  todo add TEXT           Add a to-do
  todo done N             Tick off (or remove) to-do number N
  countdown NAME WHEN     WHEN: 17:30, 2026-12-25, "2026-12-25 09:00", +45m, +2h, +3d
  countdown               List countdowns
  countdown rm N          Remove countdown number N
  history [N]             Show the last N health log rows (default 20)
"""
import os
import sys
import csv
import json
import math
import time
import copy
import fcntl
import re
import shutil
import signal
import socket
import logging
import threading
import subprocess
import faulthandler
import contextlib
from collections import deque
from datetime import datetime, date, timedelta
from logging.handlers import RotatingFileHandler

HOME = os.path.expanduser("~")
RUNTIME_DIR = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/floating-clock-{os.getuid()}",
                           "floating-clock")
JOBS_DIR = os.path.join(RUNTIME_DIR, "jobs")
FOCUS_FILE = os.path.join(RUNTIME_DIR, "focus.json")
PID_FILE = os.path.join(RUNTIME_DIR, "clock.pid")
CONFIG_FILE = os.path.join(HOME, ".config/floating-clock/config.json")
AUTOSTART_FILE = os.path.join(HOME, ".config/autostart/floating-clock.desktop")
STATE_DIR = os.path.join(HOME, ".local/state/floating-clock")
LOG_FILE = os.path.join(STATE_DIR, "clock.log")
HISTORY_FILE = os.path.join(STATE_DIR, "history.csv")
SCREEN_FILE = os.path.join(STATE_DIR, "screentime.json")
SESSION_FILE = os.path.join(STATE_DIR, "session.json")
CRASH_FILE = os.path.join(STATE_DIR, "crash-report.txt")
DATA_FILE = os.path.join(HOME, ".local/share/floating-clock/data.json")
HISTORY_HEADER = ["time", "cpu%", "ram%", "swap%", "cpu_C", "gpu%", "vram_MB", "gpu_C", "top_process"]
USAGE = __doc__


# ---------------------------------------------------------------- files
def read_json(path):
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_json(path, data):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


def remove_file(path):
    with contextlib.suppress(FileNotFoundError):
        os.remove(path)


@contextlib.contextmanager
def edit_data():
    """Lock, load and save the to-do / task / countdown file."""
    os.makedirs(os.path.dirname(DATA_FILE), mode=0o700, exist_ok=True)
    with open(DATA_FILE + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = load_data()
        yield data
        write_json(DATA_FILE, data)


def load_data():
    data = read_json(DATA_FILE)
    data.setdefault("task", "")
    data.setdefault("todos", [])
    data.setdefault("countdowns", [])
    return data


def fmt_duration(seconds):
    m, s = divmod(max(0, int(seconds)), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def fmt_left(seconds):
    d, rest = divmod(max(0, int(seconds)), 86400)
    h, m = divmod(rest // 60, 60)
    if d:
        return f"{d}d {h}h"
    return f"{h}h {m:02d}m" if h else f"{m}m"


def notify(title, body="", urgent=False):
    if shutil.which("notify-send"):
        cmd = ["notify-send", "--app-name=Floating Clock"]
        if urgent:
            cmd.append("--urgency=critical")
        subprocess.Popen(cmd + [title, body])


# ---------------------------------------------------------------- commands
def job_label(cmd):
    words = [os.path.basename(cmd[0])]
    words += [os.path.basename(a) for a in cmd[1:] if not a.startswith("-")][:1]
    return " ".join(" ".join(words).split())[:28]  # one line, even for python -c "multi-line code"


def run_job(cmd):
    limit = None
    if cmd[:1] == ["--max-ram"]:
        if len(cmd) < 2:
            raise UserError("Give a size after --max-ram, for example 6G")
        limit, cmd = parse_size(cmd[1]), cmd[2:]
        if not shutil.which("systemd-run"):
            raise UserError("--max-ram needs systemd-run. Nothing was started.")
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        print(USAGE)
        return 2
    path = os.path.join(JOBS_DIR, f"{os.getpid()}.json")
    job = {"pid": os.getpid(), "name": job_label(cmd), "start": time.time(), "end": None, "code": None}
    child = None

    def forward(signum, _frame):
        if child is not None:
            child.send_signal(signum)

    for sig in (signal.SIGINT, signal.SIGQUIT, signal.SIGUSR1, signal.SIGUSR2):
        signal.signal(sig, lambda *_: None)
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, forward)

    write_json(path, job)
    try:
        prefix = (["systemd-run", "--user", "--scope", "--quiet", "-p", f"MemoryMax={limit}",
                   "-p", "MemorySwapMax=0", "--"] if limit else [])
        child = subprocess.Popen(prefix + cmd)
        code = child.wait()
    except OSError as e:
        print(f"floating-clock: cannot run {cmd[0]}: {e.strerror}", file=sys.stderr)
        code = 127
    code = 128 - code if code < 0 else code
    job.update(end=time.time(), code=code)
    if limit and code == 137:
        job["name"] = (job["name"][:18] + " · RAM limit")
        print(f"floating-clock: the job was killed, most likely for passing {limit} of RAM.", file=sys.stderr)
    write_json(path, job)
    notify(("Finished: " if code == 0 else f"Failed ({code}): ") + job["name"],
           "Took " + fmt_duration(job["end"] - job["start"]))
    return code


def clear_jobs():
    with contextlib.suppress(FileNotFoundError):
        for name in os.listdir(JOBS_DIR):
            path = os.path.join(JOBS_DIR, name)
            job = read_json(path)
            if job.get("end") or not os.path.exists(f"/proc/{job.get('pid')}"):
                remove_file(path)


def start_focus(minutes=25.0, rest=5.0):
    write_json(FOCUS_FILE, {"phase": "focus", "end": time.time() + minutes * 60, "break": rest})


def parse_when(text):
    try:
        return _parse_when(text)
    except (ValueError, KeyError, IndexError, OverflowError):
        raise UserError(f"Could not read the time '{text}'. Try 17:30, 2026-12-25, +45m, +2h or +3d")


def _parse_when(text):
    now = datetime.now()
    text = text.strip()
    if text.startswith("+"):
        unit = {"m": "minutes", "h": "hours", "d": "days"}[text[-1]]
        amount = float(text[1:-1])
        if not 0 < amount < 100000:
            raise ValueError
        return (now + timedelta(**{unit: amount})).timestamp()
    if len(text) <= 5 and ":" in text:
        t = datetime.strptime(text, "%H:%M")
        when = now.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
        return (when if when > now else when + timedelta(days=1)).timestamp()
    return datetime.fromisoformat(text).timestamp()


def cmd_todo(args):
    if args[:1] == ["add"] and args[1:]:
        with edit_data() as d:
            d["todos"].append(" ".join(args[1:]))
    elif args[:1] in (["done"], ["rm"]) and args[1:]:
        with edit_data() as d:
            d["todos"].pop(list_index(args[1], d["todos"], "to-do"))
    elif args:
        raise UserError("Use: todo | todo add TEXT | todo done N")
    for i, text in enumerate(load_data()["todos"], 1):
        print(f"{i:2d}. {text}")


def cmd_countdown(args):
    if args[:1] == ["rm"]:
        with edit_data() as d:
            d["countdowns"].pop(list_index(args[1] if args[1:] else "", d["countdowns"], "countdown"))
    elif len(args) >= 2:
        when = parse_when(args[-1])
        with edit_data() as d:
            d["countdowns"].append({"name": " ".join(args[:-1]), "at": when})
            d["countdowns"].sort(key=lambda c: c["at"])
    elif args:
        raise UserError('Use: countdown "Name" 17:30')
    for i, c in enumerate(load_data()["countdowns"], 1):
        print(f"{i:2d}. {c['name']}  {datetime.fromtimestamp(c['at']):%d %b %H:%M}")


def running_pid():
    try:
        with open(PID_FILE) as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return int(f.read())
    except (OSError, ValueError):
        pass
    return None


def signal_clock(signum):
    pid = running_pid()
    if pid is None:
        print("Floating Clock is not running.", file=sys.stderr)
        return 1
    os.kill(pid, signum)
    return 0


def quit_clock():
    pid = running_pid()
    if pid:
        os.kill(pid, signal.SIGTERM)
        for _ in range(40):
            if running_pid() is None:
                break
            time.sleep(0.1)


def restart_clock():
    quit_clock()
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(os.path.join(STATE_DIR, "output.log"), "w") as out:
        subprocess.Popen(["/usr/bin/python3", os.path.abspath(__file__)], stdin=subprocess.DEVNULL,
                         stdout=out, stderr=out, start_new_session=True)


def set_autostart(enable):
    if not enable:
        remove_file(AUTOSTART_FILE)
        return
    os.makedirs(os.path.dirname(AUTOSTART_FILE), exist_ok=True)
    with open(AUTOSTART_FILE, "w") as f:
        f.write("[Desktop Entry]\nType=Application\nName=Floating Clock\n"
                f'Exec=/usr/bin/python3 "{os.path.abspath(__file__)}"\nX-GNOME-Autostart-enabled=true\n')


def show_history(count):
    try:
        with open(HISTORY_FILE) as f:
            rows = list(csv.reader(f))[1:][-count:]
    except OSError:
        print("No history yet.")
        return
    fmt = "{:19} {:>4} {:>4} {:>5} {:>5} {:>4} {:>7} {:>5}  {}"
    print(fmt.format(*HISTORY_HEADER))
    for row in rows:
        print(fmt.format(*row) if len(row) == 9 else ",".join(row))


SCENES = ("blackhole", "solar")  # large space scenes in their own strip
ANIMATIONS = (("blackhole", "Black hole"), ("solar", "Solar system"), ("pulse", "Heartbeat"), ("cat", "Running cat"), ("wave", "Wave"),
              ("bars", "Equalizer"), ("orbit", "Orbit"), ("off", "Off (lightest)"))
CORNERS = ("top-left", "top-right", "bottom-left", "bottom-right")


def toggle_flag(name):
    path = os.path.join(RUNTIME_DIR, name)
    if os.path.exists(path):
        remove_file(path)
    else:
        os.makedirs(RUNTIME_DIR, mode=0o700, exist_ok=True)
        open(path, "w").close()


class UserError(Exception):
    """A mistake in a command, with a message worth showing."""


def parse_size(text):
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([MG])B?", text.strip(), re.IGNORECASE)
    if not m or float(m[1]) <= 0:
        raise UserError(f"Bad memory size '{text}'. Examples: 800M, 6G")
    return f"{int(float(m[1]) * (1024 if m[2].upper() == 'G' else 1))}M"


def list_index(text, items, what):
    if not text.isdigit() or not 1 <= int(text) <= len(items):
        raise UserError(f"There is no {what} number {text}. There are {len(items)}.")
    return int(text) - 1


def read_memory():
    mem = {}
    with open("/proc/meminfo") as f:
        for line in f:
            key, value = line.split(":", 1)
            mem[key] = int(value.split()[0])
    return mem


class MemoryTrend:
    """Watches how fast free RAM is falling."""

    def __init__(self):
        self.samples = deque()  # (seconds, available MiB)

    def add(self, now, available):
        self.samples.append((now, available))
        while now - self.samples[0][0] > 60:
            self.samples.popleft()

    def rate(self, window):
        """MiB per second being used up (negative when RAM is being freed)."""
        if not self.samples:
            return 0.0
        end = self.samples[-1][0]
        pts = [(t, a) for t, a in self.samples if end - t <= window]
        if len(pts) < 3 or end - pts[0][0] < window * 0.5:
            return 0.0
        mt = sum(t for t, _ in pts) / len(pts)
        ma = sum(a for _, a in pts) / len(pts)
        spread = sum((t - mt) ** 2 for t, _ in pts)
        return -sum((t - mt) * (a - ma) for t, a in pts) / spread if spread else 0.0

    def seconds_left(self, total):
        """Estimated seconds until RAM runs out, or None if there is no real risk."""
        slow, fast = self.rate(20), self.rate(8)
        if slow < 15 or fast < 15:  # not growing, or it has levelled off
            return None
        available = self.samples[-1][1]
        left = available / min(slow, fast)
        return left if left < 120 and available < total * 0.5 else None


def top_processes(count):
    """[(name, pid, GiB)] of the processes using the most RAM."""
    sizes = []
    for pid in filter(str.isdigit, os.listdir("/proc")):
        with contextlib.suppress(OSError, ValueError, IndexError):
            with open(f"/proc/{pid}/statm") as f:
                sizes.append((int(f.read().split()[1]), pid))
    out = []
    for pages, pid in sorted(sizes, reverse=True):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                args = [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
        except OSError:
            continue
        if not args:
            continue
        python = os.path.basename(args[0]).startswith("python")
        name = job_label(args) if python else os.path.basename(args[0])
        out.append((name[:24], int(pid), pages * os.sysconf("SC_PAGE_SIZE") / 1024 ** 3))
        if len(out) == count:
            break
    return out


def show_top():
    print(f"{'RAM':>7}  {'PID':>7}  PROCESS")
    for name, pid, gib in top_processes(8):
        print(f"{gib:6.2f}G  {pid:7d}  {name}")


def boot_id():
    try:
        with open("/proc/sys/kernel/random/boot_id") as f:
            return f.read().strip()
    except OSError:
        return ""


def journal(*args):
    try:
        return subprocess.run(["journalctl", "--no-pager", *args], capture_output=True, text=True,
                              errors="replace", timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def shut_down_cleanly(log_tail):
    return bool(re.search(r"Journal stopped|systemd-shutdown|Reached target .*(Shutdown|Power.?Off|Reboot)",
                          log_tail, re.IGNORECASE))


def check_last_session():
    """Note a restart that happened without a normal shutdown, and keep the evidence."""
    last = read_json(SESSION_FILE)
    if not last or last.get("clean") or last.get("boot") == boot_id():
        return
    tail = journal("-b", "-1", "-n", "300")
    if shut_down_cleanly(tail):
        return
    try:
        with open(HISTORY_FILE) as f:
            history = f.read().splitlines()[-30:]
    except OSError:
        history = []
    kernel = [l for l in journal("-b", "-1", "-k").splitlines()
              if re.search(r"thermal|temperature|out of memory|oom|nvrm|xid|mce|hardware error", l, re.I)]
    with open(CRASH_FILE, "w") as f:
        f.write(f"Clock last seen: {last.get('seen', '?')}\n"
                + ("" if tail else "Could not read the system journal, so this may have been a normal shutdown.\n")
                + "\n== Health log before the restart ==\n" + ",".join(HISTORY_HEADER) + "\n" + "\n".join(history)
                + "\n\n== Kernel warnings ==\n" + ("\n".join(kernel[-30:]) or "none found")
                + "\n\n== Last system log lines ==\n" + "\n".join(tail.splitlines()[-40:]) + "\n")
    remove_file(CRASH_FILE + ".seen")


def show_crash():
    try:
        with open(CRASH_FILE) as f:
            print(f.read())
        open(CRASH_FILE + ".seen", "w").close()
    except OSError:
        print("No unexpected restart has been recorded.")


def update_script(new_file, target=None):
    target = target or os.path.abspath(__file__)
    try:
        with open(new_file) as f:
            code = f.read()
        compile(code, new_file, "exec")
    except (OSError, SyntaxError, ValueError) as e:
        raise UserError(f"Not updating: {e}")
    if "Floating Clock" not in code:
        raise UserError("Not updating: that file is not Floating Clock.")
    shutil.copy2(target, target + ".bak")
    with open(target, "w") as f:
        f.write(code)


def rollback_script(target=None):
    target = target or os.path.abspath(__file__)
    if not os.path.exists(target + ".bak"):
        raise UserError("There is no earlier version to go back to.")
    shutil.copy2(target + ".bak", target)


def handle_command(args):
    cmd, rest = args[0], args[1:]
    try:
        if cmd == "run":
            return run_job(rest)
        if cmd == "focus":
            start_focus(*[float(a) for a in rest[:2]])
        elif cmd == "stop":
            remove_file(FOCUS_FILE)
        elif cmd == "clear":
            clear_jobs()
        elif cmd == "task":
            with edit_data() as d:
                d["task"] = " ".join(rest)
        elif cmd == "todo":
            cmd_todo(rest)
        elif cmd == "countdown":
            cmd_countdown(rest)
        elif cmd == "top":
            show_top()
        elif cmd == "crash":
            show_crash()
        elif cmd in ("update", "rollback"):
            if cmd == "update":
                if not rest:
                    raise UserError("Give the new file: update ~/Downloads/new.py")
                update_script(rest[0])
            else:
                rollback_script()
            restart_clock()
            time.sleep(4)
            if running_pid() is None and cmd == "update":
                rollback_script()
                restart_clock()
                raise UserError("The new version did not start, so the old one was restored.")
            print("Done. The clock was restarted.")
        elif cmd == "history":
            show_history(int(rest[0]) if rest else 20)
        elif cmd == "toggle":
            return signal_clock(signal.SIGUSR1)
        elif cmd == "settings":
            return signal_clock(signal.SIGUSR2)
        elif cmd in ("expand", "hide"):
            toggle_flag("expanded" if cmd == "expand" else "hidden")
        elif cmd in ("move", "animation"):
            key, allowed = (("corner", CORNERS) if cmd == "move"
                            else ("animation", [a for a, _ in ANIMATIONS]))
            if not rest or rest[0] not in allowed:
                print("Choose one of: " + ", ".join(allowed))
                return 2
            write_json(os.path.join(RUNTIME_DIR, "request.json"), {key: rest[0]})
        elif cmd == "remind":
            cmd_countdown([" ".join(rest[1:]) or "Reminder", f"+{float(rest[0])}m"])
        elif cmd == "quiet":
            minutes = float(rest[0]) if rest else 30
            write_json(os.path.join(RUNTIME_DIR, "quiet.json"), {"until": time.time() + minutes * 60})
        elif cmd == "quit":
            quit_clock()
        elif cmd == "restart":
            restart_clock()
        elif cmd == "install":
            set_autostart(True)
            restart_clock()
            print("Installed: starts at login, and is running now.")
        else:
            print(USAGE)
            return 0 if cmd in ("-h", "--help", "help") else 2
    except UserError as e:
        print(f"floating-clock: {e}", file=sys.stderr)
        return 2
    except (ValueError, IndexError, KeyError):
        print("floating-clock: could not understand that. See: help", file=sys.stderr)
        return 2
    return 0


# Commands run before GTK is imported, so they also work inside a venv.
if __name__ == "__main__" and len(sys.argv) > 1:
    sys.exit(handle_command(sys.argv[1:]))

# GNOME on Wayland only allows "always on top" through XWayland.
os.environ["GDK_BACKEND"] = "x11"

import gi  # noqa: E402

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Gtk, Gdk, GLib, Gio, Pango, PangoCairo  # noqa: E402
import cairo  # noqa: E402

log = logging.getLogger("floating-clock")


# ---------------------------------------------------------------- sensors
def read_text(path, default=""):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


class Sensors:
    def __init__(self):
        self.cpu = self.ram = self.swap = 0
        self.ram_total = 0
        self.trend = MemoryTrend()
        self.ram_free_gb = 0.0
        self.cpu_temp = None
        self.battery = None          # (percent, discharging)
        self.disk_pct, self.disk_free_gb = 0, 0.0
        self.down = self.up = 0.0    # bytes per second
        self.online = True
        self.gpu = None              # (util, used MiB, total MiB, temp)
        self._cpu_prev = None
        self._net_prev = None
        self._gpu_busy = self._net_busy = False
        self._offline_count = 0
        self.has_gpu = shutil.which("nvidia-smi") is not None
        self._temp_path = self._find_cpu_temp()

    @staticmethod
    def _find_cpu_temp():
        base = "/sys/class/hwmon"
        with contextlib.suppress(OSError):
            for h in sorted(os.listdir(base)):
                if read_text(f"{base}/{h}/name") in ("coretemp", "k10temp", "zenpower"):
                    return f"{base}/{h}/temp1_input"
        base = "/sys/class/thermal"
        with contextlib.suppress(OSError):
            for z in sorted(os.listdir(base)):
                if read_text(f"{base}/{z}/type") == "x86_pkg_temp":
                    return f"{base}/{z}/temp"
        return None

    def fast(self):
        """Cheap readings, every 2 seconds."""
        vals = [int(v) for v in read_text("/proc/stat").split("\n", 1)[0].split()[1:9]]
        total, idle = sum(vals), vals[3] + vals[4]
        if self._cpu_prev and total > self._cpu_prev[0]:
            self.cpu = round(100 * (1 - (idle - self._cpu_prev[1]) / (total - self._cpu_prev[0])))
            self.cpu = max(0, min(100, self.cpu))
        self._cpu_prev = total, idle

        mem = read_memory()
        self.ram_total = mem["MemTotal"] / 1024
        self.trend.add(time.monotonic(), mem["MemAvailable"] / 1024)
        self.ram = round(100 * (1 - mem["MemAvailable"] / mem["MemTotal"]))
        self.ram_free_gb = mem["MemAvailable"] / 1024 ** 2
        self.swap = round(100 * (1 - mem["SwapFree"] / mem["SwapTotal"])) if mem.get("SwapTotal") else 0

        rx = tx = 0
        for line in read_text("/proc/net/dev").splitlines()[2:]:
            name, data = line.split(":", 1)
            if os.path.exists(f"/sys/class/net/{name.strip()}/device"):  # real hardware only
                f = data.split()
                rx, tx = rx + int(f[0]), tx + int(f[8])
        now = time.monotonic()
        if self._net_prev:
            dt = now - self._net_prev[0]
            self.down = max(0, rx - self._net_prev[1]) / dt
            self.up = max(0, tx - self._net_prev[2]) / dt
        self._net_prev = now, rx, tx

        if self._temp_path:
            raw = read_text(self._temp_path)
            self.cpu_temp = int(raw) / 1000 if raw else None

    def slow(self):
        """Battery and disk, every 30 seconds."""
        base = "/sys/class/power_supply"
        self.battery = None
        with contextlib.suppress(OSError):
            for name in sorted(os.listdir(base)):
                cap = read_text(f"{base}/{name}/capacity")
                if name.startswith("BAT") and cap:
                    self.battery = int(cap), read_text(f"{base}/{name}/status") == "Discharging"
                    break
        usage = shutil.disk_usage(HOME)
        self.disk_pct = round(100 * usage.used / (usage.used + usage.free))
        self.disk_free_gb = usage.free / 1024 ** 3

    def check_gpu(self):
        if self.has_gpu and not self._gpu_busy:
            self._gpu_busy = True
            threading.Thread(target=self._read_gpu, daemon=True).start()

    def _read_gpu(self):
        try:
            out = subprocess.run(
                ["nvidia-smi", "--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu",
                 "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=10, check=True).stdout
            rows = [[float(v) for v in line.split(",")] for line in out.strip().splitlines()]
            self.gpu = (max(r[0] for r in rows), sum(r[1] for r in rows),
                        sum(r[2] for r in rows), max(r[3] for r in rows))
        except (OSError, ValueError, IndexError, subprocess.SubprocessError):
            self.gpu = None
        finally:
            self._gpu_busy = False

    def check_online(self, host):
        if not self._net_busy:
            self._net_busy = True
            threading.Thread(target=self._read_online, args=(host,), daemon=True).start()

    def _read_online(self, host):
        try:
            socket.create_connection((host, 443), timeout=3).close()
            self._offline_count = 0
        except OSError:
            self._offline_count += 1
        finally:
            self.online = self._offline_count < 2
            self._net_busy = False


def fmt_rate(bps):
    if bps >= 1024 ** 2:
        return f"{bps / 1024 ** 2:.1f} MB/s"
    return f"{bps / 1024:.0f} KB/s"


# ---------------------------------------------------------------- settings
DEFAULTS = {
    "use_24h": True, "show_seconds": False, "show_date": True, "date_format": "%a, %d %b",
    "name": "TARS (v4)", "scale": 1.0, "opacity": 0.82, "accent": [0.36, 0.78, 0.98], "animation": "blackhole",
    "always_expanded": False, "click_through": True, "locked": False,
    "alert_threshold": 85, "cpu_temp_alert": 90, "gpu_temp_alert": 85,
    "disk_alert": 90, "battery_alert": 20, "idle_minutes": 5, "online_check_host": "1.1.1.1",
    "job_keep_minutes": 10, "anchor": None, "expand_on_spike": False,
}
COLORS = {
    "text": (0.94, 0.96, 0.99), "dim": (0.58, 0.65, 0.75), "ok": (0.36, 0.84, 0.56),
    "warn": (0.98, 0.74, 0.30), "bad": (0.97, 0.40, 0.42),
}
HEIGHTS = {"name": 13, "scene": 80, "header": 34, "stats": 30, "info": 15, "date": 17, "spark": 34, "meter": 17, "kv": 17, "line": 18, "todo": 18, "sep": 9}
WIDE, NARROW, PAD = 270, 232, 12


def safe(fn):
    """A failing timer callback is logged and keeps running, so the clock never stops updating."""
    def wrapper(self, *args):
        try:
            fn(self, *args)
        except Exception:
            key = fn.__name__
            if time.monotonic() - self._logged.get(key, -1e9) > 60:
                self._logged[key] = time.monotonic()
                log.exception("error in %s", key)
        return True
    return wrapper


class Clock(Gtk.Window):
    def __init__(self):
        super().__init__(type=Gtk.WindowType.TOPLEVEL)
        self._logged = {}
        self.cfg = copy.deepcopy(DEFAULTS)
        self.cfg.update({k: v for k, v in read_json(CONFIG_FILE).items() if k in DEFAULTS})
        self.s = Sensors()
        self.cpu_history = deque([0] * 60, maxlen=60)
        self.alerts = []
        self.rows, self.signature, self.cache = [], None, None
        self.size = (0, 0)          # transparent window, fixed
        self.card = [0.0, 0.0]      # visible card right now
        self.target = (0, 0)        # card size we are easing towards
        self.tween = None
        self.hidden = False
        self.flag = False
        self.drag = None
        self.leave_id = None
        self.hover = False
        self.peek_until = 0
        self.frame = 0
        self.anim_box = (0, 0, 0, 0)
        self.anim_id, self.anim_ms = None, 0
        self.notified = {}
        self.dbus = None
        self.tops = []
        self.tops_at = 0
        self.screen_locked = False
        self.ram_history = deque([0] * 60, maxlen=60)
        saved = read_json(SCREEN_FILE)
        self.screen_day = saved.get("day", str(date.today()))
        self.screen_seconds = saved.get("seconds", 0)
        self.last_active_check = time.monotonic()
        self.seen_jobs = set()

        self.set_title("Floating Clock")
        self.set_decorated(False)
        self.set_resizable(False)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.set_keep_above(True)
        self.set_accept_focus(False)
        self.set_focus_on_map(False)
        self.set_app_paintable(True)
        self.set_type_hint(Gdk.WindowTypeHint.UTILITY)
        self.stick()
        visual = self.get_screen().get_rgba_visual()
        if visual:
            self.set_visual(visual)

        self.area = Gtk.DrawingArea()
        self.area.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK
                             | Gdk.EventMask.BUTTON1_MOTION_MASK | Gdk.EventMask.ENTER_NOTIFY_MASK
                             | Gdk.EventMask.LEAVE_NOTIFY_MASK)
        self.area.connect("draw", self.on_draw)
        self.area.connect("button-press-event", self.on_press)
        self.area.connect("button-release-event", self.on_release)
        self.area.connect("motion-notify-event", self.on_motion)
        self.area.connect("enter-notify-event", lambda *_: self.set_hover(True))
        self.area.connect("leave-notify-event", lambda *_: self.set_hover(False))
        self.add(self.area)
        self.connect("destroy", Gtk.main_quit)

        for sig, fn in ((signal.SIGUSR1, self.toggle_click_through), (signal.SIGUSR2, self.open_settings),
                        (signal.SIGTERM, self.quit), (signal.SIGINT, self.quit)):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, lambda f=fn: (f(), True)[1])

        self.s.fast()
        self.poll_slow()
        self.poll_fast()
        self.size = self.window_size()
        self.tick()
        self.area.set_size_request(*self.size)
        self.show_all()
        self.apply_click_through()
        self.place()
        self.animate_setup()
        GLib.timeout_add(1000, self.tick)
        GLib.timeout_add_seconds(2, self.poll_fast)
        GLib.timeout_add_seconds(5, self.poll_gpu)
        GLib.timeout_add_seconds(10, self.poll_screen_time)
        GLib.timeout_add_seconds(30, self.poll_slow)
        os.makedirs(RUNTIME_DIR, mode=0o700, exist_ok=True)
        self.monitor = Gio.File.new_for_path(RUNTIME_DIR).monitor_directory(Gio.FileMonitorFlags.WATCH_MOVES, None)
        self.monitor.set_rate_limit(100)
        self.monitor.connect("changed", lambda *_: self.poll_commands())
        GLib.timeout_add_seconds(5, self.poll_commands)  # fallback

    # ---- polling
    @safe
    def poll_fast(self):
        self.s.fast()
        self.cpu_history.append(self.s.cpu)
        self.ram_history.append(self.s.ram)
        self.check_alerts()

    @safe
    def poll_gpu(self):
        # Ask less often on battery: polling can keep a laptop GPU awake.
        self.frame_gpu = getattr(self, "frame_gpu", 0) + 1
        if not (self.s.battery and self.s.battery[1]) or self.frame_gpu % 6 == 0:
            self.s.check_gpu()

    @safe
    def poll_slow(self):
        self.s.slow()
        if self.s.gpu is None:
            self.s.check_gpu()
        self.s.check_online(self.cfg["online_check_host"])
        self.write_history()
        write_json(SESSION_FILE, {"boot": boot_id(), "clean": False, "seen": f"{datetime.now():%d %b %H:%M:%S}"})

    def write_history(self):
        os.makedirs(STATE_DIR, exist_ok=True)
        if os.path.exists(HISTORY_FILE) and os.path.getsize(HISTORY_FILE) > 2_000_000:
            os.replace(HISTORY_FILE, HISTORY_FILE + ".old")
        new = not os.path.exists(HISTORY_FILE)
        g = self.s.gpu
        top = next(((n, g) for n, _p, g in top_processes(1)), None)
        with open(HISTORY_FILE, "a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(HISTORY_HEADER)
            w.writerow([f"{datetime.now():%Y-%m-%d %H:%M:%S}", self.s.cpu, self.s.ram, self.s.swap,
                        "" if self.s.cpu_temp is None else round(self.s.cpu_temp),
                        round(g[0]) if g else "", round(g[1]) if g else "", round(g[3]) if g else "",
                        f"{top[0]} {top[1]:.1f}G" if top else ""])
            f.flush()
            os.fsync(f.fileno())  # survive a sudden restart

    def idle_or_locked(self):
        """Ask GNOME. On other desktops all running time is counted."""
        try:
            self.dbus = self.dbus or Gio.bus_get_sync(Gio.BusType.SESSION, None)

            def call(name, path, iface, method):
                return self.dbus.call_sync(name, path, iface, method, None, None,
                                           Gio.DBusCallFlags.NONE, 300, None).unpack()[0]

            self.screen_locked = bool(call("org.gnome.ScreenSaver", "/org/gnome/ScreenSaver",
                                           "org.gnome.ScreenSaver", "GetActive"))
            if self.screen_locked:
                return True
            idle = call("org.gnome.Mutter.IdleMonitor", "/org/gnome/Mutter/IdleMonitor/Core",
                        "org.gnome.Mutter.IdleMonitor", "GetIdletime")
            return idle > self.cfg["idle_minutes"] * 60000
        except GLib.Error:
            return False

    @safe
    def poll_screen_time(self):
        now = time.monotonic()
        passed, self.last_active_check = min(now - self.last_active_check, 15), now
        if self.screen_day != str(date.today()):
            self.screen_day, self.screen_seconds = str(date.today()), 0
        if not self.idle_or_locked():
            self.screen_seconds += passed
        write_json(SCREEN_FILE, {"day": self.screen_day, "seconds": self.screen_seconds})

    # ---- alerts
    def check_alerts(self):
        s, c = self.s, self.cfg
        limit = c["alert_threshold"]
        found = []  # (key, text)
        left = s.trend.seconds_left(s.ram_total)
        watch = s.ram >= 70 or s.trend.rate(8) >= 30
        if (watch or left) and time.monotonic() - self.tops_at > 5:
            self.tops, self.tops_at = top_processes(5), time.monotonic()
        elif not watch and not left:
            self.tops = []
        if left is not None:
            found.append(("spike", f"RAM full in about {max(5, int(round(left / 5) * 5))} s"))
        if s.ram >= limit or s.ram_free_gb < 1.0:
            found.append(("mem", f"Low memory: {s.ram_free_gb:.1f}G free"))
        elif s.ram >= 80 and s.swap >= 60:
            found.append(("mem", f"Memory pressure: RAM {s.ram}%, swap {s.swap}%"))
        if s.cpu_temp and s.cpu_temp >= c["cpu_temp_alert"]:
            found.append(("cputemp", f"CPU hot: {s.cpu_temp:.0f}°C"))
        if s.gpu and s.gpu[3] >= c["gpu_temp_alert"]:
            found.append(("gputemp", f"GPU hot: {s.gpu[3]:.0f}°C"))
        if s.battery and s.battery[1] and s.battery[0] <= c["battery_alert"]:
            found.append(("battery", f"Battery low: {s.battery[0]}%"))
        if s.disk_pct >= c["disk_alert"]:
            found.append(("disk", f"Disk nearly full: {s.disk_free_gb:.0f}G free"))
        if not s.online:
            found.append(("net", "Internet is down"))

        if time.time() < read_json(os.path.join(RUNTIME_DIR, "quiet.json")).get("until", 0):
            self.alerts = []
            return
        old = {k for k, _ in self.alerts}
        new = {k for k, _ in found} - old
        if new & {"spike", "mem"} and time.monotonic() - self.notified.get("snapshot", -1e9) > 60:
            self.notified["snapshot"] = time.monotonic()
            log.warning("memory warning: RAM %s%%, swap %s%%, top: %s", s.ram, s.swap,
                        "; ".join(f"{n} (pid {p}) {g:.1f}G" for n, p, g in top_processes(5)))
        if "spike" in new and c["expand_on_spike"]:
            self.peek(20)
        self.alerts = found  # shown on the card only: no desktop pop-ups

    def hog_rows(self):
        """Growth rate and heaviest process, shown only when RAM deserves a look."""
        if not self.tops:
            return []
        rate = self.s.trend.rate(8)
        name, _pid, gib = self.tops[0]
        growth = f"  +{rate:.0f} MB/s" if rate >= 5 else ""
        return [("kv", f"↑ {name}", f"{gib:.1f}G{growth}", "warn")]

    def crash_rows(self):
        if os.path.exists(CRASH_FILE) and not os.path.exists(CRASH_FILE + ".seen"):
            return [("line", "! Unexpected restart · run: fc crash", "warn")]
        return []

    def peek(self, seconds):
        self.peek_until = max(self.peek_until, time.monotonic() + seconds)

    # ---- content
    def jobs(self):
        now, keep, out = time.time(), self.cfg["job_keep_minutes"] * 60, []
        with contextlib.suppress(FileNotFoundError):
            for name in os.listdir(JOBS_DIR):
                if not name.endswith(".json"):
                    continue
                path = os.path.join(JOBS_DIR, name)
                job = read_json(path)
                if not {"pid", "name", "start"} <= job.keys():
                    continue
                if job.get("end") is None and not os.path.exists(f"/proc/{job['pid']}"):
                    job.update(end=now, code=-1)
                    write_json(path, job)
                if job.get("end") is not None:
                    if now - job["end"] > keep:
                        remove_file(path)
                        continue
                    if name not in self.seen_jobs:
                        self.seen_jobs.add(name)
                        self.peek(8)
                out.append(job)
        out.sort(key=lambda j: (j.get("end") is not None, -j["start"]))
        rows = []
        for job in out[:3]:
            done = job.get("end") is not None
            mark, color = ("▶", "text") if not done else ("✓", "ok") if job["code"] == 0 else ("✗", "bad")
            took = (job["end"] if done else now) - job["start"]
            rows.append(("kv", f"{mark} {job['name']}", fmt_duration(took), color))
        return rows

    def focus(self):
        state = read_json(FOCUS_FILE)
        if not state:
            return []
        now = time.time()
        if now >= state["end"]:
            self.peek(10)
            if state["phase"] == "focus" and state["break"] > 0:
                state.update(phase="break", end=now + state["break"] * 60)
                notify("Focus done", "Time for a break.")
            elif state["phase"] != "over":
                state.update(phase="over", end=now + 60)
                notify("Timer done", "Back to work.")
            else:
                remove_file(FOCUS_FILE)
                return []
            write_json(FOCUS_FILE, state)
        if state["phase"] == "over":
            return [("line", "● Timer done", "ok")]
        label, color = ("● Focus", "accent") if state["phase"] == "focus" else ("● Break", "ok")
        return [("kv", label, fmt_duration(state["end"] - now), color)]

    def countdowns(self, data):
        now, rows = time.time(), []
        for item in data["countdowns"]:
            left = item["at"] - now
            key = f"cd{item['at']}{item['name']}"
            if left < -3600:
                continue  # hidden an hour after it passed
            if left <= 600 and key not in self.notified:
                self.notified[key] = now
                self.peek(10)
                notify(item["name"], "Now" if left <= 0 else f"In {fmt_left(left)}")
            rows.append(("kv", f"◷ {item['name']}", "now" if left <= 0 else fmt_left(left),
                         "warn" if left <= 600 else "text"))
        return rows[:2]

    def stat_rows(self):
        """The important numbers, always visible on the small card."""
        s, c = self.s, self.cfg
        limit = c["alert_threshold"]
        cells = [("CPU", s.cpu, s.cpu >= limit), ("RAM", s.ram, s.ram >= limit)]
        info = []
        if s.cpu_temp:
            info.append(f"CPU {s.cpu_temp:.0f}°C")
        if s.gpu:
            util, used, total, temp = s.gpu
            cells.append(("GPU", round(util), temp >= c["gpu_temp_alert"]))
            cells.append(("VRAM", round(100 * used / total), False))
            info.append(f"GPU {temp:.0f}°C")
        else:
            cells.append(("SWAP", s.swap, s.swap >= limit))
            cells.append(("DISK", s.disk_pct, s.disk_pct >= c["disk_alert"]))
        info.append(f"{s.ram_free_gb:.1f}G free")
        if s.battery:
            info.append(f"BAT {s.battery[0]}%" + ("" if s.battery[1] else "⚡"))
        return [("stats", tuple(cells)), ("info", " · ".join(info))]

    def build_rows(self):
        c, s, now = self.cfg, self.s, datetime.now()
        fmt = ("%H:%M" if c["use_24h"] else "%-I:%M") + (":%S" if c["show_seconds"] else "")
        clock = now.strftime(fmt)
        ampm = "" if c["use_24h"] else now.strftime("%p")
        data = load_data()
        jobs, focus, counts = self.jobs(), self.focus(), self.countdowns(data)
        alerts = [("line", "▲ " + text, "bad") for _k, text in self.alerts]
        expanded = (c["always_expanded"] or self.hover or time.monotonic() < self.peek_until
                    or os.path.exists(os.path.join(RUNTIME_DIR, "expanded")))

        rows = [("name", c["name"])] if c["name"] else []
        rows.append(("header", clock, ampm))
        if c["animation"] in SCENES:
            rows.append(("scene",))
        if not expanded:
            rows.extend(self.stat_rows())
            rows.extend(self.hog_rows() + self.crash_rows())
            extra = alerts[:1] + jobs[:1] + focus
            extra += [r for r in counts if r[3] == "warn"][:1]
            if data["task"]:
                extra.append(("line", "→ " + data["task"], "dim"))
            return expanded, rows + extra[:3]

        if c["show_date"]:
            rows.append(("date", now.strftime(c["date_format"])))
        rows.extend(alerts + self.hog_rows() + self.crash_rows())
        if data["task"]:
            rows.append(("line", "→ " + data["task"], "text"))
        rows.append(("spark", tuple(self.cpu_history), tuple(self.ram_history)))
        limit = c["alert_threshold"]
        temp = f"  {s.cpu_temp:.0f}°C" if s.cpu_temp else ""
        rows.append(("meter", "CPU", s.cpu, f"{s.cpu}%{temp}", s.cpu >= limit))
        rows.append(("meter", "RAM", s.ram, f"{s.ram}%  {s.ram_free_gb:.1f}G free", s.ram >= limit))
        rows.append(("meter", "SWAP", s.swap, f"{s.swap}%", s.swap >= limit))
        if s.has_gpu:
            if s.gpu:
                util, used, total, gtemp = s.gpu
                rows.append(("meter", "GPU", util, f"{util:.0f}%  {gtemp:.0f}°C", gtemp >= c["gpu_temp_alert"]))
                rows.append(("meter", "VRAM", 100 * used / total,
                             f"{used / 1024:.1f} / {total / 1024:.0f}G", False))
            else:
                rows.append(("kv", "GPU", "n/a", "dim"))
        rows.append(("meter", "DISK", s.disk_pct, f"{s.disk_free_gb:.0f}G free", s.disk_pct >= c["disk_alert"]))
        rows.append(("sep",))
        rows.append(("kv", "Network", f"↓ {fmt_rate(s.down)}  ↑ {fmt_rate(s.up)}" if s.online else "offline",
                     "dim" if s.online else "bad"))
        if s.battery:
            pct, discharging = s.battery
            rows.append(("kv", "Battery", f"{pct}%" + ("" if discharging else "  ⚡"),
                         "bad" if discharging and pct <= c["battery_alert"] else "dim"))
        mins = int(self.screen_seconds // 60)
        rows.append(("kv", "Screen time", f"{mins // 60}h {mins % 60:02d}m", "dim"))
        work = counts + jobs + focus
        if work:
            rows.append(("sep",))
            rows.extend(work)
        if data["todos"]:
            rows.append(("sep",))
            rows.extend(("todo", i, text) for i, text in enumerate(data["todos"][:4]))
            if len(data["todos"]) > 4:
                rows.append(("line", f"+{len(data['todos']) - 4} more", "dim"))
        return expanded, rows

    # ---- drawing
    @safe
    def tick(self):
        faulthandler.cancel_dump_traceback_later()
        faulthandler.dump_traceback_later(30, file=self.stall_log)  # log the stack if we hang
        expanded, rows = self.build_rows()
        signature = (expanded, self.cfg["animation"], tuple(rows), self.cfg["scale"], self.cfg["opacity"],
                     tuple(self.cfg["accent"]), bool(self.alerts))
        if signature == self.signature:
            return
        self.signature, self.rows = signature, rows
        width = WIDE if expanded else NARROW
        height = PAD * 2 - 4 + sum(HEIGHTS[r[0]] for r in rows)
        k = self.cfg["scale"]
        self.render_cache(width, height, (int(width * k), int(height * k)))
        target = (width * k, height * k)
        if target != self.target:
            self.target = target
            if not self.card[0]:
                self.card = list(target)
            elif not self.tween:
                self.tween = GLib.timeout_add(16, self.ease)
        self.area.queue_draw()

    def ease(self):
        """Grow or shrink the card smoothly; the window itself never resizes."""
        for i in (0, 1):
            step = (self.target[i] - self.card[i]) * 0.28
            self.card[i] = self.target[i] if abs(step) < 0.6 else self.card[i] + step
        self.area.queue_draw()
        if tuple(self.card) != self.target:
            return True
        self.tween = None
        self.apply_click_through()
        return False

    def window_size(self):
        k = self.cfg["scale"]
        return int(WIDE * k), min(self.monitor_area().height, int(660 * k))

    def card_origin(self):
        anchor = self.cfg["anchor"]
        right, bottom = (anchor[2], anchor[3]) if anchor else (True, False)
        return (self.size[0] - self.card[0] if right else 0,
                self.size[1] - self.card[1] if bottom else 0)

    @safe
    def poll_commands(self):
        hidden = os.path.exists(os.path.join(RUNTIME_DIR, "hidden"))
        if hidden != self.hidden:
            self.hidden = hidden
            self.set_visible(not hidden)
            self.animate_setup()
            if not hidden:
                self.apply_click_through()
                self.place()
        path = os.path.join(RUNTIME_DIR, "request.json")
        request = read_json(path)
        if request:
            remove_file(path)
            if "animation" in request:
                self.cfg["animation"] = request["animation"]
                self.apply()
            if "corner" in request:
                self.move_to_corner(request["corner"])
        flag = os.path.exists(os.path.join(RUNTIME_DIR, "expanded"))
        if flag != self.flag:
            self.flag = flag
            self.tick()

    def move_to_corner(self, corner):
        area = self.monitor_area()
        right, bottom = corner.endswith("right"), corner.startswith("bottom")
        self.cfg["anchor"] = [area.x + area.width - 16 if right else area.x + 16,
                              area.y + area.height - 16 if bottom else area.y + 16, right, bottom]
        self.save()
        self.place()
        self.apply_click_through()
        self.area.queue_draw()

    def render_cache(self, width, height, size):
        f = self.get_scale_factor()
        self.cache = cairo.ImageSurface(cairo.FORMAT_ARGB32, size[0] * f, size[1] * f)
        self.cache.set_device_scale(f, f)
        cr = cairo.Context(self.cache)
        cr.scale(self.cfg["scale"], self.cfg["scale"])
        accent = tuple(self.cfg["accent"])
        colors = dict(COLORS, accent=accent)

        def box(x, y, w, h, r):
            r = min(r, w / 2, h / 2)
            cr.new_sub_path()
            for cx, cy, a in ((x + w - r, y + r, -1), (x + w - r, y + h - r, 0),
                              (x + r, y + h - r, 1), (x + r, y + r, 2)):
                cr.arc(cx, cy, r, a * math.pi / 2, (a + 1) * math.pi / 2)
            cr.close_path()

        def text(value, x, y, size_px, color, bold=False, right=False, width_px=None, mono=False):
            lay = PangoCairo.create_layout(cr)
            font = Pango.FontDescription("Monospace" if mono else "Ubuntu, Cantarell, Sans")
            font.set_absolute_size(size_px * Pango.SCALE)
            font.set_weight(Pango.Weight.BOLD if bold else Pango.Weight.NORMAL)
            lay.set_font_description(font)
            lay.set_text(value, -1)
            if width_px:
                lay.set_width(int(width_px * Pango.SCALE))
                lay.set_ellipsize(Pango.EllipsizeMode.END)
            w = lay.get_pixel_size()[0]
            cr.set_source_rgb(*color)
            cr.move_to(x - w if right else x, y)
            PangoCairo.show_layout(cr, lay)
            return w

        y, right = PAD - 4, width - PAD
        for row in self.rows:
            kind = row[0]
            if kind == "header":
                self.header_y = y
                w = text(row[1], PAD, y, 28, colors["text"], bold=True)
                if row[2]:
                    text(row[2], PAD + w + 4, y + 15, 10, colors["dim"])
            elif kind == "name":
                nx = PAD
                for letter in row[1]:
                    nx += text(letter, nx, y - 3, 9, accent, bold=True) + 3
            elif kind == "scene":
                self.scene_y = y
            elif kind == "stats":
                cell = (width - 2 * PAD) / len(row[1])
                for i, (label, pct, hot) in enumerate(row[1]):
                    cx, cy = PAD + i * cell + 10, y + 15
                    color = colors["bad"] if hot else colors["warn"] if pct >= 70 and label != "VRAM" else accent
                    cr.set_line_width(3)
                    cr.new_sub_path()
                    cr.arc(cx, cy, 8.5, 0, 2 * math.pi)
                    cr.set_source_rgba(1, 1, 1, 0.12)
                    cr.stroke()
                    if pct > 0:
                        cr.new_sub_path()
                        cr.arc(cx, cy, 8.5, -math.pi / 2, -math.pi / 2 + 2 * math.pi * min(pct, 100) / 100)
                        cr.set_source_rgb(*color)
                        cr.stroke()
                    text(f"{pct}%", cx + 13, y + 3, 11, colors["bad"] if hot else colors["text"], bold=True)
                    text(label, cx + 13, y + 17, 8, colors["dim"])
            elif kind == "info":
                text(row[1], PAD, y, 10, colors["dim"], width_px=width - 2 * PAD)
            elif kind == "date":
                text(row[1], PAD, y, 12, colors["dim"], width_px=width - 2 * PAD)
            elif kind == "spark":
                step = (width - 2 * PAD) / (len(row[1]) - 1)
                for values, color, label, lx in ((row[1], accent, "CPU", PAD),
                                                 (row[2], colors["warn"], "RAM", PAD + 30)):
                    for i, v in enumerate(values):
                        px, py = PAD + i * step, y + 31 - 20 * v / 100
                        cr.line_to(px, py) if i else cr.move_to(px, py)
                    cr.set_source_rgba(*color, 0.9)
                    cr.set_line_width(1.3)
                    cr.stroke()
                    text(label, lx, y - 2, 8, color, bold=True)
                cr.set_source_rgba(1, 1, 1, 0.07)
                cr.set_line_width(1)
                for level in (11, 21, 31):
                    cr.move_to(PAD, y + level + 0.5)
                    cr.line_to(right, y + level + 0.5)
                cr.stroke()
            elif kind == "meter":
                _, label, pct, value, hot = row
                color = colors["bad"] if hot else accent
                text(label, PAD, y + 1, 10, colors["dim"], bold=True)
                box(PAD + 36, y + 6, 92, 4, 2)
                cr.set_source_rgba(1, 1, 1, 0.10)
                cr.fill()
                if pct > 0:
                    box(PAD + 36, y + 6, max(4, 92 * min(pct, 100) / 100), 4, 2)
                    cr.set_source_rgb(*color)
                    cr.fill()
                text(value, right, y, 11, colors["bad"] if hot else colors["text"], right=True)
            elif kind == "kv":
                w = text(row[2], right, y, 12, colors[row[3]], right=True)
                text(row[1], PAD, y, 12, colors[row[3]], width_px=width - 2 * PAD - w - 8)
            elif kind == "line":
                text(row[1], PAD, y, 12, colors[row[2]], width_px=width - 2 * PAD)
            elif kind == "todo":
                cr.new_sub_path()
                cr.arc(PAD + 5, y + 8, 4.5, 0, 2 * math.pi)
                cr.set_source_rgb(*colors["dim"])
                cr.set_line_width(1.2)
                cr.stroke()
                text(row[2], PAD + 16, y, 12, colors["text"], width_px=width - 2 * PAD - 16)
            elif kind == "sep":
                cr.move_to(PAD, y + 3.5)
                cr.line_to(right, y + 3.5)
                cr.set_source_rgba(1, 1, 1, 0.09)
                cr.set_line_width(1)
                cr.stroke()
            y += HEIGHTS[kind]

    def on_draw(self, _widget, cr):
        try:
            cr.set_operator(cairo.OPERATOR_SOURCE)
            cr.set_source_rgba(0, 0, 0, 0)
            cr.paint()
            if not self.cache:
                return
            cr.set_operator(cairo.OPERATOR_OVER)
            k = self.cfg["scale"]
            cr.translate(*self.card_origin())
            w, h = self.card
            r = 14 * k
            cr.new_sub_path()
            for cx, cy, a in ((w - r - .5, r + .5, -1), (w - r - .5, h - r - .5, 0),
                              (r + .5, h - r - .5, 1), (r + .5, r + .5, 2)):
                cr.arc(cx, cy, r, a * math.pi / 2, (a + 1) * math.pi / 2)
            cr.close_path()
            cr.set_source_rgba(0.055, 0.07, 0.10, self.cfg["opacity"])
            cr.fill_preserve()
            cr.set_source_rgba(*(COLORS["bad"] + (0.8,) if self.alerts else (1, 1, 1, 0.09)))
            cr.set_line_width(1)
            cr.stroke_preserve()
            cr.clip()
            cr.set_source_surface(self.cache, 0, 0)
            cr.paint()
            if self.cfg["animation"] in SCENES:
                self.anim_box = (PAD, self.scene_y + 2, w / k - 2 * PAD, 74)
            else:
                self.anim_box = (w / k - PAD - 56, self.header_y + 4, 56, 26)
            cr.scale(k, k)
            self.draw_animation(cr)
        except Exception:
            log.exception("error while drawing")

    def draw_animation(self, cr):
        mode = self.cfg["animation"]
        if mode == "off":
            return
        x, y, w, h = self.anim_box
        color = COLORS["bad"] if self.alerts else tuple(self.cfg["accent"])
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        if mode in SCENES:
            cr.save()
            cr.rectangle(x, y, w, h)
            cr.clip()
            self.draw_stars(cr, x, y, w, h)
            draw = self.draw_blackhole if mode == "blackhole" else self.draw_solar
            draw(cr, x + w / 2, y + h / 2)
            cr.restore()
            return
        if mode == "wave":
            for offset, alpha in ((0, 0.9), (2.1, 0.45), (4.2, 0.22)):
                for i in range(29):
                    px = x + w * i / 28
                    py = y + h / 2 + math.sin(i / 3.2 - self.frame / 2.5 + offset) * 9 * math.sin(math.pi * i / 28)
                    cr.line_to(px, py) if i else cr.move_to(px, py)
                cr.set_source_rgba(*color, alpha)
                cr.set_line_width(1.6)
                cr.stroke()
            return
        if mode == "bars":
            cr.set_line_width(3.5)
            for i in range(8):
                level = abs(math.sin(self.frame / 3 + i * 1.7) * math.cos(self.frame / 7 + i))
                tall = 3 + level * (10 + self.s.cpu / 100 * 10)
                cr.move_to(x + 4 + i * 7, y + h - 2)
                cr.line_to(x + 4 + i * 7, y + h - 2 - tall)
                cr.set_source_rgba(*color, 0.45 + 0.5 * level)
                cr.stroke()
            return
        if mode == "orbit":
            cx, cy = x + w - 16, y + h / 2
            cr.arc(cx, cy, 3.5, 0, 2 * math.pi)
            cr.set_source_rgba(*color, 0.9)
            cr.fill()
            for radius, speed, size in ((8, 3.0, 2.2), (13, 5.5, 1.8)):
                for trail in range(5):
                    a = self.frame / speed - trail * 0.28
                    cr.new_sub_path()
                    cr.arc(cx + radius * math.cos(a), cy + radius * math.sin(a), size * (1 - trail / 7),
                           0, 2 * math.pi)
                    cr.set_source_rgba(*color, 0.9 - trail * 0.18)
                    cr.fill()
            return
        if mode == "pulse":
            # A heartbeat trace with a bright head sweeping across it.
            shape = [(0, .5), (.28, .5), (.36, .35), (.43, .5), (.50, .95), (.58, .02),
                     (.66, .72), (.72, .5), (1, .5)]
            pts = [(x + px * w, y + py * h) for px, py in shape]
            head = (self.frame * 0.04) % 1.3
            for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
                age = head - ((x1 + x2) / 2 - x) / w
                cr.set_source_rgba(*color, max(0.35, 1 - age * 2) if age >= 0 else 0.35)
                cr.set_line_width(1.8)
                cr.move_to(x1, y1)
                cr.line_to(x2, y2)
                cr.stroke()
            return
        # A little runner cat: faster when the CPU is busier, naps when idle.
        cr.set_source_rgba(*color, 0.95)
        asleep = self.s.cpu < 6 and not self.alerts
        t = self.frame * math.pi / 3
        bob = 0 if asleep else abs(math.sin(t)) * 2
        bx, by = x + 26, y + (17 if asleep else 13) - bob
        cr.save()
        cr.translate(bx, by)
        cr.scale(1.7, 1)
        cr.arc(0, 0, 6, 0, 2 * math.pi)
        cr.restore()
        cr.fill()
        hx, hy = bx + 13, by - (-1 if asleep else 4)
        cr.arc(hx, hy, 5, 0, 2 * math.pi)
        cr.fill()
        for ex in (-4, 2):
            cr.move_to(hx + ex, hy - 2)
            cr.line_to(hx + ex + 1, hy - 8)
            cr.line_to(hx + ex + 4, hy - 3)
            cr.fill()
        cr.set_line_width(2.2)
        wag = math.sin(self.frame / (6 if asleep else 2)) * 3
        cr.move_to(bx - 9, by - 1)
        cr.curve_to(bx - 16, by - 2, bx - 14, by - 9 + wag, bx - 20, by - 8 + wag)
        cr.stroke()
        if asleep:
            cr.set_source_rgba(*color, 0.6)
            cr.set_font_size(7 + (self.frame // 3) % 3)
            cr.move_to(hx + 4, hy - 8)
            cr.show_text("z")
            return
        for i, leg in enumerate((-7, -4, 4, 7)):
            swing = math.sin(t + (i % 2) * math.pi + (0 if i < 2 else 1.6)) * 5
            cr.move_to(bx + leg, by + 3)
            cr.line_to(bx + leg + swing, y + h - 2 - max(0, math.cos(t + i)) * 2)
            cr.stroke()

    def draw_stars(self, cr, x, y, w, h):
        for i in range(34):
            sx = x + (i * 0.618034) % 1 * w
            sy = y + (i * 0.754877) % 1 * h
            glow = 0.25 + 0.55 * abs(math.sin(self.frame / 14 + i * 2.3))
            cr.arc(sx, sy, 0.5 + (i % 3) * 0.25, 0, 2 * math.pi)
            cr.set_source_rgba(0.85, 0.9, 1, glow)
            cr.fill()

    def draw_blackhole(self, cr, cx, cy):
        """A black hole: tilted disk of hot gas, with its far side bent up and over the top."""
        hot = (1.0, 0.36, 0.30) if self.alerts else (1.0, 0.66, 0.28)
        t = self.frame * (1 + self.s.cpu / 100)
        R = 19

        def glow(radius, alpha):
            g = cairo.RadialGradient(cx, cy, R * 0.9, cx, cy, radius)
            g.add_color_stop_rgba(0, *hot, alpha)
            g.add_color_stop_rgba(1, *hot, 0)
            cr.set_source(g)
            cr.arc(cx, cy, radius, 0, 2 * math.pi)
            cr.fill()

        def disk(front):
            for band in range(6):
                radius = 28 + band * 9.5
                heat = 1 - band / 6
                speed = 0.16 / (1 + band * 0.45)  # inner gas moves faster
                for n in range(5):
                    start = (t * speed + n * 2 * math.pi / 5 + band * 0.9) % (2 * math.pi)
                    for piece in range(6):  # a streak that fades towards its tail
                        a = (start - piece * 0.16) % (2 * math.pi)
                        if (math.sin(a) > 0) != front:
                            continue
                        side = 1 - 0.35 * math.cos(a)  # the approaching side looks brighter
                        cr.save()
                        cr.translate(cx, cy)
                        cr.scale(1, 0.17)
                        cr.new_sub_path()
                        cr.arc(0, 0, radius, a - 0.17, a)
                        cr.restore()
                        cr.set_source_rgba(1.0, hot[1] + 0.28 * heat, hot[2] + 0.5 * heat,
                                           min(1, (0.25 + 0.7 * heat) * side * (1 - piece / 7)))
                        cr.set_line_width(1.1 + heat)
                        cr.stroke()

        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        glow(37, 0.34)
        disk(front=False)
        # light from the far side of the disk, lensed into a halo
        for i, (radius, alpha, width) in enumerate(((R + 3, 0.95, 2.6), (R + 7, 0.45, 2.0), (R + 11, 0.18, 1.6))):
            shimmer = 0.85 + 0.15 * math.sin(t / 5 + i * 2)
            cr.set_line_width(width)
            cr.set_source_rgba(1.0, 0.80, 0.52, alpha * shimmer)
            cr.arc(cx, cy, radius, math.pi * 1.02, math.pi * 1.98)
            cr.stroke()
            cr.set_source_rgba(1.0, 0.70, 0.40, alpha * shimmer * 0.45)
            cr.arc(cx, cy, radius - 1, math.pi * 0.12, math.pi * 0.88)
            cr.stroke()
        cr.arc(cx, cy, R, 0, 2 * math.pi)
        cr.set_source_rgb(0, 0, 0)
        cr.fill()
        cr.arc(cx, cy, R + 0.8, 0, 2 * math.pi)
        cr.set_source_rgba(1.0, 0.92, 0.78, 0.9)
        cr.set_line_width(1.1)
        cr.stroke()
        # the bright inner edge of the disk, crossing in front of the hole
        line = cairo.LinearGradient(cx - 80, cy, cx + 80, cy)
        line.add_color_stop_rgba(0, *hot, 0)
        line.add_color_stop_rgba(0.35, 1.0, 0.90, 0.72, 0.9)
        line.add_color_stop_rgba(1, *hot, 0)
        cr.set_source(line)
        cr.set_line_width(2.2)
        cr.move_to(cx - 80, cy + 2)
        cr.curve_to(cx - 30, cy + 5, cx + 30, cy + 5, cx + 80, cy + 2)
        cr.stroke()
        disk(front=True)

    def draw_solar(self, cr, cx, cy):
        """The Sun and six planets on tilted orbits (sizes and speeds are not to scale)."""
        t = self.frame * (1 + self.s.cpu / 100)
        tilt = 0.32
        planets = ((15, 2.0, (0.72, 0.68, 0.62), 0.130), (24, 2.8, (0.95, 0.78, 0.48), 0.095),
                   (35, 3.0, (0.36, 0.66, 1.00), 0.072), (47, 2.4, (0.95, 0.45, 0.30), 0.056),
                   (66, 5.2, (0.86, 0.70, 0.52), 0.032), (88, 4.0, (0.90, 0.82, 0.60), 0.022))
        for orbit, *_ in planets:
            cr.save()
            cr.translate(cx, cy)
            cr.scale(1, tilt)
            cr.new_sub_path()
            cr.arc(0, 0, orbit, 0, 2 * math.pi)
            cr.restore()
            cr.set_source_rgba(1, 1, 1, 0.11)
            cr.set_line_width(0.8)
            cr.stroke()
        bodies = []
        for i, (orbit, size, color, speed) in enumerate(planets):
            a = t * speed + i * 1.9
            bodies.append((math.sin(a) * orbit * tilt, math.cos(a) * orbit, size, color, i))
        bodies.append((0.0, 0.0, 0, None, -1))  # the Sun, so nearer planets pass in front
        for dy, dx, size, color, i in sorted(bodies, key=lambda b: b[0]):
            px, py = cx + dx, cy + dy
            if i < 0:
                pulse = 1 + 0.08 * math.sin(t / 6)
                g = cairo.RadialGradient(cx, cy, 2, cx, cy, 17 * pulse)
                g.add_color_stop_rgba(0, 1, 0.97, 0.80, 1)
                g.add_color_stop_rgba(0.38, 1, 0.72, 0.25, 1)
                g.add_color_stop_rgba(1, 1, 0.45, 0.10, 0)
                cr.set_source(g)
                cr.arc(cx, cy, 17 * pulse, 0, 2 * math.pi)
                cr.fill()
                continue
            cr.arc(px, py, size, 0, 2 * math.pi)
            cr.set_source_rgb(*color)
            cr.fill()
            if i == 5:  # Saturn's ring
                cr.save()
                cr.translate(px, py)
                cr.rotate(-0.25)
                cr.scale(1, 0.34)
                cr.new_sub_path()
                cr.arc(0, 0, size * 2, 0, 2 * math.pi)
                cr.restore()
                cr.set_source_rgba(0.95, 0.88, 0.70, 0.85)
                cr.set_line_width(1.2)
                cr.stroke()

    def animate_setup(self):
        """Faster animation when busier; only the small animation box is redrawn."""
        mode = self.cfg["animation"]
        if mode == "off" or self.hidden or self.screen_locked:
            ms = 0
        else:
            on_battery = bool(self.s.battery and self.s.battery[1])
            if mode in SCENES:
                fps = 10 + self.s.cpu / 100 * 4
            elif mode == "cat":
                fps = 3 if self.s.cpu < 6 else 6 + self.s.cpu / 100 * 8
            else:
                fps = 8 + self.s.cpu / 100 * 6
            ms = int(1000 / min(fps, 6 if on_battery else 14))
            ms = max(70, ms // 20 * 20)
        if ms != self.anim_ms:
            if self.anim_id:
                GLib.source_remove(self.anim_id)
            self.anim_ms = ms
            self.anim_id = GLib.timeout_add(ms, self.animate) if ms else None
            self.area.queue_draw()
        if not hasattr(self, "anim_check"):
            self.anim_check = GLib.timeout_add_seconds(3, lambda: (self.animate_setup(), True)[1])

    def animate(self):
        self.frame += 1
        if self.hidden:
            return True
        k = self.cfg["scale"]
        x, y, w, h = self.anim_box
        ox, oy = self.card_origin()
        self.area.queue_draw_area(int(ox + (x - 8) * k), int(oy + (y - 6) * k),
                                  int((w + 16) * k), int((h + 10) * k))
        return True

    # ---- window
    def monitor_area(self):
        display = self.get_display()
        a = self.cfg["anchor"]
        monitor = (display.get_monitor_at_point(a[0], a[1]) if a
                   else display.get_primary_monitor() or display.get_monitor(0))
        return monitor.get_workarea()

    def place(self):
        """Put the window so the anchored corner of the card sits at the anchor."""
        area = self.monitor_area()
        if not self.cfg["anchor"]:
            self.cfg["anchor"] = [area.x + area.width - 16, area.y + 16, True, False]
        ax, ay, right, bottom = self.cfg["anchor"]
        w, h = self.size
        self.move(int(ax - w if right else ax), int(ay - h if bottom else ay))

    def save(self):
        write_json(CONFIG_FILE, self.cfg)

    def apply(self):
        self.signature = None
        size = self.window_size()
        if size != self.size:
            self.size = size
            self.area.set_size_request(*size)
            self.resize(*size)
            self.place()
        self.save()
        self.tick()
        self.animate_setup()

    def set_hover(self, value):
        if self.leave_id:
            GLib.source_remove(self.leave_id)
            self.leave_id = None
        if value:
            self.hover = True
            self.tick()
        else:  # short delay so brushing the edge does not make it blink
            def left():
                self.leave_id = None
                self.hover = False
                self.tick()
                return False
            self.leave_id = GLib.timeout_add(400, left)

    def apply_click_through(self):
        # Only the visible card can be clicked, and nothing in click-through mode.
        if self.cfg["click_through"]:
            region = cairo.Region()
        else:
            x, y = self.card_origin()
            region = cairo.Region(cairo.RectangleInt(int(x), int(y), int(self.card[0]), int(self.card[1])))
        self.input_shape_combine_region(region)

    def toggle_click_through(self):
        self.cfg["click_through"] = not self.cfg["click_through"]
        self.hover = False
        self.peek(3)
        self.apply_click_through()
        self.apply()
        notify("Floating Clock", "Click-through on" if self.cfg["click_through"] else "You can move and click it now")

    def quit(self):
        Gtk.main_quit()

    def on_press(self, _widget, event):
        if event.button == 3:
            self.show_menu(event)
        elif event.button == 1:
            y, k = PAD - 4, self.cfg["scale"]
            ox, oy = self.card_origin()
            px, py = (event.x - ox) / k, (event.y - oy) / k
            for row in self.rows:
                if row[0] == "todo" and px < PAD + 14 and y <= py < y + HEIGHTS["todo"]:
                    with edit_data() as d:
                        if d["todos"][row[1]:row[1] + 1] == [row[2]]:
                            d["todos"].pop(row[1])
                    self.tick()
                    return True
                y += HEIGHTS[row[0]]
            if not self.cfg["locked"]:
                wx, wy = self.get_position()
                self.drag = (event.x_root - wx, event.y_root - wy)
        return True

    def on_motion(self, _widget, event):
        if self.drag:
            self.move(int(event.x_root - self.drag[0]), int(event.y_root - self.drag[1]))
        return True

    def on_release(self, _widget, event):
        if not self.drag:
            return True
        ox, oy = self.card_origin()
        x, y = event.x_root - self.drag[0] + ox, event.y_root - self.drag[1] + oy
        self.drag = None
        w, h = self.card
        self.cfg["anchor"] = [int(x), int(y), False, False]
        area = self.monitor_area()
        x = max(area.x, min(x, area.x + area.width - w))
        y = max(area.y, min(y, area.y + area.height - h))
        right = x + w / 2 > area.x + area.width / 2
        bottom = y + h / 2 > area.y + area.height / 2
        self.cfg["anchor"] = [int(x + w if right else x), int(y + h if bottom else y), right, bottom]
        self.save()
        self.place()
        self.apply_click_through()
        self.area.queue_draw()
        return True

    # ---- menus and dialogs
    def ask(self, title, hint, callback):
        dlg = Gtk.Dialog(title=title)
        dlg.set_keep_above(True)
        entry = Gtk.Entry(placeholder_text=hint, width_chars=34, margin=14, activates_default=True)
        dlg.get_content_area().add(entry)
        dlg.add_button("Cancel", Gtk.ResponseType.CANCEL)
        dlg.add_button("Save", Gtk.ResponseType.OK).set_can_default(True)
        dlg.set_default_response(Gtk.ResponseType.OK)

        def done(d, response):
            if response == Gtk.ResponseType.OK:
                try:
                    callback(entry.get_text().strip())
                except (ValueError, IndexError, KeyError):
                    notify("Floating Clock", "Could not understand that.")
            d.destroy()
            self.tick()

        dlg.connect("response", done)
        dlg.show_all()

    def show_menu(self, event):
        menu = Gtk.Menu()

        def item(label, fn):
            mi = Gtk.MenuItem(label=label)
            mi.connect("activate", lambda *_: (fn(), self.tick()))
            menu.append(mi)

        def add_todo(text):
            if text:
                cmd_todo(["add", text])

        def add_countdown(text):
            name, when = text.rsplit(",", 1)
            cmd_countdown([name.strip(), when.strip()])

        def set_task(text):
            with edit_data() as d:
                d["task"] = text

        item("Set current task…", lambda: self.ask("Current task", "Leave empty to clear", set_task))
        item("Add to-do…", lambda: self.ask("New to-do", "What needs doing?", add_todo))
        item("Add countdown…", lambda: self.ask("Countdown", "Demo, 17:30   or   Release, +3d", add_countdown))
        item("Start focus (25 + 5)", start_focus)
        item("Stop focus", lambda: remove_file(FOCUS_FILE))
        item("Clear finished jobs", clear_jobs)
        item("Quiet alerts for 30 minutes", lambda: handle_command(["quiet"]))

        def submenu(label, choices, fn):
            parent, sub = Gtk.MenuItem(label=label), Gtk.Menu()
            for key, name in choices:
                mi = Gtk.MenuItem(label=name)
                mi.connect("activate", lambda _m, k=key: fn(k))
                sub.append(mi)
            parent.set_submenu(sub)
            menu.append(parent)

        def set_animation(name):
            self.cfg["animation"] = name
            self.apply()

        submenu("Animation", ANIMATIONS, set_animation)
        submenu("Move to corner", [(c, c.replace("-", " ").title()) for c in CORNERS], self.move_to_corner)
        menu.append(Gtk.SeparatorMenuItem())
        item("Settings…", self.open_settings)
        item("Quit", self.quit)
        menu.show_all()
        menu.popup_at_pointer(event)

    def open_settings(self):
        c = self.cfg
        dlg = Gtk.Dialog(title="Clock Settings")
        dlg.set_keep_above(True)
        dlg.add_button("Close", Gtk.ResponseType.CLOSE)
        grid = Gtk.Grid(column_spacing=14, row_spacing=8, margin=16)
        dlg.get_content_area().add(grid)
        n = [0]

        def row(label, widget):
            grid.attach(Gtk.Label(label=label, xalign=0), 0, n[0], 1, 1)
            grid.attach(widget, 1, n[0], 1, 1)
            n[0] += 1

        def put(key, value):
            c[key] = value
            self.apply()

        for key, label in (("expand_on_spike", "Expand on a RAM spike"), ("always_expanded", "Always show full card"), ("show_seconds", "Show seconds"),
                           ("use_24h", "24-hour time"), ("show_date", "Show date"),
                           ("click_through", "Click-through"), ("locked", "Lock position")):
            sw = Gtk.Switch(active=c[key], halign=Gtk.Align.START)

            def switched(w, _p, k=key):
                put(k, w.get_active())
                self.apply_click_through()

            sw.connect("notify::active", switched)
            row(label, sw)
        combo = Gtk.ComboBoxText()
        for key, label in ANIMATIONS:
            combo.append(key, label)
        combo.set_active_id(c["animation"])
        combo.connect("changed", lambda w: put("animation", w.get_active_id()))
        row("Animation", combo)
        for key, label, lo, hi, step in (
                ("scale", "Size", 0.7, 2.0, 0.05), ("opacity", "Opacity", 0.3, 1.0, 0.05),
                ("alert_threshold", "Memory / CPU alert %", 50, 100, 1),
                ("cpu_temp_alert", "CPU alert °C", 60, 105, 1), ("gpu_temp_alert", "GPU alert °C", 60, 105, 1),
                ("disk_alert", "Disk alert %", 50, 100, 1), ("battery_alert", "Battery alert %", 5, 60, 1)):
            spin = Gtk.SpinButton.new_with_range(lo, hi, step)
            spin.set_digits(2 if step < 1 else 0)
            spin.set_value(c[key])
            spin.connect("value-changed", lambda w, k=key, s=step:
                         put(k, round(w.get_value(), 2) if s < 1 else int(w.get_value())))
            row(label, spin)
        color = Gtk.ColorButton(rgba=Gdk.RGBA(*c["accent"], 1))
        color.connect("color-set", lambda w: put("accent", [w.get_rgba().red, w.get_rgba().green, w.get_rgba().blue]))
        row("Accent colour", color)
        auto = Gtk.Switch(active=os.path.exists(AUTOSTART_FILE), halign=Gtk.Align.START)
        auto.connect("notify::active", lambda w, _p: set_autostart(w.get_active()))
        row("Start at login", auto)
        dlg.connect("response", lambda d, _r: d.destroy())
        dlg.show_all()


def main():
    os.makedirs(RUNTIME_DIR, mode=0o700, exist_ok=True)
    os.makedirs(STATE_DIR, exist_ok=True)
    lock = open(PID_FILE, "a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("Floating Clock is already running. Use: restart", file=sys.stderr)
        return
    lock.truncate(0)
    lock.write(str(os.getpid()))
    lock.flush()

    handler = RotatingFileHandler(LOG_FILE, maxBytes=200_000, backupCount=1)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    sys.excepthook = lambda *info: log.error("unhandled error", exc_info=info)
    Clock.stall_log = open(os.path.join(STATE_DIR, "stall.log"), "a")
    faulthandler.enable(file=Clock.stall_log)
    log.info("started")
    try:
        check_last_session()
    except Exception:
        log.exception("could not check the last session")
    try:
        win = Clock()
        Gtk.main()
        win.save()
        write_json(SESSION_FILE, {"boot": boot_id(), "clean": True})
        log.info("closed normally")
    except Exception:
        log.exception("crashed")
        raise


if __name__ == "__main__":
    main()
