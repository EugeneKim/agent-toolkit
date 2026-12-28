---
name: screen-recording
description: Records the user's screen, microphone and computer sound to an MP4 video with the screen-recorder tools. Use when the user asks to record their screen, or to capture a demo or a bug on video.
license: MIT
compatibility: Requires ffmpeg. Works on Windows and Linux with X11.
---

# Screen recording

- **Preflight dependencies before starting**:
  - Verify `ffmpeg` is available, or `FFMPEG_PATH` points to a valid executable.
  - Verify `uv` is available; it starts the server and installs declared Python dependencies.
  - On Linux, verify an X11 session and PulseAudio or PipeWire if audio is requested.
  - If a tool reports a missing dependency, stop and give the user the specific installation step. Do not retry until it is resolved.
- **Only record when the user asks.** Everything on screen and everything audible is captured, so remind them in one line to hide anything private first.
- **Start** with `start_recording`:
  - Set `duration_seconds` only if the user gave a length. Otherwise the recording runs until it is stopped.
  - Sound is on by default: microphone and computer sound, both at 100%.
    - Set `mic_volume` or `system_volume` (percent, 0–300) if the user wants one louder or quieter.
    - Use 0 to leave a source out, for example `mic_volume: 0` for "no microphone".
    - Volumes over 100 can distort loud sound.
  - Set `region` (`x`, `y`, `width`, `height`) or `screen` only if the user asked for part of the screen or another display.
  - Tell the user that recording has started, what sound is being recorded, and that they can say "stop recording". Without a length, remind them that it keeps recording until they do. If the result says a sound source was left out, pass that on.
- **Stop** with `stop_recording` when the user says so, or when the steps you were recording are done. Give the user the saved file path.
- **Check** with `recording_status` if you're not sure whether a recording is running.
- **Never** upload or share a recording unless the user asks.

If a tool reports a problem, pass its message on. It explains the fix:
- installing ffmpeg
- Linux needing an X11 session
