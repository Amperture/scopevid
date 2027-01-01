#!/usr/bin/env python3
"""Benchmark how fast a Rigol DS1000Z can deliver screenshots and raw waveforms.

Runs every test sequentially on one connection and refuses to start while any
other local process is connected to the scope. Sample images go to --out.
"""

import argparse
import io
import os
import socket
import subprocess
import sys
import time

from PIL import Image

SET_SETTLE_S = 0.2


class Scope:
    def __init__(self, host, port, timeout):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.f = self.sock.makefile("rb")

    def send(self, cmd):
        self.sock.sendall(cmd.encode() + b"\n")

    def query(self, cmd):
        self.send(cmd)
        return self.f.readline().strip().decode()

    def set(self, cmd, check, expect):
        """Send a setting, then confirm it took effect before continuing.

        The scope silently drops a query sent less than ~0.2 s after a setting.
        """
        self.send(cmd)
        time.sleep(SET_SETTLE_S)
        got = self.query(check)
        if got != expect:
            raise RuntimeError(f"{cmd!r}: {check} returned {got!r}, expected {expect!r}")

    def block(self, cmd):
        """Query returning an IEEE 488.2 block. Returns (data, first_byte_s, total_s)."""
        t0 = time.monotonic()
        self.send(cmd)
        head = self.f.read(2)
        t1 = time.monotonic()
        if head[:1] != b"#":
            raise RuntimeError(f"{cmd!r}: unexpected reply {head!r}")
        length = int(self.f.read(int(head[1:2])))
        data = self.f.read(length)
        self.f.readline()
        return data, t1 - t0, time.monotonic() - t0


def other_clients(host, port):
    out = subprocess.run(["ss", "-tnpH", "state", "established", f"dst {host}:{port}"],
                         capture_output=True, text=True).stdout
    return [line for line in out.splitlines() if f"pid={os.getpid()}," not in line]


def stats(xs):
    xs = sorted(xs)
    return f"min {xs[0]:.3f}  median {xs[len(xs) // 2]:.3f}  max {xs[-1]:.3f}"


def bench_screenshots(scope, reps, out):
    print("\n== Screenshots (:DISP:DATA? ON,OFF,<fmt>)")
    for fmt in ["BMP24", "BMP8", "PNG", "JPEG", "TIFF"]:
        firsts, totals, sizes, bad = [], [], [], 0
        for i in range(reps):
            data, first, total = scope.block(f":DISP:DATA? ON,OFF,{fmt}")
            firsts.append(first)
            totals.append(total)
            sizes.append(len(data))
            try:
                im = Image.open(io.BytesIO(data))
                im.load()
                if i == 0:
                    im.convert("RGB").save(os.path.join(out, f"shot_{fmt}.png"))
            except Exception as e:
                bad += 1
                with open(os.path.join(out, f"bad_{fmt}_{i}.bin"), "wb") as fh:
                    fh.write(data)
                print(f"   {fmt} rep {i}: decode failed: {e}")
        print(f"{fmt:6} {min(sizes):8d}-{max(sizes):8d} B  decoded {reps - bad}/{reps}  "
              f"first-byte s [{stats(firsts)}]  total s [{stats(totals)}]  "
              f"=> {1 / (sum(totals) / reps):.2f} fps")


def bench_waveforms(scope, seconds):
    print("\n== Raw waveforms (:WAV:MODE NORM, BYTE)")
    scope.set(":WAV:MODE NORM", ":WAV:MODE?", "NORM")
    scope.set(":WAV:FORM BYTE", ":WAV:FORM?", "BYTE")
    on = [ch for ch in (1, 2, 3, 4) if scope.query(f":CHAN{ch}:DISP?") == "1"]
    print(f"channels on: {on}   trigger status: {scope.query(':TRIG:STAT?')}")
    if not on:
        print("no channels displayed; skipping")
        return

    scope.set(f":WAV:SOUR CHAN{on[0]}", ":WAV:SOUR?", f"CHAN{on[0]}")
    print(f"preamble CHAN{on[0]}: {scope.query(':WAV:PRE?')}")
    totals, t_end = [], time.monotonic() + seconds
    while time.monotonic() < t_end:
        data, _, total = scope.block(":WAV:DATA?")
        totals.append(total)
    print(f"CHAN{on[0]} only: {len(totals) / seconds:.1f} reads/s, {len(data)} pts, "
          f"read s [{stats(totals)}]")

    frames, t_end = 0, time.monotonic() + seconds
    while time.monotonic() < t_end:
        for ch in on:
            scope.set(f":WAV:SOUR CHAN{ch}", ":WAV:SOUR?", f"CHAN{ch}")
            scope.block(":WAV:DATA?")
        frames += 1
    print(f"all {len(on)} channels per frame (with verified source switch): "
          f"{frames / seconds:.1f} frames/s")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--host", default="192.168.1.220")
    p.add_argument("--port", type=int, default=5555)
    p.add_argument("--reps", type=int, default=5, help="screenshots per format")
    p.add_argument("--seconds", type=float, default=5, help="duration of each waveform test")
    p.add_argument("--out", default=".", help="directory for sample images")
    p.add_argument("--only", choices=["screenshots", "waveforms"])
    args = p.parse_args()

    others = other_clients(args.host, args.port)
    if others:
        sys.exit("other connections to the scope are open; stop them first:\n" + "\n".join(others))

    scope = Scope(args.host, args.port, timeout=15)
    print(scope.query("*IDN?"))
    if args.only != "waveforms":
        bench_screenshots(scope, args.reps, args.out)
    if args.only != "screenshots":
        bench_waveforms(scope, args.seconds)


if __name__ == "__main__":
    main()
