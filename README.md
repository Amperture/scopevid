# scopevid

Use a Rigol DS1000Z oscilloscope as a live video source in OBS, over the network.

Demo clips: [waveforms](wave_demo.mp4), [waveforms with an I2C event table](decode_demo.mp4).

## Scripts

- **`wave2cam.py`** reads the raw waveform points (`:WAV:DATA?`) and draws its own
  display: grid, traces with persistence, readouts, and serial-decode event tables
  when they are enabled on the scope. About 16 acquisitions/s with one channel.
- **`scope2cam.py`** streams the scope's own screenshots (`:DISP:DATA?`). Slow:
  about 0.6–1.5 frames/s depending on image format.
- **`scopebench.py`** measures screenshot and waveform throughput.

## Setup

Requirements: Python 3 with `numpy` and `Pillow`, `ffmpeg`, `v4l2loopback`, and
`v4l2-ctl` (from `v4l-utils`).

Create the loopback device:

```sh
sudo v4l2loopback-ctl add -n "Rigol Scope" -x 1 /dev/video10
```

Run, then add "Rigol Scope" as a Video Capture Device in OBS:

```sh
./wave2cam.py --host 192.168.1.220
./wave2cam.py --record demo.mp4 --seconds 30   # record to a file instead
```

## Scope notes

- The scope serves one SCPI client at a time on port 5555. Close other clients
  first, including `scope2cam.py`.
- Queries sent too soon after a setting command are silently dropped. Allow about
  0.2 s, or about 0.5 s while a decoder is on.
- With a decoder on, switching channels takes about 0.3 s, so two channels refresh
  about twice a second.
