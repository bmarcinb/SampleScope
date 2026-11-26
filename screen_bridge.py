#!/usr/bin/env python3
"""screen_bridge.py - SampleScope: your MPC Sample's screen, pads and sound in one browser tab.

It logs in to the MPC's Remote Screen service (TCP 7447) with your Remote Screen password, decodes
the live screen, serves the SampleScope page at http://127.0.0.1:8765/ and opens it in your
browser. It also starts usb_audio.py, which plays the MPC's USB audio on your computer.

This talks to hardware you own, with your own password. It only reads the screen; it sends nothing
to the MPC but the login proof, per-frame acknowledgements and a keep-alive ping.

Windows:  double-click install.bat once, then start.bat
          (or: py -m pip install -r requirements.txt  and  py screen_bridge.py 192.168.155.1 --password YOURPASSWORD)
macOS:    double-click install.command once, then start.command
          (or: python3 -m pip install -r requirements.txt  and  python3 screen_bridge.py 192.168.155.1 --password YOURPASSWORD)

Password can also come from the MPC_RSCR_PASSWORD environment variable (keeps it out of the
process list). Get a password by turning Remote Screen on in the MPC's MIDI Config > Dev
Enhancements (Beta); it only works over the USB-network connection.
"""
import argparse, hashlib, hmac, io, json, os, socket, struct, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import lz4.block
import zstandard
from PIL import Image

PBKDF2_SALT = b"remote-screen/v1"
PBKDF2_ITERS = 10000
CLIENT_LABEL = b"RSCR-client"
SERVER_LABEL = b"RSCR-server"
CLIENT_TRAILER = b"\x1f\x01"          # capability bytes the official viewer sends; replicated verbatim

# message types
T_HELLO, T_AUTH, T_RESULT, T_GEOM, T_TILES, T_ACK, T_PING = 1, 2, 3, 4, 5, 6, 9

# Ports the bridge tries (in order). Deliberately off the common dev-server ports (3000, 8080,
# 8787, 5173, …) so it doesn't collide with something you already run.
PAGE_PORTS = [8765, 8766, 8767, 8768, 8769, 8770, 8771]

ASSETS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")


def app_version():
    """The release version, from the VERSION file next to this script ("dev" when running from git)."""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "VERSION")) as f:
            return f.read().strip() or "dev"
    except OSError:
        return "dev"
ASSET_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
               ".gif": "image/gif", ".svg": "image/svg+xml", ".css": "text/css; charset=utf-8",
               ".woff2": "font/woff2", ".woff": "font/woff", ".ttf": "font/ttf"}

_zstd = zstandard.ZstdDecompressor()

_BLACK = None
def _black_jpeg():
    global _BLACK
    if _BLACK is None:
        buf = io.BytesIO()
        Image.new("RGB", (320, 240), (0, 0, 0)).save(buf, "JPEG", quality=50)
        _BLACK = buf.getvalue()
    return _BLACK


class ProtocolError(Exception):
    pass


