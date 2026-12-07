import io
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch
import wave

from voice import alsa_audio
from voice import voice as backend
from voice.process import ProcessTimeout, run_command
from body.voice_client import load_listen


class ProcessTests(unittest.TestCase):
    def test_timed_out_process_is_killed_and_reaped(self):
        class FakeProcess:
            returncode = -9

            def __init__(self):
                self.calls = 0
                self.killed = False

            def communicate(self, timeout=None):
                self.calls += 1
                if self.calls == 1:
                    import subprocess

                    raise subprocess.TimeoutExpired(["whisper-cli"], timeout)
                return b"", b""

            def kill(self):
                self.killed = True

        process = FakeProcess()
        with patch("voice.process.subprocess.Popen", return_value=process):
            with self.assertRaises(ProcessTimeout):
                run_command(["whisper-cli"], 0.01)

        self.assertTrue(process.killed)
        self.assertEqual(process.calls, 2)

    def test_real_timed_out_child_is_stopped(self):
        with self.assertRaises(ProcessTimeout):
            run_command(
                [sys.executable, "-c", "import time; time.sleep(10)"],
                0.05,
            )

    def test_file_based_voice_loader_resolves_sibling_modules(self):
        voice_path = Path(__file__).resolve().parents[1] / "voice" / "voice.py"

        self.assertTrue(callable(load_listen(voice_path)))

    def test_non_finite_timeout_is_rejected(self):
        for timeout in (float("nan"), float("inf")):
            with self.subTest(timeout=timeout):
                with self.assertRaises(ProcessTimeout):
                    run_command(["unused-command"], timeout)


class AudioCaptureTests(unittest.TestCase):
    class FakeProcess:
        def __init__(self, audio):
            self.stdout = io.BytesIO(audio)
            self.returncode = None
            self.terminated = False

        def poll(self):
            return self.returncode

        def terminate(self):
            self.terminated = True
            self.returncode = -15

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            self.returncode = -9

    def test_voice_activity_stops_after_silence_and_writes_complete_wav(self):
        silence = b"\0" * alsa_audio._FRAME_BYTES
        speech = struct.pack("<480h", *([1200] * alsa_audio._FRAME_SAMPLES))
        audio = silence * 10 + speech * 5 + silence * alsa_audio._END_SILENCE_FRAMES
        process = self.FakeProcess(audio)

        with tempfile.TemporaryDirectory() as directory:
            output_path = Path(directory) / "recording.wav"
            with patch(
                "voice.alsa_audio.subprocess.Popen",
                return_value=process,
            ) as popen:
                alsa_audio.record_wav(output_path, max_seconds=8, timeout=2)

            with wave.open(str(output_path), "rb") as recording:
                self.assertEqual(recording.getframerate(), 16000)
                self.assertEqual(recording.getnchannels(), 1)
                self.assertGreater(recording.getnframes(), 0)

        command = popen.call_args.args[0]
        self.assertEqual(command.count("-t"), 1)
        self.assertEqual(command[command.index("-t") + 1], "raw")
        self.assertTrue(process.terminated)

    def test_voice_activity_rejects_speech_cut_off_at_maximum(self):
        silence = b"\0" * alsa_audio._FRAME_BYTES
        speech = struct.pack("<480h", *([1200] * alsa_audio._FRAME_SAMPLES))
        process = self.FakeProcess(silence * 10 + speech * 30)

        with tempfile.TemporaryDirectory() as directory:
            output_path = Path(directory) / "incomplete.wav"
            with patch("voice.alsa_audio.subprocess.Popen", return_value=process):
                with self.assertRaises(alsa_audio.ProcessError):
                    alsa_audio.record_wav(output_path, max_seconds=1, timeout=2)

            self.assertFalse(output_path.exists())

    def test_audio_device_failure_is_not_reported_as_silence(self):
        process = self.FakeProcess(b"")
        process.returncode = 1

        with tempfile.TemporaryDirectory() as directory:
            output_path = Path(directory) / "recording.wav"
            with patch("voice.alsa_audio.subprocess.Popen", return_value=process):
                with self.assertRaisesRegex(alsa_audio.ProcessError, "終了コード 1"):
                    alsa_audio.record_wav(output_path, max_seconds=8, timeout=2)


class VoiceBackendTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.speak_patch = patch.object(
            backend, "_speak",
            side_effect=lambda text, deadline=None: self.events.append(("speak", text)),
        )
        self.record_patch = patch.object(
            backend.alsa_audio,
            "record_wav",
            side_effect=lambda path, max_seconds, timeout: (
                self.events.append(("record", max_seconds)),
                path.write_bytes(b"synthetic wav"),
            ),
        )
        self.transcribe_patch = patch.object(
            backend, "_transcribe",
            side_effect=lambda path, output, deadline: (
                self.events.append(("transcribe", path.exists())),
                "預入",
            )[1],
        )
        self.speak_mock = self.speak_patch.start()
        self.record_mock = self.record_patch.start()
        self.transcribe_mock = self.transcribe_patch.start()
        self.addCleanup(self.speak_patch.stop)
        self.addCleanup(self.record_patch.stop)
        self.addCleanup(self.transcribe_patch.stop)

    def test_choice_returns_only_exact_allowed_choice_after_prompt(self):
        result = backend.listen("預入か返却を選んでください", ["預入", "返却"])

        self.assertEqual(result, {"ok": True, "choice": "預入", "text": "預入"})
        self.assertEqual(
            [event[0] for event in self.events],
            ["speak", "record", "transcribe"],
        )

    def test_non_list_choices_are_rejected(self):
        with self.assertRaises(ValueError):
            backend.listen("選んでください", "預入")

    def test_ambiguous_or_negative_text_is_not_forced_into_a_choice(self):
        self.transcribe_mock.side_effect = [
            "やめて、動かして",
            "動かさない",
        ]

        result = backend.listen("続けますか", ["動かして", "やめる"])

        self.assertFalse(result["ok"])
        self.assertEqual(self.events.count(("speak", backend._RETRY_PROMPT)), 1)

    def test_free_text_preserves_transcribed_name(self):
        self.transcribe_mock.side_effect = lambda path, output, deadline: "山田"

        result = backend.listen_text("お名前をどうぞ")

        self.assertEqual(result, {"ok": True, "text": "山田"})

    def test_failed_recognition_cleans_temporary_audio(self):
        paths = []

        def capture(path, seconds, timeout):
            path.write_bytes(b"synthetic wav")
            paths.append(path)

        self.record_mock.side_effect = capture
        self.transcribe_mock.side_effect = ProcessTimeout("synthetic timeout")

        result = backend.listen_text("お名前をどうぞ")

        self.assertFalse(result["ok"])
        self.assertEqual(len(paths), 1)
        self.assertFalse(paths[0].exists())

    def test_no_speech_reprompts_once_before_returning_a_choice(self):
        self.record_mock.side_effect = [
            alsa_audio.NoSpeechDetected("no speech"),
            None,
        ]

        result = backend.listen("預入か返却を選んでください", ["預入", "返却"])

        self.assertEqual(result["choice"], "預入")
        self.assertEqual(self.events.count(("speak", backend._RETRY_PROMPT)), 1)

    def test_speak_serializes_tts_generation_and_playback(self):
        self.speak_patch.stop()
        with tempfile.TemporaryDirectory() as directory:
            dictionary = Path(directory) / "dict"
            dictionary.mkdir()
            voice_file = Path(directory) / "voice.htsvoice"
            voice_file.write_bytes(b"voice")

            def run(args, timeout):
                output_path = Path(args[args.index("-ow") + 1])
                output_path.write_bytes(b"\0" * 64)
                self.events.append(("tts", args[0]))
                return b""

            with (
                patch.dict(os.environ, {
                    "OPEN_JTALK_DIC": str(dictionary),
                    "OPEN_JTALK_VOICE": str(voice_file),
                }),
                patch.object(backend, "run_command", side_effect=run),
                patch.object(
                    backend.alsa_audio,
                    "play_wav",
                    side_effect=lambda path, timeout: self.events.append(("play", path.exists())),
                ),
            ):
                backend.speak("お名前をどうぞ")

        self.assertEqual([event[0] for event in self.events], ["tts", "play"])
        self.assertTrue(self.events[1][1])


if __name__ == "__main__":
    unittest.main()
