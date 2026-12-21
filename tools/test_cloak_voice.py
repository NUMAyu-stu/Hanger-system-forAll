"""クロークモードの声の操作の試験（Issue #38）。Python 標準ライブラリだけで動く。

    python -m unittest tools.test_cloak_voice

声・画像処理・機械は試験用の偽物（台本どおりに答える）を使い、登録データは一時フォルダだけを使う。
キーボード入力（input）を使ったら失敗にする（画面・キーボードなしで完走できることの確認）。
Issue #38 の完了条件 1〜6 に対応する試験をそろえている。
"""

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from body import cloak_voice, config            # noqa: E402
from body.cloak_voice import normalize_name    # noqa: E402
from body.machine import PrintMachine, Ticket   # noqa: E402
from body.store import Store, StoreSaveError    # noqa: E402
from body.vision_client import VisionError      # noqa: E402

CONFIRM = config.HOME_CONFIRM_WORD


class ScriptedVoice:
    """台本どおりに答える偽の声。台本が尽きたら None（無音）"""

    def __init__(self, answers):
        self.answers = list(answers)
        self.said = []
        self.calls = []

    def _next(self):
        return self.answers.pop(0) if self.answers else None

    def ask(self, prompt, choices):
        self.calls.append(("listen", prompt))
        a = self._next()
        assert a is None or a in choices, (a, choices)
        return a

    def ask_text(self, prompt):
        self.calls.append(("listen_text", prompt))
        return self._next()

    def say(self, text):
        self.calls.append(("speak", text))
        self.said.append(text)

    def heard(self, words):
        return any(words in s for s in self.said)


class StubVision:
    """台本どおりに測る偽の画像処理。scan の呼ばれ方を記録する"""

    load_error = None

    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    def scan(self, want_shoulder, known):
        self.calls.append(want_shoulder)
        r = self.results.pop(0)
        if isinstance(r, Exception):
            raise r
        return SimpleNamespace(face=r.get("face", {"model": "stub", "who": r.get("who")}),
                               shoulder_cm=r.get("cm"), match=r.get("match"), score=None, note=None)


class RecordingMachine(PrintMachine):
    """送った命令を記録する。reply を変えると ESP32 の返事を変えられる"""

    def __init__(self, reply="OK"):
        super().__init__()
        self.sent = []
        self.reply = reply

    def send(self, text, session=None):
        self.sent.append(text)
        if text.startswith(("GET:", "PUT:", "DROP:")) and self.reply != "OK":
            t = Ticket(text)
            t.finish(self.reply if self.reply != "ERR" else f"ERR:NOT_READY:{text}")
            return t
        return super().send(text, session=session)


def no_keyboard(*_a, **_k):
    raise AssertionError("キーボード入力を使った")


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.st = Store(Path(self._tmp.name) / "people.json", 4, width_hangers=(1,))
        self._kb = patch("builtins.input", no_keyboard)
        self._kb.start()

    def tearDown(self):
        self._kb.stop()
        self._tmp.cleanup()

    def run_flow(self, fn, answers, vision_results=(), mc=None):
        vc = ScriptedVoice(answers)
        vs = StubVision(vision_results)
        mc = mc or RecordingMachine()
        with contextlib.redirect_stdout(io.StringIO()):
            fn(config, self.st, vs, vc, mc)
        return vc, vs, mc

    def deposit(self, answers, vision_results=(), mc=None):
        return self.run_flow(cloak_voice.deposit, answers, vision_results, mc)

    def give_back(self, answers, vision_results=(), mc=None):
        return self.run_flow(cloak_voice.give_back, answers, vision_results, mc)


