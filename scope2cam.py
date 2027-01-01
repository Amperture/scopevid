#!/usr/bin/env python3
"""Stream a Rigol DS1000Z screen to a v4l2loopback device for OBS / Twitch.

Frames are requested as 8-bit BMP (~0.9 s each, ~1.1 fps). The scope's TIFF and
PNG output is faster but comes back corrupt on busy screens. Frames are grabbed
on a background thread and the latest one is pushed to a single long-running
ffmpeg at a steady output rate. The camera never closes, so OBS
keeps the source alive even if the scope drops off the network.
"""

import argparse
import io
import socket
import subprocess
import sys
import threading
import time

from PIL import Image

WIDTH, HEIGHT = 800, 480


class Scope:
    def __init__(self, host, port):
        self.host, self.port = host, port
        self.sock = None

    def _rx(self, n):
        buf = bytearray()
        while len(buf) < n:
            chunk = self.sock.recv(min(1 << 16, n - len(buf)))
            if not chunk:
                raise ConnectionError("scope closed connection")
            buf += chunk
        return bytes(buf)

    def _rx_line(self):
        buf = bytearray()
        while not buf.endswith(b"\n"):
            buf += self._rx(1)
        return bytes(buf)

    def grab(self):
        if self.sock is None:
            self.sock = socket.create_connection((self.host, self.port), timeout=5)
        self.sock.sendall(b":DISP:DATA? ON,OFF,BMP8\n")
        header = self._rx(2)  # IEEE 488.2 block: '#' + digit count
        if header[:1] != b"#":
            raise ValueError(f"unexpected reply {header!r}")
        length = int(self._rx(int(header[1:2])))
        data = self._rx(length)
        self._rx_line()  # trailing terminator
        return Image.open(io.BytesIO(data)).convert("RGB").resize((WIDTH, HEIGHT)).tobytes()

    def close(self):
        if self.sock:
            self.sock.close()
        self.sock = None


def grabber(scope, state, stop):
    frames, t0 = 0, time.monotonic()
    while not stop.is_set():
        try:
            state["frame"] = scope.grab()
            frames += 1
            if not state["connected"]:
                print(f"connected to {scope.host}", file=sys.stderr)
                state["connected"] = True
        except Image.UnidentifiedImageError as e:
            print(f"bad frame from scope: {e}", file=sys.stderr)
        except (OSError, ValueError) as e:
            if state["connected"]:
                print(f"scope error: {e}; reconnecting", file=sys.stderr)
            state["connected"] = False
            scope.close()
            stop.wait(2)
        if time.monotonic() - t0 >= 10:
            print(f"scope: {frames / (time.monotonic() - t0):.2f} fps", file=sys.stderr)
            frames, t0 = 0, time.monotonic()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--host", default="192.168.1.220")
    p.add_argument("--port", type=int, default=5555)
    p.add_argument("--device", default="/dev/video10")
    p.add_argument("--fps", type=int, default=15, help="output frame rate")
    args = p.parse_args()

    info = subprocess.run(["v4l2-ctl", "-d", args.device, "--info"], capture_output=True, text=True)
    if info.returncode != 0:
        sys.exit(f"{args.device} not found; create it with:\n"
                 f"  sudo v4l2loopback-ctl add -n 'Rigol Scope' -x 1 {args.device}")
    caps = info.stdout.split("Device Caps", 1)[-1]
    if "Video Output" not in caps:
        sys.exit(f"{args.device} already has a writer (is scope2cam already running?)")

    ffmpeg = subprocess.Popen(
        ["ffmpeg", "-loglevel", "error",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{WIDTH}x{HEIGHT}",
         "-framerate", str(args.fps), "-i", "pipe:",
         "-f", "v4l2", "-pix_fmt", "yuv420p", args.device],
        stdin=subprocess.PIPE,
    )

    state = {"frame": bytes(WIDTH * HEIGHT * 3), "connected": False}
    stop = threading.Event()
    threading.Thread(target=grabber, args=(Scope(args.host, args.port), state, stop), daemon=True).start()

    print(f"writing to {args.device} at {args.fps} fps; Ctrl-C to stop", file=sys.stderr)
    period, next_t = 1 / args.fps, time.monotonic()
    try:
        while True:
            ffmpeg.stdin.write(state["frame"])
            next_t += period
            time.sleep(max(0, next_t - time.monotonic()))
    except (KeyboardInterrupt, BrokenPipeError):
        pass
    finally:
        stop.set()
        try:
            ffmpeg.stdin.close()
        except BrokenPipeError:
            pass
        ffmpeg.wait()


if __name__ == "__main__":
    main()
