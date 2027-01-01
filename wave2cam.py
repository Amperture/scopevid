#!/usr/bin/env python3
"""Render a Rigol DS1000Z's raw waveforms as a live video feed.

Instead of screenshots, this reads the 1200 on-screen sample points per channel
(:WAV:DATA? in NORMal mode, ~16 new acquisitions/s for one channel) and draws
its own display: grid, phosphor-style traces and readouts. Scope features are
re-checked once a second; while a serial decoder's event table is on, its
packets are read (~1/s) and drawn under the plot. Output goes to a
v4l2loopback device for OBS, or to a video file with --record.
"""

import argparse
import multiprocessing as mp
import queue
import socket
import subprocess
import sys
import time

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

W, H = 1280, 720
PX, PY, PW = 40, 60, 1200  # plot area: 12 x 8 divisions
PH_FULL, PH_WITH_TABLE = 600, 400  # plot height without / with a decode table
DIV_X = PW / 12
TABLE_PERIOD_S = 1.0  # an event-table read costs ~0.35 s of scope time while running
COUNTS_PER_DIV = 25  # NORM-mode BYTE data: 8 divisions span 200 counts around 127
GHOST_LEVEL = 0.55  # brightness a superseded trace starts fading from
COLORS = {1: (255, 225, 30), 2: (40, 225, 255), 3: (255, 70, 200), 4: (60, 130, 255)}
# The scope silently drops a query sent too soon after a setting. Measured safe delays:
SET_SETTLE_S = 0.5  # general settings (0.2 s fails while a decoder is running)
SOURCE_SETTLE_S = 0.08  # :WAV:SOUR switch, decoders off (60 ms works)
SOURCE_SETTLE_DECODE_S = 0.35  # :WAV:SOUR switch while a decoder is on (0.15 s fails, 0.3 s works)
FONT_DIR = "/usr/share/fonts/TTF/"


def font(size, bold=False):
    try:
        return ImageFont.truetype(FONT_DIR + ("JetBrainsMono-Bold.ttf" if bold else "JetBrainsMono-Medium.ttf"), size)
    except OSError:
        return ImageFont.load_default(size)


def si(value, unit):
    if value == 0:
        return f"0 {unit}"
    for factor, prefix in ((1, ""), (1e-3, "m"), (1e-6, "µ"), (1e-9, "n")):
        if abs(value) >= factor or factor == 1e-9:
            return f"{value / factor:.3g} {prefix}{unit}"
    return f"0 {unit}"


class Scope:
    def __init__(self, host, port):
        self.sock = socket.create_connection((host, port), timeout=3)
        self.last = None  # last command sent, for error reports
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.f = self.sock.makefile("rb")

    def send(self, cmd, settle=SET_SETTLE_S):
        self.last = cmd
        self.sock.sendall(cmd.encode() + b"\n")
        time.sleep(settle)

    def query(self, cmd):
        self.last = cmd
        self.sock.sendall(cmd.encode() + b"\n")
        line = self.f.readline()
        if not line:
            raise ConnectionError("scope closed connection")
        return line.strip().decode()

    def block(self, cmd):
        """IEEE 488.2 block query. Returns None when the scope answers with the
        plain-text 'command error' it sends when it is busy."""
        self.last = cmd
        self.sock.sendall(cmd.encode() + b"\n")
        first = self.f.read(1)
        if first != b"#":
            line = (first + self.f.readline()).strip()
            if line == b"command error":
                return None
            raise ValueError(f"{cmd}: unexpected reply {line[:40]!r}")
        data = self.f.read(int(self.f.read(int(self.f.read(1)))))
        self.f.readline()
        return data

    def settings(self):
        chans = {}
        for ch in (1, 2, 3, 4):
            if self.query(f":CHAN{ch}:DISP?") == "1":
                chans[ch] = {"scale": float(self.query(f":CHAN{ch}:SCAL?")),
                             "offset": float(self.query(f":CHAN{ch}:OFFS?"))}
        decoders = [n for n in (1, 2) if self.query(f":DEC{n}:DISP?") == "1"]
        tables = [n for n in decoders if self.query(f":ETAB{n}:DISP?") == "1"]
        return {
            "chans": chans,
            "decoding": bool(decoders),
            "tables": tables,
            "timebase": float(self.query(":TIM:MAIN:SCAL?")),
            "status": self.query(":TRIG:STAT?"),
            "trig_src": self.query(":TRIG:EDG:SOUR?"),
            "trig_slope": self.query(":TRIG:EDG:SLOP?"),
            "trig_level": float(self.query(":TRIG:EDG:LEV?")),
        }

    def close(self):
        self.sock.close()