class Condition1And2NormalFlow(Base):
    """条件 1・2: キーボードなしで預ける・返すを完走し、声・画像処理・命令が決まった順に 1 回ずつ呼ばれる"""

    def test_deposit_width_hanger(self):
        vc, vs, mc = self.deposit(["田中", "はい", CONFIRM], [{"who": "田中", "cm": 44.0}])
        self.assertEqual(mc.sent, ["PUT:1:44.0"])
        self.assertEqual(vs.calls, [True])                    # 肩幅つきで 1 回だけ測る
        self.assertIn("田中", self.st.people)
        kinds = [k for k, _ in vc.calls]
        self.assertEqual(kinds[:2], ["listen_text", "listen"])  # 名前 → 復唱の確認
        self.assertTrue(vc.heard("服を掛けてください"))

    def test_give_back_by_name_and_release(self):
        self.st.register("田中", 44.0, {"model": "stub"})
        vc, vs, mc = self.give_back(["名前", "田中", "はい", "はい"])
        self.assertEqual(mc.sent, ["GET:1"])
        self.assertEqual(vs.calls, [])
        self.assertNotIn("田中", self.st.people)
        self.assertTrue(vc.heard("空きました"))

    def test_give_back_by_face(self):
        self.st.register("田中", 44.0, {"model": "stub"})
        vc, vs, mc = self.give_back(["顔", "はい"], [{"match": "田中"}])
        self.assertEqual(vs.calls, [False])                   # 顔だけで 1 回測る
        self.assertEqual(mc.sent, ["GET:1"])
        self.assertNotIn("田中", self.st.people)

    def test_give_back_not_received_keeps_registration(self):
        self.st.register("田中", 44.0, {"model": "stub"})
        vc, _, mc = self.give_back(["名前", "田中", "はい", "いいえ"])
        self.assertEqual(mc.sent, ["GET:1"])
        self.assertIn("田中", self.st.people)

    def test_name_correction(self):
        vc, _, mc = self.deposit(["田中", "いいえ", "私は佐藤です", "はい", CONFIRM], [{"who": "佐藤", "cm": 44.0}])
        self.assertIn("佐藤", self.st.people)
        self.assertNotIn("田中", self.st.people)

    def test_run_loop_in_live_never_uses_keyboard(self):
        vc = ScriptedVoice(["預けたい", "田中", "はい", CONFIRM, "終わり"])
        vs = StubVision([{"who": "田中", "cm": 44.0}])
        mc = RecordingMachine()
        with contextlib.redirect_stdout(io.StringIO()):
            cloak_voice.run(config, self.st, vs, vc, mc, allow_quit=True)
        self.assertEqual(mc.sent, ["PUT:1:44.0"])


class Condition3HangerKinds(Base):
    """条件 3: 1 番（伸縮）と 2〜4 番（固定）で案内を分ける"""

    def test_width_hanger_asks_confirmation_before_moving(self):
        vc, _, _ = self.deposit(["田中", "はい", CONFIRM], [{"who": "田中", "cm": 44.0}])
        self.assertTrue(any(CONFIRM in p for k, p in vc.calls if k == "listen"))
        self.assertTrue(vc.heard("幅を合わせます"))

    def test_fixed_hanger_no_confirmation_and_says_fixed(self):
        self.st.register("先客", 44.0, {"model": "stub"})      # 1 番が埋まっている → 2 番
        vc, _, mc = self.deposit(["田中", "はい"], [{"who": "田中", "cm": 46.0}])
        self.assertEqual(mc.sent, ["PUT:2:46.0"])
        self.assertFalse(any(CONFIRM in p for k, p in vc.calls if k == "listen"))
        self.assertTrue(vc.heard("2 番に服を掛けてください"))
        self.assertTrue(vc.heard("幅が変わりません"))


class Condition4HonestStatus(Base):
    """条件 4: 断られた・分からないのに「完了」と言わない。満杯・保存失敗も正しく案内する"""

    def test_refused_put_does_not_say_done(self):
        vc, _, mc = self.deposit(["田中", "はい", CONFIRM], [{"who": "田中", "cm": 44.0}], RecordingMachine("ERR"))
        self.assertTrue(vc.heard("幅は変わりません"))
        self.assertFalse(vc.heard("止まったら、服を掛けてください"))

    def test_no_reply_put_says_unknown(self):
        vc, _, _ = self.deposit(["田中", "はい", CONFIRM], [{"who": "田中", "cm": 44.0}], RecordingMachine("NO_REPLY"))
        self.assertTrue(vc.heard("変わったか分かりません"))

    def test_refused_get_keeps_registration(self):
        self.st.register("田中", 44.0, {"model": "stub"})
        vc, _, _ = self.give_back(["名前", "田中", "はい"], mc=RecordingMachine("ERR"))
        self.assertIn("田中", self.st.people)
        self.assertTrue(vc.heard("登録はそのまま"))
        self.assertFalse(vc.heard("空きました"))

    def test_full(self):
        for i, name in enumerate(["A", "B", "C", "D"], start=1):
            self.st.register(name, 44.0, {"model": "stub"})
        vc, vs, mc = self.deposit(["田中"])
        self.assertTrue(vc.heard("空いているハンガーがありません"))
        self.assertEqual((mc.sent, vs.calls), ([], []))

    def test_save_failure_sends_nothing(self):
        with patch.object(self.st, "register", side_effect=StoreSaveError("試験")):
            vc, _, mc = self.deposit(["田中", "はい", CONFIRM], [{"who": "田中", "cm": 44.0}])
        self.assertEqual(mc.sent, [])
        self.assertTrue(vc.heard("登録しませんでした"))


