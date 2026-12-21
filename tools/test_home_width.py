"""家庭モードの幅の決め方の試験（Issue #13）。Python 標準ライブラリだけで動く。

    python -m unittest tools.test_home_width

声・画像処理・機械は試験用の偽物を使い、登録データは一時フォルダだけを使う。
4 つの方法（S/M/L・数・登録した人・カメラ）で幅が決まること、範囲外では動かさないこと、
どの方法でも確認の言葉を聞いてから PUT を送ることを確かめる。
"""

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from body import config, home, home_width  # noqa: E402
from body.home_width import parse_cm       # noqa: E402
from body.machine import PrintMachine      # noqa: E402


class ScriptedVoice:
    """決めた順に答える偽の声"""

    def __init__(self, answers):
        self.answers = list(answers)
        self.said = []

    def ask(self, prompt, choices):
        a = self.answers.pop(0)
        assert a is None or a in choices, (a, choices)
        return a

    def ask_text(self, prompt):
        return self.answers.pop(0)

    def say(self, text):
        self.said.append(text)


class RecordingMachine(PrintMachine):
    def __init__(self):
        super().__init__()
        self.sent = []

    def send(self, text, session=None):
        self.sent.append(text)
        return super().send(text, session=session)


def cfg(**over):
    base = {k: getattr(config, k) for k in dir(config) if k.isupper()}
    base.update(over)
    return SimpleNamespace(**base)


class ParseCm(unittest.TestCase):
    def test_numbers(self):
        cases = {
            "42センチ": 42.0, "42.5 cm": 42.5, "４２センチ": 42.0, "幅は45です": 45.0,
            "四十二センチ": 42.0, "四十二点五": 42.5, "四十": 40.0, "十五": 15.0, "百": 100.0,
        }
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(parse_cm(text), want)

    def test_unclear(self):
        for text in ("", "わからない", "42じゃなくて45", None):
            with self.subTest(text=text):
                self.assertIsNone(parse_cm(text))


class Methods(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data = Path(self._tmp.name) / "people.json"
        self.data.write_text(json.dumps({"people": [
            {"name": "佐藤", "hanger": 1, "shoulder_cm": 44.0, "face": None},
            {"name": "鈴木", "hanger": 2, "shoulder_cm": None, "face": None},
        ]}, ensure_ascii=False), encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def hang(self, answers, **over):
        c = cfg(DATA_FILE=self.data, **over)
        vc = ScriptedVoice(answers)
        mc = RecordingMachine()
        with contextlib.redirect_stdout(io.StringIO()):
            home.do_hang(c, vc, mc, {})
        return vc, mc

    def test_size(self):
        _, mc = self.hang(["サイズ", "L", config.HOME_CONFIRM_WORD])
        self.assertEqual(mc.sent, [f"PUT:1:{float(config.HOME_SIZE_CM['L'])}"])

    def test_cm(self):
        _, mc = self.hang(["センチ", "四十三点五センチ", config.HOME_CONFIRM_WORD])
        self.assertEqual(mc.sent, ["PUT:1:43.5"])

    def test_cm_unclear_twice_gives_up(self):
        vc, mc = self.hang(["センチ", "えーと", "わからない"])
        self.assertEqual(mc.sent, [])
        self.assertTrue(any("やめました" in s for s in vc.said))

    def test_person_uses_registered_shoulder(self):
        _, mc = self.hang(["登録した人", "佐藤", config.HOME_CONFIRM_WORD])
        self.assertEqual(mc.sent, ["PUT:1:44.0"])

    def test_person_without_shoulder_is_not_offered(self):
        c = cfg(DATA_FILE=self.data)
        offered = []

        class Vc(ScriptedVoice):
            def ask(self, prompt, choices):
                offered.append(list(choices))
                return "やめる"

        with contextlib.redirect_stdout(io.StringIO()):
            home_width.by_person(c, Vc([]), {})
        self.assertNotIn("鈴木", offered[0])

    def test_broken_store_is_read_once(self):
        # 登録データが壊れているとき、読むたびに .broken の写しを作らない（レビューの細かい点）
        self.data.write_text("{broken", encoding="utf-8")
        c = cfg(DATA_FILE=self.data)
        cache = {}
        with contextlib.redirect_stdout(io.StringIO()):
            for _ in range(3):
                self.assertIsNone(home_width.by_person(c, ScriptedVoice([]), cache))
        copies = list(self.data.parent.glob(self.data.name + ".broken-*"))
        self.assertEqual(len(copies), 1)
        self.assertIn("store_error", cache)

    def test_camera(self):
        fake_vision = Path(self._tmp.name) / "vision_stub.py"
        fake_vision.write_text(
            "def measure(want_shoulder, known):\n"
            "    return {'ok': True, 'face': {'model': 'stub'}, 'shoulder_cm': 46.2, 'match': None}\n",
            encoding="utf-8")
        _, mc = self.hang(["カメラ", config.HOME_CONFIRM_WORD], VISION_FILE=fake_vision)
        self.assertEqual(mc.sent, ["PUT:1:46.2"])

    def test_out_of_range_does_not_move_or_confirm(self):
        vc, mc = self.hang(["センチ", "95センチ"])   # 確認の言葉は聞かれない
        self.assertEqual(mc.sent, [])
        self.assertTrue(any("範囲" in s for s in vc.said))

    def test_range_comes_from_config(self):
        _, mc = self.hang(["サイズ", "S"], HOME_WIDTH_RANGE_CM=(40.0, 55.0))   # S=38 は 40〜55 の外
        self.assertEqual(mc.sent, [])

    def test_cancel_at_confirmation_does_not_move(self):
        _, mc = self.hang(["サイズ", "M", "やめる"])
        self.assertEqual(mc.sent, [])

    def test_fixed_method_skips_choice(self):
        _, mc = self.hang(["M", config.HOME_CONFIRM_WORD], HOME_WIDTH_METHOD="size")
        self.assertEqual(mc.sent, [f"PUT:1:{float(config.HOME_SIZE_CM['M'])}"])


if __name__ == "__main__":
    unittest.main()
