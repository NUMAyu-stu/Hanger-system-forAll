"""家庭モードの「服 1 枚ごとの循環」と、接続・再接続の扱いの試験。Python 標準ライブラリだけで動く。

    python -m unittest tools.test_home_cycle

声と機械は試験用の偽物（台本どおりに答える）、工程の記録は一時フォルダだけを使う。
"""

import contextlib
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from body import config, home, home_cycle    # noqa: E402
from body.home_cycle import HomeCycle        # noqa: E402
from body.machine import PrintMachine, Ticket  # noqa: E402

GO = config.HOME_CONFIRM_WORD


class Voice:
    """台本どおりに答える偽の声。台本が尽きたら None（無音）"""

    path = Path("scripted_voice.py")
    load_error = None

    def __init__(self, answers):
        self.answers = list(answers)
        self.said = []

    def ask(self, prompt, choices):
        a = self.answers.pop(0) if self.answers else None
        assert a is None or a in choices, (a, choices, prompt)
        return a

    def ask_text(self, prompt):
        return self.answers.pop(0) if self.answers else None

    def say(self, text):
        self.said.append(text)

    def heard(self, words):
        return any(words in s for s in self.said)


class Machine(PrintMachine):
    """記録する偽の機械。接続の目印を替えて「つなぎ直した」ことにできる。命令ごとに返事を変えられる"""

    def __init__(self):
        super().__init__()
        self.sent = []
        self.replies = {}        # 命令の頭 → 返事（"ERR:UNKNOWN" など）
        self.session = object()

    def session_token(self):
        return self.session

    def reconnect(self):
        self.session = object()

    def send(self, text, session=None):
        self.sent.append(text)
        for head, reply in self.replies.items():
            if text.startswith(head):
                t = Ticket(text)
                t.finish(f"{reply}:{text}" if reply.startswith("ERR:") else reply)
                return t
        return super().send(text, session=session)

    def moves(self):
        return [s for s in self.sent if not s.startswith("STATUS")]


def cfg(**over):
    base = {k: getattr(config, k) for k in dir(config) if k.isupper()}
    base.update(over)
    return SimpleNamespace(**base)


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.cfg = cfg(DATA_FILE=self.dir / "people.json", HOME_WIDTH_METHOD="size")
        self.mc = Machine()

    def tearDown(self):
        self._tmp.cleanup()

    def cycle(self):
        return home.open_cycle(self.cfg)

    def record(self):
        return json.loads((self.dir / "home_cycle.json").read_text(encoding="utf-8"))

    def write_record(self, data):
        (self.dir / "home_cycle.json").write_text(json.dumps(data), encoding="utf-8")

    def run_home(self, answers, cycle=None):
        vc = Voice(answers)
        cycle = cycle or self.cycle()
        self.mc.on_event = home.make_dry_handler(self.mc, cycle, self.cfg)
        with patch.object(home, "Voice", lambda _path: vc), contextlib.redirect_stdout(io.StringIO()):
            home.run_home(self.cfg, self.mc, cycle)
        return vc, cycle

    def dry(self, cycle, auto_zero=True):
        """乾燥の知らせを入れ、返事の処理（別スレッド。落としたあとの自動のゼロ戻しも）が終わるまで待つ"""
        handler = home.make_dry_handler(self.mc, cycle, self.cfg if auto_zero else None)
        with contextlib.redirect_stdout(io.StringIO()):
            handler("DRY:1")
            for _ in range(500):
                if not cycle.drop_pending:
                    break
                time.sleep(0.01)
        with cycle.lock:
            pass