def acquire(host, port, out, stop):
    """Child process: talk to the scope and push ('settings'|'trace'|'table', ...)
    messages to `out`. Scope I/O runs in its own process because sharing the GIL
    with the renderer made the scope drop queries (measured, cause unknown)."""
    scope = None
    while not stop.is_set():
        try:
            scope = Scope(host, port)
            scope.send(":WAV:MODE NORM")
            scope.send(":WAV:FORM BYTE")
            print(f"connected to {host}", file=sys.stderr)
            source, next_settings, next_table = None, 0.0, 0.0
            settings, last = None, {}
            while not stop.is_set():
                if time.monotonic() >= next_settings:
                    settings = scope.settings()
                    out.put(("settings", settings))
                    next_settings = time.monotonic() + 1
                if settings["tables"] and time.monotonic() >= next_table:
                    for n in settings["tables"]:
                        body = scope.block(f":ETAB{n}:DATA?")
                        if body is not None:
                            out.put(("table", n, parse_event_table(body)))
                    next_table = time.monotonic() + TABLE_PERIOD_S
                chans = list(settings["chans"])
                if not chans:
                    stop.wait(0.2)
                    continue
                for ch in chans:
                    if source != ch:
                        scope.send(f":WAV:SOUR CHAN{ch}",
                                   SOURCE_SETTLE_DECODE_S if settings["decoding"] else SOURCE_SETTLE_S)
                        source = ch
                    data = scope.block(":WAV:DATA?")
                    if data is not None and data != last.get(ch):
                        last[ch] = data
                        out.put(("trace", ch, data))
                if len(chans) == 1:
                    stop.wait(0.02)  # the scope only refreshes every ~60 ms
        except (OSError, ValueError) as e:
            last = scope.last if scope else None
            print(f"scope error after {last!r}: {e}; reconnecting", file=sys.stderr)
            if scope:
                scope.close()
            stop.wait(0.5)


def parse_event_table(body):
    """'Decoder1,I2C,\r\nTime,W/R,...,\r\n<rows>' -> {protocol, columns, rows}."""
    lines = [line.rstrip(",").split(",") for line in body.decode(errors="replace").split("\r\n") if line.strip()]
    if len(lines) < 2:
        return {"protocol": "?", "columns": [], "rows": []}
    return {"protocol": lines[0][1] if len(lines[0]) > 1 else "?", "columns": lines[1], "rows": lines[2:]}


