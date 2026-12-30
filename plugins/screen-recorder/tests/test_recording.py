"""Exercise recording state, file cleanup, and FFmpeg encoding."""

import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import BinaryIO
from unittest.mock import Mock
from unittest.mock import call
from unittest.mock import patch

SCREEN_RECORDER = Path(__file__).resolve().parents[1] / "server" / "screen_recorder.py"
SPEC = importlib.util.spec_from_file_location("screen_recorder_lifecycle", SCREEN_RECORDER)
assert SPEC is not None and SPEC.loader is not None
screen_recorder = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(screen_recorder)

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")


def _running_process() -> Mock:
    process = Mock()
    process.poll.return_value = None
    process.wait.side_effect = [subprocess.TimeoutExpired("ffmpeg", 2), 0]
    return process


class RecordingTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.output = Path(directory.name) / "recording.mp4"
        self.arguments = {
            "output_path": str(self.output),
            "mic_volume": 0,
            "system_volume": 0,
        }
        self.recorder = screen_recorder.Recorder()

        self._patch("sys", new=SimpleNamespace(platform="linux"))
        self._patch("tempfile", new=SimpleNamespace(TemporaryFile=io.BytesIO))
        self._patch("find_ffmpeg", return_value="ffmpeg")
        self._patch("preflight_dependencies")
        self.methods = self._patch("capture_methods", return_value=["x11grab"])
        self.video = self._patch("video_input", return_value=(["-i", ":22"], []))
        self.audio = self._patch("audio_inputs", return_value=([], [], [], None))

        launcher = patch.object(screen_recorder.subprocess, "Popen")
        self.launch = launcher.start()
        self.addCleanup(launcher.stop)

    def _patch(self, name: str, **options: object) -> Mock:
        patcher = patch.object(screen_recorder, name, **options)
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def test_starts_reports_status_and_stops_cleanly(self) -> None:
        process = _running_process()
        loopback = Mock()
        self.launch.return_value = process
        self.audio.return_value = (
            [(["-f", "f32le", "-i", "tcp://127.0.0.1:1"], 50)],
            ["computer sound at 50%"],
            [],
            loopback,
        )
        self._patch(
            "time",
            new=SimpleNamespace(
                monotonic=Mock(side_effect=[100, 102, 104]),
                time_ns=Mock(return_value=100_000_000_000),
            ),
        )

        started = self.recorder.start({**self.arguments, "duration_seconds": 8})
        self.assertIn("computer sound at 50%", started)
        self.assertIn("stops after 8 s", started)
        self.assertIn("for 2 s (stops after 8 s)", self.recorder.status())

        self.output.write_bytes(b"simulated recording")
        stopped = self.recorder.stop()
        self.assertIn(f"Saved {self.output} (4 s", stopped)
        self.assertEqual(self.recorder.status(), f"Not recording. Last recording: {stopped}")
        self.assertIsNone(self.recorder.process)
        process.stdin.write.assert_called_once_with(b"q")
        process.stdin.flush.assert_called_once_with()
        process.kill.assert_not_called()
        loopback.close.assert_called_once_with()

    def test_refuses_second_recording_while_first_is_active(self) -> None:
        self.launch.return_value = _running_process()
        self.recorder.start(self.arguments)

        with self.assertRaisesRegex(screen_recorder.RecorderError, "Already recording"):
            self.recorder.start(self.arguments)

        self.launch.assert_called_once()

    def test_refuses_to_replace_existing_output(self) -> None:
        self.output.write_bytes(b"previous recording")

        with self.assertRaisesRegex(screen_recorder.RecorderError, "already exists"):
            self.recorder.start(self.arguments)

        self.assertEqual(self.output.read_bytes(), b"previous recording")
        self.launch.assert_not_called()

    def test_status_finalizes_automatic_completion(self) -> None:
        process = _running_process()
        self.launch.return_value = process
        self.recorder.start({**self.arguments, "duration_seconds": 5})
        self.output.write_bytes(b"completed recording")
        process.poll.return_value = 0

        status = self.recorder.status()

        self.assertIn(f"Not recording. Last recording: Saved {self.output}", status)
        self.assertEqual(self.recorder.status(), status)
        process.stdin.write.assert_not_called()
        self.assertIsNone(self.recorder.process)

    def test_ffmpeg_start_failure_removes_partial_output_and_closes_audio(self) -> None:
        loopback = Mock()
        self.audio.return_value = [], [], [], loopback
        failed = Mock()
        failed.wait.return_value = 1

        def launch(command: list[str], *, stderr: BinaryIO, **options: object) -> Mock:
            self.output.write_bytes(b"incomplete output")
            stderr.write(b"capture input failed")
            return failed

        self.launch.side_effect = launch
        with self.assertRaisesRegex(screen_recorder.RecorderError, "capture input failed"):
            self.recorder.start(self.arguments)

        self.assertFalse(self.output.exists())
        self.assertEqual(self.recorder.status(), "Not recording.")
        loopback.close.assert_called_once_with()

    def test_fallback_starts_after_cleaning_failed_capture(self) -> None:
        self.methods.return_value = ["ddagrab", "gdigrab"]
        failed = Mock()
        failed.wait.return_value = 1
        running = _running_process()

        def launch(command: list[str], *, stderr: BinaryIO, **options: object) -> Mock:
            if self.launch.call_count == 1:
                self.output.write_bytes(b"incomplete output")
                return failed
            self.assertFalse(self.output.exists())
            return running

        self.launch.side_effect = launch
        started = self.recorder.start(self.arguments)

        self.assertIn("fallback capture", started)
        self.assertIs(self.recorder.process, running)
        self.assertEqual(
            self.video.call_args_list,
            [call("ffmpeg", "ddagrab", 0, None), call("ffmpeg", "gdigrab", 0, None)],
        )

    def test_stop_kills_ffmpeg_if_graceful_stop_times_out(self) -> None:
        process = _running_process()
        process.wait.side_effect = [
            subprocess.TimeoutExpired("ffmpeg", 2),
            subprocess.TimeoutExpired("ffmpeg", 20),
            0,
        ]
        self.launch.return_value = process
        self.recorder.start(self.arguments)

        self.assertEqual(self.recorder.stop(), "Nothing was recorded.")
        process.stdin.write.assert_called_once_with(b"q")
        process.kill.assert_called_once_with()
        self.assertEqual(process.wait.call_args_list, [call(timeout=2), call(timeout=20), call()])
        self.assertIsNone(self.recorder.process)


