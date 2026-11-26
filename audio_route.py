#!/usr/bin/env python3
"""audio_route.py - switch the computer's default sound output (for "Sample from PC").

Turning "Sample from PC" on makes the MPC Sample the default output, so everything the computer
plays goes into the MPC over USB and the MPC can sample it (Source: USB). Turning it off puts the
previous output back. The previous output is also saved to a small file, so it is restored on the
next start if SampleScope ever stops while the switch is on.

Uses only what the OS provides, through ctypes - no extra packages:
  Windows: the Core Audio endpoint API (IMMDeviceEnumerator) and the policy-config interface that
           the Sound control panel itself uses to set the default device.
  macOS:   Core Audio's kAudioHardwarePropertyDefaultOutputDevice.

    python audio_route.py --list                 outputs and the current default
    python audio_route.py --to "MPC Sample"      make the first output matching the name the default
    python audio_route.py --restore              put back the output saved by the last --to
"""
import argparse
import json
import os
import sys

IS_WIN = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"
STATE_FILE = os.path.join(os.path.expanduser("~"), ".samplescope-audio-route.json")


class RouteError(Exception):
    pass


# =================================================================================================
# Windows
# =================================================================================================
if IS_WIN:
    import ctypes
    from ctypes import POINTER, byref, c_uint, c_void_p, c_wchar_p, HRESULT
    from ctypes import wintypes

    class GUID(ctypes.Structure):
        _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16), ("Data3", ctypes.c_uint16),
                    ("Data4", ctypes.c_ubyte * 8)]

        @classmethod
        def of(cls, s):
            g = cls()
            ctypes.oledll.ole32.CLSIDFromString(c_wchar_p(s), byref(g))
            return g

    class PROPERTYKEY(ctypes.Structure):
        _fields_ = [("fmtid", GUID), ("pid", wintypes.DWORD)]

    class PROPVARIANT(ctypes.Structure):
        _fields_ = [("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort), ("r2", ctypes.c_ushort),
                    ("r3", ctypes.c_ushort), ("ptr", c_void_p), ("pad", c_void_p)]

    CLSID_MMDeviceEnumerator = "{BCDE0395-E52F-467C-8E3D-C4579291692E}"
    IID_IMMDeviceEnumerator = "{A95664D2-9614-4F35-A746-DE8DB63617E6}"
    CLSID_PolicyConfigClient = "{870AF99C-171D-4F9E-AF0D-E63DF40C2BC9}"
    IID_IPolicyConfig = "{F8679F50-850A-41CF-9C72-430F290290C8}"
    PKEY_FriendlyName = ("{A45C254E-DF1C-4EFD-8020-67D146A850E0}", 14)
    eRender, DEVICE_STATE_ACTIVE, STGM_READ, VT_LPWSTR = 0, 1, 0, 31
    ROLES = (0, 1, 2)                    # eConsole, eMultimedia, eCommunications
    CLSCTX_ALL = 23

    def _vcall(obj, index, argtypes, *args, restype=HRESULT):
        """Call method `index` of the COM object `obj` through its vtable (HRESULT errors raise OSError)."""
        vtbl = ctypes.cast(obj, POINTER(POINTER(c_void_p))).contents
        return ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)(vtbl[index])(obj, *args)

    def _release(obj):
        if obj:
            _vcall(obj, 2, [], restype=ctypes.c_ulong)

    def _create(clsid, iid):
        try:
            ctypes.oledll.ole32.CoInitializeEx(None, 0)   # COINIT_MULTITHREADED
        except OSError:
            pass                                          # already initialised in this thread: fine
        obj = c_void_p()
        hr = ctypes.windll.ole32.CoCreateInstance(byref(GUID.of(clsid)), None, CLSCTX_ALL,
                                                  byref(GUID.of(iid)), byref(obj))
        if hr < 0:
            raise RouteError("CoCreateInstance failed (HRESULT 0x%08X)" % (hr & 0xFFFFFFFF))
        return obj

    def _device_id(dev):
        p = c_wchar_p()
        _vcall(dev, 5, [POINTER(c_wchar_p)], byref(p))                              # IMMDevice::GetId
        try:
            return p.value
        finally:
            ctypes.windll.ole32.CoTaskMemFree(p)

    def _device_name(dev):
        store = c_void_p()
        _vcall(dev, 4, [wintypes.DWORD, POINTER(c_void_p)], STGM_READ, byref(store))  # OpenPropertyStore
        try:
            key = PROPERTYKEY(GUID.of(PKEY_FriendlyName[0]), PKEY_FriendlyName[1])
            pv = PROPVARIANT()
            _vcall(store, 5, [POINTER(PROPERTYKEY), POINTER(PROPVARIANT)], byref(key), byref(pv))  # GetValue
            name = ctypes.wstring_at(pv.ptr) if pv.vt == VT_LPWSTR and pv.ptr else ""
            ctypes.windll.ole32.PropVariantClear(byref(pv))
            return name
        finally:
            _release(store)

    def list_outputs():
        try:
            enum = _create(CLSID_MMDeviceEnumerator, IID_IMMDeviceEnumerator)
            try:
                coll = c_void_p()
                _vcall(enum, 3, [ctypes.c_int, wintypes.DWORD, POINTER(c_void_p)],
                       eRender, DEVICE_STATE_ACTIVE, byref(coll))                     # EnumAudioEndpoints
                try:
                    count = c_uint()
                    _vcall(coll, 3, [POINTER(c_uint)], byref(count))                   # GetCount
                    out = []
                    for i in range(count.value):
                        dev = c_void_p()
                        _vcall(coll, 4, [c_uint, POINTER(c_void_p)], i, byref(dev))    # Item
                        try:
                            out.append({"id": _device_id(dev), "name": _device_name(dev)})
                        finally:
                            _release(dev)
                    return out
                finally:
                    _release(coll)
            finally:
                _release(enum)
        except OSError as e:
            raise RouteError("listing sound outputs failed: %s" % e)

    def default_output(role=1):
        try:
            enum = _create(CLSID_MMDeviceEnumerator, IID_IMMDeviceEnumerator)
            try:
                dev = c_void_p()
                try:
                    _vcall(enum, 4, [ctypes.c_int, ctypes.c_int, POINTER(c_void_p)],
                           eRender, role, byref(dev))                                 # GetDefaultAudioEndpoint
                except OSError:
                    return None                                                       # no default output at all
                try:
                    return {"id": _device_id(dev), "name": _device_name(dev)}
                finally:
                    _release(dev)
            finally:
                _release(enum)
        except OSError as e:
            raise RouteError("reading the default output failed: %s" % e)

    def set_default_output(dev_id):
        try:
            pc = _create(CLSID_PolicyConfigClient, IID_IPolicyConfig)
            try:
                for role in ROLES:
                    _vcall(pc, 13, [c_wchar_p, ctypes.c_int], dev_id, role)          # SetDefaultEndpoint
            finally:
                _release(pc)
        except OSError as e:
            raise RouteError("setting the default output failed: %s" % e)


