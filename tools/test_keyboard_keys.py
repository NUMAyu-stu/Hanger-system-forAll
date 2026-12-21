"""キーボード入力を半角英語にする決まりと、音声がだめなときの onemore の試験。Python 標準ライブラリだけで動く。

    python -m unittest tools.test_keyboard_keys
"""

import contextlib
import io
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from body import cloak_voice, config, home, home_cycle, home_width, keyboard_keys, voice_client  # noqa: E402
from body.keyboard_keys import KEYS, ONEMORE, keys_for, match                             # noqa: E402


PROMPTS = []   # input に出した問いかけ（選択肢の一覧を確かめる）


def typed(*lines):
    """input の代わり。lines を順に返し、尽きたら入力の終わり（EOFError）"""
    it = iter(lines)
    PROMPTS.clear()

    def fake_input(_prompt=""):
        PROMPTS.append(_prompt)
        try:
            return next(it)
        except StopIteration:
            raise EOFError from None
    return fake_input


class Keys(unittest.TestCase):
    def test_every_spoken_word_has_a_half_width_key(self):
        words = [cloak_voice.DEPOSIT, cloak_voice.GIVE_BACK, cloak_voice.CANCEL, cloak_voice.QUIT,
                 cloak_voice.YES, cloak_voice.NO, cloak_voice.BY_FACE, cloak_voice.BY_NAME,
                 home.CANCEL, home.CMD_HANG, home.CMD_QUIT, home.CMD_RESET, home.CMD_FAKE_DRY,
                 home_cycle.YES, home_cycle.NO, home_cycle.CANCEL, home_width.CANCEL,
                 config.HOME_CONFIRM_WORD] + list(home_width.METHOD_WORDS.values())
        for w in words:
            with self.subTest(word=w):
                self.assertIn(w, KEYS)
                self.assertTrue(KEYS[w].isascii() and KEYS[w].isalpha() and KEYS[w].islower())

    def test_keys_for(self):
        pairs = keys_for(["掛ける", "S", "佐藤", "終わり"])
        self.assertEqual(pairs, [("hang", "掛ける"), ("s", "S"), ("3", "佐藤"), ("quit", "終わり")])

    def test_full_width_is_accepted_and_japanese_is_not(self):
        pairs = keys_for(["掛ける", "終わり"])
        self.assertEqual(match("ＨＡＮＧ", pairs), "掛ける")
        self.assertEqual(match(" Quit ", pairs), "終わり")
        self.assertIsNone(match("掛ける", pairs))

    def test_read_half_width_asks_again_for_japanese(self):
        with patch("builtins.input", typed("さとう", "ｓａｔｏ")), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(keyboard_keys.read_half_width("> "), "sato")
        self.assertIn("半角英数字で入力してください", out.getvalue())


class Onemore(unittest.TestCase):
    """音声で聞き取れずにキーボードに切り替わったら、onemore でもう一度音声で聞ける（開発 dev）"""

    def setUp(self):
        self._dev = patch.object(config, "PROFILE", "dev")
        self._dev.start()
        self.vc = voice_client.Voice(ROOT / "tools" / "fake_voice.py")
        self.heard = []

    def tearDown(self):
        self._dev.stop()

    def voice(self, *replies):
        """listen を台本に差し替える。None は聞き取れなかった"""
        it = iter(replies)

        def listen(prompt, choices):
            self.heard.append(prompt)
            r = next(it)
            return {"ok": False, "message": "聞き取れません（試験）"} if r is None else {"ok": True, "choice": r}
        self.vc.listen_fn = listen

        def listen_text(prompt):
            self.heard.append(prompt)
            r = next(it)
            return {"ok": False, "message": "聞き取れません（試験）"} if r is None else {"ok": True, "text": r}
        self.vc.listen_text_fn = listen_text

    def test_onemore_listens_again(self):
        self.voice(None, "掛ける")
        with patch("builtins.input", typed(ONEMORE)), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.vc.ask("何をしますか？", ["掛ける", "終わり"]), "掛ける")
        self.assertEqual(len(self.heard), 2)
        self.assertIn("hang=掛ける / quit=終わり / onemore=もう一度声で", PROMPTS[0])

    def test_key_answers_without_listening_again(self):
        self.voice(None)
        with patch("builtins.input", typed("hang")), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.vc.ask("何をしますか？", ["掛ける", "終わり"]), "掛ける")
        self.assertEqual(len(self.heard), 1)

    def test_onemore_on_text(self):
        self.voice(None, "佐藤です")
        with patch("builtins.input", typed("ONEMORE")), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.vc.ask_text("お名前を言ってください"), "佐藤です")

    def test_onemore_on_waiting(self):
        self.voice(None, None, "預けたい")
        with patch("builtins.input", typed(ONEMORE, ONEMORE)), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.vc.ask_waiting("ご用件をどうぞ", ["預けたい", "返して"]), "預けたい")
        self.assertEqual(len(self.heard), 3)

    def test_no_onemore_without_voice(self):
        # 音声を読み込めないとき（listen がない）は、onemore を出さない（聞き直せないので）
        self.vc.listen_fn = None
        self.vc.load_error = "音声を読み込めません（試験）"
        with patch("builtins.input", typed(ONEMORE, "quit")), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.vc.ask("何をしますか？", ["掛ける", "終わり"]), "終わり")
        self.assertEqual(len(PROMPTS), 2)   # onemore は選択肢にないので、聞き直された
        self.assertNotIn("onemore", PROMPTS[0])

    def test_live_never_offers_keyboard(self):
        self._dev.stop()
        self._dev = patch.object(config, "PROFILE", "live")
        self._dev.start()
        self.voice(None, None, None)
        with patch("builtins.input", side_effect=AssertionError("キーボードを使った")), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(self.vc.ask("何をしますか？", ["掛ける", "終わり"]))


class FakeVoiceTakesKeys(unittest.TestCase):
    """仮の音声（tools/fake_voice.py）も、半角英語で入力する"""

    def test_fake_voice_maps_keys(self):
        vc = voice_client.Voice(ROOT / "tools" / "fake_voice.py")
        with patch("builtins.input", typed("deposit")), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(vc.listen("ご用件をどうぞ", ["預けたい", "返して"]), "預けたい")
        with patch("builtins.input", typed("2")), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(vc.listen("どの人？", ["佐藤", "鈴木"]), "鈴木")


if __name__ == "__main__":
    unittest.main()
