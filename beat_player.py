#!/usr/bin/env python3
"""beat_player.py - play a boom bap groove into an Akai MPC Sample over USB MIDI.

The MPC plays its own pads/samples; this script only sends notes (which pad, when, how hard).

Setup (Windows, once):
    py -m pip install mido python-rtmidi

Usage:
    py beat_player.py --list                 show MIDI ports
    py beat_player.py --probe                hit each pad note one by one, to learn which note is which pad
    py beat_player.py                        play the groove (90 BPM) until Ctrl+C
    py beat_player.py --bars 8               play 8 bars, then stop (good for recording into the MPC)
    py beat_player.py --clock                also send MIDI clock + start/stop (MPC set to sync to external clock)
    py beat_player.py --export beat.mid      write the groove to a MIDI file instead of playing (open it in FL)
    py beat_player.py --dry-run --bars 4     print the events without any MIDI

Pad notes default to the MPC Sample's chromatic layout: pad 1 = 36 ... pad 16 = 51.
Defaults: kick = pad 1, snare = pad 2, closed hat = pad 3, open hat = pad 4, perc = pad 5.
Change them with --kick/--snare/--hat/--ohat/--perc after running --probe.
"""

import argparse
import random
import sys
import time

STEPS = 16  # 16th notes per bar


# ------------------------------------------------------------------------------------------------
# The groove: 4-bar phrase. Each entry: step -> velocity. Bar 4 carries the fill.
# Steps: 0 1 2 3 | 4 5 6 7 | 8 9 10 11 | 12 13 14 15   (beat 1 = step 0, beat 2 = step 4 ...)
# ------------------------------------------------------------------------------------------------

def bar_pattern(bar, rng, variation):
    """Return {role: {step: velocity}} for bar index 0..3 of the phrase."""
    kick = {0: 118, 10: 104}
    snare = {4: 120, 12: 122}
    hat = {s: (96 if s % 4 == 0 else 74) for s in range(0, STEPS, 2)}
    ohat = {}
    perc = {}

    if bar == 1:                       # second bar: the classic "boom ... boom-boom"
        kick = {0: 118, 7: 92, 10: 108}
    if bar == 2:
        kick = {0: 118, 3: 84, 10: 104}
    if bar == 3:                       # fill bar
        kick = {0: 118, 10: 100}
        snare = {4: 120, 12: 118, 14: 86, 15: 100}
        ohat = {14: 90}
        hat.pop(14, None)

    # ghost snares and hat pickups, a little different each time round
    if rng.random() < 0.5 * variation:
        snare.setdefault(7, rng.randint(34, 48))
    if rng.random() < 0.4 * variation:
        snare.setdefault(15 if bar != 3 else 9, rng.randint(30, 44))
    if rng.random() < 0.35 * variation:
        hat[rng.choice([3, 7, 11, 15])] = rng.randint(50, 64)
    if bar in (1, 3) and rng.random() < 0.5 * variation:
        perc[rng.choice([6, 13])] = rng.randint(70, 90)

    return {"kick": kick, "snare": snare, "hat": hat, "ohat": ohat, "perc": perc}