class RemoteScreen:
    """Connects, authenticates, and keeps a BGRA framebuffer updated from the tile stream."""

    def __init__(self, host, password, port=7447):
        self.host, self.port, self.password = host, port, password.encode()
        self.sock = None
        self.w = self.h = 0
        self.fb = b""                 # BGRA framebuffer, w*h*4
        self.lock = threading.Lock()
        self.frame_id = 0             # bumps on every applied update, so the server can wait for new ones
        self.cond = threading.Condition(self.lock)
        self._slock = threading.Lock()  # serialises socket sends (ack thread + heartbeat thread)
        self._alive = True

    # -- framing ------------------------------------------------------------------------------
    def _recv(self, n):
        b = b""
        while len(b) < n:
            d = self.sock.recv(n - len(b))
            if not d:
                raise ProtocolError("connection closed by MPC")
            b += d
        return b

    def _read_msg(self):
        head = self._recv(5)
        ln = struct.unpack_from("<I", head, 1)[0]
        return head[0], self._recv(ln)

    def _send(self, typ, payload=b""):
        with self._slock:
            self.sock.sendall(bytes([typ]) + struct.pack("<I", len(payload)) + payload)

    def _heartbeat(self):
        # The MPC closes the stream unless the client pings ~every 2 s (type 9, an 8-byte timestamp
        # it echoes back as type 10). Without this the connection drops seconds after login.
        while self._alive:
            try:
                self._send(T_PING, struct.pack("<Q", int(time.monotonic() * 1e6)))
            except OSError:
                return
            time.sleep(2.0)

    # -- login --------------------------------------------------------------------------------
    def connect(self):
        self.sock = socket.create_connection((self.host, self.port), timeout=8)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock.settimeout(20)
        typ, payload = self._read_msg()
        if typ != T_HELLO or payload[:4] != b"RSCR":
            raise ProtocolError("not an MPC Remote Screen server")
        server_nonce = payload[8:24]
        key = hashlib.pbkdf2_hmac("sha256", self.password, PBKDF2_SALT, PBKDF2_ITERS, 32)
        client_nonce = os.urandom(16)
        proof = hmac.new(key, CLIENT_LABEL + server_nonce + client_nonce, hashlib.sha256).digest()
        self._send(T_AUTH, client_nonce + proof + CLIENT_TRAILER)
        typ, payload = self._read_msg()
        if typ != T_RESULT or not payload or payload[0] != 1:
            # failure payload: 0x00, a length byte, then the MPC's message ("authentication failed",
            # "Server full", ...). Strip the non-text bytes rather than trusting the exact layout.
            msg = payload[1:].decode("utf-8", "replace").lstrip("".join(map(chr, range(32)))).strip() or "rejected"
            if "full" in msg.lower():
                raise ProtocolError("the MPC says '%s': another viewer is already connected (close the Akai "
                                    "Remote Screen Viewer or the other SampleScope window)" % msg)
            raise ProtocolError("login failed: %s (check the password the MPC shows now)" % msg)
        expect = hmac.new(key, SERVER_LABEL + server_nonce + client_nonce, hashlib.sha256).digest()
        if payload[1:33] != expect:
            raise ProtocolError("the MPC did not prove it knows the password - not trusting it")
        return self

    # -- screen stream ------------------------------------------------------------------------
    def _apply_tiles(self, payload):
        _seq, _flag, ntiles = struct.unpack_from("<IBH", payload, 0)
        off = 7
        fb = bytearray(self.fb)
        for _ in range(ntiles):
            x, y, w, h, fmt = struct.unpack_from("<HHHHH", payload, off)
            clen = struct.unpack_from("<I", payload, off + 10)[0]
            data = payload[off + 14:off + 14 + clen]
            off += 14 + clen
            if fmt == 1:
                raw = lz4.block.decompress(data, uncompressed_size=w * h * 4)
            elif fmt == 2:
                raw = _zstd.decompress(data, max_output_size=w * h * 4)
            else:
                continue
            if w == self.w and x == 0 and h * w * 4 == len(raw) and y + h <= self.h:
                fb[(y * self.w + x) * 4: (y * self.w + x) * 4 + len(raw)] = raw   # full-width run
            else:
                for row in range(h):                                             # blit a sub-rect row by row
                    src = row * w * 4
                    dst = ((y + row) * self.w + x) * 4
                    fb[dst:dst + w * 4] = raw[src:src + w * 4]
        with self.cond:
            self.fb = bytes(fb)
            self.frame_id += 1
            self.cond.notify_all()

    def run(self, on_stop=None):
        self._alive = True
        threading.Thread(target=self._heartbeat, daemon=True).start()   # keep the stream alive
        try:
            while True:
                typ, payload = self._read_msg()
                if typ == T_GEOM:
                    self.w, self.h = struct.unpack_from("<HH", payload, 0)
                    self.fb = b"\x00\x00\x00\xff" * (self.w * self.h)
                elif typ == T_TILES:
                    seq = struct.unpack_from("<I", payload, 0)[0]
                    self._apply_tiles(payload)
                    self._send(T_ACK, struct.pack("<I", seq))
                # other message types (audio, control, keepalive) are ignored for a read-only view
        except (ProtocolError, OSError) as e:
            if on_stop:
                on_stop(e)
        finally:
            self._alive = False

    def jpeg(self, quality=80):
        with self.lock:
            if not self.w:
                # Before the first frame, hand back a black 320x240 so the page's <img> still loads
                # (otherwise an empty body reads as a broken image and discovery flaps).
                return _black_jpeg(), self.frame_id
            fid = self.frame_id
            img = Image.frombytes("RGBA", (self.w, self.h), self.fb, "raw", "BGRA").convert("RGB")
        buf = io.BytesIO()
        # Windows: full colour detail (4:4:4) for sharp text and no coloured fringes. macOS keeps the
        # 1.1.0 frames unchanged (the user's request - the Mac build stays exactly as it was).
        if sys.platform.startswith("win"):
            img.save(buf, "JPEG", quality=quality, subsampling=0)
        else:
            img.save(buf, "JPEG", quality=quality)
        return buf.getvalue(), fid

    def wait_frame(self, last, timeout):
        with self.cond:
            if self.frame_id == last:
                self.cond.wait(timeout)
            return self.frame_id


