#!/usr/bin/env python3
"""SampleScope smoke test - runs on Windows, macOS and Linux with no MPC attached.

1. A fake MPC Sample speaks the Remote Screen protocol (login with a test password, an LZ4 keyframe,
   a zstd tile update, pings); the real bridge client logs in and must decode the exact pixels.
2. The bridge's web server serves the page (fresh on every load), theme files, the screen image,
   and refuses paths outside assets/.
3. The audio engine keeps two drifting clocks in step with no dropouts and low distortion.
4. usb_audio.py loads and can list audio devices on this OS (skipped if PortAudio is missing).

Run:  python tests/smoke_test.py
"""
import hashlib
import hmac
import http.client
import os
import socket
import struct
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import lz4.block
import numpy as np
import zstandard

import screen_bridge as sb
import usb_audio as ua

FAILS = []


def check(name, ok, detail=""):
    print(("PASS  " if ok else "FAIL  ") + name + (("  - " + detail) if detail else ""), flush=True)
    if not ok:
        FAILS.append(name)


# ---------------------------------------------------------------------------------------------
# 1. fake MPC
# ---------------------------------------------------------------------------------------------

PASSWORD = "TESTPASS"
W, H = 320, 240


def msg(t, payload):
    return bytes([t]) + struct.pack("<I", len(payload)) + payload


def recv_exact(c, n):
    b = b""
    while len(b) < n:
        d = c.recv(n - len(b))
        if not d:
            raise EOFError
        b += d
    return b


def fake_mpc(server_sock, stats):
    c, _ = server_sock.accept()
    c.settimeout(10)
    try:
        sn = os.urandom(16)
        c.sendall(msg(1, b"RSCR" + b"\x02\x00\x01\x00" + sn))
        h = recv_exact(c, 5)
        resp = recv_exact(c, struct.unpack_from("<I", h, 1)[0])
        key = hashlib.pbkdf2_hmac("sha256", PASSWORD.encode(), b"remote-screen/v1", 10000, 32)
        cn, proof = resp[:16], resp[16:48]
        ok = h[0] == 2 and hmac.compare_digest(proof, hmac.new(key, b"RSCR-client" + sn + cn, hashlib.sha256).digest())
        stats["login_ok"] = ok
        if not ok:
            c.sendall(msg(3, b"\x00" + bytes([21]) + b"authentication failed"))
            return
        c.sendall(msg(3, b"\x01" + hmac.new(key, b"RSCR-server" + sn + cn, hashlib.sha256).digest()))
        c.sendall(msg(4, struct.pack("<HH", W, H) + b"\x20\x10\x08\x08\x08\x00\x08\x03MPC\x00\x07\x07"))
        # keyframe: whole screen, LZ4 (fmt 1). BGRA with a gradient so every pixel is distinct-ish.
        x = np.arange(W, dtype=np.uint8)[None, :].repeat(H, 0)
        y = np.arange(H, dtype=np.uint8)[:, None].repeat(W, 1)
        bgra = np.stack([x, y, (x ^ y), np.full_like(x, 255)], -1).tobytes()
        stats["key_bgra"] = bgra
        comp = lz4.block.compress(bgra, store_size=False)
        c.sendall(msg(5, struct.pack("<IBH", 1, 0, 1) + struct.pack("<HHHHH", 0, 0, W, H, 1)
                      + struct.pack("<I", len(comp)) + comp))
        # update: a 32x32 tile at (64, 32), zstd (fmt 2), solid BGRA (10, 20, 230, 255) -> red-ish
        tile = bytes([10, 20, 230, 255]) * (32 * 32)
        zc = zstandard.ZstdCompressor().compress(tile)
        c.sendall(msg(5, struct.pack("<IBH", 2, 0, 1) + struct.pack("<HHHHH", 64, 32, 32, 32, 2)
                      + struct.pack("<I", len(zc)) + zc))
        # read acks / pings for a moment
        c.settimeout(3)
        t_end = time.time() + 2.5
        while time.time() < t_end:
            try:
                h = recv_exact(c, 5)
            except (socket.timeout, EOFError):
                break
            body = recv_exact(c, struct.unpack_from("<I", h, 1)[0])
            if h[0] == 6:
                stats.setdefault("acks", []).append(struct.unpack_from("<I", body, 0)[0])
            elif h[0] == 9:
                stats["pings"] = stats.get("pings", 0) + 1
                c.sendall(msg(10, body))
    finally:
        c.close()