@unittest.skipUnless(
    sys.platform in {"win32", "linux"} and FFMPEG and FFPROBE,
    "Requires FFmpeg and FFprobe on Windows or Linux",
)
class FFmpegRecordingTests(unittest.TestCase):
    def test_encodes_h264_and_aac_using_generated_inputs(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        output = Path(directory.name) / "generated.mp4"
        recorder = screen_recorder.Recorder()
        video = ["-re", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=30"]
        audio = ["-re", "-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000"]

        with (
            tempfile.TemporaryFile() as log,
            patch.object(screen_recorder, "tempfile", SimpleNamespace(TemporaryFile=lambda: log)),
            patch.object(screen_recorder, "find_ffmpeg", return_value=FFMPEG),
            patch.object(screen_recorder, "preflight_dependencies"),
            patch.object(screen_recorder, "capture_methods", return_value=["testsrc2"]),
            patch.object(screen_recorder, "video_input", return_value=(video, [])),
            patch.object(
                screen_recorder,
                "audio_inputs",
                return_value=([(audio, 50)], ["test tone"], [], None),
            ),
        ):
            recorder.start(
                {
                    "output_path": str(output),
                    "duration_seconds": 4,
                    "mic_volume": 0,
                    "system_volume": 0,
                }
            )
            process = recorder.process
            self.assertIsNotNone(process)
            self.addCleanup(process.stdin.close)
            self.addCleanup(recorder.stop)
            self.assertEqual(process.wait(timeout=15), 0)

        self.assertIn(f"Saved {output}", recorder.status())
        probe = subprocess.run(
            [FFPROBE, "-v", "error", "-show_streams", "-of", "json", str(output)],
            capture_output=True,
            check=True,
            text=True,
            timeout=15,
        )
        streams = {stream["codec_type"]: stream for stream in json.loads(probe.stdout)["streams"]}
        self.assertEqual(set(streams), {"audio", "video"})
        self.assertEqual(streams["video"]["codec_name"], "h264")
        self.assertEqual((streams["video"]["width"], streams["video"]["height"]), (160, 120))
        self.assertEqual(streams["audio"]["codec_name"], "aac")
        self.assertGreater(float(streams["video"]["duration"]), 2)
        self.assertGreater(float(streams["audio"]["duration"]), 2)


if __name__ == "__main__":
    unittest.main()