# =================================================================================================
# macOS
# =================================================================================================
elif IS_MAC:
    import ctypes
    import ctypes.util
    from ctypes import byref, c_uint32, c_void_p, c_int32, sizeof

    _ca = ctypes.CDLL(ctypes.util.find_library("CoreAudio"))
    _cf = ctypes.CDLL(ctypes.util.find_library("CoreFoundation"))

    class _Addr(ctypes.Structure):
        _fields_ = [("mSelector", c_uint32), ("mScope", c_uint32), ("mElement", c_uint32)]

    def _fcc(s):
        return int.from_bytes(s.encode(), "big")

    SYSTEM = 1
    GLOBAL, OUTPUT, MAIN = _fcc("glob"), _fcc("outp"), 0
    for f in ("AudioObjectGetPropertyDataSize", "AudioObjectGetPropertyData", "AudioObjectSetPropertyData"):
        getattr(_ca, f).restype = c_int32
    _cf.CFStringGetCString.argtypes = [c_void_p, ctypes.c_char_p, ctypes.c_long, c_uint32]
    _cf.CFStringGetCString.restype = ctypes.c_bool
    _cf.CFRelease.argtypes = [c_void_p]

    def _get(obj, selector, scope=GLOBAL):
        a = _Addr(_fcc(selector), scope, MAIN)
        size = c_uint32()
        if _ca.AudioObjectGetPropertyDataSize(obj, byref(a), 0, None, byref(size)):
            return None
        buf = ctypes.create_string_buffer(size.value)
        if _ca.AudioObjectGetPropertyData(obj, byref(a), 0, None, byref(size), buf):
            return None
        return buf.raw[:size.value]

    def _name(dev):
        a = _Addr(_fcc("lnam"), GLOBAL, MAIN)
        ref = c_void_p()
        size = c_uint32(sizeof(c_void_p))
        if _ca.AudioObjectGetPropertyData(dev, byref(a), 0, None, byref(size), byref(ref)) or not ref:
            return ""
        out = ctypes.create_string_buffer(512)
        ok = _cf.CFStringGetCString(ref, out, 512, 0x08000100)          # kCFStringEncodingUTF8
        _cf.CFRelease(ref)
        return out.value.decode("utf-8", "replace") if ok else ""

    def _has_output(dev):
        streams = _get(dev, "stm#", OUTPUT)
        return bool(streams)

    def list_outputs():
        raw = _get(SYSTEM, "dev#") or b""
        ids = [int.from_bytes(raw[i:i + 4], "little") for i in range(0, len(raw), 4)]
        return [{"id": str(d), "name": _name(d)} for d in ids if _has_output(d)]

    def default_output(role=None):
        raw = _get(SYSTEM, "dOut")
        if not raw:
            return None
        d = int.from_bytes(raw[:4], "little")
        return {"id": str(d), "name": _name(d)}

    def set_default_output(dev_id):
        a = _Addr(_fcc("dOut"), GLOBAL, MAIN)
        v = c_uint32(int(dev_id))
        err = _ca.AudioObjectSetPropertyData(SYSTEM, byref(a), 0, None, sizeof(v), byref(v))
        if err:
            raise RouteError("setting the default output failed (OSStatus %d)" % err)