class WholeCycle(Base):
    """音声登録 → 幅調整 → 乾燥して落とす → 幅をゼロ位置へ → 最初から"""

    def test_two_garments_in_order(self):
        cycle = self.cycle()
        # 起動: ゼロ調整 → 1 枚目を掛ける
        _, cycle = self.run_home([GO, "掛ける", "M", GO, "終わり"], cycle)
        self.assertEqual(self.mc.moves(), ["ZERO:1", "PUT:1:42.0"])
        self.assertEqual((cycle.stage, self.record()["stage"]), ("hanging", "hanging"))
        # 乾いた → 1 回だけ落とす → 落とし終わったら自動で幅をゼロ位置へ
        self.mc.sent.clear()
        self.dry(cycle)
        self.dry(cycle)
        self.assertEqual(self.mc.moves(), ["DROP:1", "ZERO:1"])
        self.assertEqual(cycle.stage, "idle")
        self.assertTrue(any("服を落としました" in t for t in cycle.notices))
        # 2 枚目: ゼロに戻っているので、そのまま掛けられる
        self.mc.sent.clear()
        vc, _ = self.run_home(["掛ける", "L", GO, "終わり"], cycle)
        self.assertEqual(self.mc.moves(), ["PUT:1:46.0"])
        self.assertEqual(cycle.stage, "hanging")
        self.assertTrue(vc.heard("服を落としました"))   # 別スレッドの案内は、次の受付で読み上げる

    def test_drop_without_auto_zero_asks_on_next_garment(self):
        # 自動で戻せなかった（落とし終わったか分からない）ときは、次の「掛ける」で確かめてから戻す
        cycle = self.cycle()
        cycle.set("hanging", 42.0)
        cycle.seen_session = self.mc.session
        self.dry(cycle, auto_zero=False)
        self.assertEqual(cycle.stage, "dropping")
        self.mc.sent.clear()
        self.run_home(["掛ける", "はい", GO, "L", GO, "終わり"], cycle)
        self.assertEqual(self.mc.moves(), ["ZERO:1", "PUT:1:46.0"])

    def test_auto_zero_unsupported_goes_idle(self):
        cycle = self.cycle()
        cycle.set("hanging", 42.0)
        self.mc.replies["ZERO:"] = "ERR:UNKNOWN"
        self.dry(cycle)
        self.assertEqual(cycle.stage, "idle")
        self.assertFalse(cycle.zero_supported)

    def test_next_garment_refused_while_drying(self):
        cycle = self.cycle()
        cycle.set("hanging", 42.0)
        cycle.seen_session = self.mc.session          # 接続はもう扱った
        vc, _ = self.run_home(["掛ける", "終わり"], cycle)
        self.assertEqual(self.mc.moves(), [])
        self.assertTrue(vc.heard("まだ服を乾かしています"))

    def test_dry_ignored_unless_hanging(self):
        cycle = self.cycle()
        for stage in ("need_zero", "idle", "dropping"):
            with self.subTest(stage=stage):
                cycle.set(stage)
                self.dry(cycle)
                self.assertNotIn("DROP:1", self.mc.sent)

    def test_drop_refused_stays_hanging_and_retries_on_next_dry(self):
        cycle = self.cycle()
        cycle.set("hanging", 42.0)
        self.mc.replies["DROP:"] = "ERR:NOT_READY"
        self.dry(cycle)
        self.assertEqual(cycle.stage, "hanging")
        del self.mc.replies["DROP:"]
        self.dry(cycle)
        self.assertEqual(cycle.stage, "idle")        # 落とし終わって、自動でゼロに戻った
        self.assertEqual(self.mc.sent.count("DROP:1"), 2)

    def test_drop_no_reply_is_not_resent(self):
        cycle = self.cycle()
        cycle.set("hanging", 42.0)
        self.mc.replies["DROP:"] = "NO_REPLY"
        self.dry(cycle)
        self.dry(cycle)
        self.assertEqual(self.mc.sent.count("DROP:1"), 1)
        self.assertEqual(cycle.stage, "dropping")

    def test_reset_command(self):
        cycle = self.cycle()
        cycle.set("hanging", 42.0)
        cycle.seen_session = self.mc.session
        self.run_home(["やり直す", "はい", GO, "終わり"], cycle)
        self.assertEqual(self.mc.moves(), ["ZERO:1"])
        self.assertEqual(cycle.stage, "idle")


class Zeroing(Base):
    def test_zero_on_connect_needs_confirmation(self):
        vc, cycle = self.run_home(["やめる", "終わり"])
        self.assertEqual(self.mc.moves(), [])
        self.assertEqual(cycle.stage, "need_zero")
        self.assertTrue(vc.heard("幅をゼロに戻すまで"))

    def test_hang_before_zero_asks_zero_first(self):
        cycle = self.cycle()
        cycle.seen_session = self.mc.session
        self.run_home(["掛ける", GO, "M", GO, "終わり"], cycle)
        self.assertEqual(self.mc.moves(), ["ZERO:1", "PUT:1:42.0"])

    def test_zero_unsupported_goes_on(self):
        self.mc.replies["ZERO:"] = "ERR:UNKNOWN"
        vc, cycle = self.run_home([GO, "掛ける", "M", GO, "終わり"])
        self.assertTrue(vc.heard("ゼロに戻す命令がありません"))
        self.assertEqual(self.mc.moves(), ["ZERO:1", "PUT:1:42.0"])   # 2 回目からは ZERO を送らない
        self.assertFalse(cycle.zero_supported)

    def test_zero_waits_until_ready(self):
        statuses = iter(["MOVING", "MOVING", "READY:1"])

        class Slow(Machine):
            def send(self, text, session=None):
                if text == "STATUS":
                    self.rack_status = next(statuses, "READY:1")
                return super().send(text, session=session)

        self.mc = Slow()
        cycle = self.cycle()
        cycle.seen_session = self.mc.session
        cycle.set("need_zero")
        vc = Voice([GO])
        original = self.mc.send

        def send(text, session=None):
            t = original(text, session)
            if text.startswith("ZERO:"):
                self.mc.rack_status = "MOVING"   # 受け付けた直後は動作中
            return t

        self.mc.send = send
        with contextlib.redirect_stdout(io.StringIO()):
            ok = home_cycle.ensure_zero(self.cfg, vc, self.mc, cycle)
        self.assertTrue(ok)
        self.assertEqual(cycle.stage, "idle")
        self.assertGreaterEqual(self.mc.sent.count("STATUS"), 2)


