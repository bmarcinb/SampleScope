# Changelog

## [Unreleased]

- **macOS tested on real hardware** with an MPC Sample: screen, sound, pads and playing the MPC all work.
- Mac: when Chrome sees no MIDI inputs, the page now says to quit Chrome (Cmd+Q) and reopen it —
  Chrome on macOS only finds MIDI devices that were plugged in when it started.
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