def test_protocol():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    stats = {}
    t = threading.Thread(target=fake_mpc, args=(srv, stats), daemon=True)
    t.start()
    screen = sb.RemoteScreen("127.0.0.1", PASSWORD, port)
    try:
        screen.connect()
        connected = True
    except Exception as e:
        connected = False
        check("login to fake MPC", False, str(e))
        return
    check("login to fake MPC (mutual proof)", connected and stats.get("login_ok"))
    threading.Thread(target=screen.run, daemon=True).start()
    deadline = time.time() + 5
    while time.time() < deadline and screen.frame_id < 2:
        time.sleep(0.05)
    check("geometry 320x240", (screen.w, screen.h) == (W, H), "%sx%s" % (screen.w, screen.h))
    check("decoded LZ4 keyframe + zstd tile", screen.frame_id >= 2, "frame_id %d" % screen.frame_id)
    fb = screen.fb
    key = stats.get("key_bgra", b"")
    px = lambda buf, xx, yy: buf[(yy * W + xx) * 4:(yy * W + xx) * 4 + 4]
    check("keyframe pixels exact", px(fb, 5, 7) == px(key, 5, 7) and px(fb, 300, 200) == px(key, 300, 200))
    check("tile pixels exact", px(fb, 64, 32) == bytes([10, 20, 230, 255]) and px(fb, 95, 63) == bytes([10, 20, 230, 255])
          and px(fb, 96, 63) == px(key, 96, 63))
    t.join(timeout=6)
    check("frames acknowledged", stats.get("acks", [])[:2] == [1, 2], str(stats.get("acks")))
    check("keep-alive ping sent", stats.get("pings", 0) >= 1, "pings %d" % stats.get("pings", 0))
    jpg, _ = screen.jpeg()
    check("JPEG encode", jpg[:2] == b"\xff\xd8")

    # wrong password must be refused with a readable message
    srv2 = socket.socket(); srv2.bind(("127.0.0.1", 0)); srv2.listen(1)
    st2 = {}
    threading.Thread(target=fake_mpc, args=(srv2, st2), daemon=True).start()
    try:
        sb.RemoteScreen("127.0.0.1", "WRONG", srv2.getsockname()[1]).connect()
        check("wrong password refused", False)
    except sb.ProtocolError as e:
        check("wrong password refused", "authentication failed" in str(e), str(e))


# ---------------------------------------------------------------------------------------------
# 2. web server
# ---------------------------------------------------------------------------------------------

def test_web():
    from http.server import ThreadingHTTPServer
    screen = sb.RemoteScreen("x", "y")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), sb.make_handler(screen, 80, 15, lambda: sb.load_page()))
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def get(path):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("GET", path)
        r = c.getresponse()
        return r.status, r.getheader("Content-Type") or "", r.read()

    st, ct, body = get("/")
    check("page served at /", st == 200 and b"SampleScope" in body and "html" in ct)
    st, ct, _ = get("/assets/themes.css")
    check("themes.css served", st == 200 and "css" in ct)
    st, ct, body = get("/screen.jpg?t=1")
    check("screen.jpg placeholder", st == 200 and body[:2] == b"\xff\xd8")
    st, _, _ = get("/assets/..%2Fscreen_bridge.py")
    check("path outside assets/ refused", st == 404)
    st, ct, body = get("/route")
    check("/route answers with JSON", st == 200 and "json" in ct and body.startswith(b"{"), body[:80].decode(errors="replace"))
    srv.shutdown()


# ---------------------------------------------------------------------------------------------
# 3. audio engine
# ---------------------------------------------------------------------------------------------