else:
    def list_outputs():
        raise RouteError("switching the sound output is only supported on Windows and macOS")

    def default_output(role=None):
        return None

    def set_default_output(dev_id):
        raise RouteError("switching the sound output is only supported on Windows and macOS")


# =================================================================================================
# The switch
# =================================================================================================

def find_output(name):
    for d in list_outputs():
        if name.lower() in d["name"].lower():
            return d
    return None


def route_to(name="MPC Sample"):
    """Make the output matching `name` the default; remember the current one to restore later."""
    target = find_output(name)
    if not target:
        raise RouteError("no sound output matching %r (is the MPC connected by USB?)" % name)
    current = default_output()
    if current and current["id"] != target["id"]:
        with open(STATE_FILE, "w") as f:
            json.dump({"previous": current}, f)
    set_default_output(target["id"])
    return {"on": True, "output": target["name"], "previous": current["name"] if current else None}


def restore():
    """Put back the output saved by route_to (no-op if there is nothing saved)."""
    try:
        with open(STATE_FILE) as f:
            prev = json.load(f).get("previous")
    except (OSError, ValueError):
        return {"on": False, "output": (default_output() or {}).get("name")}
    if prev:
        ids = {d["id"] for d in list_outputs()}
        if prev["id"] in ids:
            set_default_output(prev["id"])
    try:
        os.remove(STATE_FILE)
    except OSError:
        pass
    return {"on": False, "output": prev["name"] if prev else None}


def status(name="MPC Sample"):
    cur = default_output()
    on = bool(cur and name.lower() in cur["name"].lower())
    return {"on": on, "output": cur["name"] if cur else None, "pending_restore": os.path.exists(STATE_FILE)}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--list", action="store_true")
    g.add_argument("--to", metavar="NAME")
    g.add_argument("--restore", action="store_true")
    a = ap.parse_args()
    try:
        if a.to:
            print(json.dumps(route_to(a.to)))
        elif a.restore:
            print(json.dumps(restore()))
        else:
            cur = default_output()
            for d in list_outputs():
                print(("* " if cur and d["id"] == cur["id"] else "  ") + d["name"])
            print(json.dumps(status()))
    except RouteError as e:
        sys.exit("audio_route: %s" % e)


if __name__ == "__main__":
    main()