class Reconnect(Base):
    def hanging_cycle(self):
        cycle = self.cycle()
        cycle.set("hanging", 44.0)
        cycle.seen_session = self.mc.session
        self.mc.reconnect()      # 再接続した
        return cycle

    def test_resume_realigns_width_and_keeps_drying(self):
        vc, cycle = self.run_home([GO, "終わり"], self.hanging_cycle())
        # 設計 6.2: 案内 → ゼロ位置 → 記録した幅 → 乾燥待ち
        self.assertEqual(self.mc.moves(), ["ZERO:1", "PUT:1:44.0"])
        self.assertEqual(cycle.stage, "hanging")
        self.assertTrue(vc.heard("服を乾かす工程から続けます"))

    def test_resume_declined_resets(self):
        # 合わせ直さないなら、記録どおりに続けられないのでリセット（服を外してもらってからゼロ位置）
        vc, cycle = self.run_home(["やめる", "はい", GO, "終わり"], self.hanging_cycle())
        self.assertEqual(self.mc.moves(), ["ZERO:1"])
        self.assertEqual(cycle.stage, "idle")
        self.assertTrue(vc.heard("最初からやり直します"))

    def test_resume_put_refused_resets(self):
        self.mc.replies["PUT:1:44.0"] = "ERR:RANGE"
        vc, cycle = self.run_home([GO, "はい", GO, "終わり"], self.hanging_cycle())
        self.assertEqual(self.mc.moves(), ["ZERO:1", "PUT:1:44.0", "ZERO:1"])
        self.assertEqual(cycle.stage, "idle")
        self.assertTrue(vc.heard("合わせ直せなかったので"))

    def test_reset_policy(self):
        self.cfg.HOME_RECONNECT = "reset"
        vc, cycle = self.run_home(["はい", GO, "終わり"], self.hanging_cycle())
        self.assertEqual(self.mc.moves(), ["ZERO:1"])
        self.assertEqual(cycle.stage, "idle")
        self.assertTrue(vc.heard("最初から"))

    def test_dropping_asks_to_check_then_zeroes(self):
        cycle = self.cycle()
        cycle.set("dropping")
        cycle.seen_session = self.mc.session
        self.mc.reconnect()
        vc, cycle = self.run_home([GO, "終わり"], cycle)
        self.assertEqual(self.mc.moves(), ["ZERO:1"])
        self.assertEqual(cycle.stage, "idle")
        self.assertTrue(vc.heard("落とす工程のあとから続けます"))

    def test_idle_reconnect_does_not_move(self):
        # 設計 6.2: 幅を決める前（PUT の前）に切れたら、動かさずに「掛ける」から
        cycle = self.cycle()
        cycle.set("idle")
        cycle.seen_session = self.mc.session
        self.mc.reconnect()
        vc, cycle = self.run_home(["終わり"], cycle)
        self.assertEqual(self.mc.moves(), [])
        self.assertEqual(cycle.stage, "idle")
        self.assertTrue(vc.heard("次の服を掛けるところから続けます"))

    def test_zeroing_reconnect_zeroes_again(self):
        cycle = self.cycle()
        cycle.set("zeroing")
        cycle.seen_session = self.mc.session
        self.mc.reconnect()
        self.run_home([GO, "終わり"], cycle)
        self.assertEqual(self.mc.moves(), ["ZERO:1"])

    def test_restart_with_hanging_record_resumes(self):
        self.write_record({"version": 1, "hanger": 1, "stage": "hanging", "width_cm": 45.0})
        cycle = self.cycle()
        self.assertEqual((cycle.stage, cycle.width_cm), ("hanging", 45.0))
        self.run_home([GO, "終わり"], cycle)
        self.assertEqual(self.mc.moves(), ["ZERO:1", "PUT:1:45.0"])

    def test_broken_or_inconsistent_record_resets(self):
        bad = ["{broken", json.dumps({"stage": "flying"}),
               json.dumps({"stage": "hanging", "width_cm": None}),
               json.dumps({"stage": "hanging", "width_cm": 300})]
        for text in bad:
            with self.subTest(text=text):
                (self.dir / "home_cycle.json").write_text(text, encoding="utf-8")
                self.mc = Machine()
                vc, cycle = self.run_home(["はい", GO, "終わり"])
                self.assertTrue(vc.heard("記録が読めない"))
                self.assertEqual(self.mc.moves(), ["ZERO:1"])
                self.assertEqual(cycle.stage, "idle")


if __name__ == "__main__":
    unittest.main()
