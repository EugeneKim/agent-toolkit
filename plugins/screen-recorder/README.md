# Screen Recorder

An [Agent Plugin](https://agent-toolkit.org/) that lets your agent record your screen, microphone and computer sound to an MP4 file with ffmpeg.

Ask things like "record my screen for 30 seconds", "start recording with the music at half volume" … "stop recording".

## Requirements

- **ffmpeg**:
  - Windows: `winget install Gyan.FFmpeg`
  - Linux: `sudo apt install ffmpeg`
- **uv** starts the recorder and installs Python if needed: [install uv](https://docs.astral.sh/uv/getting-started/installation/)

Restart your agent after installing them.

## How it works

The plugin adds three tools: `start_recording`, `stop_recording` and `recording_status`.

| | |
|---|---|
| Video | H.264 MP4, 30 fps, with the mouse pointer |
| Sound | Your microphone and your computer's sound, mixed into one AAC track. Each has its own volume: `mic_volume` and `system_volume`, in percent (100 is normal, 0 leaves it out). |
| Saved to | `agent-recordings` in your Videos folder: `C:\Users\<you>\Videos\agent-recordings` on Windows, `~/Videos/agent-recordings` on Linux. Set `SCREEN_RECORDER_DIR` to change it. |
| Time limit | None: it records until you ask the agent to stop, unless you give a length ("record for 30 seconds") |
| Agent closes | The recording is stopped and saved |

| Platform | Notes |
|---|---|
| Windows | Records the main display (or another one you ask for), or part of it. Uses the default microphone and speakers. On first start, uv downloads the [soundcard](https://github.com/bastibe/SoundCard) package, which records the computer's sound. |
| Linux | Needs an X11 session (Wayland isn't supported) and PulseAudio or PipeWire for sound. |

If ffmpeg isn't on your `PATH`, set `FFMPEG_PATH` to its full path.
