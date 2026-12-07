import contextlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from body.voice_client import Voice
from voice.mock_voice import ScriptedVoice


class ScriptedVoiceTests(unittest.TestCase):
    def test_choice_is_limited_to_supplied_choices(self):
        voice = ScriptedVoice(["m"])

        reply = voice.listen("サイズを選んでください", ["S", "M", "L"])

        self.assertEqual(reply, {"ok": True, "choice": "M", "text": "m"})

    def test_unrecognized_utterance_is_not_guessed(self):
        voice = ScriptedVoice(["たぶんM"])

        reply = voice.listen("サイズを選んでください", ["S", "M", "L"])

        self.assertTrue(reply["ok"])
        self.assertIsNone(reply["choice"])

    def test_free_text_preserves_name_without_choice_classification(self):
        voice = ScriptedVoice(["田中さん"])

        reply = voice.listen_text("お名前をどうぞ")

        self.assertEqual(reply, {"ok": True, "text": "田中さん"})

    def test_empty_or_exhausted_input_is_a_safe_failure(self):
        voice = ScriptedVoice([None])

        first = voice.listen("操作を選んでください", ["預入", "返却"])
        second = voice.listen("もう一度", ["預入", "返却"])

        self.assertFalse(first["ok"])
        self.assertFalse(second["ok"])

    def test_script_can_retry_correct_a_name_and_cancel(self):
        voice = ScriptedVoice([None, "田中", "山田", "やめる"])

        failed = voice.listen_text("お名前をどうぞ")
        first_name = voice.listen_text("復唱します。正しいですか")
        corrected_name = voice.listen_text("訂正後のお名前をどうぞ")
        cancelled = voice.listen("続けますか", ["確定", "やめる"])

        self.assertFalse(failed["ok"])
        self.assertEqual(first_name["text"], "田中")
        self.assertEqual(corrected_name["text"], "山田")
        self.assertEqual(cancelled["choice"], "やめる")

    def test_speech_output_is_recorded_without_audio_io(self):
        voice = ScriptedVoice([])

        voice.speak("お名前をどうぞ")

        self.assertEqual(voice.announcements, ["お名前をどうぞ"])

    def test_scripted_choice_works_through_current_voice_client(self):
        source = (
            "from voice.mock_voice import ScriptedVoice\n"
            "_mock = ScriptedVoice(['預入'])\n"
            "def listen(prompt, choices):\n"
            "    return _mock.listen(prompt, choices)\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            plugin = Path(directory) / "mock_plugin.py"
            plugin.write_text(source, encoding="utf-8")
            voice = Voice(plugin)

            self.assertEqual(voice.listen("操作を選んでください", ["預入", "返却"]), "預入")

    def test_backend_error_and_invalid_choice_fall_back_to_keyboard(self):
        sources = [
            "def listen(prompt, choices):\n"
            "    raise TimeoutError('synthetic backend timeout')\n",
            "def listen(prompt, choices):\n"
            "    return {'ok': True, 'choice': 'unexpected'}\n",
        ]
        for source in sources:
            with self.subTest(source=source), tempfile.TemporaryDirectory() as directory:
                plugin = Path(directory) / "mock_plugin.py"
                plugin.write_text(source, encoding="utf-8")
                voice = Voice(plugin)
                output = io.StringIO()
                with patch("builtins.input", return_value="返却") as keyboard, contextlib.redirect_stdout(output):
                    choice = voice.ask("操作を選んでください", ["預入", "返却"])

                self.assertEqual(choice, "返却")
                keyboard.assert_called_once()


if __name__ == "__main__":
    unittest.main()