def test_audio_engine():
    fs, bs, drift = 48000, 128, 80e-6
    br = ua.DriftBridge(2, 1.0, bs * 2 + 64, fs)
    k_in = k_out = 0
    n_in = 0
    out = []
    rng = np.random.default_rng(3)
    j_in, j_out = rng.uniform(0, 0.001), rng.uniform(0, 0.001)   # each callback a little late, not cumulative
    while k_out * bs / fs < 20:
        t_in = (k_in + 1) * bs / (fs * (1 + drift)) + j_in
        t_out = (k_out + 1) * bs / fs + j_out
        if t_in <= t_out:
            n = np.arange(n_in, n_in + bs)
            x = (0.5 * np.sin(2 * np.pi * 55 * n / fs) + 0.25 * np.sin(2 * np.pi * 3000 * n / fs)).astype(np.float32)
            br.push(np.stack([x, x], 1)); n_in += bs; k_in += 1; j_in = rng.uniform(0, 0.001)
        else:
            o = np.zeros((bs, 2), np.float32); br.pull(o); out.append(o[:, 0].copy())
            k_out += 1; j_out = rng.uniform(0, 0.001)
    y = np.concatenate(out)[fs * 10: fs * 10 + (1 << 17)]
    Y = np.abs(np.fft.rfft(y * np.kaiser(len(y), 20))) ** 2
    f = np.fft.rfftfreq(len(y), 1 / fs)
    sig = (np.abs(f - 55) < 25) | (np.abs(f - 3000) < 25)
    thdn = 10 * np.log10(Y[~sig & (f > 20)].sum() / Y[sig].sum())
    check("audio: no dropouts with drifting clocks", br.dropouts == 0, "dropouts %d" % br.dropouts)
    check("audio: clean (distortion+noise < -70 dB)", thdn < -70, "%.1f dB" % thdn)


# ---------------------------------------------------------------------------------------------
# 4. this OS's audio library
# ---------------------------------------------------------------------------------------------

def test_sound_library():
    print("platform: %s  (usb_audio IS_WIN=%s IS_MAC=%s)" % (sys.platform, ua.IS_WIN, ua.IS_MAC))
    try:
        import sounddevice as sd
    except Exception as e:
        print("SKIP  sounddevice/PortAudio not available here: %s" % e)
        return
    apis = [a["name"] for a in sd.query_hostapis()]
    devs = sd.query_devices()
    check("audio library loads and lists devices", True, "host APIs %s, %d devices" % (apis, len(devs)))
    if sys.platform == "darwin":
        check("Core Audio present on macOS", any("Core Audio" in a for a in apis), str(apis))
    if sys.platform.startswith("win"):
        check("WASAPI present on Windows", any("WASAPI" in a for a in apis), str(apis))


# ---------------------------------------------------------------------------------------------
# 5. "Sample from PC": switching the default sound output (Windows / macOS)
# ---------------------------------------------------------------------------------------------

def test_route():
    import audio_route as ar
    if not (ar.IS_WIN or ar.IS_MAC):
        print("SKIP  sound output switching (Windows and macOS only)")
        return
    try:
        outs = ar.list_outputs()
        cur = ar.default_output()
    except ar.RouteError as e:
        check("list sound outputs", False, str(e))
        return
    check("list sound outputs", True, "%d outputs, default %s" % (len(outs), cur["name"] if cur else None))
    if not cur or len(outs) < 2:
        print("SKIP  switch round trip (this machine has fewer than 2 outputs)")
        return
    other = next(o for o in outs if o["id"] != cur["id"])
    moved = False
    try:
        ar.set_default_output(other["id"])
        moved = ar.default_output()["id"] == other["id"]
    finally:
        ar.set_default_output(cur["id"])
    check("switch the default output and back", moved and ar.default_output()["id"] == cur["id"],
          "%s -> %s -> %s" % (cur["name"], other["name"], ar.default_output()["name"]))


if __name__ == "__main__":
    test_protocol()
    test_web()
    test_audio_engine()
    test_sound_library()
    test_route()
    print("\n%s" % ("ALL PASSED" if not FAILS else "FAILED: " + ", ".join(FAILS)))
    sys.exit(1 if FAILS else 0)
