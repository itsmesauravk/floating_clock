#!/usr/bin/env python3
"""
Floating Clock - a transparent, always-on-top, draggable desktop clock
with a compact system-monitor mode and high-usage red blink alert.

Controls:
  Left-click + drag   Move the clock (interactive mode)
  Right-click         Menu (interactive mode)

Commands:
  floating_clock.py                     Start the clock
  floating_clock.py run CMD [ARGS...]   Run a command and watch it on the clock
  floating_clock.py focus [MIN] [BRK]   Start a focus timer (default 25 + 5)
  floating_clock.py stop                Stop the focus timer
  floating_clock.py clear               Remove finished jobs from the clock
  floating_clock.py toggle              Switch click-through / interactive mode
  floating_clock.py settings            Open settings

By default, mouse clicks pass through the clock to windows underneath.
Settings are saved to ~/.config/floating-clock/config.json
"""
import os
import sys
import json
import time
import copy
import fcntl
import shutil
import signal
import threading
import subprocess

RUNTIME_DIR = os.path.join(
    os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/floating-clock-{os.getuid()}",
    "floating-clock",
)
JOBS_DIR = os.path.join(RUNTIME_DIR, "jobs")
FOCUS_FILE = os.path.join(RUNTIME_DIR, "focus.json")
PID_FILE = os.path.join(RUNTIME_DIR, "clock.pid")
USAGE = __doc__[__doc__.index("Commands:"):]


