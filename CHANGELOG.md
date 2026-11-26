# Changelog

## [1.2.0] - 2026-11-26

Windows sound and screen polish. macOS audio is unchanged (verified bit-for-bit identical to 1.1.0).

- **Crisp** (Windows): one click plays the MPC untouched — exclusive mode skips Windows' mixer, effects/EQ software and
  resampling, like the Mac. Remembered; the page tells you if another app is holding the output.
- **Windows: dropouts handled in one step.** If the MPC's audio pauses (seen on Windows, not on Mac), SampleScope now
  measures how long the pause was when the audio comes back and sizes the buffer to cover it at once — one dropout
  instead of a string of them (buffer capped at 50 ms). The console says how long the MPC was silent. If the MPC stops
  sending audio altogether, SampleScope notices within 1.5 s and reopens the audio by itself.
  (macOS audio is unchanged — verified bit-for-bit identical to 1.1.0.)
- **Smoother MPC screen** (default on Windows; on macOS pick **Smooth** to try it): "sharp-smooth" scaling (whole-number enlargement, then smoothed to fit) gives even, crisp,
  anti-aliased pixels like the MPC's own screen; on Windows, frames are sent at higher quality with full colour detail.
  **Smooth / Pixel** choice on the screen panel.
- No more horizontal scrollbar flashing at the bottom of the page; long MIDI log lines wrap; moved panels can't be
  dropped off the right edge.

## [1.1.0] - 2026-11-26

Sample from your computer without unplugging, pick where you hear the MPC, and clean audio on Windows.
Tested on Windows and macOS with a real MPC Sample.

- **Sample from PC**: the MPC Sample has one USB port, so you can't plug a phone in while SampleScope uses it — you
  don't need to. One button makes the MPC the computer's sound output, so anything playing on the computer can be
  sampled (on the MPC: Source **USB**, Monitor On). A strip in the page reminds you of the MPC settings. Click again — or
  just close SampleScope — to get your normal output back; it's restored on the next start even after a crash.
- **Hear on**: choose where you hear the MPC (headphones, speakers, TV…) from a menu in the page. Switching restarts only
  the audio, and your choice is remembered.
- **Windows: your other apps stay audible.** The output is shared again (only the MPC's input is taken exclusively, for
  smooth low-latency audio), so YouTube and everything else keep playing. `--audio-exclusive` still gives the lowest
  latency if you don't need that.
- **No more dropouts on Windows**: before playing, the audio measures your system's real timing and sizes its buffer to
  fit. About 12 ms of buffer on Windows, ~7 ms on a Mac. If a dropout ever happens later, it recovers in 30 ms.
- SampleScope's own audio never plays into the MPC, so there's no echo loop.

## [1.1.0-beta.1] - 2026-11-26

Test build of the next version, from the `pc-sampling` branch. Please report anything that breaks.

- **Sample from PC**: one button makes the MPC the computer's sound output, so anything playing on the computer can be
  sampled (MPC Source: USB) without unplugging SampleScope. Click again — or just close SampleScope — to get your normal
  output back; it's restored on the next start even after a crash. Windows and macOS.
- **Windows: your other apps stay audible.** Audio now uses WASAPI shared mode by default (like macOS). The previous
  lowest-latency mode, which silenced other apps, is still there as `--audio-exclusive`.
- SampleScope's own audio never plays into the MPC, so there's no echo loop when the MPC is the default output.

## [1.0.0] - 2026-11-26

First stable release, for **Windows** and **macOS** (both tested with a real MPC Sample).

- **Live MPC screen** in the browser: SampleScope logs in to the MPC Sample's Remote Screen itself
  (no Akai viewer needed), keeps the connection alive and reconnects on its own.
- **Pads, knobs and MIDI log** through Web MIDI, with velocity glow, hit counters, hits/min and tempo.
- **Play the MPC from the page**: click/tap the on-screen pads or use the keyboard (needs Pad MIDI In on).
- **Low-latency, clean audio** of the MPC's USB In 1/2 (~7 ms), drift-corrected, in its own process.
- **7 themes** (Studio, Mindgrinder VHS, Luna 2001, Neon Grid, Amber CRT, Hi-Fi 1977, Pocket LCD),
  movable/resizable panels, compact and OBS modes.
- One-double-click launchers for both systems, and a **START HERE.txt** in each download.

Since 1.0.0-beta.1:
- macOS confirmed on real hardware: screen, sound, pads and playing the MPC.
- Mac: when Chrome sees no MIDI inputs, the page says to quit Chrome (Cmd+Q) and reopen it — Chrome on
  macOS only finds MIDI devices that were plugged in when it started.
- Release builds use the current GitHub Actions versions.

## [1.0.0-beta.1] - 2026-11-26

First versioned release, with downloads for Windows and macOS. macOS is new and still being tested on
real hardware — please report anything that breaks.

- **Live MPC screen** in the browser: SampleScope logs in to the MPC Sample's Remote Screen itself
  (no Akai viewer needed), keeps the connection alive and reconnects on its own.
- **Pads, knobs and MIDI log** through Web MIDI, with velocity glow, hit counters, hits/min and tempo.
- **Play the MPC from the page**: click/tap the on-screen pads or use the keyboard (needs Pad MIDI In on).
- **Low-latency audio** of the MPC's USB In 1/2 (~7 ms), drift-corrected so it doesn't crackle, in its own
  high-priority process.
- **7 themes** (Studio, Mindgrinder VHS, Luna 2001, Neon Grid, Amber CRT, Hi-Fi 1977, Pocket LCD),
  movable/resizable panels, compact and OBS modes.
- **macOS**: `install.command` / `start.command`, Core Audio, opens Chrome/Edge.
- **Windows**: `install.bat` / `start.bat`.
- Version shown in the page header and by `screen_bridge.py --version`.
