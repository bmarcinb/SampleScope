#!/usr/bin/env python3
"""usb_audio.py - hear the MPC's USB audio on your computer: clean and low latency.

The MPC Sample is a USB audio interface; its main mix arrives as the input "MPC Sample USB In 1/2"
(the same In 1 / In 2 you'd use in FL Studio). This plays that input on your headphones/speakers,
so you can turn the MPC's own volume down and still hear it on the PC.

Why it sounds clean:
  * The MPC and your PC's sound card run on two different clocks that drift apart slightly. A naive
    pass-through clicks every so often. This keeps a tiny buffer between them and nudges the
    playback speed (by at most 0.2 %, inaudible) to hold it steady, using smooth 4-point
    interpolation, so there are no dropouts and no added harshness.
  * It runs in its own process at high priority (the screen bridge starts it that way), so screen
    decoding can never stall the audio.

Install once:             Windows: py -m pip install sounddevice numpy    macOS: python3 -m pip install sounddevice numpy
List devices:             py usb_audio.py --list               (macOS: python3 usb_audio.py --list)
Run:                      py usb_audio.py
Pick output:              py usb_audio.py --out "Headphones"
Lower latency:            py usb_audio.py --blocksize 64      (raise to 256 if you hear dropouts)
Exclusive (Windows):      py usb_audio.py --exclusive         (lowest latency, but other apps go silent)
Status every few seconds: py usb_audio.py --stats

Windows uses WASAPI in shared mode, so your other apps stay audible; --exclusive trades that for the
lowest latency (other apps can't play while it runs). macOS uses Core Audio, which is low-latency as it
is; the first run asks permission for Terminal to use the microphone (that is how macOS gates every
audio input, including the MPC's USB input) - allow it, or the MPC will be silent.

It plays audio only; it records nothing and sends nothing anywhere. Ctrl+C to stop.
"""
import argparse
import sys
import time

IS_WIN = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"

import numpy as np


# -------------------------------------------------------------------------------------------------
# The core: a ring buffer between two clocks with gentle adaptive resampling (no sound-card code,
# so it can be tested on its own).
# -------------------------------------------------------------------------------------------------