class Condition5NothingHappens(Base):
    """条件 5: 無音・否定・キャンセル・測定失敗では、登録・削除・命令が 0 件のまま最初に戻る"""

    def assert_nothing(self, vc, mc):
        self.assertEqual(mc.sent, [])
        self.assertEqual(self.st.people, {})

    def test_silence_at_name(self):
        self.assert_nothing(*self.deposit([None])[::2])

    def test_cancel_word_at_name(self):
        vc, _, mc = self.deposit(["キャンセル"])
        self.assert_nothing(vc, mc)

    def test_cancel_at_name_confirmation(self):
        vc, _, mc = self.deposit(["田中", "キャンセル"])
        self.assert_nothing(vc, mc)

    def test_name_denied_three_times(self):
        vc, _, mc = self.deposit(["田中", "いいえ", "田中", "いいえ", "田中", "いいえ"])
        self.assert_nothing(vc, mc)
        self.assertTrue(vc.heard("確かめられませんでした"))

    def test_cancel_at_width_confirmation(self):
        vc, _, mc = self.deposit(["田中", "はい", "キャンセル"], [{"who": "田中", "cm": 44.0}])
        self.assert_nothing(vc, mc)

    def test_silence_at_width_confirmation(self):
        vc, _, mc = self.deposit(["田中", "はい", None], [{"who": "田中", "cm": 44.0}])
        self.assert_nothing(vc, mc)

    def test_measure_failure(self):
        vc, _, mc = self.deposit(["田中", "はい"], [VisionError("顔が映っていません")])
        self.assert_nothing(vc, mc)

    def test_shoulder_out_of_range(self):
        vc, _, mc = self.deposit(["田中", "はい"], [{"who": "田中", "cm": 120.0}])
        self.assert_nothing(vc, mc)

    def test_face_already_registered(self):
        self.st.register("佐藤", 44.0, {"model": "stub"})
        vc, _, mc = self.deposit(["田中", "はい"], [{"who": "田中", "cm": 44.0, "match": "佐藤"}])
        self.assertEqual(mc.sent, [])
        self.assertEqual(set(self.st.people), {"佐藤"})

    def test_give_back_cancel_and_unknown(self):
        self.st.register("田中", 44.0, {"model": "stub"})
        for answers in (["キャンセル"], [None], ["名前", "鈴木", "はい"], ["顔"]):
            with self.subTest(answers=answers):
                results = [{"match": None}] if answers == ["顔"] else []
                vc, _, mc = self.give_back(answers, results)
                self.assertEqual(mc.sent, [])
                self.assertIn("田中", self.st.people)

    def test_not_ready_rack_measures_nothing(self):
        mc = RecordingMachine()
        mc.rack_status = "INIT_REQUIRED:3"
        vc, vs, mc = self.deposit(["田中"], mc=mc)
        self.assertEqual((mc.sent, vs.calls), (["STATUS"], []))   # 聞き直すだけ。測らない・動かさない
        self.assertEqual(self.st.people, {})


class Names(unittest.TestCase):
    def test_normalize(self):
        cases = {"田中": "田中", "私は田中です。": "田中", "名前は 佐藤 です": "佐藤", "鈴木さん": "鈴木",
                 "高橋と申します": "高橋", "ＴＡＮＡＫＡ": "TANAKA", "": "", "。": "", "あ" * 30: ""}
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(normalize_name(text), want)