def read_json(path):
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def write_json(path, data):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def remove_file(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def fmt_duration(seconds):
    m, s = divmod(max(0, int(seconds)), 60)
    h, m = divmod(m, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def notify(title, body=""):
    if shutil.which("notify-send"):
        subprocess.Popen(["notify-send", "--app-name=Floating Clock", title, body])


def job_label(cmd):
    """Short name for a command, e.g. 'python train.py'."""
    words = [os.path.basename(cmd[0])]
    words += [os.path.basename(a) for a in cmd[1:] if not a.startswith("-")][:1]
    return " ".join(words)[:28]


def run_job(cmd):
    """Run a command in this terminal and publish its status for the clock."""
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

    # Python handlers (unlike SIG_IGN) are reset to default in the child.
    for sig in (signal.SIGINT, signal.SIGQUIT, signal.SIGUSR1, signal.SIGUSR2):
        signal.signal(sig, lambda *_: None)
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, forward)

    write_json(path, job)
    try:
        child = subprocess.Popen(cmd)
        code = child.wait()
    except OSError as e:
        print(f"floating-clock: cannot run {cmd[0]}: {e.strerror}", file=sys.stderr)
        code = 127
    code = 128 - code if code < 0 else code
    job.update(end=time.time(), code=code)
    write_json(path, job)
    notify(("Finished: " if code == 0 else f"Failed ({code}): ") + job["name"],
           "Took " + fmt_duration(job["end"] - job["start"]))
    return code


def start_focus(minutes=25.0, rest=5.0):
    write_json(FOCUS_FILE, {"phase": "focus", "end": time.time() + minutes * 60, "break": rest})


def clear_jobs():
    try:
        names = os.listdir(JOBS_DIR)
    except FileNotFoundError:
        return
    for name in names:
        path = os.path.join(JOBS_DIR, name)
        job = read_json(path)
        if job and (job.get("end") or not os.path.exists(f"/proc/{job.get('pid')}")):
            remove_file(path)


def signal_clock(signum):
    """Send a signal to the running clock, if there is one."""
    try:
        with open(PID_FILE) as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.kill(int(f.read()), signum)
                return 0
    except (OSError, ValueError):
        pass
    print("Floating Clock is not running.", file=sys.stderr)
    return 1


def handle_command(args):
    cmd, rest = args[0], args[1:]
    if cmd == "run":
        return run_job(rest)
    if cmd == "focus":
        try:
            start_focus(*[float(a) for a in rest[:2]])
        except ValueError:
            print(USAGE)
            return 2
        return 0
    if cmd == "stop":
        remove_file(FOCUS_FILE)
        return 0
    if cmd == "clear":
        clear_jobs()
        return 0
    if cmd == "toggle":
        return signal_clock(signal.SIGUSR1)
    if cmd == "settings":
        return signal_clock(signal.SIGUSR2)
    print(USAGE)
    return 0 if cmd in ("-h", "--help") else 2


# Commands are handled before GTK is imported, so they also work inside a venv.
if __name__ == "__main__" and len(sys.argv) > 1:
    sys.exit(handle_command(sys.argv[1:]))

# GNOME on Wayland does not let normal windows stay "always on top" or position
# themselves. Running through XWayland makes both work reliably.
os.environ["GDK_BACKEND"] = "x11"

import gi  # noqa: E402

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Gtk, Gdk, GLib, Pango, PangoCairo  # noqa: E402
import cairo  # noqa: E402
import math  # noqa: E402
from datetime import datetime  # noqa: E402

CONFIG_DIR = os.path.expanduser("~/.config/floating-clock")
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")
AUTOSTART_FILE = os.path.expanduser("~/.config/autostart/floating-clock.desktop")

DEFAULTS = {
    "mode": "phenix",  # "clock" or "phenix"
    "use_24h": True,
    "show_seconds": False,
    "show_date": True,
    "date_format": "%A · %d %b %Y",
    "font": "Sans Bold 44",
    "clock_scale": 0.28,
    "date_scale": 0.28,
    "text_color": [0.95, 0.98, 1.0, 1.0],
    "date_color": [0.66, 0.76, 0.88, 1.0],
    "accent_color": [0.22, 0.74, 0.97, 0.95],
    "alert_color": [0.95, 0.22, 0.26, 1.0],
    "alert_threshold": 85,
    "gpu_temp_alert": 85,
    "ok_color": [0.30, 0.85, 0.48, 1.0],
    "job_keep_minutes": 10,
    "bg_color": [0.03, 0.05, 0.08, 0.52],
    "radius": 14,
    "padding": 14,
    "shadow": True,
    "locked": False,
    "click_through": True,
    "x": None,
    "y": None,
}


def load_config():
    cfg = copy.deepcopy(DEFAULTS)
    try:
        with open(CONFIG_FILE) as f:
            data = json.load(f)
            if isinstance(data, dict):
                cfg.update(data)
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    for k, v in DEFAULTS.items():
        if isinstance(v, list) and (not isinstance(cfg.get(k), list) or len(cfg[k]) != 4):
            cfg[k] = list(v)
    return cfg


def save_config(cfg):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    with open(CONFIG_FILE, "w") as f:
        json.dump(cfg, f, indent=2)


def rgba_to_list(rgba):
    return [rgba.red, rgba.green, rgba.blue, rgba.alpha]


def list_to_rgba(c):
    return Gdk.RGBA(*c)


def rounded_rect(cr, x, y, w, h, r):
    r = max(0, min(r, w / 2, h / 2))
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


class SystemMonitor:
    """Lightweight Linux CPU, RAM, and Swap reader using /proc."""

    def __init__(self):
        self._prev_cpu = self._read_cpu_totals()
        self.cpu_pct = 0
        self.mem_pct = 0
        self.swap_pct = 0

    @staticmethod
    def _read_cpu_totals():
        try:
            with open("/proc/stat") as f:
                parts = f.readline().split()
            if len(parts) < 5 or parts[0] != "cpu":
                return None
            vals = [int(x) for x in parts[1:]]
            idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
            total = sum(vals)
            return total, idle
        except (OSError, ValueError):
            return None

    @staticmethod
    def _read_memory_metrics():
        mem = {}
        try:
            with open("/proc/meminfo") as f:
                for line in f:
                    if line.startswith(("MemTotal:", "MemAvailable:", "SwapTotal:", "SwapFree:")):
                        k, v = line.split(":", 1)
                        mem[k] = int(v.strip().split()[0])

            mem_total = mem.get("MemTotal", 0)
            mem_avail = mem.get("MemAvailable", 0)
            mem_pct = (
                max(0, min(100, int(round(((mem_total - mem_avail) / mem_total) * 100))))
                if mem_total > 0
                else 0
            )

            swap_total = mem.get("SwapTotal", 0)
            swap_free = mem.get("SwapFree", 0)
            swap_pct = (
                max(0, min(100, int(round(((swap_total - swap_free) / swap_total) * 100))))
                if swap_total > 0
                else 0
            )
            return mem_pct, swap_pct
        except (OSError, ValueError):
            return 0, 0

    def sample(self):
        cur = self._read_cpu_totals()
        if cur and self._prev_cpu:
            dt = cur[0] - self._prev_cpu[0]
            didle = cur[1] - self._prev_cpu[1]
            if dt > 0:
                self.cpu_pct = max(0, min(100, int(round(((dt - didle) / dt) * 100))))
        if cur:
            self._prev_cpu = cur
        self.mem_pct, self.swap_pct = self._read_memory_metrics()
        return self.format_metrics()

    def is_high(self, threshold):
        return (
            self.cpu_pct >= threshold
            or self.mem_pct >= threshold
            or self.swap_pct >= threshold
        )

    def format_metrics(self):
        return f"CPU {self.cpu_pct:02d}% · RAM {self.mem_pct:02d}% · SWAP {self.swap_pct:02d}%"


class GpuMonitor:
    """Reads NVIDIA stats with nvidia-smi in a background thread."""

    QUERY = ["nvidia-smi",
             "--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu",
             "--format=csv,noheader,nounits"]

    def __init__(self):
        self.stats = None  # (util %, used MiB, total MiB, temp C)
        self.available = shutil.which("nvidia-smi") is not None
        self._busy = False

    def sample(self):
        if self.available and not self._busy:
            self._busy = True
            threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        try:
            out = subprocess.run(self.QUERY, capture_output=True, text=True, timeout=10, check=True).stdout
            rows = [[float(v) for v in line.split(",")] for line in out.strip().splitlines()]
            # Several GPUs: busiest, total memory, hottest.
            self.stats = (max(r[0] for r in rows), sum(r[1] for r in rows),
                          sum(r[2] for r in rows), max(r[3] for r in rows))
        except (OSError, ValueError, IndexError, subprocess.SubprocessError):
            self.stats = None
        finally:
            self._busy = False

    def format_metrics(self):
        if not self.stats:
            return "GPU n/a"
        util, used, total, temp = self.stats
        return f"GPU {util:02.0f}% · VRAM {used / 1024:.1f}/{total / 1024:.0f}G · {temp:.0f}°C"


def top_memory_process():
    """Return (name, GiB) of the process using the most resident memory."""
    best_pages, best_pid = 0, None
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            with open(f"/proc/{pid}/statm") as f:
                pages = int(f.read().split()[1])
        except (OSError, ValueError, IndexError):
            continue
        if pages > best_pages:
            best_pages, best_pid = pages, pid
    if best_pid is None:
        return None
    try:
        with open(f"/proc/{best_pid}/cmdline", "rb") as f:
            args = [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
    except OSError:
        return None
    if not args:
        return None
    name = os.path.basename(args[0])
    if name.startswith("python"):
        name = job_label(args)
    return name[:28], best_pages * os.sysconf("SC_PAGE_SIZE") / 1024 ** 3


class ClockWindow(Gtk.Window):
    def __init__(self):
        super().__init__(type=Gtk.WindowType.TOPLEVEL)
        self.cfg = load_config()
        self.sysmon = SystemMonitor()
        self.sysmon.sample()
        self.gpu = GpuMonitor()
        self.gpu.sample()
        self.top_proc = None
        self._last_state = None
        self._save_pos_id = None
        self._blink_on = True

        self.set_title("Floating Clock")
        self.set_decorated(False)
        self.set_resizable(False)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.set_keep_above(True)
        self.set_app_paintable(True)
        self.set_type_hint(Gdk.WindowTypeHint.UTILITY)
        self.stick()

        screen = self.get_screen()
        visual = screen.get_rgba_visual()
        if visual is not None:
            self.set_visual(visual)

        self.area = Gtk.DrawingArea()
        self.area.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK)
        self.area.connect("draw", self.on_draw)
        self.area.connect("button-press-event", self.on_press)
        self.area.connect("button-release-event", self.on_release)
        self.add(self.area)

        self.connect("destroy", Gtk.main_quit)
        self.connect("configure-event", self.on_configure)

        signal.signal(signal.SIGUSR1, lambda *_: GLib.idle_add(self.toggle_click_through))
        signal.signal(signal.SIGUSR2, lambda *_: GLib.idle_add(self.open_settings))

        self.refresh_size()
        self.show_all()
        self.apply_click_through()
        if self.cfg["x"] is not None and self.cfg["y"] is not None:
            self.move(int(self.cfg["x"]), int(self.cfg["y"]))
        else:
            self.set_position(Gtk.WindowPosition.CENTER)

        self.set_keep_above(True)
        GLib.timeout_add(250, self.tick)
        GLib.timeout_add(2000, self.poll_sysmon)
        GLib.timeout_add(500, self.blink_tick)

    def is_phenix(self):
        return self.cfg.get("mode") == "phenix"

    def is_gpu_hot(self):
        stats = self.gpu.stats
        return bool(stats) and stats[3] >= int(self.cfg.get("gpu_temp_alert", 85))

    def is_alert_active(self):
        if not self.is_phenix():
            return False
        # Busy GPU / full VRAM is normal while training, so only heat alerts.
        threshold = int(self.cfg.get("alert_threshold", 85))
        return self.sysmon.is_high(threshold) or self.is_gpu_hot()

    def blink_tick(self):
        if self.is_alert_active():
            self._blink_on = not self._blink_on
            self.area.queue_draw()
        else:
            if not self._blink_on:
                self._blink_on = True
                self.area.queue_draw()
        return True

    def poll_sysmon(self):
        if self.is_phenix():
            self.sysmon.sample()
            self.gpu.sample()
            high = self.sysmon.mem_pct >= int(self.cfg.get("alert_threshold", 85))
            self.top_proc = top_memory_process() if high else None
            self.tick()
        return True

    def time_text(self):
        now = datetime.now()
        c = self.cfg
        if c["use_24h"]:
            fmt = "%H:%M:%S" if c["show_seconds"] else "%H:%M"
        else:
            fmt = "%-I:%M:%S %p" if c["show_seconds"] else "%-I:%M %p"
        date_str = now.strftime(c["date_format"]) if c["show_date"] else ""
        return now.strftime(fmt), date_str

    def metric_lines(self):
        if not self.is_phenix():
            return []
        accent = self.cfg["accent_color"]
        alert_col = self.cfg["alert_color"]
        blink = alert_col if self._blink_on else [*alert_col[:3], 0.25]
        high = self.sysmon.is_high(int(self.cfg.get("alert_threshold", 85)))
        lines = [(self.sysmon.format_metrics(), blink if high else accent)]
        if self.gpu.available:
            lines.append((self.gpu.format_metrics(), blink if self.is_gpu_hot() else accent))
        if self.top_proc:
            name, gib = self.top_proc
            lines.append((f"Top RAM: {name} {gib:.1f}G", alert_col))
        return lines

    def job_lines(self):
        try:
            names = os.listdir(JOBS_DIR)
        except FileNotFoundError:
            return []
        now = time.time()
        keep = self.cfg.get("job_keep_minutes", 10) * 60
        jobs = []
        for name in names:
            if not name.endswith(".json"):
                continue
            path = os.path.join(JOBS_DIR, name)
            job = read_json(path)
            if not job:
                continue
            if job.get("end") is None and not os.path.exists(f"/proc/{job['pid']}"):
                job.update(end=now, code=-1)  # wrapper was killed
                write_json(path, job)
            if job.get("end") is not None and now - job["end"] > keep:
                remove_file(path)
                continue
            jobs.append(job)
        jobs.sort(key=lambda j: j["start"], reverse=True)

        lines = []
        for job in jobs[:3]:
            if job["end"] is None:
                lines.append((f"▶ {job['name']}  {fmt_duration(now - job['start'])}", self.cfg["text_color"]))
            else:
                ok = job["code"] == 0
                lines.append((f"{'✓' if ok else '✗'} {job['name']}  {fmt_duration(job['end'] - job['start'])}",
                              self.cfg["ok_color"] if ok else self.cfg["alert_color"]))
        if len(jobs) > 3:
            lines.append((f"+{len(jobs) - 3} more", self.cfg["date_color"]))
        return lines

    def focus_lines(self):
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
            return [("Timer done", self.cfg["ok_color"])]
        label, color = (("🍅 Focus", self.cfg["accent_color"]) if state["phase"] == "focus"
                        else ("☕ Break", self.cfg["ok_color"]))
        return [(f"{label}  {fmt_duration(state['end'] - now)}", color)]

    def make_layouts(self):
        """Return (layout, color, gap_above, divider_above) for every line."""
        t, d = self.time_text()
        c = self.cfg
        base_font = Pango.FontDescription(c["font"])
        base_size = base_font.get_size() or 12 * Pango.SCALE

        def layout(text, font, scale):
            font.set_size(max(1, int(base_size * scale)))
            lay = self.area.create_pango_layout(text)
            lay.set_font_description(font)
            return lay

        clock_scale = c.get("clock_scale", c["date_scale"])
        items = [(layout(t, base_font.copy(), clock_scale), c["text_color"], 0, False)]
        if d:
            dfont = base_font.copy()
            dfont.set_weight(Pango.Weight.NORMAL)
            items.append((layout(d, dfont, c["date_scale"]), c["date_color"], 4, False))

        for group in (self.metric_lines(), self.job_lines() + self.focus_lines()):
            for i, (text, color) in enumerate(group):
                lay = layout(text, Pango.FontDescription("Monospace Bold"), 0.21)
                items.append((lay, color, 8 if i == 0 else 2, i == 0))
        return items

    def measure(self):
        w = h = 0
        for lay, _color, gap, _div in self.make_layouts():
            lw, lh = lay.get_pixel_size()
            w = max(w, lw)
            h += lh + gap
        pad = self.cfg["padding"]
        return int(w + pad * 2), int(h + pad * 2)

    def refresh_size(self):
        w, h = self.measure()
        self.area.set_size_request(w, h)
        self.resize(1, 1)

    def tick(self):
        key = (
            tuple((lay.get_text(), tuple(color)) for lay, color, _g, _d in self.make_layouts()),
            self.cfg["font"],
            self.cfg.get("clock_scale"),
            self.cfg["date_scale"],
            self.cfg["padding"],
        )
        if key != self._last_state:
            self._last_state = key
            self.refresh_size()
            self.area.queue_draw()
        return True

    def apply_settings(self):
        self._last_state = None
        self.tick()
        save_config(self.cfg)

    def apply_click_through(self):
        # An empty input region sends clicks to the window underneath.
        region = cairo.Region() if self.cfg.get("click_through", True) else None
        self.input_shape_combine_region(region)

    def toggle_click_through(self):
        self.cfg["click_through"] = not self.cfg.get("click_through", True)
        self.apply_click_through()
        save_config(self.cfg)
        print("Floating Clock: " + ("click-through enabled" if self.cfg["click_through"] else "interactive mode enabled"), flush=True)
        return False

    def toggle_mode(self):
        self.cfg["mode"] = "clock" if self.is_phenix() else "phenix"
        self.apply_settings()

    def on_draw(self, widget, cr):
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)

        alloc = widget.get_allocation()
        W, H = alloc.width, alloc.height
        c = self.cfg
        pad = c["padding"]
        alert_col = c["alert_color"]
        alert = self.is_alert_active()

        # Base card background (subtle red tint pulse when alert is active)
        rounded_rect(cr, 0, 0, W, H, c["radius"])
        if alert and self._blink_on:
            bg = list(c["bg_color"])
            bg[0] = min(1.0, bg[0] * 0.4 + alert_col[0] * 0.22)
            bg[1] = bg[1] * 0.4
            bg[2] = bg[2] * 0.4
            bg[3] = max(bg[3], 0.62)
            cr.set_source_rgba(*bg)
        else:
            cr.set_source_rgba(*c["bg_color"])
        cr.fill()

        items = self.make_layouts()
        total_h = sum(lay.get_pixel_size()[1] + gap for lay, _c, gap, _d in items)
        y = (H - total_h) / 2

        for lay, color, gap, divider in items:
            lw, lh = lay.get_pixel_size()
            y += gap
            if divider:
                col = alert_col if alert else c["accent_color"]
                cr.move_to(pad, y - 4)
                cr.line_to(W - pad, y - 4)
                cr.set_source_rgba(col[0], col[1], col[2], 0.45 if alert else 0.35)
                cr.set_line_width(1.0)
                cr.stroke()
            x = (W - lw) / 2
            if c["shadow"]:
                cr.move_to(x + 2, y + 2)
                cr.set_source_rgba(0, 0, 0, 0.55 * color[3])
                PangoCairo.show_layout(cr, lay)
            cr.move_to(x, y)
            cr.set_source_rgba(*color)
            PangoCairo.show_layout(cr, lay)
            y += lh

        return False

    def on_press(self, widget, event):
        if event.button == 1 and not self.cfg["locked"]:
            self.begin_move_drag(1, int(event.x_root), int(event.y_root), event.time)
            return True
        if event.button == 3:
            self.show_menu(event)
            return True
        return False

    def on_release(self, widget, event):
        self.remember_position()
        return False

    def on_configure(self, widget, event):
        if self._save_pos_id:
            GLib.source_remove(self._save_pos_id)
        self._save_pos_id = GLib.timeout_add(500, self.remember_position)
        return False

    def remember_position(self):
        self._save_pos_id = None
        x, y = self.get_position()
        if (x, y) != (self.cfg["x"], self.cfg["y"]):
            self.cfg["x"], self.cfg["y"] = x, y
            save_config(self.cfg)
        return False

    def show_menu(self, event):
        menu = Gtk.Menu()

        item = Gtk.MenuItem(label="Settings…")
        item.connect("activate", lambda *_: self.open_settings())
        menu.append(item)

        mode_item = Gtk.CheckMenuItem(label="Phenix system-monitor mode")
        mode_item.set_active(self.is_phenix())
        mode_item.connect("toggled", lambda *_: self.toggle_mode())
        menu.append(mode_item)

        for label, action in (
            ("Start focus timer (25 + 5)", start_focus),
            ("Stop focus timer", lambda: remove_file(FOCUS_FILE)),
            ("Clear finished jobs", clear_jobs),
        ):
            entry = Gtk.MenuItem(label=label)
            entry.connect("activate", lambda _m, fn=action: (fn(), self.tick()))
            menu.append(entry)

        menu.append(Gtk.SeparatorMenuItem())

        def add_check(label, key):
            mi = Gtk.CheckMenuItem(label=label)
            mi.set_active(self.cfg[key])

            def toggled(m):
                self.cfg[key] = m.get_active()
                self.apply_settings()
                if key == "click_through":
                    self.apply_click_through()

            mi.connect("toggled", toggled)
            menu.append(mi)

        add_check("24-hour format", "use_24h")
        add_check("Show seconds", "show_seconds")
        add_check("Show date", "show_date")
        add_check("Text shadow", "shadow")
        add_check("Lock position", "locked")
        add_check("Click-through (mouse passes behind)", "click_through")

        auto = Gtk.CheckMenuItem(label="Start at login")
        auto.set_active(os.path.exists(AUTOSTART_FILE))
        auto.connect("toggled", lambda m: self.set_autostart(m.get_active()))
        menu.append(auto)

        menu.append(Gtk.SeparatorMenuItem())
        quit_item = Gtk.MenuItem(label="Quit")
        quit_item.connect("activate", lambda *_: Gtk.main_quit())
        menu.append(quit_item)

        menu.show_all()
        menu.popup_at_pointer(event)

    def set_autostart(self, enable):
        if enable:
            os.makedirs(os.path.dirname(AUTOSTART_FILE), exist_ok=True)
            script = os.path.abspath(__file__)
            with open(AUTOSTART_FILE, "w") as f:
                f.write(
                    "[Desktop Entry]\nType=Application\nName=Floating Clock\n"
                    f'Exec=/usr/bin/python3 "{script}"\nX-GNOME-Autostart-enabled=true\n'
                )
        else:
            try:
                os.remove(AUTOSTART_FILE)
            except FileNotFoundError:
                pass

    def open_settings(self):
        dlg = Gtk.Dialog(title="Clock Settings", transient_for=None, modal=False)
        dlg.set_keep_above(True)
        dlg.add_button("Close", Gtk.ResponseType.CLOSE)
        grid = Gtk.Grid(column_spacing=12, row_spacing=10, margin=16)
        dlg.get_content_area().add(grid)
        c = self.cfg

        def row(i, text, widget):
            lbl = Gtk.Label(label=text, xalign=0)
            grid.attach(lbl, 0, i, 1, 1)
            grid.attach(widget, 1, i, 1, 1)

        mode_cb = Gtk.ComboBoxText()
        mode_cb.append("phenix", "Phenix (Clock + System Monitor)")
        mode_cb.append("clock", "Classic Clock")
        mode_cb.set_active_id(c.get("mode", "phenix"))
        mode_cb.connect("changed", lambda b: (c.__setitem__("mode", b.get_active_id()), self.apply_settings()))
        row(0, "Layout mode", mode_cb)

        fb = Gtk.FontButton()
        fb.set_font(c["font"])
        fb.set_use_font(True)
        fb.connect("font-set", lambda b: (c.__setitem__("font", b.get_font()), self.apply_settings()))
        row(1, "Base font", fb)

        tc = Gtk.ColorButton()
        tc.set_use_alpha(True)
        tc.set_rgba(list_to_rgba(c["text_color"]))
        tc.connect("color-set", lambda b: (c.__setitem__("text_color", rgba_to_list(b.get_rgba())), self.apply_settings()))
        row(2, "Text color", tc)

        ac = Gtk.ColorButton()
        ac.set_use_alpha(True)
        ac.set_rgba(list_to_rgba(c["accent_color"]))
        ac.connect("color-set", lambda b: (c.__setitem__("accent_color", rgba_to_list(b.get_rgba())), self.apply_settings()))
        row(3, "Accent color", ac)

        thr = Gtk.SpinButton.new_with_range(10, 100, 1)
        thr.set_value(c.get("alert_threshold", 85))
        thr.connect("value-changed", lambda s: (c.__setitem__("alert_threshold", int(s.get_value())), self.apply_settings()))
        row(4, "Alert threshold %", thr)

        bc = Gtk.ColorButton()
        bc.set_use_alpha(True)
        bc.set_rgba(list_to_rgba(c["bg_color"]))
        bc.connect("color-set", lambda b: (c.__setitem__("bg_color", rgba_to_list(b.get_rgba())), self.apply_settings()))
        row(5, "Background (alpha = transparency)", bc)

        op = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
        op.set_value(c["bg_color"][3] * 100)
        op.set_size_request(200, -1)

        def op_changed(s):
            c["bg_color"][3] = s.get_value() / 100.0
            bc.set_rgba(list_to_rgba(c["bg_color"]))
            self.apply_settings()

        op.connect("value-changed", op_changed)
        row(6, "Background opacity %", op)

        rad = Gtk.SpinButton.new_with_range(0, 200, 1)
        rad.set_value(c["radius"])
        rad.connect("value-changed", lambda s: (c.__setitem__("radius", s.get_value()), self.apply_settings()))
        row(7, "Corner radius", rad)

        pad = Gtk.SpinButton.new_with_range(0, 200, 1)
        pad.set_value(c["padding"])
        pad.connect("value-changed", lambda s: (c.__setitem__("padding", int(s.get_value())), self.apply_settings()))
        row(8, "Padding", pad)

        cs = Gtk.SpinButton.new_with_range(0.1, 1.0, 0.05)
        cs.set_digits(2)
        cs.set_value(c.get("clock_scale", c["date_scale"]))
        cs.connect("value-changed", lambda s: (c.__setitem__("clock_scale", s.get_value()), self.apply_settings()))
        row(9, "Clock size (relative)", cs)

        ds = Gtk.SpinButton.new_with_range(0.1, 1.0, 0.05)
        ds.set_digits(2)
        ds.set_value(c["date_scale"])
        ds.connect("value-changed", lambda s: (c.__setitem__("date_scale", s.get_value()), self.apply_settings()))
        row(10, "Date size (relative)", ds)

        de = Gtk.Entry()
        de.set_text(c["date_format"])
        de.set_tooltip_text("strftime format, e.g. %A · %d %b %Y  |  %Y-%m-%d")

        def de_changed(e):
            try:
                datetime.now().strftime(e.get_text())
            except ValueError:
                return
            c["date_format"] = e.get_text()
            self.apply_settings()

        de.connect("changed", de_changed)
        row(11, "Date format", de)

        reset = Gtk.Button(label="Reset to defaults")

        def do_reset(_b):
            x, y = c["x"], c["y"]
            c.clear()
            c.update(copy.deepcopy(DEFAULTS))
            c["x"], c["y"] = x, y
            self.apply_settings()
            dlg.destroy()

        reset.connect("clicked", do_reset)
        grid.attach(reset, 0, 12, 2, 1)

        dlg.connect("response", lambda d, r: d.destroy())
        dlg.show_all()


def main():
    os.makedirs(RUNTIME_DIR, mode=0o700, exist_ok=True)
    lock = open(PID_FILE, "a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("Floating Clock is already running.", file=sys.stderr)
        return
    lock.truncate(0)
    lock.write(str(os.getpid()))
    lock.flush()
    win = ClockWindow()
    win.show()
    Gtk.main()


if __name__ == "__main__":
    main()
