# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "soundcard>=0.4.3; sys_platform == 'win32'",  # captures the computer's sound on Windows
# ]
# ///
"""Screen recorder MCP server: records the screen, the microphone and the computer's sound
to an MP4 file with ffmpeg, on Windows and Linux (X11).

Tools: start_recording, stop_recording, recording_status.
Talks MCP over stdio (one JSON-RPC message per line).

Optional environment variables:
    SCREEN_RECORDER_DIR  folder for recordings (default ~/Videos/agent-recordings)
    FFMPEG_PATH          ffmpeg to use instead of the one on PATH
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path


def plugin_version() -> str:
    plugin_json = Path(__file__).resolve().parent.parent / "plugin.json"
    with plugin_json.open(encoding="utf-8") as file:
        return json.load(file)["version"]


VERSION = plugin_version()
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
FPS = 30
AUDIO_RATE = 48000
MAX_SECONDS = 4 * 60 * 60
MAX_VOLUME = 300  # percent
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

INSTALL_HINTS = {
    "win32": "Install it with `winget install Gyan.FFmpeg`",
    "linux": "Install it with your package manager, for example `sudo apt install ffmpeg`",
}


class RecorderError(Exception):
    """A problem to report to the user as the tool result."""


def run(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=15,
        stdin=subprocess.DEVNULL,
        creationflags=NO_WINDOW,
    )


def find_ffmpeg() -> str:
    configured = os.environ.get("FFMPEG_PATH")
    found = shutil.which(configured or "ffmpeg")
    if not found:
        if configured:
            raise RecorderError(
                f"FFMPEG_PATH is set to {configured!r}, but no ffmpeg was found there."
            )
        raise RecorderError(
            f"ffmpeg was not found. {INSTALL_HINTS[sys.platform]}, then restart the agent."
        )
    return found


def preflight_dependencies(mic_volume: int, system_volume: int) -> None:
    if sys.platform == "win32" and system_volume:
        try:
            import soundcard  # noqa: F401
        except ImportError as exc:
            raise RecorderError(
                "The SoundCard package is required for Windows computer sound. "
                "Run the plugin with uv so it can install the declared dependency."
            ) from exc

    if sys.platform == "linux":
        if not os.environ.get("DISPLAY"):
            raise RecorderError(
                "Screen recording requires an X11 session. Wayland is not supported."
            )
        if mic_volume or system_volume:
            pulse_available = (
                os.environ.get("PULSE_SERVER")
                or shutil.which("pactl")
                or shutil.which("pulseaudio")
            )
            pipewire_available = shutil.which("pw-cli") or shutil.which("pipewire")
            if not pulse_available and not pipewire_available:
                raise RecorderError(
                    "Screen recording needs PulseAudio or PipeWire for audio. "
                    "Install and start one of them, or set mic_volume and system_volume to 0."
                )


def recordings_dir() -> Path:
    configured = os.environ.get("SCREEN_RECORDER_DIR")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / "Videos" / "agent-recordings"


# ---------------------------------------------------------------------------
# Video
# ---------------------------------------------------------------------------

def video_input(
    ffmpeg: str,
    method: str,
    screen: int,
    region: dict | None,
) -> tuple[list[str], list[str]]:
    """Returns the ffmpeg input arguments and any filters needed to capture the screen."""
    x, y, w, h = (region[k] for k in ("x", "y", "width", "height")) if region else (0, 0, 0, 0)

    if method == "ddagrab":  # Windows Desktop Duplication: keeps up with 30 fps even at 4K
        source = f"ddagrab=output_idx={screen}:framerate={FPS}:draw_mouse=1"
        if region:
            source += f":offset_x={x}:offset_y={y}:video_size={w}x{h}"
        # settb: microsecond timestamps, so wall-clock stamping
        # (see build_command) never repeats a value
        return ["-f", "lavfi", "-i", source + ",hwdownload,format=bgra,settb=AVTB"], []

    if method == "gdigrab":  # older Windows capture: whole desktop, slower on big screens
        args = ["-f", "gdigrab", "-framerate", str(FPS), "-draw_mouse", "1"]
        if region:
            args += ["-offset_x", str(x), "-offset_y", str(y), "-video_size", f"{w}x{h}"]
        return args + ["-i", "desktop"], []

    # Linux, X11 only
    display = os.environ.get("DISPLAY")
    if not display:
        raise RecorderError(
            "No X11 display found (DISPLAY is not set). Wayland sessions aren't supported."
        )
    args = ["-f", "x11grab", "-framerate", str(FPS), "-draw_mouse", "1"]
    if region:
        return args + ["-video_size", f"{w}x{h}", "-i", f"{display}+{x},{y}"], []
    return args + ["-i", display], []


def capture_methods(ffmpeg: str, screen: int) -> list[str]:
    if sys.platform == "linux":
        return ["x11grab"]
    has_ddagrab = " ddagrab " in run([ffmpeg, "-hide_banner", "-filters"]).stdout
    if not has_ddagrab:
        return ["gdigrab"]
    # gdigrab can't pick a display, so it is only a fallback for the main one.
    return ["ddagrab", "gdigrab"] if screen == 0 else ["ddagrab"]


# ---------------------------------------------------------------------------
# Audio
# ---------------------------------------------------------------------------

class WindowsSystemAudio:
    """Streams what the speakers play (WASAPI loopback) to ffmpeg over a local socket.

    ffmpeg can't capture this on Windows by itself, so the soundcard package records it
    and ffmpeg reads it as raw audio from tcp://127.0.0.1:<port>.
    """

    def __init__(self) -> None:
        import soundcard  # installed by uv on Windows (see the script header)

        speaker = soundcard.default_speaker()
        self.device = soundcard.get_microphone(id=str(speaker.name), include_loopback=True)
        self.name = speaker.name
        self.server = socket.create_server(("127.0.0.1", 0))
        self.server.settimeout(20)
        self.stopped = threading.Event()
        threading.Thread(target=self._stream, daemon=True).start()

    @property
    def input_args(self) -> list[str]:
        port = self.server.getsockname()[1]
        return ["-f", "f32le", "-ar", str(AUDIO_RATE), "-ac", "2", "-i", f"tcp://127.0.0.1:{port}"]

    def _stream(self) -> None:
        try:
            connection, _ = self.server.accept()  # ffmpeg connects while it opens its inputs
            # Room for several seconds of sound, so a busy ffmpeg never makes
            # the speakers' feed overflow.
            connection.setsockopt(
                socket.SOL_SOCKET,
                socket.SO_SNDBUF,
                8 * 1024 * 1024,
            )
            with connection, self.device.recorder(
                samplerate=AUDIO_RATE,
                channels=2,
                blocksize=960,
            ) as recorder:
                while not self.stopped.is_set():
                    connection.sendall(recorder.record(numframes=None).astype("<f4").tobytes())
        except OSError:
            pass  # ffmpeg stopped reading: the recording is over
        finally:
            self.server.close()

    def close(self) -> None:
        self.stopped.set()
        self.server.close()  # also ends a wait for ffmpeg that never connected


def default_windows_microphone(ffmpeg: str) -> str | None:
    try:
        import soundcard
        return soundcard.default_microphone().name
    except Exception:  # fall back to the first microphone ffmpeg can see
        listing = run(
            [
                ffmpeg,
                "-hide_banner",
                "-list_devices",
                "true",
                "-f",
                "dshow",
                "-i",
                "dummy",
            ]
        ).stderr
        match = re.search(r'"([^"]+)" \(audio\)', listing)
        return match[1] if match else None


def audio_inputs(ffmpeg: str, mic_volume: int, system_volume: int):
    """Plans the audio inputs.

    Returns (inputs, labels, notes, windows_system_audio): inputs is a list of
    (ffmpeg input arguments, volume percent), labels describe them for the user,
    and notes explain anything that was left out.
    """
    inputs: list[tuple[list[str], int]] = []
    labels: list[str] = []
    notes: list[str] = []
    loopback = None

    if mic_volume:
        if sys.platform == "win32":
            name = default_windows_microphone(ffmpeg)
            if name:
                inputs.append(
                    (
                        [
                            "-f",
                            "dshow",
                            "-audio_buffer_size",
                            "50",
                            "-i",
                            f"audio={name}",
                        ],
                        mic_volume,
                    )
                )
                labels.append(f"microphone \"{name}\" at {mic_volume}%")
            else:
                notes.append("No microphone was found, so it was left out.")
        else:
            inputs.append((["-f", "pulse", "-i", "default"], mic_volume))
            labels.append(f"microphone at {mic_volume}%")

    if system_volume:
        if sys.platform == "win32":
            try:
                loopback = WindowsSystemAudio()
                inputs.append((loopback.input_args, system_volume))
                labels.append(f"computer sound from \"{loopback.name}\" at {system_volume}%")
            except Exception as exc:
                notes.append(f"Computer sound was left out: it couldn't be captured ({exc}).")
        else:
            inputs.append((["-f", "pulse", "-i", "@DEFAULT_MONITOR@"], system_volume))
            labels.append(f"computer sound at {system_volume}%")

    return inputs, labels, notes, loopback


# ---------------------------------------------------------------------------
# ffmpeg command
# ---------------------------------------------------------------------------

def build_command(
    ffmpeg: str,
    output: Path,
    seconds: int | None,
    video_args: list[str],
    video_filters: list[str],
    audio: list[tuple[list[str], int]],
    start_us: int,
) -> list[str]:
    """Video is input 0 and the audio inputs follow.

    Each audio input gets its own volume before mixing.

    ffmpeg opens the inputs one after another and normally starts each one's clock at 0, which puts
    the sound out of step with the picture and makes ffmpeg skip screen frames. So every input is
    stamped with wall-clock time (kept by -copyts) and shifted by start_us, a moment just before
    ffmpeg starts. Video and sound also get separate filter graphs, so the sound never holds up the
    screen capture.
    """
    wall_clock = ["-use_wallclock_as_timestamps", "1"]
    shift = f"{start_us}/(TB*1000000)"
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostats",
        "-copyts",
        *wall_clock,
        *video_args,
    ]
    chains = []
    for index, (args, volume) in enumerate(audio, start=1):
        cmd += [*wall_clock, *args]
        # Timestamps from the sample count keep the sound smooth; first_pts=0 pads every source
        # with silence back to the shared start, so they line up when mixed.
        chains.append(
            f"[{index}:a]asetpts=N/SR/TB+STARTPTS-{shift},"
            f"aresample={AUDIO_RATE}:async=1:first_pts=0,"
            f"aformat=channel_layouts=stereo,volume={volume / 100:g}"
        )
    if len(chains) > 1:
        chains = [f"{chain}[a{i}]" for i, chain in enumerate(chains)]
        chains.append(
            f"{''.join(f'[a{i}]' for i in range(len(audio)))}"
            f"amix=inputs={len(audio)}:duration=longest:normalize=0"
        )

    video_filter = ",".join(
        [
            f"setpts=PTS-{shift}",
            *video_filters,
            "pad=ceil(iw/2)*2:ceil(ih/2)*2",
        ]
    )  # H.264 needs even sizes
    cmd += ["-map", "0:v", "-vf", video_filter]
    if chains:
        cmd += [
            "-filter_complex",
            ";".join(chains) + "[sound]",
            "-map",
            "[sound]",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
        ]
    if seconds:
        cmd += ["-t", str(seconds)]
    return cmd + [
        # zerolatency: frames leave the encoder at once, so ffmpeg doesn't
        # hold the sound back waiting for them
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-tune",
        "zerolatency",
        "-crf",
        "23",
        "-pix_fmt",
        "yuv420p",
        "-movflags", "+faststart",  # index at the front, so the file plays while it downloads
        str(output),
    ]


# ---------------------------------------------------------------------------
# Tool arguments
# ---------------------------------------------------------------------------

def int_arg(args: dict, key: str, default: int, low: int, high: int) -> int:
    value = args.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise RecorderError(f"{key} must be a whole number from {low} to {high}.")
    return value


def region_arg(value) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict) or not all(
            isinstance(value.get(k), int)
            and not isinstance(value.get(k), bool)
            for k in ("x", "y", "width", "height")
        ):
        raise RecorderError("region needs whole numbers for x, y, width and height.")
    if value["width"] < 16 or value["height"] < 16:
        raise RecorderError("region width and height must be at least 16 pixels.")
    return value


def output_arg(value) -> Path:
    if not value:
        return recordings_dir() / f"recording-{dt.datetime.now():%Y%m%d-%H%M%S}.mp4"
    path = Path(value).expanduser()
    if path.suffix.lower() != ".mp4":
        raise RecorderError("output_path must end in .mp4")
    path = path if path.is_absolute() else recordings_dir() / path
    if path.exists():
        raise RecorderError(f"{path} already exists. Choose another output_path.")
    return path


def describe(seconds: float) -> str:
    minutes, secs = divmod(int(round(seconds)), 60)
    return f"{minutes} min {secs} s" if minutes else f"{secs} s"


# ---------------------------------------------------------------------------
# Recorder
# ---------------------------------------------------------------------------

class Recorder:
    def __init__(self) -> None:
        self.process: subprocess.Popen | None = None
        self.loopback: WindowsSystemAudio | None = None
        self.output: Path | None = None
        self.started = 0.0
        self.limit: int | None = None  # seconds, or None to record until stopped
        self.last = ""

    def start(self, args: dict) -> str:
        if self.process and self.process.poll() is None:
            raise RecorderError(f"Already recording to {self.output}. Stop that recording first.")
        if sys.platform not in INSTALL_HINTS:
            raise RecorderError("Screen recording works only on Windows and Linux.")
        self.process = None
        seconds = (int_arg(args, "duration_seconds", None, 1, MAX_SECONDS)
                   if args.get("duration_seconds") is not None else None)
        screen = int_arg(args, "screen", 0, 0, 16)
        mic_volume = int_arg(args, "mic_volume", 100, 0, MAX_VOLUME)
        system_volume = int_arg(args, "system_volume", 100, 0, MAX_VOLUME)
        region = region_arg(args.get("region"))
        output = output_arg(args.get("output_path"))
        ffmpeg = find_ffmpeg()
        preflight_dependencies(mic_volume, system_volume)
        output.parent.mkdir(parents=True, exist_ok=True)

        methods = capture_methods(ffmpeg, screen)
        for method in methods:
            video_args, video_filters = video_input(ffmpeg, method, screen, region)
            audio, sources, notes, loopback = audio_inputs(ffmpeg, mic_volume, system_volume)
            log = tempfile.TemporaryFile()
            command = build_command(
                ffmpeg,
                output,
                seconds,
                video_args,
                video_filters,
                audio,
                time.time_ns() // 1000,
            )
            process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=log,
                creationflags=NO_WINDOW,
            )
            started = time.monotonic()
            try:
                process.wait(timeout=2)  # ffmpeg that fails to start exits right away
            except subprocess.TimeoutExpired:
                break  # still running: recording works
            if loopback:
                loopback.close()
            log.seek(0)
            failure = "\n".join(log.read().decode("utf-8", "replace").strip().splitlines()[-6:])
            output.unlink(missing_ok=True)
        else:
            hint = f"Check that display {screen} exists." if screen else ""
            raise RecorderError(f"ffmpeg could not start recording:\n{failure}\n{hint}".strip())

        self.process, self.loopback, self.output = process, loopback, output
        self.started, self.limit = started, seconds

        if method == "gdigrab":
            what = "the whole desktop" + (" (slower fallback capture)" if len(methods) > 1 else "")
        elif method == "x11grab":
            what = "the screen"
        else:
            what = f"display {screen}"
        if region:
            what = (
                f"a {region['width']}x{region['height']} area at "
                f"({region['x']}, {region['y']}) of {what}"
            )
        sound = f"with {' and '.join(sources)}" if sources else "without sound"
        until = (f"It stops after {describe(seconds)} or when stop_recording is called." if seconds
                 else "It runs until stop_recording is called.")
        return " ".join([f"Recording {what} {sound} to {output}.", until, *notes])

    def stop(self) -> str:
        if self.process is None:
            return "Not recording." + (f" Last recording: {self.last}" if self.last else "")
        if self.process.poll() is None:
            try:
                self.process.stdin.write(b"q")  # ffmpeg's quit key: it finishes the file cleanly
                self.process.stdin.flush()
            except OSError:
                pass
            try:
                self.process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        return self._finish()

    def status(self) -> str:
        if self.process and self.process.poll() is None:
            limit = f" (stops after {describe(self.limit)})" if self.limit else ""
            return (
                f"Recording to {self.output} for "
                f"{describe(time.monotonic() - self.started)}{limit}."
            )
        if self.process:  # ffmpeg stopped by itself, at the time limit
            return "Not recording. Last recording: " + self._finish()
        return self.stop()

    def _finish(self) -> str:
        if self.loopback:
            self.loopback.close()
            self.loopback = None
        length = time.monotonic() - self.started
        if self.limit:
            length = min(length, self.limit)
        size = self.output.stat().st_size if self.output.exists() else 0
        self.last = (f"Saved {self.output} ({describe(length)}, {size / 1_000_000:.1f} MB)." if size
                     else "Nothing was recorded.")
        self.process = None
        return self.last


# ---------------------------------------------------------------------------
# MCP over stdio
# ---------------------------------------------------------------------------

VOLUME_HELP = (
    "in percent: 100 is normal, below 100 is quieter, above 100 is louder "
    "(up to {max}), 0 leaves it out."
)
TOOLS = [
    {
        "name": "start_recording",
        "description": (
            "Start recording the user's screen, microphone and computer sound "
            "to an MP4 file in the background. Only use this when the user asks "
            "for a recording; everything on screen and everything audible is "
            "captured. Finish with stop_recording."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "duration_seconds": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_SECONDS,
                    "description": (
                        "Stop automatically after this many seconds. Leave it out "
                        "to record until stop_recording is called."
                    ),
                },
                "mic_volume": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": MAX_VOLUME,
                    "description": (
                        "Microphone volume "
                        + VOLUME_HELP.format(max=MAX_VOLUME)
                        + " Default 100."
                    ),
                },
                "system_volume": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": MAX_VOLUME,
                    "description": (
                        "Computer sound (what plays through the speakers) volume "
                        + VOLUME_HELP.format(max=MAX_VOLUME)
                        + " Default 100."
                    ),
                },
                "region": {
                    "type": "object",
                    "description": (
                        "Record only this area, in pixels from the display's "
                        "top-left corner."
                    ),
                    "properties": {
                        "x": {"type": "integer"},
                        "y": {"type": "integer"},
                        "width": {"type": "integer", "minimum": 16},
                        "height": {"type": "integer", "minimum": 16},
                    },
                    "required": ["x", "y", "width", "height"],
                },
                "screen": {
                    "type": "integer",
                    "minimum": 0,
                    "description": (
                        "Which display to record on Windows. Default 0, "
                        "usually the main one."
                    ),
                },
                "output_path": {
                    "type": "string",
                    "description": (
                        "File name or full path ending in .mp4. "
                        "Default: recording-<date>-<time>.mp4."
                    ),
                },
            },
        },
    },
    {
        "name": "stop_recording",
        "description": (
            "Stop the screen recording and return the saved file's path, "
            "length and size."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "recording_status",
        "description": (
            "Tell whether a screen recording is running, for how long, and "
            "where it is being saved."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def handle(recorder: Recorder, message: dict) -> dict | None:
    if "id" not in message:
        return None  # notifications need no reply
    method, params = message.get("method"), message.get("params") or {}
    if method == "initialize":
        requested = params.get("protocolVersion")
        result = {
            "protocolVersion": (
                requested
                if requested in PROTOCOL_VERSIONS
                else PROTOCOL_VERSIONS[0]
            ),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "screen-recorder", "version": VERSION},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        tools = {"start_recording": recorder.start, "stop_recording": lambda _: recorder.stop(),
                 "recording_status": lambda _: recorder.status()}
        tool = tools.get(params.get("name"))
        if tool is None:
            return error(message["id"], -32602, f"Unknown tool: {params.get('name')}")
        try:
            text, failed = tool(params.get("arguments") or {}), False
        except RecorderError as exc:
            text, failed = str(exc), True
        except Exception as exc:
            text, failed = f"Unexpected error: {exc!r}", True
        result = {"content": [{"type": "text", "text": text}], "isError": failed}
    else:
        return error(message["id"], -32601, f"Method not found: {method}")
    return {"jsonrpc": "2.0", "id": message["id"], "result": result}


def error(msg_id, code: int, text: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": text}}


def main() -> None:
    recorder = Recorder()
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        for line in sys.stdin.buffer:
            if not line.strip():
                continue
            try:
                message = json.loads(line)
                reply = (
                    handle(recorder, message)
                    if isinstance(message, dict)
                    else error(None, -32600, "Invalid request")
                )
            except json.JSONDecodeError:
                reply = error(None, -32700, "Parse error")
            if reply:
                sys.stdout.buffer.write(json.dumps(reply).encode("utf-8") + b"\n")
                sys.stdout.buffer.flush()
    finally:
        recorder.stop()  # the agent disconnected: save any running recording


if __name__ == "__main__":
    main()