class Stop(Exception):
    """試験で受付のくり返しを止める"""


SILENT_VOICE = """
LISTENS = []        # listen が呼ばれた回数（音声認識を呼んだ回数）
SPOKEN = []         # 読み上げた文
ANSWERS = []        # 台本。尽きたら無音

def listen(prompt, choices):
    LISTENS.append(prompt)
    if ANSWERS:
        answer = ANSWERS.pop(0)
        if answer is not None:
            return {"ok": True, "choice": answer}
    return {"ok": False, "message": "タイムアウト（無音）"}

def speak(text):
    SPOKEN.append(text)
"""


class IdleReception(Base):
    """本番の受付で誰も話さないとき、音声認識を呼び続けない（諸野さんの指摘。#34 / #38）

    本物の voice_client.Voice に、無音を返す偽の音声ファイルをつないで、listen の回数と間隔を確かめる。
    """

    def setUp(self):
        super().setUp()
        voice_file = Path(self._tmp.name) / "silent_voice.py"
        voice_file.write_text(SILENT_VOICE, encoding="utf-8")
        from body.voice_client import Voice
        self.vc = Voice(voice_file)
        self.assertIsNone(self.vc.load_error)
        self.g = self.vc.listen_fn.__globals__
        self.cfg = SimpleNamespace(**{k: getattr(config, k) for k in dir(config) if k.isupper()})
        self._live = patch.object(config, "PROFILE", "live")
        self._live.start()

    def tearDown(self):
        self._live.stop()
        super().tearDown()

    def run_until(self, sleeps_before_stop):
        sleeps = []

        def fake_sleep(sec):
            sleeps.append(sec)
            if len(sleeps) >= sleeps_before_stop:
                raise Stop

        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(Stop):
            cloak_voice.run(self.cfg, self.st, StubVision([]), self.vc, RecordingMachine(),
                            allow_quit=False, sleep=fake_sleep)
        return sleeps

    def test_silence_backs_off_and_listens_once_per_round(self):
        sleeps = self.run_until(7)
        # 無音 1・2 回目は 1 秒。3 回目から 10 秒、20 秒、上限 30 秒（config の CLOAK_IDLE_*）
        self.assertEqual(sleeps, [1.0, 1.0, 10.0, 20.0, 30.0, 30.0, 30.0])
        # 1 回の受付で音声認識は 1 回だけ（聞き直さない）
        self.assertEqual(len(self.g["LISTENS"]), 7)
        self.assertNotIn("もう一度言ってください", self.g["SPOKEN"])
        self.assertNotIn("聞き取れませんでした", self.g["SPOKEN"])

    def test_answer_resets_interval(self):
        self.g["ANSWERS"].extend([None, None, None, "キャンセル", None])
        sleeps = self.run_until(4)
        self.assertEqual(sleeps, [1.0, 1.0, 10.0, 1.0])
        self.assertEqual(len(self.g["LISTENS"]), 5)
        self.assertIn("キャンセルしました", self.g["SPOKEN"])

    def test_settings_are_used(self):
        self.cfg.CLOAK_IDLE_RETRY_SEC = 2.0
        self.cfg.CLOAK_IDLE_AFTER = 2
        self.cfg.CLOAK_IDLE_WAIT_SEC = 5.0
        self.cfg.CLOAK_IDLE_WAIT_MAX_SEC = 12.0
        self.assertEqual([cloak_voice.idle_wait(self.cfg, n) for n in range(1, 6)], [2.0, 5.0, 10.0, 12.0, 12.0])

    def test_dev_still_uses_keyboard_when_voice_fails(self):
        # 開発（dev）では、今までどおり音声がだめならキーボードで聞く（allow_quit も真）
        self._live.stop()
        self._live = patch.object(config, "PROFILE", "dev")
        self._live.start()
        with patch("builtins.input", lambda _p="": "quit"), contextlib.redirect_stdout(io.StringIO()):
            cloak_voice.run(self.cfg, self.st, StubVision([]), self.vc, RecordingMachine(), allow_quit=True)
        self.assertEqual(len(self.g["LISTENS"]), 1)


if __name__ == "__main__":
    unittest.main()