# -------------------------------------------------------------------------------------------------
# HTTP server: MJPEG stream + a tiny landing page
# -------------------------------------------------------------------------------------------------

PAGE = b"""<!doctype html><meta charset=utf-8><title>MPC Screen</title>
<style>body{margin:0;background:#111;display:grid;place-items:center;height:100vh}
img{image-rendering:pixelated;width:min(96vw,640px);border:1px solid #333;border-radius:8px}</style>
<img src="/screen.jpg" alt="MPC screen" id=s>
<script>const s=document.getElementById('s');(function f(){s.onload=s.onerror=()=>setTimeout(f,66);
s.src='/screen.jpg?t='+Date.now();})();</script>"""


SETTINGS_FILE = os.path.join(os.path.expanduser("~"), ".samplescope-settings.json")


def load_settings():
    try:
        with open(SETTINGS_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_setting(key, value):
    st = load_settings()
    st[key] = value
    try:
        with open(SETTINGS_FILE, "w") as f:
            json.dump(st, f)
    except OSError:
        pass


class AudioManager:
    """Runs the MPC audio pass-through (usb_audio.py) as its own high-priority process.

    A separate process, not a thread: Python runs one thread at a time, so screen decoding in this
    process would otherwise make the audio miss its deadlines (heard as crackle on held notes).
    It can be restarted on another output (the page's "Hear on" menu). Its console lines are passed
    through and read, so the page can show which device is actually playing. Never fatal."""

    def __init__(self, args):
        self.args = args
        self.script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "usb_audio.py")
        self.proc = None
        self.requested = None          # output name asked for (None = system default)
        self.playing_on = None         # output the audio actually opened (from its startup line)
        # "Crisp" (Windows): exclusive output - the MPC's sound goes to the device untouched, skipping
        # Windows' mixer, effects and resampling; other apps can't play on that output meanwhile.
        self.exclusive = bool(args.audio_exclusive or load_settings().get("audio_exclusive"))
        self.out_mode = None           # "exclusive" / "shared" - what the audio actually got
        self.lock = threading.Lock()
        self._outputs = (0.0, None)

    def _cmd(self, out):
        a = self.args
        cmd = [sys.executable, self.script, "--in", a.audio_in, "--blocksize", str(a.audio_blocksize),
               "--margin", str(a.audio_margin)]
        if out:
            cmd += ["--out", out]
        if self.exclusive and not a.audio_shared:
            cmd.append("--exclusive")
        if a.audio_tight:
            cmd.append("--tight")
        if a.audio_stats:
            cmd.append("--stats")
        return cmd

    def start(self, out=None, exclusive=None):
        import subprocess
        if not os.path.isfile(self.script):
            print("audio off — usb_audio.py is not next to this script", flush=True)
            return False
        with self.lock:
            self._stop_locked()
            if exclusive is not None:
                self.exclusive = bool(exclusive)
            self.requested, self.playing_on, self.out_mode = out, None, None
            env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
            try:
                self.proc = subprocess.Popen(self._cmd(out), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                             env=env)
            except Exception as e:
                print("audio off — %s" % e, flush=True)
                self.proc = None
                return False
            threading.Thread(target=self._pump, args=(self.proc,), daemon=True).start()
            return True

    def _pump(self, proc):
        import re
        for raw in iter(proc.stdout.readline, b""):
            line = raw.decode("utf-8", "replace")
            sys.stdout.write(line)
            sys.stdout.flush()
            m = re.match(r"\s*out:\s*\[\d+\]\s*(.*?)\s*@\s*\d+", line)
            if m and proc is self.proc:
                self.playing_on = m.group(1)
            m = re.search(r"\[clean: drift-corrected, (\w+) in / (\w+) out", line)
            if m and proc is self.proc:
                self.out_mode = m.group(2)

    def _stop_locked(self):
        p, self.proc = self.proc, None
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(3)
            except Exception:
                p.kill()

    def stop(self):
        with self.lock:
            self._stop_locked()

    def status(self):
        return {"running": bool(self.proc and self.proc.poll() is None),
                "requested": self.requested, "playing_on": self.playing_on,
                "exclusive": self.exclusive, "out_mode": self.out_mode,
                "exclusive_supported": sys.platform.startswith("win")}

    def outputs(self):
        """Outputs to choose from (cached for a few seconds; listing takes a moment)."""
        import subprocess
        t, cached = self._outputs
        if cached and time.time() - t < 10:
            return cached
        try:
            r = subprocess.run([sys.executable, self.script, "--in", self.args.audio_in, "--list-outputs-json"],
                               capture_output=True, timeout=20)
            data = json.loads(r.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
        except Exception as e:
            data = {"outputs": [], "default": None, "error": str(e)}
        self._outputs = (time.time(), data)
        return data


def open_browser(url):
    """Open the page. On macOS prefer Chrome or Edge: Safari has no Web MIDI, so the pads would not work."""
    import subprocess, webbrowser
    if sys.platform == "darwin":
        for app in ("Google Chrome", "Microsoft Edge", "Brave Browser", "Arc", "Chromium"):
            try:
                if subprocess.run(["open", "-a", app, url], capture_output=True).returncode == 0:
                    return
            except Exception:
                pass
        print("  Tip: open it in Chrome or Edge — Safari can't show the pads (no Web MIDI).", flush=True)
    webbrowser.open(url)


def load_page(path=None):
    """The app page to serve at '/'. Prefer the full pad display next to this script; else the stub."""
    import os
    here = os.path.dirname(os.path.abspath(__file__))
    for name in ([path] if path else []) + ["samplescope.html", "pad-display.html"]:
        p = name if os.path.isabs(name) else os.path.join(here, name)
        if os.path.isfile(p):
            with open(p, "rb") as f:
                return f.read()
    return PAGE


def make_handler(screen, quality, fps, page, route_name="MPC Sample", audio=None):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _cors(self):
            self.send_header("Access-Control-Allow-Origin", "*")

        def _json(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            from urllib.parse import urlparse, parse_qs
            u = urlparse(self.path)
            if u.path == "/audio":
                # "Hear on": restart the audio on another output ("" = the system default) and remember it
                if audio is None:
                    return self._json(200, {"disabled": True})
                q = parse_qs(u.query, keep_blank_values=True)
                out = (q["out"][0] or None) if "out" in q else audio.requested      # keep the device if not given
                excl = (q["exclusive"][0] == "1") if "exclusive" in q else None
                audio.start(out, exclusive=excl)
                save_setting("audio_out", out)
                if excl is not None:
                    save_setting("audio_exclusive", excl)
                deadline = time.time() + 4                     # give it a moment to report its device
                while time.time() < deadline and audio.status()["running"] and not (audio.playing_on and audio.out_mode):
                    time.sleep(0.1)
                return self._json(200, audio.status())
            # "Sample from PC": make the MPC the computer's default output (on) or put the old one back (off)
            if u.path != "/route":
                return self._json(404, {"error": "not found"})
            want_on = parse_qs(u.query).get("on", ["1"])[0] == "1"
            try:
                import audio_route
                res = audio_route.route_to(route_name) if want_on else audio_route.restore()
                return self._json(200, res)
            except Exception as e:
                return self._json(500, {"error": str(e)})

        def do_GET(self):
            from urllib.parse import urlparse, parse_qs
            u = urlparse(self.path)
            if u.path == "/screen.jpg":
                return self.single(parse_qs(u.query))
            if u.path == "/screen.mjpg":
                return self.stream()
            if u.path == "/audio":
                if audio is None:
                    return self._json(200, {"disabled": True})
                st = audio.status()
                st.update(audio.outputs())
                return self._json(200, st)
            if u.path == "/route":
                try:
                    import audio_route
                    return self._json(200, audio_route.status(route_name))
                except Exception as e:
                    return self._json(200, {"on": False, "unsupported": True, "error": str(e)})
            if u.path == "/version":
                v = app_version().encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(v)))
                self.end_headers()
                return self.wfile.write(v)
            if u.path.startswith("/assets/"):
                return self.asset(u.path[len("/assets/"):])
            # Everything else serves the app page. Served from here, the page is SAME-ORIGIN as the
            # screen image, so the browser never blocks it (which it does for a file:// page).
            body = page() if callable(page) else page   # re-read each time: edits show on refresh
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self._cors()
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def asset(self, name):
            # Theme files (logos, fonts, css) from the assets/ folder beside this script. Only a bare
            # file name with a known extension is served, so nothing outside assets/ is reachable.
            import os
            from urllib.parse import unquote
            name = os.path.basename(unquote(name))
            ext = os.path.splitext(name)[1].lower()
            path = os.path.join(ASSETS_DIR, name)
            if ext not in ASSET_TYPES or not os.path.isfile(path):
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            with open(path, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", ASSET_TYPES[ext])
            self.send_header("Cache-Control", "max-age=300")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def single(self, q):
            # Long-poll: with ?since=<id>, wait until a newer frame exists, so the page gets
            # near-realtime updates with one plain image request per frame (works everywhere).
            if "since" in q:
                try:
                    screen.wait_frame(int(q["since"][0]), 5.0)
                except ValueError:
                    pass
            jpg, fid = screen.jpeg(quality)
            jpg = jpg or b""
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self._cors()
            self.send_header("Access-Control-Expose-Headers", "X-Frame-Id")
            self.send_header("X-Frame-Id", str(fid))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(jpg)))
            self.end_headers()
            try:
                self.wfile.write(jpg)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def stream(self):          # multipart MJPEG, kept as a fallback for a plain <img>
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self._cors()
            self.end_headers()
            last, min_dt = 0, 1.0 / fps
            try:
                while True:
                    last = screen.wait_frame(last, 2.0)
                    jpg, _ = screen.jpeg(quality)
                    if not jpg:
                        time.sleep(0.1)
                        continue
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n"
                                     % len(jpg))
                    self.wfile.write(jpg)
                    self.wfile.write(b"\r\n")
                    time.sleep(min_dt)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
    return H