def build_events(args, rng):
    """List of (time_s, type, note, velocity) for the whole run; type is 'on', 'off', 'clock', 'start', 'stop'."""
    step_s = 60.0 / args.bpm / 4.0
    swing = max(50.0, min(75.0, args.swing))
    notes = {"kick": args.kick, "snare": args.snare, "hat": args.hat, "ohat": args.ohat, "perc": args.perc}
    jitter = args.humanize / 1000.0
    events = []

    for b in range(args.bars):
        bar_t = b * STEPS * step_s
        pat = bar_pattern(b % 4, rng, args.variation)
        for role, hits in pat.items():
            for step, vel in hits.items():
                pair_t = (step // 2) * 2 * step_s
                t = bar_t + pair_t + (2 * step_s * swing / 100.0 if step % 2 else 0.0)
                if role != "kick" or step != 0:          # keep the downbeat kick tight
                    t += rng.uniform(-jitter, jitter)
                v = max(1, min(127, vel + rng.randint(-args.vel_spread, args.vel_spread)))
                t = max(0.0, t)
                events.append((t, "on", notes[role], v))
                events.append((t + args.gate / 1000.0, "off", notes[role], 0))

    if args.clock:
        total = args.bars * STEPS * step_s
        tick = 60.0 / args.bpm / 24.0
        events.append((0.0, "start", 0, 0))
        n = 0
        while n * tick < total:
            events.append((n * tick, "clock", 0, 0))
            n += 1
        events.append((total, "stop", 0, 0))

    order = {"start": 0, "clock": 1, "off": 2, "on": 3, "stop": 4}
    events.sort(key=lambda e: (e[0], order[e[1]]))
    return events


# ------------------------------------------------------------------------------------------------
# MIDI
# ------------------------------------------------------------------------------------------------

def open_port(name_hint):
    import mido
    names = mido.get_output_names()
    for n in names:
        if name_hint.lower() in n.lower():
            return mido.open_output(n), n
    sys.exit("No MIDI output matching %r. Ports: %s\nIs the MPC Sample plugged in by USB?" % (name_hint, names or "none"))


def send(port, ev, channel):
    import mido
    _, kind, note, vel = ev
    if kind == "on":
        port.send(mido.Message("note_on", note=note, velocity=vel, channel=channel))
    elif kind == "off":
        port.send(mido.Message("note_off", note=note, velocity=0, channel=channel))
    else:
        port.send(mido.Message(kind))


def play(events, port, channel, t0):
    """Send events on time, relative to the perf_counter() time t0."""
    for ev in events:
        target = t0 + ev[0]
        while True:
            left = target - time.perf_counter()
            if left <= 0:
                break
            time.sleep(left - 0.002 if left > 0.003 else 0)  # sleep, then spin the last ~2 ms
        send(port, ev, channel)


def all_notes_off(port, channel, notes):
    import mido
    for n in set(notes):
        port.send(mido.Message("note_off", note=n, velocity=0, channel=channel))


def export_midi(events, path, bpm):
    import mido
    mid = mido.MidiFile(ticks_per_beat=480)
    tr = mido.MidiTrack()
    mid.tracks.append(tr)
    tr.append(mido.MetaMessage("set_tempo", tempo=mido.bpm2tempo(bpm), time=0))
    tr.append(mido.MetaMessage("track_name", name="Boom Bap %d" % bpm, time=0))
    last = 0
    for t, kind, note, vel in events:
        if kind not in ("on", "off"):
            continue
        tick = int(round(t * bpm / 60.0 * 480))
        msg = "note_on" if kind == "on" else "note_off"
        tr.append(mido.Message(msg, note=note, velocity=vel, channel=9, time=tick - last))
        last = tick
    mid.save(path)


# ------------------------------------------------------------------------------------------------

def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--bpm", type=float, default=90.0)
    p.add_argument("--swing", type=float, default=58.0, help="50 = straight, 66 = triplet feel (default 58)")
    p.add_argument("--bars", type=int, default=0, help="bars to play (default: loop the 4-bar phrase until Ctrl+C)")
    p.add_argument("--variation", type=float, default=1.0, help="0 = same every time, 1 = ghost notes and pickups")
    p.add_argument("--humanize", type=float, default=6.0, help="timing jitter in ms (default 6)")
    p.add_argument("--vel-spread", type=int, default=6, help="random velocity +/- (default 6)")
    p.add_argument("--gate", type=float, default=60.0, help="note length in ms (default 60)")
    p.add_argument("--seed", type=int, default=None, help="repeat the exact same variation")
    p.add_argument("--kick", type=int, default=36)
    p.add_argument("--snare", type=int, default=37)
    p.add_argument("--hat", type=int, default=38)
    p.add_argument("--ohat", type=int, default=39)
    p.add_argument("--perc", type=int, default=40)
    p.add_argument("--channel", type=int, default=1, help="MIDI channel 1-16 (default 1)")
    p.add_argument("--port", default="MPC Sample", help="part of the MIDI output name (default 'MPC Sample')")
    p.add_argument("--clock", action="store_true", help="send MIDI clock and start/stop")
    p.add_argument("--list", action="store_true", help="list MIDI output ports")
    p.add_argument("--probe", nargs="?", const="36-51", help="hit notes one at a time (default 36-51)")
    p.add_argument("--export", metavar="FILE.mid", help="write a MIDI file instead of playing")
    p.add_argument("--dry-run", action="store_true", help="print events, send nothing")
    args = p.parse_args()
    ch = max(1, min(16, args.channel)) - 1

    if args.list:
        import mido
        print("\n".join(mido.get_output_names()) or "no MIDI outputs")
        return

    if args.probe:
        notes = []
        for part in args.probe.split(","):
            a, _, b = part.partition("-")
            notes += list(range(int(a), int(b or a) + 1))
        port, name = open_port(args.port)
        print("Probing on %s, channel %d. Note which pad lights up / which sound plays." % (name, ch + 1))
        import mido
        for n in notes:
            print("  note %3d" % n, flush=True)
            port.send(mido.Message("note_on", note=n, velocity=100, channel=ch))
            time.sleep(0.15)
            port.send(mido.Message("note_off", note=n, velocity=0, channel=ch))
            time.sleep(0.85)
        return

    rng = random.Random(args.seed)
    loop = args.bars == 0
    if loop:
        args.bars = 4
    events = build_events(args, rng)
    phrase_s = args.bars * STEPS * 60.0 / args.bpm / 4.0

    if args.export:
        export_midi(events, args.export, args.bpm)
        print("Wrote %s (%d bars, %.0f BPM)" % (args.export, args.bars, args.bpm))
        return

    if args.dry_run:
        for t, kind, note, vel in events:
            if kind == "on":
                bar = int(t // (phrase_s / args.bars)) + 1
                print("%7.3fs  bar %d  note %3d  vel %3d" % (t, bar, note, vel))
        print("%d hits over %d bars (%.2fs)" % (sum(e[1] == "on" for e in events), args.bars, phrase_s))
        return

    port, name = open_port(args.port)
    print("Playing boom bap at %.0f BPM, swing %.0f%%, on %s (ch %d). Ctrl+C to stop."
          % (args.bpm, args.swing, name, ch + 1))
    try:
        t0 = time.perf_counter() + 0.2
        if loop:
            # back-to-back 4-bar phrases, ghost notes re-rolled each time; with --clock the MPC
            # gets one start and a continuous clock (build_events adds start/stop per phrase, so drop them)
            first = True
            while True:
                evs = build_events(args, rng)
                if args.clock:
                    evs = [e for e in evs if e[1] not in (("stop",) if first else ("start", "stop"))]
                play(evs, port, ch, t0)
                t0 += phrase_s
                first = False
        else:
            play(events, port, ch, t0)
    except KeyboardInterrupt:
        pass
    finally:
        if args.clock:
            import mido
            port.send(mido.Message("stop"))
        all_notes_off(port, ch, [args.kick, args.snare, args.hat, args.ohat, args.perc])
        port.close()
        print("stopped")


if __name__ == "__main__":
    main()