class Renderer:
    def __init__(self, decay):
        self.decay = decay
        self.current = {}  # latest acquisition per channel, held at full brightness
        self.ghost = {}  # superseded acquisitions, fading out
        self.seen = {}
        self.f_label, self.f_big, self.f_small = font(20, True), font(22, True), font(16)
        self.f_table, self.f_table_b = font(17), font(17, True)
        self._layout(PH_FULL)

    def _layout(self, ph):
        self.ph, self.div_y = ph, ph / 8
        self.background = self._background()
        self.current, self.ghost, self.seen = {}, {}, {}

    def _background(self):
        img = Image.new("RGB", (W, H), (8, 10, 14))
        d = ImageDraw.Draw(img)
        PH, DIV_Y = self.ph, self.div_y
        d.rectangle([PX, PY, PX + PW, PY + PH], fill=(4, 6, 9))
        for i in range(13):
            x = PX + i * DIV_X
            d.line([(x, PY), (x, PY + PH)], fill=(40, 46, 56) if i % 6 else (70, 78, 92))
        for j in range(9):
            y = PY + j * DIV_Y
            d.line([(PX, y), (PX + PW, y)], fill=(40, 46, 56) if j % 4 else (70, 78, 92))
        cx, cy = PX + PW / 2, PY + PH / 2
        for k in range(12 * 5):  # minor ticks on the centre axes
            x = PX + k * DIV_X / 5
            d.line([(x, cy - 4), (x, cy + 4)], fill=(70, 78, 92))
        for k in range(8 * 5):
            y = PY + k * DIV_Y / 5
            d.line([(cx - 4, y), (cx + 4, y)], fill=(70, 78, 92))
        return np.asarray(img, dtype=np.float32)

    def _trace_layer(self, data):
        PH, DIV_Y = self.ph, self.div_y
        y = PH / 2 - (np.frombuffer(data, np.uint8).astype(np.float32) - 127) / COUNTS_PER_DIV * DIV_Y
        x = np.linspace(0, PW - 1, len(y))
        layer = Image.new("L", (PW, PH))
        ImageDraw.Draw(layer).line(list(zip(x, np.clip(y, -2, PH + 2))), fill=255, width=2, joint="curve")
        glow = layer.filter(ImageFilter.GaussianBlur(4))
        return np.maximum(np.asarray(layer, np.float32), np.asarray(glow, np.float32) * 1.6) / 255

    def frame(self, state):
        settings = state["settings"]
        traces = dict(state["traces"])
        tables = {n: state["tables"][n] for n in settings["tables"] if n in state["tables"]}
        ph = PH_WITH_TABLE if tables else PH_FULL
        if ph != self.ph:
            self._layout(ph)
        for ch in list(self.current):
            if ch not in settings["chans"]:
                del self.current[ch], self.ghost[ch]
        for ch in settings["chans"]:
            if ch in traces and traces[ch][1] != self.seen.get(ch):
                self.seen[ch] = traces[ch][1]
                old = self.current.get(ch)
                if old is not None:
                    self.ghost[ch] = np.maximum(self.ghost.get(ch, old * 0), old * GHOST_LEVEL)
                self.current[ch] = self._trace_layer(traces[ch][0])

        img = self.background.copy()
        plot = img[PY:PY + self.ph, PX:PX + PW]
        for ch, cur in self.current.items():
            ghost = self.ghost.get(ch)
            lit = cur if ghost is None else np.maximum(cur, ghost)
            plot += lit[..., None] * np.array(COLORS[ch], np.float32)
            if ghost is not None:
                ghost *= self.decay
        out = Image.fromarray(np.clip(img, 0, 255).astype(np.uint8))
        d = ImageDraw.Draw(out)
        self._overlay(d, settings, state)
        if tables:
            top = PY + self.ph + 58
            width = (PW - 16 * (len(tables) - 1)) / len(tables)
            for i, (n, table) in enumerate(sorted(tables.items())):
                self._table(d, n, table, PX + i * (width + 16), top, width, H - 8 - top)
        return out.tobytes()

    def _table(self, d, n, table, x0, y0, w, h):
        row_h, pad = 24, 10
        d.rounded_rectangle([x0, y0, x0 + w, y0 + h], 8, fill=(14, 18, 24), outline=(55, 62, 74))
        rows = table["rows"]
        d.text((x0 + pad, y0 + 16), f"DECODE {n} · {table['protocol']}", font=self.f_table_b,
               fill=(120, 230, 140), anchor="lm")
        d.text((x0 + w - pad, y0 + 16), f"{len(rows)} packet{'s' * (len(rows) != 1)}",
               font=self.f_table, fill=(110, 118, 130), anchor="rm")
        cols = table["columns"]
        if not cols:
            return
        # size every column to its content; 'Data' (or the widest column) absorbs what is left
        widths = [max([d.textlength(c, font=self.f_table_b)] +
                      [d.textlength(r[i], font=self.f_table) for r in rows if i < len(r)]) + 18
                  for i, c in enumerate(cols)]
        flex = cols.index("Data") if "Data" in cols else max(range(len(cols)), key=lambda i: widths[i])
        widths[flex] = max(60, w - 2 * pad - (sum(widths) - widths[flex]))
        y = y0 + 32
        d.rectangle([x0 + 1, y, x0 + w - 1, y + row_h], fill=(26, 32, 42))
        max_rows = int((y0 + h - y - row_h) // row_h)
        shown = rows if len(rows) <= max_rows else rows[:max_rows - 1]
        for r, cells in enumerate([cols] + shown):
            yy = y + r * row_h + row_h / 2
            xx = x0 + pad
            if r and r % 2 == 0:
                d.rectangle([x0 + 1, yy - row_h / 2, x0 + w - 1, yy + row_h / 2], fill=(19, 24, 31))
            for i, cw in enumerate(widths):
                text = cells[i] if i < len(cells) else ""
                f = self.f_table_b if r == 0 else self.f_table
                while text and d.textlength(text, font=f) > cw - 10:
                    text = text[:-2] + "…"
                d.text((xx, yy), text, font=f, anchor="lm",
                       fill=(150, 158, 170) if r == 0 else (225, 228, 232))
                xx += cw
        if len(shown) < len(rows):
            yy = y + (len(shown) + 1) * row_h + row_h / 2
            d.text((x0 + pad, yy), f"+{len(rows) - len(shown)} more", font=self.f_table, fill=(110, 118, 130), anchor="lm")
        if not rows:
            d.text((x0 + pad, y + row_h * 1.5), "no packets in this capture", font=self.f_table,
                   fill=(110, 118, 130), anchor="lm")

    def _overlay(self, d, s, state):
        PH, DIV_Y = self.ph, self.div_y
        d.text((PX, 18), "RIGOL DS1054Z", font=self.f_big, fill=(235, 235, 235))
        status_color = {"TD": (80, 220, 120), "STOP": (240, 70, 70)}.get(s["status"], (240, 180, 60))
        d.rounded_rectangle([PX + 200, 16, PX + 290, 44], 6, fill=status_color)
        d.text((PX + 245, 30), s["status"], font=self.f_label, fill=(10, 10, 10), anchor="mm")
        d.text((PX + 320, 30), f"H {si(s['timebase'], 's')}/div", font=self.f_label, fill=(235, 235, 235), anchor="lm")

        trig_ch = int(s["trig_src"][-1]) if s["trig_src"].startswith("CHAN") else None
        slope = {"POS": "↑", "NEG": "↓"}.get(s["trig_slope"], "↕")
        trig_text = f"T {s['trig_src']} {slope} {si(s['trig_level'], 'V')}"
        d.text((PX + PW, 30), trig_text, font=self.f_label, fill=COLORS.get(trig_ch, (235, 235, 235)), anchor="rm")

        x = PX
        for ch, c in s["chans"].items():
            label = f"CH{ch}  {si(c['scale'], 'V')}/div"
            w = d.textlength(label, font=self.f_label) + 24
            d.rounded_rectangle([x, PY + PH + 14, x + w, PY + PH + 46], 6, outline=COLORS[ch], width=2)
            d.text((x + 12, PY + PH + 30), label, font=self.f_label, fill=COLORS[ch], anchor="lm")
            ground = PY + PH / 2 - c["offset"] / c["scale"] * DIV_Y
            if PY <= ground <= PY + PH:
                d.polygon([(PX - 16, ground - 8), (PX - 2, ground), (PX - 16, ground + 8)], fill=COLORS[ch])
            if ch == trig_ch:
                ty = PY + PH / 2 - (s["trig_level"] + c["offset"]) / c["scale"] * DIV_Y
                if PY <= ty <= PY + PH:
                    d.polygon([(PX + PW + 16, ty - 8), (PX + PW + 2, ty), (PX + PW + 16, ty + 8)], fill=(255, 140, 0))
            x += w + 16
        d.text((PX + PW, PY + PH + 30), f"{state['acq_rate']:.1f} acq/s", font=self.f_small, fill=(110, 118, 130), anchor="rm")


def drain(inbox, state):
    """Apply every message the acquisition process has sent since the last frame."""
    while True:
        try:
            msg = inbox.get_nowait()
        except queue.Empty:
            return
        if msg[0] == "settings":
            state["settings"] = msg[1]
            for n in list(state["tables"]):
                if n not in msg[1]["tables"]:
                    del state["tables"][n]
        elif msg[0] == "table":
            state["tables"][msg[1]] = msg[2]
        elif msg[0] == "trace":
            state["seq"] += 1
            state["acquisitions"] += 1
            state["traces"][msg[1]] = (msg[2], state["seq"])


def open_output(args):
    raw = ["ffmpeg", "-loglevel", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24",
           "-s", f"{W}x{H}", "-framerate", str(args.fps), "-i", "pipe:"]
    if args.record:
        cmd = raw + ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", args.record]
    else:
        info = subprocess.run(["v4l2-ctl", "-d", args.device, "--info"], capture_output=True, text=True)
        if info.returncode != 0:
            sys.exit(f"{args.device} not found; create it with:\n"
                     f"  sudo v4l2loopback-ctl add -n 'Rigol Scope' -x 1 {args.device}")
        if "Video Output" not in info.stdout.split("Device Caps", 1)[-1]:
            sys.exit(f"{args.device} already has a writer (is scope2cam/wave2cam already running?)")
        cmd = raw + ["-f", "v4l2", "-pix_fmt", "yuv420p", args.device]
    return subprocess.Popen(cmd, stdin=subprocess.PIPE)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--host", default="192.168.1.220")
    p.add_argument("--port", type=int, default=5555)
    p.add_argument("--device", default="/dev/video10")
    p.add_argument("--record", metavar="FILE", help="write a video file instead of the device")
    p.add_argument("--seconds", type=float, help="stop after this long")
    p.add_argument("--fps", type=int, default=30)
    p.add_argument("--persistence", type=float, default=0.25,
                   help="seconds for an old trace to fade to ~10%% (0 = show only the latest)")
    args = p.parse_args()

    decay = 0.1 ** (1 / (args.persistence * args.fps)) if args.persistence > 0 else 0
    state = {"traces": {}, "tables": {}, "seq": 0, "acquisitions": 0, "acq_rate": 0.0,
             "settings": {"chans": {}, "decoding": False, "tables": [], "timebase": 0, "status": "----",
                          "trig_src": "", "trig_slope": "", "trig_level": 0}}
    stop = mp.Event()
    inbox = mp.Queue(maxsize=256)
    worker = mp.Process(target=acquire, args=(args.host, args.port, inbox, stop), daemon=True)
    worker.start()

    out = open_output(args)
    renderer = Renderer(decay)
    period, start = 1 / args.fps, time.monotonic()
    next_t, rate_t, rate_n = start, start, 0
    print(f"rendering at {args.fps} fps to {args.record or args.device}; Ctrl-C to stop", file=sys.stderr)
    try:
        while args.seconds is None or time.monotonic() - start < args.seconds:
            now = time.monotonic()
            if now - rate_t >= 1:
                state["acq_rate"] = (state["acquisitions"] - rate_n) / (now - rate_t)
                rate_t, rate_n = now, state["acquisitions"]
            drain(inbox, state)
            out.stdin.write(renderer.frame(state))
            next_t += period
            time.sleep(max(0, next_t - time.monotonic()))
    except (KeyboardInterrupt, BrokenPipeError):
        pass
    finally:
        stop.set()
        worker.join(timeout=3)
        try:
            out.stdin.close()
        except BrokenPipeError:
            pass
        out.wait()


if __name__ == "__main__":
    main()