class DriftBridge:
    """push() is called from the input callback, pull() from the output callback.

    The read position is fractional. Each pull reads at ratio0 * (1 + corr) input frames per output
    frame, where ratio0 = input rate / output rate and corr is a tiny correction (|corr| <= 0.2 %)
    from a slow PI controller that keeps the buffer fill at `target` frames. Samples between input
    frames come from 4-point, 3rd-order Hermite interpolation (flat in the audio band at these ratios).
    """

    MAX_CORR = 0.002

    def __init__(self, chans, ratio0, target, fs_out, size=1 << 15, margin=64, measure=True, windows=False):
        # Before playing, watch the real callback timing for half a second ("virtual buffer") and size
        # the buffer to how far it dips between callbacks + a margin. Smooth Core Audio / exclusive
        # WASAPI blocks give a small buffer; Windows shared mode's 10 ms bursts get what they need.
        self.measuring = measure
        self.margin = margin
        self.base_target = float(target)
        self._v = 0.0
        self._vs = []
        self._pulled = 0
        self._maxframes = 0
        self.measure_frames = int(0.5 * fs_out)
        self.measured = None            # {"dip": ..., "target": ...} once measured
        self.restarts = 0
        # Windows-only extras (macOS keeps exactly the 1.1.0 behaviour): time each dropout and grow the
        # buffer in one step to cover the pause that caused it.
        self.windows = windows
        self._last_push = None
        self._last_pull = None
        self._out_gap = 0.0
        self._dropped_in_gap = False
        self.last_drop = None           # {"in_ms": silence from the MPC, "out_ms": output callback gap}
        self.N = size
        self.mask = size - 1
        self.buf = np.zeros((size, chans), dtype=np.float32)
        self.w = 0                      # input frames written so far (monotonic int)
        self.r = 0.0                    # read position in input frames (monotonic float)
        self.ratio0 = float(ratio0)
        self.target = float(target)
        self.fs_out = float(fs_out)
        self.fill_s = None              # smoothed fill
        self.integ = 0.0
        self.corr = 0.0
        self.started = False
        # speed control: lock on quickly for the first seconds, then hold very smoothly, so clock
        # drift is caught fast and callback jitter can never turn into an audible warble afterwards
        self.fast = (0.02, 0.15, 0.004, 1e-3)    # (fill smoothing, P gain, I gain, max change / s)
        self.slow = (0.002, 0.03, 0.001, 5e-5)
        self.lock_frames = int(8 * fs_out)
        self.run_frames = 0
        self.fade_n = int(0.15 * fs_out)   # 150 ms fade-in after (re)start
        self.fade_pos = 0
        self.dropouts = 0
        self.resyncs = 0
        self._taps = np.arange(-1, 3)
        # grow the buffer a little after each dropout, up to max_target (adaptive latency)
        self.grow = max(32, int(target) // 4)
        self.max_target = 8192
        self.win_max_target = int(0.05 * fs_out * ratio0)  # Windows: never more than 50 ms of buffer
        # same nominal rate (only clock drift): 4-point Hermite is transparent there.
        # different rates (e.g. 44.1k -> 48k): band-limited windowed-sinc with interpolated phases.
        self.use_sinc = abs(self.ratio0 - 1.0) > 1e-3
        if self.use_sinc:
            self._build_sinc()

    def _build_sinc(self, half=12, phases=256, beta=8.6):
        fc = 0.92 * min(1.0, 1.0 / self.ratio0)        # cutoff as a fraction of the input Nyquist
        k = np.arange(-half + 1, half + 1)              # taps relative to floor(pos): -11 .. 12
        ph = np.arange(phases + 1) / phases             # fractional phase 0 .. 1 (inclusive)
        t = k[None, :] - ph[:, None]                    # distance from each tap to the read point
        win = np.i0(beta * np.sqrt(np.clip(1 - (t / half) ** 2, 0, 1))) / np.i0(beta)
        h = fc * np.sinc(fc * t) * win
        h /= h.sum(axis=1, keepdims=True)               # unity gain at DC for every phase
        self._sk = k
        self._st = h.astype(np.float32)                 # (phases+1, taps)
        self._sphases = phases
        self._shalf = half

    def push(self, x):
        n = len(x)
        i = self.w & self.mask
        first = min(n, self.N - i)
        self.buf[i:i + first] = x[:first]
        if first < n:
            self.buf[:n - first] = x[first:]
        self.w += n                     # publish after the data is in place
        if self.windows:
            now = time.perf_counter()
            if self._dropped_in_gap and self._last_push:
                # audio is back after a pause that caused a dropout: now we know how long the MPC was
                # silent, so size the buffer to cover that whole pause (+30 %) in one step
                gap = now - self._last_push
                self.last_drop = {"in_ms": 1000 * gap, "out_ms": 1000 * self._out_gap}
                self.target = min(max(self.target, 1.3 * gap * self.fs_out * self.ratio0 + self.margin + 160),
                                  self.win_max_target)
            self._dropped_in_gap = False
            self._last_push = now
        if self.measuring:
            self._v += n

    def pull(self, out):
        frames = len(out)
        if self.windows:
            now = time.perf_counter()
            self._out_gap = now - self._last_pull if self._last_pull else 0.0
            self._last_pull = now
        w = self.w
        fill = w - self.r
        if self.measuring:
            self._vs.append(self._v)    # what a buffer would hold right before this pull
            self._v -= frames * self.ratio0
            self._pulled += frames
            self._maxframes = max(self._maxframes, frames)
            out[:] = 0
            if self._pulled >= self.measure_frames:
                vs = np.array(self._vs[len(self._vs) // 2:])     # skip the start-up transient
                dip = float(vs.mean() - vs.min()) if len(vs) else 0.0
                need = self._maxframes * self.ratio0 + (self._shalf + 2 if self.use_sinc else 3)
                self.target = max(self.target, 1.3 * dip + need + self.margin)   # +30%: half a second can miss the worst dip
                self.measured = {"dip": dip, "target": self.target}
                self.measuring = False
            return
        if not self.started:
            if fill < self.target + 4:
                out[:] = 0
                return
            self.started = True
            if self.restarts:                         # after a dropout: short fade, it's mid-stream
                self.fade_n = max(1, int(0.03 * self.fs_out))
            self.restarts += 1
            self.r = w - self.target
            fill = self.target
            self.fill_s = fill
            self.fade_pos = 0
            self.run_frames = 0               # re-lock quickly after a (re)start; keep the learned drift
        if fill > self.N - 4096:        # output stalled for a long time: jump back to the target
            self.r = w - self.target
            fill = self.target
            self.fill_s = fill
            self.resyncs += 1

        # slow PI control of the read speed: hold the smoothed fill at the target. The speed may
        # only change gently (slew limit), so callback jitter can't turn into an audible warble.
        alpha, kp, ki, slew = self.fast if self.run_frames < self.lock_frames else self.slow
        self.run_frames += frames
        self.fill_s += alpha * (fill - self.fill_s)
        err = (self.fill_s - self.target) / self.fs_out          # seconds of excess buffer
        self.integ = min(max(self.integ + err * frames / self.fs_out, -2.0), 2.0)
        want = min(max(kp * err + ki * self.integ, -self.MAX_CORR), self.MAX_CORR)
        lim = slew * frames / self.fs_out
        self.corr += min(max(want - self.corr, -lim), lim)
        step = self.ratio0 * (1.0 + self.corr)

        need = step * frames + (self._shalf + 2 if self.use_sinc else 3)
        if fill < need:                 # not enough input (input stalled): silence, bigger buffer, re-prime
            out[:] = 0
            self.started = False
            self.dropouts += 1
            if not self.windows:                                  # macOS: unchanged from 1.1.0
                self.target = min(self.target + self.grow, self.max_target)
                return
            self._dropped_in_gap = True                           # sized when the audio comes back (push)
            if self._out_gap * self.fs_out > 2 * frames:          # the output side stalled instead
                self.last_drop = {"in_ms": 0.0, "out_ms": 1000 * self._out_gap}
                self.target = min(max(self.target, 1.3 * self._out_gap * self.fs_out * self.ratio0 + need + self.margin),
                                  self.win_max_target)
            else:
                self.target = min(self.target + self.grow, self.win_max_target)
            return

        pos = self.r + step * np.arange(frames)
        i0 = np.floor(pos)
        frac = pos - i0
        if self.use_sinc:
            p = frac * self._sphases
            pi = np.minimum(p.astype(np.int64), self._sphases - 1)
            pf = (p - pi).astype(np.float32)[:, None]
            coef = self._st[pi] * (1 - pf) + self._st[pi + 1] * pf            # (frames, taps)
            idx = (i0.astype(np.int64)[:, None] + self._sk) & self.mask
            out[:] = np.einsum("ft,ftc->fc", coef, self.buf[idx])
        else:
            f = frac.astype(np.float32)[:, None]
            idx = (i0.astype(np.int64)[:, None] + self._taps) & self.mask
            y = self.buf[idx]                                     # (frames, 4, chans)
            ym1, y0, y1, y2 = y[:, 0], y[:, 1], y[:, 2], y[:, 3]
            c1 = 0.5 * (y1 - ym1)
            c2 = ym1 - 2.5 * y0 + 2.0 * y1 - 0.5 * y2
            c3 = 0.5 * (y2 - ym1) + 1.5 * (y0 - y1)
            out[:] = ((c3 * f + c2) * f + c1) * f + y0
        self.r += step * frames

        if self.fade_pos < self.fade_n:                           # fade in after a (re)start
            g = np.clip((self.fade_pos + np.arange(frames, dtype=np.float32)) / self.fade_n, 0, 1)
            out *= g[:, None]
            self.fade_pos += frames


# -------------------------------------------------------------------------------------------------
# Sound-card side
# -------------------------------------------------------------------------------------------------

def list_devices(sd):
    print(sd.query_devices())
    print("\nHost APIs:")
    for i, a in enumerate(sd.query_hostapis()):
        print("  [%d] %-14s default out: %s" % (i, a["name"], a["default_output_device"]))


def print_outputs_json(sd, inp):
    """Outputs you can listen on (never the MPC itself), for the page's "Hear on" menu."""
    import json
    api = wasapi_api(sd)
    if api is None:
        try:
            api = sd.default.hostapi
        except Exception:
            api = None
    names, seen = [], set()
    for d in sd.query_devices():
        if d["max_output_channels"] <= 0 or inp.lower() in d["name"].lower():
            continue
        if api is not None and d["hostapi"] != api:
            continue
        if d["name"] not in seen:
            seen.add(d["name"]); names.append(d["name"])
    default = None
    try:
        idx = sd.query_hostapis()[api]["default_output_device"] if api is not None else sd.default.device[1]
        default = sd.query_devices(idx)["name"] if idx is not None and idx >= 0 else None
    except Exception:
        pass
    print(json.dumps({"outputs": names, "default": default}))


def wasapi_api(sd):
    for i, a in enumerate(sd.query_hostapis()):
        if "WASAPI" in a["name"]:
            return i
    return None


def find(sd, name, kind, api=None):
    want_in = kind == "input"
    for i, d in enumerate(sd.query_devices()):
        if api is not None and d["hostapi"] != api:
            continue
        chans = d["max_input_channels"] if want_in else d["max_output_channels"]
        if chans > 0 and name.lower() in d["name"].lower():
            return i
    return None


def resolve(sd, inp, out):
    api = wasapi_api(sd)                 # WASAPI: low latency + exclusive mode on Windows
    in_idx = find(sd, inp, "input", api)
    if in_idx is None:
        in_idx = find(sd, inp, "input")
    if in_idx is None:
        raise SystemExit('No input matching %r. Run "py usb_audio.py --list". Is the MPC connected by USB?' % inp)
    if out:
        out_idx = find(sd, out, "output", api)
        if out_idx is None:
            out_idx = find(sd, out, "output")
    elif api is not None and sd.query_hostapis()[api]["default_output_device"] >= 0:
        out_idx = sd.query_hostapis()[api]["default_output_device"]
    else:
        out_idx = sd.default.device[1]
    # Never play into the MPC itself: if the default output is the MPC (e.g. "Sample from PC" is on),
    # its own sound would loop back into it. Use the first other output on the same host API instead.
    if out_idx is not None and out_idx >= 0 and inp.lower() in sd.query_devices(out_idx)["name"].lower():
        others = [i for i, d in enumerate(sd.query_devices())
                  if d["max_output_channels"] > 0 and inp.lower() not in d["name"].lower()
                  and (api is None or d["hostapi"] == api)]
        out_idx = others[0] if others else None
    if out_idx is None or out_idx < 0:
        raise SystemExit('No output matching %r. Run "py usb_audio.py --list".' % (out or "default"))
    return in_idx, out_idx


def raise_priority():
    """High process priority on Windows so nothing else starves the audio callbacks. (Core Audio on
    macOS already runs its callbacks on real-time threads, so nothing is needed there.)"""
    if not IS_WIN:
        return False
    try:
        import ctypes
        k = ctypes.windll.kernel32
        k.SetPriorityClass(k.GetCurrentProcess(), 0x00000080)      # HIGH_PRIORITY_CLASS
        return True
    except Exception:
        return False


def open_stream(sd, kind, device, sr, chans, blocksize, exclusive, callback):
    """Open an input or output stream, exclusive first if asked; fall back to shared."""
    cls = sd.InputStream if kind == "in" else sd.OutputStream
    tries = []
    if exclusive:
        try:
            tries.append(("exclusive", sd.WasapiSettings(exclusive=True)))
        except Exception:
            pass
    tries.append(("shared", None))
    last = None
    for mode, extra in tries:
        try:
            s = cls(device=device, samplerate=sr, channels=chans, blocksize=blocksize, dtype="float32",
                    latency="low", callback=callback, extra_settings=extra)
            return s, mode
        except Exception as e:
            last = e
    raise last


def pick_rates(sd, in_idx, out_idx, chans, exclusive):
    """Use one rate for both sides when the output accepts the MPC's rate (no resampling at all
    apart from drift); otherwise each side runs at its own rate and the bridge converts."""
    fs_in = int(sd.query_devices(in_idx)["default_samplerate"])
    extra = None
    if exclusive:
        try:
            extra = sd.WasapiSettings(exclusive=True)
        except Exception:
            extra = None
    try:
        sd.check_output_settings(device=out_idx, samplerate=fs_in, channels=chans, dtype="float32",
                                 extra_settings=extra)
        return fs_in, fs_in
    except Exception:
        return fs_in, int(sd.query_devices(out_idx)["default_samplerate"])


def run(args):
    import sounddevice as sd
    in_idx, out_idx = resolve(sd, args.inp, args.out)
    di, do = sd.query_devices(in_idx), sd.query_devices(out_idx)
    chans = min(2, di["max_input_channels"], do["max_output_channels"]) or 1
    # Windows: take the MPC's INPUT exclusively (smooth, low-latency blocks; it blocks no one but another
    # app recording the MPC, and falls back to shared if one is). The OUTPUT stays shared so your other
    # apps keep playing, unless --exclusive. --shared makes both sides shared.
    in_excl = IS_WIN and not args.shared
    out_excl = IS_WIN and args.exclusive and not args.shared
    fs_in, fs_out = pick_rates(sd, in_idx, out_idx, chans, out_excl)
    bs = args.blocksize
    target = bs + int(bs * fs_in / fs_out) + args.margin       # a floor; the bridge measures the real need
    prio = raise_priority()
    reopened = 0
    while True:      # Windows: reopened by the watchdog if the MPC stops sending; macOS runs this once
        bridge = DriftBridge(chans, fs_in / fs_out, target, fs_out, margin=args.margin, windows=IS_WIN)

        def on_in(indata, frames, t, status, bridge=bridge):
            bridge.push(indata[:, :chans])

        def on_out(outdata, frames, t, status, bridge=bridge):
            bridge.pull(outdata)
            if args.gain != 1.0:
                outdata *= args.gain

        si, mode_in = open_stream(sd, "in", in_idx, fs_in, chans, bs, in_excl, on_in)
        so, mode_out = open_stream(sd, "out", out_idx, fs_out, chans, bs, out_excl, on_out)
        stalled = False
        with si, so:
            dev_ms = 1000.0 * (si.latency + so.latency)
            print("MPC audio -> your output   [clean: drift-corrected, %s in / %s out%s]"
                  % (mode_in, mode_out, ", high priority" if prio else ""), flush=True)
            print("  in : [%d] %s @ %d Hz" % (in_idx, di["name"], fs_in), flush=True)
            print("  out: [%d] %s @ %d Hz" % (out_idx, do["name"], fs_out), flush=True)
            print("  %d ch, block %d. Measuring your system's audio timing for half a second..." % (chans, bs), flush=True)
            if IS_MAC:
                print("  Hearing nothing? System Settings > Privacy & Security > Microphone: allow Terminal "
                      "(macOS treats the MPC's USB input like a microphone), then start again.", flush=True)
            seen = 0
            reported = False
            t_stats = time.time()
            while True:
                time.sleep(0.25)
                if bridge.measured and not reported:
                    reported = True
                    print("  ready: buffer %d frames  ->  about %.1f ms total latency. Ctrl+C to stop."
                          % (bridge.target, dev_ms + 1000.0 * bridge.target / fs_in), flush=True)
                if bridge.dropouts != seen:
                    seen = bridge.dropouts
                    d = bridge.last_drop
                    why = ("  [MPC sent nothing for %.0f ms, output gap %.0f ms]" % (d["in_ms"], d["out_ms"])) if d else ""
                    print("  audio dropout #%d — the buffer grew to %d frames (%.1f ms) to stop it happening again%s"
                          % (seen, bridge.target, 1000.0 * bridge.target / fs_in, why), flush=True)
                if args.stats and time.time() - t_stats > 5:
                    t_stats = time.time()
                    print("  stats: fill %.0f / %d frames, clock correction %+.0f ppm, dropouts %d"
                          % (bridge.fill_s or 0, bridge.target, bridge.corr * 1e6, bridge.dropouts), flush=True)
                # Windows watchdog: the MPC's input can stop altogether (seen with exclusive capture on
                # Windows). Rather than staying silent, close and reopen the audio.
                if IS_WIN and bridge._last_push and time.perf_counter() - bridge._last_push > 1.5:
                    reopened += 1
                    print("  audio: the MPC stopped sending sound for 1.5 s - reopening the audio (#%d)" % reopened,
                          flush=True)
                    stalled = True
                    break
        if not stalled:
            return
        time.sleep(0.3)


def run_tight(args):
    """Old single full-duplex path: lowest possible latency, but no drift correction (may click)."""
    import sounddevice as sd
    in_idx, out_idx = resolve(sd, args.inp, args.out)
    di, do = sd.query_devices(in_idx), sd.query_devices(out_idx)
    chans = min(2, di["max_input_channels"], do["max_output_channels"]) or 1
    sr = int(di["default_samplerate"])
    extra = sd.WasapiSettings(exclusive=True) if (IS_WIN and args.exclusive and not args.shared) else None
    raise_priority()

    def cb(indata, outdata, frames, t, status):
        outdata[:] = indata[:, :chans] * args.gain

    with sd.Stream(device=(in_idx, out_idx), samplerate=sr, blocksize=args.blocksize, channels=chans,
                   dtype="float32", latency="low", callback=cb, extra_settings=extra) as s:
        print("MPC audio -> your output   [tight full-duplex, no drift correction]  latency %.1f ms"
              % (1000.0 * sum(s.latency)), flush=True)
        while True:
            time.sleep(0.5)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", action="store_true", help="list audio devices and exit")
    ap.add_argument("--list-outputs-json", action="store_true", help=argparse.SUPPRESS)  # for the page's "Hear on" menu
    ap.add_argument("--in", dest="inp", default="MPC Sample", help='input name (default "MPC Sample")')
    ap.add_argument("--out", dest="out", default=None, help="output name (default: system output)")
    ap.add_argument("--blocksize", type=int, default=128, help="frames per block (default 128)")
    ap.add_argument("--margin", type=int, default=64, help="extra buffer frames against dropouts (default 64)")
    ap.add_argument("--exclusive", action="store_true",
                    help="Windows: WASAPI exclusive mode - lowest latency, but other apps can't play while it runs")
    ap.add_argument("--shared", action="store_true", help=argparse.SUPPRESS)      # shared is the default now; kept for old commands
    ap.add_argument("--safe", action="store_true", help=argparse.SUPPRESS)        # old flag; clean mode is the default now
    ap.add_argument("--tight", action="store_true", help="old full-duplex path: lowest latency, may click")
    ap.add_argument("--gain", type=float, default=1.0, help="output gain (default 1.0)")
    ap.add_argument("--stats", action="store_true", help="print buffer/clock stats every 5 s")
    args = ap.parse_args()

    try:
        import sounddevice as sd
    except Exception as e:
        sys.exit("audio off — sounddevice could not load (install: py -m pip install sounddevice numpy): %s" % e)
    if args.list:
        return list_devices(sd)
    if args.list_outputs_json:
        return print_outputs_json(sd, args.inp)
    try:
        (run_tight if args.tight else run)(args)
    except KeyboardInterrupt:
        print("\nstopped")
    except SystemExit:
        raise
    except Exception as e:
        sys.exit("audio error: %s\nTry --shared, a larger --blocksize, or --out with your device name." % e)


if __name__ == "__main__":
    main()