def main():
    ap = argparse.ArgumentParser(description="SampleScope: your MPC Sample's screen, pads and sound in one browser tab.")
    ap.add_argument("--version", action="version", version="SampleScope " + app_version())
    ap.add_argument("host", help="MPC address, e.g. 192.168.155.1")
    ap.add_argument("--password", default=os.environ.get("MPC_RSCR_PASSWORD"),
                    help="Remote Screen password (or set MPC_RSCR_PASSWORD)")
    ap.add_argument("--mpc-port", type=int, default=7447)
    ap.add_argument("--port", type=int, default=8765, help="local web port (default 8765)")
    ap.add_argument("--fps", type=float, default=30.0)
    ap.add_argument("--quality", type=int, default=92 if sys.platform.startswith("win") else 80,
                    help="JPEG quality of the screen (default 92 on Windows, 80 on macOS)")
    ap.add_argument("--page", default=None, help="app page to serve at / (default: samplescope.html beside this script)")
    ap.add_argument("--save", help="save one frame to this file and exit (for testing)")
    ap.add_argument("--seconds", type=float, default=0, help="with --save: collect this long first")
    # Audio passthrough (MPC USB In 1/2 -> your output), in the same process, lowest latency.
    ap.add_argument("--no-audio", action="store_true", help="do not pass the MPC's USB audio through")
    ap.add_argument("--no-browser", action="store_true", help="do not open the page in your browser")
    ap.add_argument("--audio-in", default="MPC Sample", help='audio input name (default "MPC Sample")')
    ap.add_argument("--audio-out", default=None, help="audio output name (default: system output)")
    ap.add_argument("--audio-blocksize", type=int, default=128, help="audio frames/block (default 128; 64 = less delay, 256 = more headroom)")
    ap.add_argument("--audio-margin", type=int, default=64, help="extra audio buffer frames (default 64; it also grows by itself after a dropout)")
    ap.add_argument("--audio-exclusive", action="store_true",
                    help="Windows: lowest audio latency (WASAPI exclusive), but other apps go silent while it runs")
    ap.add_argument("--audio-shared", action="store_true", help=argparse.SUPPRESS)   # shared is the default now; kept for old commands
    ap.add_argument("--audio-tight", action="store_true", help="old direct full-duplex audio: lowest latency, no drift correction")
    ap.add_argument("--audio-stats", action="store_true", help="print audio buffer/clock stats every 5 s")
    ap.add_argument("--audio-safe", action="store_true", help=argparse.SUPPRESS)   # old flag; clean mode is the default now
    args = ap.parse_args()
    if not args.password:
        sys.exit("No password. Pass --password or set MPC_RSCR_PASSWORD. "
                 "Get one from the MPC: MIDI Config > Dev Enhancements (Beta) > Remote Screen.")

    screen = RemoteScreen(args.host, args.password, args.mpc_port)

    # For a quick test, connect and dump one frame.
    if args.save:
        try:
            screen.connect()
        except (ProtocolError, OSError) as e:
            sys.exit("Could not connect: %s" % e)
        print("connected and authenticated to %s" % args.host, flush=True)
        stop = {}
        threading.Thread(target=screen.run, kwargs={"on_stop": lambda e: stop.setdefault("e", e)},
                         daemon=True).start()
        deadline = time.time() + (args.seconds or 1.5)
        while time.time() < deadline and "e" not in stop:
            time.sleep(0.1)
        jpg, _ = screen.jpeg(args.quality)
        if jpg:
            open(args.save, "wb").write(jpg)
            print("saved %s (%dx%d)" % (args.save, screen.w, screen.h))
        else:
            print("no frame received%s" % (": " + str(stop["e"]) if "e" in stop else ""))
        return

    # Bind the web server FIRST (before the slow MPC login) so the chosen port cannot be taken
    # from under us. Try a list of ports the PAGE also knows, so the two still find each other if
    # the default is already used by another app (a common cause of a blank screen panel).
    ThreadingHTTPServer.allow_reuse_address = True
    page = lambda: load_page(args.page)
    audio = None if args.no_audio else AudioManager(args)
    handler = make_handler(screen, args.quality, args.fps, page, route_name=args.audio_in, audio=audio)
    candidates = [args.port] + [p for p in PAGE_PORTS if p != args.port]
    srv = None
    for p in candidates:
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", p), handler)
            break
        except OSError:
            continue
    if srv is None:
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = "http://127.0.0.1:%d/" % port
    if port != args.port:
        print("port %d was busy; serving on %d instead" % (args.port, port), flush=True)
    print("\n  SampleScope %s" % app_version(), flush=True)
    print("\n  >>> Open this in Chrome:  %s\n" % url, flush=True)
    print("      (the pads + screen are all on that page; Ctrl+C here to stop)", flush=True)

    if not args.no_browser:
        threading.Timer(1.0, open_browser, args=(url,)).start()
    # "Sample from PC" left on by a previous run that stopped abruptly? Put the old output back first,
    # before the audio starts (so the audio picks the real output, not the MPC).
    try:
        import audio_route
        if audio_route.status(args.audio_in).get("pending_restore"):
            r = audio_route.restore()
            print("  restored your sound output to %s (Sample from PC was left on)" % r.get("output"), flush=True)
        import atexit
        atexit.register(lambda: audio_route.status(args.audio_in).get("pending_restore") and audio_route.restore())
    except Exception:
        pass
    if audio is not None:
        # --audio-out wins; otherwise the output last picked in the page's "Hear on" menu
        audio.start(args.audio_out or load_settings().get("audio_out"))
        import atexit
        atexit.register(audio.stop)

    # Keep the web server up and reconnect to the MPC whenever the stream drops, so a blip never
    # takes the page down. The last frame stays on screen while reconnecting.
    first = True
    try:
        while True:
            try:
                screen.connect()
                print("connected and authenticated to %s" % args.host, flush=True)
                screen.run(on_stop=lambda e: print("stream ended: %s — reconnecting…" % e, flush=True))
            except (ProtocolError, OSError) as e:
                if first:
                    print("could not connect to the MPC: %s" % e, flush=True)
                    print("  check: Remote Screen is on, the password is current, the MPC is reachable.",
                          flush=True)
                else:
                    print("reconnect failed: %s" % e, flush=True)
            first = False
            time.sleep(3)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
