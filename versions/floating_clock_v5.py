#!/usr/bin/env python3
"""
Floating Clock v5.1 (TARS) - a small always-on-top clock, developer HUD and RAM early warning.

Start and stop
  floating_clock_v5_1.py                 Run in this terminal (no watchdog)
  floating_clock_v5_1.py restart         (Re)start in the background, with the watchdog
  floating_clock_v5_1.py quit            Close the clock and its watchdog
  floating_clock_v5_1.py install         Start at login, and start now
  floating_clock_v5_1.py update FILE     Replace this script with a newer one (keeps a backup)
  floating_clock_v5_1.py rollback        Go back to the version before the last update
  floating_clock_v5_1.py doctor          Check everything and print a report

Memory and crashes
  top                     Show the 8 programs using the most RAM
  crash                   Report on the last unexpected restart

View
  mini [on|off]           Minimize to a small time-only pill / restore (also the button on the card)
  expand                  Keep the full card open / go back to small (same as the maximize button)
  hide                    Hide / show the clock
  move CORNER             top-left, top-right, bottom-left, bottom-right
  animation NAME          bottom line: fish, pulse, wave, off   full view: blackhole, solar, none
  status                  One-line health summary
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
import random
import shlex
import functools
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
SUP_FILE = os.path.join(RUNTIME_DIR, "watchdog.pid")
CONFIG_FILE = os.path.join(HOME, ".config/floating-clock/config.json")
AUTOSTART_FILE = os.path.join(HOME, ".config/autostart/floating-clock.desktop")
STATE_DIR = os.path.join(HOME, ".local/state/floating-clock")
LOG_FILE = os.path.join(STATE_DIR, "clock.log")
HISTORY_FILE = os.path.join(STATE_DIR, "history.csv")
SCREEN_FILE = os.path.join(STATE_DIR, "screentime.json")
SESSION_FILE = os.path.join(STATE_DIR, "session.json")
CRASH_FILE = os.path.join(STATE_DIR, "crash-report.txt")
HEARTBEAT = os.path.join(STATE_DIR, "heartbeat")
WATCHDOG_LOG = os.path.join(STATE_DIR, "watchdog.log")
PYTHON = "/usr/bin/python3"
DATA_FILE = os.path.join(HOME, ".local/share/floating-clock/data.json")
HISTORY_HEADER = ["time", "cpu%", "ram%", "swap%", "cpu_C", "gpu%", "vram_MB", "gpu_C", "top_process"]
USAGE = __doc__


# ---------------------------------------------------------------- files
def read_text(path, default=""):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def read_json(path):
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_json(path, data):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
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


_DATA_CACHE = {"key": None, "data": None}


def load_data():
    """Task, to-dos and countdowns. Re-read from disk only when the file changed."""
    try:
        st = os.stat(DATA_FILE)
        key = (st.st_mtime_ns, st.st_size)
    except OSError:
        key = None
    if key is not None and key == _DATA_CACHE["key"]:
        data = copy.deepcopy(_DATA_CACHE["data"])
    else:
        data = read_json(DATA_FILE)
        _DATA_CACHE.update(key=key, data=copy.deepcopy(data))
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


def locked_pid(path):
    """PID written in a lock file, if some process is holding the lock."""
    try:
        with open(path) as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return int(f.read())
    except (OSError, ValueError):
        pass
    return None


def running_pid():
    return locked_pid(PID_FILE)


def signal_clock(signum):
    pid = running_pid()
    if pid is None:
        print("Floating Clock is not running.", file=sys.stderr)
        return 1
    os.kill(pid, signum)
    return 0


def quit_clock():
    """Stop the watchdog and the clock. A frozen clock is killed after a few seconds."""
    sup = locked_pid(SUP_FILE)
    if sup:
        with contextlib.suppress(OSError):
            os.kill(sup, signal.SIGTERM)
    elif running_pid():
        with contextlib.suppress(OSError):
            os.kill(running_pid(), signal.SIGTERM)
    for _ in range(80):
        if running_pid() is None and locked_pid(SUP_FILE) is None:
            return
        time.sleep(0.1)
    for pid in (running_pid(), locked_pid(SUP_FILE)):
        if pid:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
    time.sleep(0.5)


def restart_clock():
    quit_clock()
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(os.path.join(STATE_DIR, "output.log"), "a") as out:
        subprocess.Popen([PYTHON, os.path.abspath(__file__), "supervise"], stdin=subprocess.DEVNULL,
                         stdout=out, stderr=out, start_new_session=True)


def memory_summary():
    try:
        mem = read_memory()
        swap = round(100 * (1 - mem["SwapFree"] / mem["SwapTotal"])) if mem.get("SwapTotal") else 0
        some, full = read_pressure()
        return (f"RAM {round(100 * (1 - mem['MemAvailable'] / mem['MemTotal']))}%, swap {swap}%, "
                f"memory stalls {some:.0f}% (full {full:.0f}%)")
    except (OSError, KeyError, ValueError, ZeroDivisionError):
        return "memory unknown"


def supervise():
    """Watchdog: run the clock, restart it if it exits unexpectedly or stops responding."""
    os.makedirs(RUNTIME_DIR, mode=0o700, exist_ok=True)
    os.makedirs(STATE_DIR, exist_ok=True)
    lock = open(SUP_FILE, "a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("The watchdog is already running. Use: restart", file=sys.stderr)
        return 0
    lock.truncate(0)
    lock.write(str(os.getpid()))
    lock.flush()

    wlog = logging.getLogger("floating-clock-watchdog")
    handler = RotatingFileHandler(WATCHDOG_LOG, maxBytes=100_000, backupCount=1)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    wlog.addHandler(handler)
    wlog.setLevel(logging.INFO)

    stall = float(os.environ.get("FLOATING_CLOCK_STALL", "60"))  # seconds without a heartbeat
    command = (shlex.split(os.environ["FLOATING_CLOCK_CHILD"]) if os.environ.get("FLOATING_CLOCK_CHILD")
               else [PYTHON, os.path.abspath(__file__)])
    stop, state = threading.Event(), {"child": None}

    def on_signal(_signum, _frame):
        stop.set()
        child = state["child"]
        if child is not None and child.poll() is None:
            with contextlib.suppress(OSError):
                child.terminate()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    wlog.info("watchdog started (pid %s), restarts the clock after %.0f s without a heartbeat", os.getpid(), stall)

    quick_failures = 0
    while not stop.is_set():
        started = time.monotonic()
        with open(os.path.join(STATE_DIR, "output.log"), "a") as out:
            child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=out, stderr=out)
        state["child"] = child
        last_mtime, last_change, last_loop, frozen = None, started, started, False
        while not stop.is_set():
            try:
                child.wait(timeout=2)
                break
            except subprocess.TimeoutExpired:
                pass
            now = time.monotonic()
            if now - last_loop > 10:  # we were suspended or starved ourselves: do not blame the clock
                last_change = now
            last_loop = now
            try:
                mtime = os.stat(HEARTBEAT).st_mtime_ns
            except OSError:
                mtime = None
            if mtime != last_mtime:
                last_mtime, last_change = mtime, now
            elif now - last_change > stall:
                wlog.warning("clock frozen for %.0f s (%s); killing it", now - last_change, memory_summary())
                frozen = True
                child.kill()
                break
        if stop.is_set():
            with contextlib.suppress(OSError):
                child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
            break
        code = child.wait()
        if code == 0 and not frozen:
            wlog.info("clock closed normally; watchdog stops")
            break
        wlog.warning("clock %s (exit code %s; %s); restarting", "was frozen" if frozen else "exited",
                     code, memory_summary())
        quick_failures = quick_failures + 1 if time.monotonic() - started < 20 else 0
        if quick_failures >= 5:
            wlog.error("the clock keeps failing right after start; giving up")
            notify("Floating Clock", "It keeps failing to start. See ~/.local/state/floating-clock/output.log",
                   urgent=True)
            break
        stop.wait(min(1 + 2 * quick_failures, 10))
    wlog.info("watchdog stopped")
    return 0


def set_autostart(enable):
    if not enable:
        remove_file(AUTOSTART_FILE)
        return
    os.makedirs(os.path.dirname(AUTOSTART_FILE), exist_ok=True)
    with open(AUTOSTART_FILE, "w") as f:
        f.write("[Desktop Entry]\nType=Application\nName=Floating Clock\n"
                f'Exec={PYTHON} "{os.path.abspath(__file__)}" supervise\nX-GNOME-Autostart-enabled=true\n')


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


SCENES = ("blackhole", "solar")  # big space scenes, shown in the full view only
LINE_CHOICES = (("fish", "Fish"), ("pulse", "Heartbeat"), ("wave", "Wave"), ("off", "Off (lightest)"))
SCENE_CHOICES = (("blackhole", "Black hole"), ("solar", "Solar system"), ("none", "None"))
LINE_NAMES = tuple(k for k, _ in LINE_CHOICES)
SCENE_NAMES = tuple(k for k, _ in SCENE_CHOICES)
ANIMATION_NAMES = LINE_NAMES + SCENE_NAMES

GREEN, AMBER, RED = (0.30, 0.86, 0.52), (0.98, 0.74, 0.30), (0.97, 0.36, 0.38)


def _mix(a, b, t):
    return tuple(x + (y - x) * t for x, y in zip(a, b))


def load_color(load):
    """Green when the system is comfortable, through amber, to red when it is struggling."""
    load = max(0.0, min(1.0, load))
    if load <= 0.5:
        return GREEN
    if load <= 0.72:
        return _mix(GREEN, AMBER, (load - 0.5) / 0.22)
    if load <= 0.92:
        return _mix(AMBER, RED, (load - 0.72) / 0.20)
    return RED


def fish_speed(load):
    """Pixels per second: a lazy swim when all is well, a dash when the system is under strain."""
    return 14 + 110 * max(0.0, min(1.0, load)) ** 1.6


def system_load(cpu, ram, swap, temp=None):
    """0 (relaxed) to 1 (in trouble). RAM below half full counts as nothing, and swap only matters when RAM is high."""
    parts = [cpu / 100, (ram - 50) / 45]
    if ram >= 60:
        parts.append((swap - 40) / 55)
    if temp:
        parts.append((temp - 60) / 35)
    return max(0.0, min(1.0, max(parts)))


class AlertTracker:
    """Decides which warnings are shown: a condition must last a moment to appear and stay calm a while to go."""
    HOLD = {"mem": 6, "cputemp": 15, "gputemp": 15}  # seconds before it is shown (others show at once)
    CLEAR = 8                                          # seconds of calm before it is hidden
    ORDER = ("spike", "mem", "cputemp", "gputemp", "battery", "disk")

    def __init__(self):
        self.first, self.calm, self.active = {}, {}, {}

    def update(self, now, found):
        """found: {key: text} for what is wrong right now. Returns [(key, text)] to show."""
        for key, text in found.items():
            self.first.setdefault(key, now)
            self.calm.pop(key, None)
            if key in self.active or now - self.first[key] >= self.HOLD.get(key, 0):
                self.active[key] = text
        for key in list(self.first):
            if key in found:
                continue
            if key not in self.active:
                self.first.pop(key)  # it came and went before it counted
                continue
            self.calm.setdefault(key, now)
            if now - self.calm[key] >= self.CLEAR:
                for table in (self.first, self.calm, self.active):
                    table.pop(key, None)
        return [(k, self.active[k]) for k in self.ORDER if k in self.active]


def migrate_config(saved, cfg, defaults):
    """Bring a config saved by an older version up to date (it keeps the user's own choices)."""
    if saved.get("version", 0) >= defaults["version"]:
        return cfg
    for key in ("opacity", "cpu_temp_alert", "gpu_temp_alert", "disk_alert", "battery_alert"):
        cfg[key] = defaults[key]
    old = saved.get("animation")
    if old in ("pulse", "wave"):
        cfg["line"] = old
    elif old == "off":
        cfg["line"], cfg["scene"] = "off", "none"
    elif old in SCENES:
        cfg["scene"] = old
    cfg["version"] = defaults["version"]
    return cfg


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
        if slow < 40 or fast < 40:  # not growing fast, or it has levelled off
            return None
        available = self.samples[-1][1]
        left = available / min(slow, fast)
        # Only when little is left: loading a video or a web page also grows RAM briefly.
        return left if left < 90 and available < min(total * 0.25, 3072) else None


def read_pressure():
    """(some, full): % of the last 10 s that programs waited for memory. Both 0 if unavailable."""
    values = {"some": 0.0, "full": 0.0}
    for line in read_text("/proc/pressure/memory").splitlines():
        m = re.match(r"(some|full).*?avg10=([\d.]+)", line)
        if m:
            values[m[1]] = float(m[2])
    return values["some"], values["full"]


def top_processes(count):
    """[(name, pid, GiB)]: private RAM per program, with all its processes added together."""
    page = os.sysconf("SC_PAGE_SIZE")
    groups = {}  # name -> [pages, processes, biggest pages, biggest pid]
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            with open(f"/proc/{pid}/statm") as f:
                parts = f.read().split()
            private = max(0, int(parts[1]) - int(parts[2]))  # resident minus shared
            if private < 256:
                continue
            name = read_text(f"/proc/{pid}/comm")
            if name.startswith("python"):  # tell scripts apart
                args = [a for a in read_text(f"/proc/{pid}/cmdline").split("\0") if a]
                name = job_label(args) if args else name
        except (OSError, ValueError, IndexError):
            continue
        g = groups.setdefault(name or pid, [0, 0, 0, pid])
        g[0] += private
        g[1] += 1
        if private > g[2]:
            g[2], g[3] = private, pid
    out = []
    for name, (pages, n, _big, pid) in sorted(groups.items(), key=lambda kv: -kv[1][0])[:count]:
        label = f"{name[:20]} ×{n}" if n > 1 else name[:24]
        out.append((label, int(pid), pages * page / 1024 ** 3))
    return out


def show_top():
    print(f"{'RAM':>7}  {'PID':>7}  PROCESS  (private RAM, all processes of a program added up)")
    for name, pid, gib in top_processes(8):
        print(f"{gib:6.2f}G  {pid:7d}  {name}")


def show_status():
    """One line: is the system comfortable right now?"""
    mem = read_memory()
    ram = round(100 * (1 - mem["MemAvailable"] / mem["MemTotal"]))
    swap = round(100 * (1 - mem["SwapFree"] / mem["SwapTotal"])) if mem.get("SwapTotal") else 0
    some, _full = read_pressure()
    load = system_load(0, ram, swap)
    word = "good" if load < 0.5 else "busy" if load < 0.8 else "heavy"
    top = top_processes(1)
    note = f", biggest: {top[0][0]} {top[0][2]:.1f}G" if top else ""
    print(f"{word}: RAM {ram}% ({mem['MemAvailable'] / 1024 ** 2:.1f}G free), swap {swap}%, "
          f"memory stalls {some:.0f}%{note}")


def find_cpu_temp():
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


def doctor():
    """Print what works and what does not, to paste when asking for help."""
    def line(mark, text):
        print(f"  {mark} {text}")

    def good(text): line("✓", text)
    def warn(text): line("!", text)
    def bad(text): line("✗", text)

    print("Floating Clock v5 doctor\n")
    print("Program")
    good(f"script: {os.path.abspath(__file__)}")
    if os.path.exists(PYTHON):
        good(f"{PYTHON} found")
    else:
        bad(f"{PYTHON} not found: the watchdog and autostart need it")
    import importlib.util
    if importlib.util.find_spec("gi"):
        good("GTK bindings (python3-gi) importable here")
    else:
        bad("GTK bindings missing in this Python. Run: sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-3.0")
    session = os.environ.get("XDG_SESSION_TYPE", "unknown")
    good(f"desktop session: {session} (the clock runs through XWayland so it can stay on top)")
    if not os.environ.get("DISPLAY"):
        warn("DISPLAY is not set in this terminal (fine if the clock itself is running)")

    print("\nRunning")
    pid, sup = running_pid(), locked_pid(SUP_FILE)
    good(f"clock running (pid {pid})") if pid else warn("clock is not running. Start it: restart")
    good(f"watchdog running (pid {sup})") if sup else warn("no watchdog: it will not restart itself. Use: restart")
    try:
        age = time.time() - os.stat(HEARTBEAT).st_mtime
        (good if age < 10 else bad if pid else warn)(f"last heartbeat {age:.0f} s ago")
    except OSError:
        warn("no heartbeat recorded yet")
    auto = read_text(AUTOSTART_FILE)
    if not auto:
        warn("not set to start at login. Run: install")
    elif "supervise" not in auto:
        warn("start at login uses the old command without the watchdog. Run: install")
    else:
        good("starts at login, with the watchdog")

    print("\nMemory")
    try:
        mem = read_memory()
        total, avail = mem["MemTotal"] / 1024 ** 2, mem["MemAvailable"] / 1024 ** 2
        good(f"RAM {total:.1f}G total, {avail:.1f}G available")
        swap_total = mem.get("SwapTotal", 0) / 1024 ** 2
        if swap_total:
            used = swap_total - mem["SwapFree"] / 1024 ** 2
            (warn if used / swap_total > 0.6 else good)(f"swap {used:.1f}G used of {swap_total:.1f}G")
        else:
            warn("no swap configured")
        some, full = read_pressure()
        if os.path.exists("/proc/pressure/memory"):
            (warn if some >= 15 else good)(f"memory stalls: {some:.0f}% (full {full:.0f}%) over the last 10 s")
        if os.path.exists("/sys/block/zram0"):
            good("zram is enabled")
        elif swap_total:
            line("·", "zram is not enabled (it can reduce freezes on low-memory laptops)")
    except (OSError, KeyError):
        bad("could not read /proc/meminfo")

    print("\nSensors and tools")
    (good if find_cpu_temp() else warn)("CPU temperature sensor" + ("" if find_cpu_temp() else " not found"))
    power = "/sys/class/power_supply"
    if any(n.startswith("BAT") for n in (os.listdir(power) if os.path.isdir(power) else [])):
        good("battery found")
    else:
        line("·", "no battery found")
    if shutil.which("nvidia-smi"):
        try:
            subprocess.run(["nvidia-smi", "-L"], capture_output=True, timeout=8, check=True)
            good("NVIDIA GPU readable with nvidia-smi")
        except (OSError, subprocess.SubprocessError):
            bad("nvidia-smi is installed but failed: check the NVIDIA driver")
    else:
        line("·", "nvidia-smi not found: no GPU line")
    good("notify-send found") if shutil.which("notify-send") else warn("notify-send missing: no job pop-ups (sudo apt install libnotify-bin)")
    good("systemd-run found (fc run --max-ram works)") if shutil.which("systemd-run") else warn("systemd-run missing: --max-ram unavailable")
    try:
        ok = subprocess.run(["journalctl", "-b", "-n", "1", "--no-pager"], capture_output=True,
                            timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False
    good("system journal readable (crash reports work)") if ok else warn("cannot read the system journal: crash reports will be limited")

    print("\nLogs")
    errors = [l for l in read_text(LOG_FILE).splitlines() if " ERROR " in l or "Traceback" in l]
    stalls = [l for l in read_text(LOG_FILE).splitlines() if "stalled" in l]
    restarts = [l for l in read_text(WATCHDOG_LOG).splitlines() if "restarting" in l or "frozen" in l]
    (warn if errors else good)(f"{len(errors)} error line(s) in clock.log")
    (warn if stalls else good)(f"{len(stalls)} main-loop stall(s) recorded")
    (warn if restarts else good)(f"{len(restarts)} watchdog restart(s) recorded")
    for l in (stalls + restarts)[-4:]:
        print(f"      {l[:150]}")
    if os.path.exists(CRASH_FILE):
        warn("an unexpected-restart report exists: run crash")
    print("\nSend this whole report if something is wrong.")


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


def send_request(request):
    if running_pid() is None:
        raise UserError("The clock is not running. Start it with: restart")
    write_json(os.path.join(RUNTIME_DIR, "request.json"), request)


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
            key, allowed = ("corner", CORNERS) if cmd == "move" else ("line", ANIMATION_NAMES)
            if not rest or rest[0] not in allowed:
                print("Choose one of: " + ", ".join(allowed))
                return 2
            if cmd == "animation" and rest[0] in SCENE_NAMES:
                key = "scene"
            send_request({key: rest[0]})
        elif cmd == "mini":
            mode = rest[0] if rest else "toggle"
            if mode not in ("toggle", "on", "off"):
                raise UserError("Use: mini | mini on | mini off")
            send_request({"mini": mode})
        elif cmd == "remind":
            cmd_countdown([" ".join(rest[1:]) or "Reminder", f"+{float(rest[0])}m"])
        elif cmd == "quiet":
            minutes = float(rest[0]) if rest else 30
            write_json(os.path.join(RUNTIME_DIR, "quiet.json"), {"until": time.time() + minutes * 60})
        elif cmd == "supervise":
            return supervise()
        elif cmd == "status":
            show_status()
        elif cmd == "doctor":
            doctor()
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

def _find_signal_add():
    """Unix signal handling moved to GLibUnix in newer PyGObject; older versions only have GLib."""
    try:
        gi.require_version("GLibUnix", "2.0")
        from gi.repository import GLibUnix
        if hasattr(GLibUnix, "signal_add"):
            return GLibUnix.signal_add
    except (ValueError, ImportError):
        pass

    def old(priority, signum, callback):
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return GLib.unix_signal_add(priority, signum, callback)
    return old


unix_signal_add = _find_signal_add()


@functools.lru_cache(maxsize=64)
def make_font(size_px, bold=False, mono=False):
    font = Pango.FontDescription("Monospace" if mono else "Ubuntu, Cantarell, Sans")
    font.set_absolute_size(size_px * Pango.SCALE)
    font.set_weight(Pango.Weight.BOLD if bold else Pango.Weight.NORMAL)
    return font

log = logging.getLogger("floating-clock")


# ---------------------------------------------------------------- sensors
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
        self.psi = (0.0, 0.0)        # memory stall % (some, full) over 10 s
        self._temp_path = find_cpu_temp()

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
        self.psi = read_pressure()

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
VERSION = "v5.1"
DEFAULTS = {
    "version": 6,
    "use_24h": True, "show_seconds": False, "show_date": True, "date_format": "%a, %d %b",
    "name": "TARS", "show_version": True, "scale": 1.0, "opacity": 0.60, "accent": [0.36, 0.78, 0.98],
    "line": "fish", "scene": "blackhole", "small_icon": True,
    "always_expanded": False, "click_through": True, "locked": False,
    "alert_threshold": 85, "cpu_temp_alert": 95, "gpu_temp_alert": 88,
    "disk_alert": 96, "battery_alert": 12, "idle_minutes": 5, "online_check_host": "1.1.1.1",
    "job_keep_minutes": 10, "anchor": None, "expand_on_spike": False,
    "mini": False, "lighter_under_load": True,
}
COLORS = {
    "text": (0.94, 0.96, 0.99), "dim": (0.60, 0.67, 0.77), "ok": (0.36, 0.84, 0.56),
    "warn": (0.98, 0.74, 0.30), "bad": (0.97, 0.40, 0.42),
}
HEIGHTS = {"mini": 22, "name": 11, "scene": 56, "header": 28, "stats": 31, "info": 13, "spark": 28,
           "meter": 14, "kv": 14, "line": 15, "todo": 15, "sep": 7, "head": 11, "strip": 11}
WIDE, NARROW, PAD = 224, 184, 10


def rounded_rect(cr, x, y, w, h, r):
    r = min(r, w / 2, h / 2)
    cr.new_sub_path()
    for cx, cy, a in ((x + w - r, y + r, -1), (x + w - r, y + h - r, 0), (x + r, y + h - r, 1), (x + r, y + r, 2)):
        cr.arc(cx, cy, r, a * math.pi / 2, (a + 1) * math.pi / 2)
    cr.close_path()


def make_grain(size=96):
    """A faint film-grain tile that gives the card its frosted-glass texture."""
    rnd = random.Random(7)
    data = bytearray(size * size * 4)
    for i in range(0, len(data), 4):
        a = rnd.randint(0, 11)
        data[i:i + 4] = bytes((a, a, a, a))  # premultiplied white
    surface = cairo.ImageSurface.create_for_data(data, cairo.FORMAT_ARGB32, size, size, size * 4)
    pattern = cairo.SurfacePattern(surface)
    pattern.set_extend(cairo.EXTEND_REPEAT)
    return data, surface, pattern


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
        saved = read_json(CONFIG_FILE)
        self.cfg = copy.deepcopy(DEFAULTS)
        self.cfg.update({k: v for k, v in saved.items() if k in DEFAULTS})
        migrate_config(saved, self.cfg, DEFAULTS)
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
        self.dot_pos = self.scene_box = self.strip_box = self.icon_box = None
        self.anim_id, self.anim_ms = None, 0
        self.tracker = AlertTracker()
        self.load_smooth = self.load_view = 0.0
        self.fish_x = self.fish_phase = 0.0
        self.anim_last = time.monotonic()
        self.is_full = False
        self.grain = make_grain()
        self.notified = {}
        self.dbus = None
        self.tops = []
        self.tops_at = 0
        self.screen_locked = False
        self.ram_history = deque([0] * 60, maxlen=60)
        self.kind = None             # "mini", "compact" or "full"
        self.prev_cache, self.fade = None, 1.0   # cross-fade between layouts
        self.tween_t = 0
        self.btn_alpha = self.btn_target = 0.28
        self.btn_id, self.over_btn = None, None
        self._region_rect = None
        self._slow_busy = self._idle_busy = self._tops_busy = False
        self.idle_state = False
        self.stress, self.eco = 0, False
        self.last_tick = time.monotonic()
        self.mctx = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1))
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
                             | Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.ENTER_NOTIFY_MASK
                             | Gdk.EventMask.LEAVE_NOTIFY_MASK)
        self.area.connect("draw", self.on_draw)
        self.area.connect("button-press-event", self.on_press)
        self.area.connect("button-release-event", self.on_release)
        self.area.connect("motion-notify-event", self.on_motion)
        self.area.connect("enter-notify-event", lambda *_: self.set_hover(True))
        self.area.connect("leave-notify-event", self.on_leave)
        self.add(self.area)
        self.connect("destroy", Gtk.main_quit)

        for sig, fn in ((signal.SIGUSR1, self.toggle_click_through), (signal.SIGUSR2, self.open_settings),
                        (signal.SIGTERM, self.quit), (signal.SIGINT, self.quit)):
            unix_signal_add(GLib.PRIORITY_DEFAULT, sig, lambda f=fn: (f(), True)[1])

        self.s.fast()
        self.s.slow()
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
        self.start_stall_watch()

    # ---- polling
    @safe
    def poll_fast(self):
        self.s.fast()
        self.cpu_history.append(self.s.cpu)
        self.ram_history.append(self.s.ram)
        self.check_alerts()
        self.update_load()
        self.update_stress()

    @safe
    def poll_gpu(self):
        # Ask less often on battery: polling can keep a laptop GPU awake.
        self.frame_gpu = getattr(self, "frame_gpu", 0) + 1
        if not (self.s.battery and self.s.battery[1]) or self.frame_gpu % 6 == 0:
            self.s.check_gpu()

    def update_stress(self):
        """How much trouble the system is in. The heavy animations slow down or pause."""
        some, full = self.s.psi
        s, level = self.s, 0
        if self.cfg["lighter_under_load"]:
            if full >= 10 or some >= 40 or (s.ram >= 90 and s.swap >= 85):
                level = 2
            elif some >= 15 or (s.ram >= 82 and s.swap >= 60) or s.ram_free_gb < 0.8:
                level = 1
        if level != self.stress:
            self.stress, self.eco = level, level > 0
            self.animate_setup()

    @safe
    def poll_slow(self):
        """Disk, battery, network check, health log: all in a worker thread so they cannot freeze the window."""
        if self._slow_busy:
            return
        self._slow_busy = True
        threading.Thread(target=self._slow_work, daemon=True).start()

    def _slow_work(self):
        try:
            self.s.slow()
            if self.s.gpu is None:
                self.s.check_gpu()
            self.s.check_online(self.cfg["online_check_host"])
            self.write_history()
            write_json(SESSION_FILE, {"boot": boot_id(), "clean": False, "seen": f"{datetime.now():%d %b %H:%M:%S}"})
        except Exception:
            log.exception("error in slow poll")
        finally:
            self._slow_busy = False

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
        if not self.idle_state:
            self.screen_seconds += passed
        if not self._idle_busy:  # the desktop is asked from a worker thread
            self._idle_busy = True
            snapshot = {"day": self.screen_day, "seconds": self.screen_seconds}
            threading.Thread(target=self._idle_work, args=(snapshot,), daemon=True).start()

    def _idle_work(self, snapshot):
        try:
            self.idle_state = self.idle_or_locked()
            write_json(SCREEN_FILE, snapshot)
        except Exception:
            log.exception("error in screen time check")
        finally:
            self._idle_busy = False

    def refresh_tops(self, reason=None):
        """Find the biggest RAM users in a worker thread, and log them if there is a reason."""
        if self._tops_busy:
            return
        self._tops_busy = True

        def work():
            try:
                tops = top_processes(5)
                self.tops = tops
                if reason:
                    log.warning("memory warning (%s): RAM %s%%, swap %s%%, stalls %.0f%%, top: %s", reason,
                                self.s.ram, self.s.swap, self.s.psi[0],
                                "; ".join(f"{n} (pid {p}) {g:.1f}G" for n, p, g in tops))
            except Exception:
                log.exception("error while listing processes")
            finally:
                self._tops_busy = False

        threading.Thread(target=work, daemon=True).start()

    def beat(self):
        """Tell the watchdog the main loop is alive."""
        try:
            os.utime(HEARTBEAT)
        except FileNotFoundError:
            os.makedirs(STATE_DIR, exist_ok=True)
            open(HEARTBEAT, "w").close()
        except OSError:
            pass

    def start_stall_watch(self):
        """Record what the program was doing if the main loop stops responding."""
        def watch():
            reported = False
            while True:
                time.sleep(5)
                idle = time.monotonic() - self.last_tick
                if idle > 20 and not reported:
                    reported = True
                    try:
                        note = (f"main loop stalled for {idle:.0f}s: RAM {self.s.ram}%, swap {self.s.swap}%, "
                                f"memory stalls {self.s.psi[0]:.0f}%")
                        log.warning(note)
                        self.stall_log.write(f"\n=== {datetime.now():%Y-%m-%d %H:%M:%S} {note} ===\n")
                        self.stall_log.flush()
                        faulthandler.dump_traceback(file=self.stall_log, all_threads=True)
                    except Exception:
                        pass
                elif idle <= 20:
                    reported = False

        threading.Thread(target=watch, daemon=True).start()

    # ---- alerts
    def check_alerts(self):
        """Only what needs action. A warning must last a few seconds to appear and stay calm a while to go."""
        s, c = self.s, self.cfg
        limit, now = c["alert_threshold"], time.monotonic()
        left = s.trend.seconds_left(s.ram_total)
        some = s.psi[0]
        critical = ((s.ram >= limit and s.swap >= 50) or s.ram >= 93 or s.ram_free_gb < 0.6
                    or (s.ram >= 80 and s.swap >= 70) or some >= 30)
        if left is not None or critical or self.is_full:
            if now - self.tops_at > 5:
                self.tops_at = now
                self.refresh_tops()
        else:
            self.tops = []
        found = {}
        if left is not None:
            found["spike"] = f"RAM full in about {max(5, int(round(left / 5) * 5))} s"
        if critical:
            if s.ram_free_gb < 0.6:
                found["mem"] = f"Memory almost full: {s.ram_free_gb:.1f}G left"
            elif some >= 30:
                found["mem"] = f"Memory stalls: waiting {some:.0f}% of the time"
            else:
                found["mem"] = f"Memory pressure: RAM {s.ram}% · swap {s.swap}%"
        if s.cpu_temp and s.cpu_temp >= c["cpu_temp_alert"]:
            found["cputemp"] = f"CPU hot: {s.cpu_temp:.0f}°C"
        if s.gpu and s.gpu[3] >= c["gpu_temp_alert"]:
            found["gputemp"] = f"GPU hot: {s.gpu[3]:.0f}°C"
        if s.battery and s.battery[1] and s.battery[0] <= c["battery_alert"]:
            found["battery"] = f"Battery low: {s.battery[0]}%"
        if s.disk_pct >= c["disk_alert"]:
            found["disk"] = f"Disk nearly full: {s.disk_free_gb:.0f}G free"
        if time.time() < read_json(os.path.join(RUNTIME_DIR, "quiet.json")).get("until", 0):
            found = {}

        old = {k for k, _ in self.alerts}
        self.alerts = self.tracker.update(now, found)  # shown on the card only: no desktop pop-ups
        shown = dict(self.alerts)
        new = set(shown) - old
        if new & {"spike", "mem"} and now - self.notified.get("snapshot", -1e9) > 60:
            self.notified["snapshot"] = now
            self.refresh_tops(reason=shown[next(k for k in ("spike", "mem") if k in new)])
        if "spike" in new and c["expand_on_spike"]:
            self.peek(20)
        if bool(old) != bool(shown):
            self.animate_setup()

    def update_load(self):
        """Smoothed 0..1 strain that sets the fish's colour and speed."""
        s = self.s
        target = 1.0 if self.alerts else system_load(s.cpu, s.ram, s.swap, s.cpu_temp)
        self.load_smooth += (target - self.load_smooth) * 0.35

    def hog_rows(self):
        """Biggest memory user and how fast it grows, only while a memory warning is showing."""
        if not self.tops or not any(k in ("mem", "spike") for k, _ in self.alerts):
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
                notify(item["name"], "Now" if left <= 0 else f"In {fmt_left(left)}")
            rows.append(("kv", f"◷ {item['name']}", "now" if left <= 0 else fmt_left(left),
                         "warn" if left <= 600 else "text"))
        return rows[:2]

    def stat_rows(self):
        """The numbers that matter, always visible on the small card."""
        s, c = self.s, self.cfg
        limit = c["alert_threshold"]
        cells = [("CPU", s.cpu, s.cpu >= limit), ("RAM", s.ram, s.ram >= limit), ("SWAP", s.swap, s.swap >= limit)]
        if s.gpu:
            cells.append(("GPU", round(s.gpu[0]), s.gpu[3] >= c["gpu_temp_alert"]))
        else:
            cells.append(("DISK", s.disk_pct, s.disk_pct >= c["disk_alert"]))
        info = [f"{s.ram_free_gb:.1f}G free"]
        if s.cpu_temp:
            info.append(f"{s.cpu_temp:.0f}°C")
        if s.battery:
            info.append(f"{s.battery[0]}%" + ("" if s.battery[1] else "⚡"))
        if s.gpu:
            info.append(f"VRAM {s.gpu[1] / 1024:.1f}G")
        return [("stats", tuple(cells)), ("info", " · ".join(info))]

    def build_rows(self):
        c, s, now = self.cfg, self.s, datetime.now()
        fmt = ("%H:%M" if c["use_24h"] else "%-I:%M") + (":%S" if c["show_seconds"] else "")
        clock = now.strftime(fmt)
        ampm = "" if c["use_24h"] else now.strftime("%p")
        data = load_data()
        jobs, focus, counts = self.jobs(), self.focus(), self.countdowns(data)  # also fire reminders
        if c["mini"]:
            return "mini", [("mini", clock, ampm, bool(self.alerts))] + ([("strip",)] if c["line"] != "off" else [])
        alerts = [("line", "▲ " + text, "bad") for _k, text in self.alerts]
        expanded = (c["always_expanded"] or self.hover or time.monotonic() < self.peek_until
                    or os.path.exists(os.path.join(RUNTIME_DIR, "expanded")))
        self.is_full = expanded

        label = (c["name"], VERSION if c["show_version"] else "", self.eco)
        date_text = now.strftime(c["date_format"]) if c["show_date"] else ""
        rows = [("name", *label), ("header", clock, ampm, date_text)]
        strip = [("strip",)] if c["line"] != "off" else []
        if not expanded:
            rows.extend(self.stat_rows())
            extra = alerts[:1] + self.hog_rows() + self.crash_rows() + jobs[:1] + focus
            extra += [r for r in counts if r[3] == "warn"][:1]
            if data["task"]:
                extra.append(("line", "→ " + data["task"], "dim"))
            return "compact", rows + extra[:3] + strip

        if c["scene"] in SCENES:
            rows.append(("scene",))
        rows.extend(alerts + self.crash_rows())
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
                rows.append(("meter", "VRAM", 100 * used / total, f"{used / 1024:.1f} / {total / 1024:.0f}G", False))
            else:
                rows.append(("kv", "GPU", "n/a", "dim"))
        rows.append(("meter", "DISK", s.disk_pct, f"{s.disk_free_gb:.0f}G free", s.disk_pct >= c["disk_alert"]))
        if self.tops:
            rows.append(("sep",))
            rows.append(("head", "TOP MEMORY"))
            rows.extend(("kv", name, f"{gib:.1f}G", "dim") for name, _pid, gib in self.tops[:3])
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
        return "full", rows + strip

    # ---- drawing
    def text_width(self, value, size_px, bold=False):
        lay = PangoCairo.create_layout(self.mctx)
        lay.set_font_description(make_font(size_px, bold))
        lay.set_text(value, -1)
        return lay.get_pixel_size()[0]

    def width_for(self, kind, rows):
        if kind == "full":
            return WIDE
        if kind == "compact":
            return NARROW
        _k, clock, ampm, _alert = rows[0]
        widest = "".join("0" if ch.isdigit() else ch for ch in clock)  # no width jitter as digits change
        extra = self.text_width(ampm, 8) + 3 if ampm else 0
        return int(PAD + 10 + self.text_width(widest, 18, True) + extra + 8 + 26)

    @safe
    def tick(self):
        self.last_tick = time.monotonic()
        self.beat()
        kind, rows = self.build_rows()
        signature = (kind, self.cfg["line"], self.cfg["scene"], self.cfg["small_icon"], tuple(rows), self.cfg["scale"],
                     self.cfg["opacity"], tuple(self.cfg["accent"]), bool(self.alerts), self.eco)
        if signature == self.signature:
            return
        self.signature, self.rows = signature, rows
        k = self.cfg["scale"]
        width = self.width_for(kind, rows)
        height = PAD * 2 - 4 + sum(HEIGHTS[r[0]] for r in rows)
        if kind != self.kind and self.cache is not None and self.card[0]:
            self.prev_cache, self.fade = self.cache, 0.0  # cross-fade from the old layout
        changed, self.kind = kind != self.kind, kind
        self.render_cache(width, height, (int(width * k), int(height * k)))
        if changed:
            self.animate_setup()
        target = (width * k, height * k)
        if target != self.target:
            self.target = target
            if not self.card[0]:
                self.card = list(target)
        self.start_tween()
        self.area.queue_draw()
        self.apply_click_through()

    def start_tween(self):
        if self.tween is None and (tuple(self.card) != tuple(self.target) or self.fade < 1):
            self.tween_t = GLib.get_monotonic_time()
            self.tween = GLib.timeout_add(16, self.ease)

    def ease(self):
        """Grow, shrink and cross-fade the card smoothly; the window itself never resizes."""
        try:
            now = GLib.get_monotonic_time()
            dt = min((now - self.tween_t) / 1e6, 0.1)
            self.tween_t = now
            factor = 1 - math.exp(-dt / 0.07)  # same speed whatever the frame rate
            for i in (0, 1):
                gap = self.target[i] - self.card[i]
                self.card[i] = self.target[i] if abs(gap) < 0.5 else self.card[i] + gap * factor
            if self.fade < 1:
                self.fade = min(1.0, self.fade + dt / 0.22)
                if self.fade >= 1:
                    self.prev_cache = None
            self.area.queue_draw()
            self.apply_click_through()
            if tuple(self.card) == tuple(self.target) and self.fade >= 1:
                self.tween = None
                return False
            return True
        except Exception:
            log.exception("error in transition")
            self.card, self.fade, self.prev_cache, self.tween = list(self.target), 1.0, None, None
            return False

    def window_size(self):
        k = self.cfg["scale"]
        return int(WIDE * k), min(self.monitor_area().height, int(560 * k))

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
            changed = False
            for key, allowed in (("line", LINE_NAMES), ("scene", SCENE_NAMES)):
                if request.get(key) in allowed:
                    self.cfg[key] = request[key]
                    changed = True
            if changed:
                self.apply()
            if "corner" in request:
                self.move_to_corner(request["corner"])
            if "mini" in request:
                self.set_mini(not self.cfg["mini"] if request["mini"] == "toggle" else request["mini"] == "on")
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
        self.dot_pos = self.scene_box = self.strip_box = self.icon_box = None

        def text(value, x, y, size_px, color, bold=False, right=False, width_px=None, mono=False):
            lay = PangoCairo.create_layout(cr)
            lay.set_font_description(make_font(size_px, bold, mono))
            lay.set_text(value, -1)
            if width_px:
                lay.set_width(int(width_px * Pango.SCALE))
                lay.set_ellipsize(Pango.EllipsizeMode.END)
            w = lay.get_pixel_size()[0]
            cr.set_source_rgb(*color)
            cr.move_to(x - w if right else x, y)
            PangoCairo.show_layout(cr, lay)
            return w

        inner = width - 2 * PAD
        y, right = PAD - 4, width - PAD
        for row in self.rows:
            kind = row[0]
            if kind == "name":
                self.dot_pos = (PAD + 4, y + 6)
                nx = PAD + 12
                for letter in row[1]:
                    nx += text(letter, nx, y - 1, 8, colors["dim"], bold=True) + 2
                if row[2]:
                    nx += text(row[2], nx + 3, y, 7, colors["dim"]) + 4
                if row[3]:  # animation is slowed because memory is short
                    text("ECO", nx + 4, y, 7, colors["warn"], bold=True)
            elif kind == "header":
                self.header_y = y
                icon = 36 if self.icon_wanted() else 0
                if icon:  # a small panel for the animation, at the right of the time
                    self.icon_box = (right - 30, y + 1, 30, 26)
                    rounded_rect(cr, *self.icon_box, 7)
                    cr.set_source_rgba(0, 0, 0, 0.30)
                    cr.fill()
                w = text(row[1], PAD, y, 22, colors["text"], bold=True)
                used = w
                if row[2]:
                    used += text(row[2], PAD + w + 3, y + 10, 9, colors["dim"]) + 3
                if row[3] and self.text_width(row[3], 9) <= inner - icon - used - 8:
                    text(row[3], right - icon, y + 12, 9, colors["dim"], right=True)
            elif kind == "mini":
                self.dot_pos = (PAD + 3, y + 13)
                w = text(row[1], PAD + 10, y + 2, 18, colors["text"], bold=True)
                if row[2]:
                    text(row[2], PAD + 10 + w + 3, y + 9, 8, colors["dim"])
            elif kind == "scene":
                self.scene_box = (PAD, y + 1, inner, HEIGHTS["scene"] - 2)
                rounded_rect(cr, *self.scene_box, 8)
                cr.set_source_rgba(0, 0, 0, 0.30)
                cr.fill()
            elif kind == "strip":
                self.strip_box = (PAD, y, inner, HEIGHTS["strip"])
            elif kind == "stats":
                cell = inner / len(row[1])
                for i, (label, pct, hot) in enumerate(row[1]):
                    cx = PAD + i * cell
                    color = colors["bad"] if hot else colors["warn"] if pct >= 70 else accent
                    text(f"{pct}%", cx, y, 11, colors["bad"] if hot else colors["text"], bold=True)
                    text(label, cx, y + 13, 8, colors["dim"])
                    rounded_rect(cr, cx, y + 25, cell - 7, 2.6, 1.3)
                    cr.set_source_rgba(1, 1, 1, 0.10)
                    cr.fill()
                    if pct > 0:
                        rounded_rect(cr, cx, y + 25, max(2.6, (cell - 7) * min(pct, 100) / 100), 2.6, 1.3)
                        cr.set_source_rgb(*color)
                        cr.fill()
            elif kind == "info":
                text(row[1], PAD, y, 9, colors["dim"], width_px=inner)
            elif kind == "spark":
                step = inner / (len(row[1]) - 1)
                cr.set_source_rgba(1, 1, 1, 0.06)
                cr.set_line_width(1)
                for level in (10, 18, 26):
                    cr.move_to(PAD, y + level + 0.5)
                    cr.line_to(right, y + level + 0.5)
                cr.stroke()
                for values, color, label, lx in ((row[1], accent, "CPU", PAD), (row[2], colors["warn"], "RAM", PAD + 24)):
                    for i, v in enumerate(values):
                        px, py = PAD + i * step, y + 26 - 16 * v / 100
                        cr.line_to(px, py) if i else cr.move_to(px, py)
                    cr.set_source_rgba(*color, 0.9)
                    cr.set_line_width(1.2)
                    cr.stroke()
                    text(label, lx, y - 1, 7, color, bold=True)
            elif kind == "meter":
                _, label, pct, value, hot = row
                color = colors["bad"] if hot else accent
                text(label, PAD, y + 1, 8, colors["dim"], bold=True)
                rounded_rect(cr, PAD + 30, y + 5, 62, 3.5, 1.75)
                cr.set_source_rgba(1, 1, 1, 0.10)
                cr.fill()
                if pct > 0:
                    rounded_rect(cr, PAD + 30, y + 5, max(3.5, 62 * min(pct, 100) / 100), 3.5, 1.75)
                    cr.set_source_rgb(*color)
                    cr.fill()
                text(value, right, y + 1, 9, colors["bad"] if hot else colors["text"], right=True)
            elif kind == "head":
                text(row[1], PAD, y + 1, 7, colors["dim"], bold=True)
            elif kind == "kv":
                w = text(row[2], right, y + 1, 10, colors[row[3]], right=True)
                text(row[1], PAD, y + 1, 10, colors[row[3]], width_px=inner - w - 8)
            elif kind == "line":
                text(row[1], PAD, y, 10, colors[row[2]], width_px=inner)
            elif kind == "todo":
                cr.new_sub_path()
                cr.arc(PAD + 4, y + 7, 3.5, 0, 2 * math.pi)
                cr.set_source_rgb(*colors["dim"])
                cr.set_line_width(1.1)
                cr.stroke()
                text(row[2], PAD + 13, y, 10, colors["text"], width_px=inner - 13)
            elif kind == "sep":
                cr.move_to(PAD, y + 3.5)
                cr.line_to(right, y + 3.5)
                cr.set_source_rgba(1, 1, 1, 0.08)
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
            rounded_rect(cr, 0, 0, w, h, 13 * k)
            cr.clip()
            self.draw_glass(cr, w, h)
            fading = self.prev_cache is not None and self.fade < 1
            ease = self.fade * self.fade * (3 - 2 * self.fade)
            if fading:
                # the old layout fades out slightly before the new one fades in: no double text
                cr.set_source_surface(self.prev_cache, 0, 0)
                cr.paint_with_alpha(max(0.0, 1 - ease * 1.6))
                cr.set_source_surface(self.cache, 0, 0)
                cr.paint_with_alpha(max(0.0, min(1.0, ease * 1.6 - 0.6)))
            else:
                cr.set_source_surface(self.cache, 0, 0)
                cr.paint()
            cr.save()
            cr.scale(k, k)
            if fading:
                cr.push_group()
                self.draw_live(cr)
                cr.pop_group_to_source()
                cr.paint_with_alpha(max(0.0, min(1.0, ease * 1.6 - 0.6)))
            else:
                self.draw_live(cr)
            cr.restore()
            self.draw_button(cr)
        except Exception:
            log.exception("error while drawing")

    def draw_glass(self, cr, w, h):
        """Frosted glass: a translucent tint, a soft sheen, a cool glow and fine grain. No border line.
        (X11 cannot blur what is behind a window, so this is a frosted look, not a true blur.)"""
        cr.set_source_rgba(0.05, 0.07, 0.11, self.cfg["opacity"])
        cr.paint()
        sheen = cairo.LinearGradient(0, 0, 0, h)
        sheen.add_color_stop_rgba(0, 1, 1, 1, 0.13)
        sheen.add_color_stop_rgba(0.45, 1, 1, 1, 0.035)
        sheen.add_color_stop_rgba(1, 1, 1, 1, 0)
        cr.set_source(sheen)
        cr.paint()
        glow = cairo.RadialGradient(w * 0.12, -8, 0, w * 0.12, -8, max(w, h) * 0.95)
        glow.add_color_stop_rgba(0, *self.cfg["accent"], 0.15)
        glow.add_color_stop_rgba(1, *self.cfg["accent"], 0)
        cr.set_source(glow)
        cr.paint()
        cr.set_source(self.grain[2])
        cr.paint()

    def icon_wanted(self):
        return self.kind == "compact" and self.cfg["small_icon"] and self.cfg["scene"] in SCENES

    def status_color(self):
        return RED if self.alerts else load_color(self.load_view)

    def draw_live(self, cr):
        """Everything that moves: the status dot, the space scene and the fish line."""
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        if self.kind == "full" and self.scene_box and self.cfg["scene"] in SCENES:
            self.draw_scene(cr)
        if self.icon_box and self.icon_wanted():
            self.draw_icon(cr)
        if self.strip_box and self.cfg["line"] != "off":
            self.draw_line(cr)
        self.draw_dot(cr)

    def draw_dot(self, cr):
        """Green breathes slowly, amber a little faster, red blinks."""
        if not self.dot_pos or (self.kind == "mini" and not self.alerts):
            return
        now, color = time.monotonic(), self.status_color()
        if self.alerts:
            alpha = 1.0 if (now * 2.5) % 1 < 0.5 else 0.2
        else:
            period = 4.0 if self.load_view < 0.5 else 2.0
            alpha = 0.62 + 0.38 * math.sin(now * 2 * math.pi / period)
        x, y = self.dot_pos
        glow = cairo.RadialGradient(x, y, 1, x, y, 6)
        glow.add_color_stop_rgba(0, *color, 0.45 * alpha)
        glow.add_color_stop_rgba(1, *color, 0)
        cr.set_source(glow)
        cr.arc(x, y, 6, 0, 2 * math.pi)
        cr.fill()
        cr.arc(x, y, 2.4, 0, 2 * math.pi)
        cr.set_source_rgba(*color, alpha)
        cr.fill()

    def draw_scene(self, cr):
        x, y, w, h = self.scene_box
        cr.save()
        rounded_rect(cr, x, y, w, h, 8)
        cr.clip()
        self.draw_stars(cr, x, y, w, h)
        cr.translate(x + w / 2, y + h / 2)
        cr.scale(h / 74, h / 74)
        (self.draw_blackhole if self.cfg["scene"] == "blackhole" else self.draw_solar)(cr, 0, 0)
        cr.restore()

    def draw_icon(self, cr):
        """The same black hole or solar system, as a small icon next to the time."""
        x, y, w, h = self.icon_box
        black = self.cfg["scene"] == "blackhole"
        cr.save()
        rounded_rect(cr, x, y, w, h, 7)
        cr.clip()
        self.draw_stars(cr, x, y, w, h)
        cr.translate(x + w / 2, y + h / 2)
        cr.scale(0.42 if black else 0.30, 0.42 if black else 0.30)
        (self.draw_blackhole if black else self.draw_solar)(cr, 0, 0, small=True)
        cr.restore()

    def draw_line(self, cr):
        """A thin moving line. Colour shows how the system feels, speed shows how hard it is working."""
        x, y, w, h = self.strip_box
        color, load, style = self.status_color(), self.load_view, self.cfg["line"]
        mid = y + h / 2
        cr.set_source_rgba(1, 1, 1, 0.07)
        cr.set_line_width(1)
        cr.move_to(x, mid + 0.5)
        cr.line_to(x + w, mid + 0.5)
        cr.stroke()
        cr.save()
        cr.rectangle(x, y, w, h)
        cr.clip()
        if style == "fish":
            self.draw_fish(cr, x, y, w, mid, color)
        else:
            amp = h / 2 - 1.5
            for px in range(0, int(w) + 1, 2):
                u = (px - self.fish_x) % 46 / 46
                if style == "wave":
                    py = mid + math.sin((px - self.fish_x) / 3.5) * (1.6 + 2.6 * load)
                else:
                    py = mid - amp * self.ecg(u)
                cr.line_to(x + px, py) if px else cr.move_to(x + px, py)
            trace = cairo.LinearGradient(x, 0, x + w, 0)
            trace.add_color_stop_rgba(0, *color, 0.10)
            trace.add_color_stop_rgba(1, *color, 0.95)
            cr.set_source(trace)
            cr.set_line_width(1.3)
            cr.stroke()
        cr.restore()

    ECG = ((0, 0), (0.30, 0), (0.36, -0.25), (0.42, 0), (0.47, 0.12), (0.52, 1.0), (0.58, -0.9), (0.63, 0), (0.80, 0),
           (0.86, 0.3), (0.92, 0), (1, 0))

    def ecg(self, u):
        for (u1, v1), (u2, v2) in zip(self.ECG, self.ECG[1:]):
            if u1 <= u <= u2:
                return v1 + (v2 - v1) * (u - u1) / (u2 - u1) if u2 > u1 else v2
        return 0.0

    def draw_fish(self, cr, x, y, w, mid, color):
        pos = x - 20 + self.fish_x % (w + 40)
        trail = cairo.LinearGradient(pos - 28, 0, pos - 6, 0)
        trail.add_color_stop_rgba(0, *color, 0)
        trail.add_color_stop_rgba(1, *color, 0.5)
        cr.set_source(trail)
        cr.rectangle(pos - 28, mid - 0.8, 22, 1.6)
        cr.fill()
        wiggle = math.sin(self.fish_phase)
        cr.save()
        cr.translate(pos, mid)
        cr.move_to(-4, 0)  # tail
        cr.line_to(-10, -3.4 + wiggle * 1.6)
        cr.line_to(-10, 3.4 + wiggle * 1.6)
        cr.close_path()
        cr.set_source_rgba(*color, 0.85)
        cr.fill()
        cr.save()
        cr.scale(6.5, 3.1)
        cr.arc(0, 0, 1, 0, 2 * math.pi)
        cr.restore()
        cr.set_source_rgba(*color, 1)
        cr.fill()
        cr.arc(3, -0.9, 0.8, 0, 2 * math.pi)  # eye
        cr.set_source_rgba(0.05, 0.07, 0.11, 0.95)
        cr.fill()
        cr.restore()

    def draw_stars(self, cr, x, y, w, h):
        for i in range(max(6, int(w * h / 420))):
            sx = x + (i * 0.618034) % 1 * w
            sy = y + (i * 0.754877) % 1 * h
            glow = 0.25 + 0.55 * abs(math.sin(self.frame / 14 + i * 2.3))
            cr.arc(sx, sy, 0.5 + (i % 3) * 0.25, 0, 2 * math.pi)
            cr.set_source_rgba(0.85, 0.9, 1, glow)
            cr.fill()

    def draw_blackhole(self, cr, cx, cy, small=False):
        """A black hole: tilted disk of hot gas, with its far side bent up and over the top."""
        hot = (1.0, 0.36, 0.30) if self.alerts else (1.0, 0.66, 0.28)
        t = self.frame * (1 + self.s.cpu / 100)
        R = 19
        bands, streaks, pieces = (3, 3, 3) if small else (6, 4, 5)

        def glow(radius, alpha):
            g = cairo.RadialGradient(cx, cy, R * 0.9, cx, cy, radius)
            g.add_color_stop_rgba(0, *hot, alpha)
            g.add_color_stop_rgba(1, *hot, 0)
            cr.set_source(g)
            cr.arc(cx, cy, radius, 0, 2 * math.pi)
            cr.fill()

        def disk(front):
            for band in range(bands):
                radius = 28 + band * 9.5
                heat = 1 - band / 6
                speed = 0.16 / (1 + band * 0.45)  # inner gas moves faster
                for n in range(streaks):
                    start = (t * speed + n * 2 * math.pi / 5 + band * 0.9) % (2 * math.pi)
                    for piece in range(pieces):  # a streak that fades towards its tail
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

    def draw_solar(self, cr, cx, cy, small=False):
        """The Sun and six planets on tilted orbits (sizes and speeds are not to scale)."""
        t = self.frame * (1 + self.s.cpu / 100)
        tilt = 0.32
        planets = ((15, 2.0, (0.72, 0.68, 0.62), 0.130), (24, 2.8, (0.95, 0.78, 0.48), 0.095),
                   (35, 3.0, (0.36, 0.66, 1.00), 0.072), (47, 2.4, (0.95, 0.45, 0.30), 0.056),
                   (66, 5.2, (0.86, 0.70, 0.52), 0.032), (88, 4.0, (0.90, 0.82, 0.60), 0.022))
        if small:
            planets = planets[:4]  # the inner planets are enough for an icon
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
        """Pick the frame rate: slower on battery or under memory strain, and none when nothing moves."""
        c = self.cfg
        scene_on = (self.kind == "full" and c["scene"] in SCENES) or self.icon_wanted()
        line_on = c["line"] != "off"
        dot_on = bool(self.alerts) if c["mini"] else True
        if self.hidden or self.screen_locked or not (scene_on or line_on or dot_on):
            ms = 0
        else:
            on_battery = bool(self.s.battery and self.s.battery[1])
            fps = 15 if line_on else (10 + self.s.cpu * 0.04) if scene_on else 6
            if c["mini"]:
                fps = 8 if line_on else 5  # the small pill moves gently
            cap = 8 if on_battery else 15
            if self.stress == 1:
                cap = 4 if scene_on else 8
            elif self.stress >= 2:
                cap = 2.5
            ms = max(60, int(1000 / min(fps, cap)) // 10 * 10)
        if ms != self.anim_ms:
            if self.anim_id:
                GLib.source_remove(self.anim_id)
            self.anim_ms = ms
            self.anim_last = time.monotonic()
            self.anim_id = GLib.timeout_add(ms, self.animate) if ms else None
            self.area.queue_draw()
        if not hasattr(self, "anim_check"):
            self.anim_check = GLib.timeout_add_seconds(3, lambda: (self.animate_setup(), True)[1])

    @safe
    def animate(self):
        now = time.monotonic()
        dt, self.anim_last = min(now - self.anim_last, 0.5), now
        self.frame += 1
        if self.hidden:
            return
        self.load_view += (self.load_smooth - self.load_view) * min(1.0, dt * 1.5)
        self.fish_x += fish_speed(self.load_view) * dt
        self.fish_phase += dt * (6 + 24 * self.load_view)
        k = self.cfg["scale"]
        ox, oy = self.card_origin()
        boxes = []
        if self.dot_pos:
            boxes.append((self.dot_pos[0] - 8, self.dot_pos[1] - 8, 16, 16))
        if self.strip_box and self.cfg["line"] != "off":
            boxes.append(self.strip_box)
        if self.kind == "full" and self.scene_box and self.cfg["scene"] in SCENES:
            boxes.append(self.scene_box)
        if self.icon_box and self.icon_wanted():
            boxes.append(self.icon_box)
        for x, y, w, h in boxes:
            self.area.queue_draw_area(int(ox + (x - 3) * k), int(oy + (y - 3) * k), int((w + 6) * k) + 1, int((h + 6) * k) + 1)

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

    def buttons(self):
        """Which buttons exist: minimize always, maximize only on the normal and full card."""
        return ("min",) if self.cfg["mini"] else ("min", "max")

    def btn_geometry(self, which="min"):
        """Centre and radius of a button, in window pixels."""
        k = self.cfg["scale"]
        ox, oy = self.card_origin()
        w, _h = self.card
        return (ox + w - (13 if which == "min" else 29) * k,
                oy + (19 if self.cfg["mini"] else 11) * k, 6 * k)

    def button_at(self, x, y):
        for which in self.buttons():
            cx, cy, r = self.btn_geometry(which)
            if abs(x - cx) <= r * 1.6 and abs(y - cy) <= r * 1.6:
                return which
        return None

    def buttons_region(self):
        cx1, cy, r = self.btn_geometry("min")
        cx2 = self.btn_geometry("max")[0]
        return int(cx2 - r * 2), int(cy - r * 2), int(cx1 - cx2 + r * 4), int(r * 4)

    def refresh_button_target(self):
        target = 1.0 if self.over_btn else 0.6 if self.hover else 0.28
        if target != self.btn_target:
            self.btn_target = target
            if self.btn_id is None:
                self.btn_id = GLib.timeout_add(30, self.fade_button)

    def fade_button(self):
        try:
            gap = self.btn_target - self.btn_alpha
            self.btn_alpha = self.btn_target if abs(gap) < 0.04 else self.btn_alpha + gap * 0.4
            self.area.queue_draw_area(*self.buttons_region())
            if self.btn_alpha == self.btn_target:
                self.btn_id = None
                return False
            return True
        except Exception:
            log.exception("error in button fade")
            self.btn_id = None
            return False

    def draw_button(self, cr):
        k = self.cfg["scale"]
        w, _h = self.card
        for which in self.buttons():
            cx, cy = w - (13 if which == "min" else 29) * k, (19 if self.cfg["mini"] else 11) * k
            r, lit = 6 * k, self.over_btn == which
            a = 1.0 if lit else self.btn_alpha
            cr.new_sub_path()
            cr.arc(cx, cy, r, 0, 2 * math.pi)
            cr.set_source_rgba(1, 1, 1, 0.05 + 0.13 * a)
            cr.fill()
            cr.set_source_rgba(0.94, 0.96, 0.99, a)
            cr.set_line_width(1.3 * k)
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            cr.set_line_join(cairo.LINE_JOIN_ROUND)
            g = r * 0.45
            if which == "min":
                cr.move_to(cx - g, cy)
                cr.line_to(cx + g, cy)
                if self.cfg["mini"]:  # "+" restores, "-" minimizes
                    cr.move_to(cx, cy - g)
                    cr.line_to(cx, cy + g)
            elif self.pinned():  # two overlapping squares: restore to the small card
                cr.rectangle(cx - g, cy - g * 0.2, g * 1.2, g * 1.2)
                cr.rectangle(cx - g * 0.2, cy - g, g * 1.2, g * 1.2)
            else:                # one square: maximize
                cr.rectangle(cx - g, cy - g, g * 2, g * 2)
            cr.stroke()

    def pinned(self):
        """True while the full card is being kept open (by the button, a setting or fc expand)."""
        return self.cfg["always_expanded"] or os.path.exists(os.path.join(RUNTIME_DIR, "expanded"))

    def toggle_maximize(self):
        if self.pinned():
            self.cfg["always_expanded"] = False
            remove_file(os.path.join(RUNTIME_DIR, "expanded"))
            self.hover, self.peek_until = False, 0
        else:
            self.cfg["always_expanded"] = True
        self.save()
        self.tick()
        self.animate_setup()

    def set_mini(self, value):
        self.cfg["mini"] = bool(value)
        self.hover = False
        self.peek_until = 0
        self.save()
        self.tick()
        self.animate_setup()
        self.refresh_button_target()

    def set_hover(self, value):
        if self.leave_id:
            GLib.source_remove(self.leave_id)
            self.leave_id = None
        if value and not self.cfg["click_through"] and not self.cfg["mini"]:
            self.hover = True
            self.tick()
        elif not value and self.hover:  # short delay so brushing the edge does not make it blink
            def left():
                self.leave_id = None
                self.hover = False
                self.tick()
                self.refresh_button_target()
                return False
            self.leave_id = GLib.timeout_add(400, left)
        self.refresh_button_target()

    def on_leave(self, *_):
        self.over_btn = None
        self.set_hover(False)

    def apply_click_through(self):
        """What can be clicked: the whole card when movable, only the small buttons otherwise."""
        if self.get_window() is None:
            return
        if self.cfg["click_through"]:
            rects = []
            for which in self.buttons():
                cx, cy, r = self.btn_geometry(which)
                rects.append((cx - r * 1.6, cy - r * 1.6, r * 3.2, r * 3.2))
        else:
            ox, oy = self.card_origin()
            rects = [(ox, oy, self.card[0], self.card[1])]
        rects = tuple((int(round(a)), int(round(b)), max(1, int(round(c))), max(1, int(round(d))))
                      for a, b, c, d in rects)
        if rects != self._region_rect:
            self._region_rect = rects
            self.input_shape_combine_region(cairo.Region([cairo.RectangleInt(*rc) for rc in rects]))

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
            which = self.button_at(event.x, event.y)
            if which == "min":
                self.set_mini(not self.cfg["mini"])
                return True
            if which == "max":
                self.toggle_maximize()
                return True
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
        over = self.button_at(event.x, event.y)
        if over != self.over_btn:
            self.over_btn = over
            self.refresh_button_target()
            self.area.queue_draw_area(*self.buttons_region())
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

        item("Restore size" if self.cfg["mini"] else "Minimize", lambda: self.set_mini(not self.cfg["mini"]))
        if not self.cfg["mini"]:
            item("Back to small card" if self.pinned() else "Maximize", self.toggle_maximize)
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

        def set_option(key):
            def setter(name):
                self.cfg[key] = name
                self.apply()
            return setter

        submenu("Line style", LINE_CHOICES, set_option("line"))
        submenu("Full-view scene", SCENE_CHOICES, set_option("scene"))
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

        for key, label in (("lighter_under_load", "Lighter animation when memory is low"), ("show_version", "Show version tag"), ("small_icon", "Animation icon on small card"), ("expand_on_spike", "Expand on a RAM spike"), ("always_expanded", "Always show full card"), ("show_seconds", "Show seconds"),
                           ("use_24h", "24-hour time"), ("show_date", "Show date"),
                           ("click_through", "Click-through"), ("locked", "Lock position")):
            sw = Gtk.Switch(active=c[key], halign=Gtk.Align.START)

            def switched(w, _p, k=key):
                put(k, w.get_active())
                self.apply_click_through()

            sw.connect("notify::active", switched)
            row(label, sw)
        for key, label, choices in (("line", "Moving line", LINE_CHOICES), ("scene", "Full-view scene", SCENE_CHOICES)):
            combo = Gtk.ComboBoxText()
            for name, text in choices:
                combo.append(name, text)
            combo.set_active_id(c[key])
            combo.connect("changed", lambda w, k=key: put(k, w.get_active_id()))
            row(label, combo)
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
    finally:
        with contextlib.suppress(Exception):
            faulthandler.disable()
            Clock.stall_log.close()


if __name__ == "__main__":
    main()
