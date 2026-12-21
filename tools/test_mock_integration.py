"""Automated mock integration tests with MACHINE_MODE=print.

Verifies end-to-end compatibility across voice/voice.py, vision/vision.py,
body/home.py, body/main.py, body/store.py, and body/machine.py without modifying
any file under body/.
"""
from __future__ import annotations

import contextlib
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from body import config, home as body_home
from body.machine import PrintMachine, open_machine
from body.store import Store
from body.vision_client import Vision
from tools.mock_cloak_voice_bridge import _load_voice_api, run_cloak_voice_turn


class _RecordingPrintMachine(PrintMachine):
    def __init__(self):
        super().__init__()
        self.commands: list[str] = []

    def send(self, text, session=None):
        self.commands.append(text)
        # 結果（Ticket）を本体に返す。本体は受け付けられたかを見て案内する
        return super().send(text, session=session)


class MockIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.voice_mod = _load_voice_api(ROOT / "voice" / "voice.py")
        self.vision = Vision(ROOT / "vision" / "vision.py")
        self.assertIsNone(self.vision.load_error)
        self.v_globals = self.vision.measure_fn.__globals__

        self.face_a = np.zeros(128, dtype=np.float32)
        self.face_a[0] = 1.0
        self.face_b = np.zeros(128, dtype=np.float32)
        self.face_b[1] = 1.0
        self.samples = max(5, int(self.v_globals["_MIN_SAMPLES"]))

    def _patch_vision_capture(self, face_vec: np.ndarray, raw_cm: float = 42.5):
        return patch.dict(
            self.v_globals,
            {
                "_load_calibration": lambda: {"factor": 1.0, "tape_px_median": 50.0},
                "_collect": lambda want, _s, _d: (
                    [face_vec.copy() for _ in range(self.samples)],
                    [raw_cm for _ in range(self.samples)] if want else [],
                    [50.0 for _ in range(self.samples)] if want else [],
                    {},
                ),
            },
        )

    def test_cloak_mode_deposit_duplicate_retrieve_unregistered_and_delete_print_mode(self):
        self.assertEqual(config.MACHINE_MODE, "print")
        mc = _RecordingPrintMachine()

        with tempfile.TemporaryDirectory() as tmp:
            st = Store(Path(tmp) / "people.json", hanger_count=4)
            with self._patch_vision_capture(self.face_a, 42.5), contextlib.redirect_stdout(io.StringIO()):
                # 1. Deposit A -> PUT:1:42.5
                responses = iter([
                    {"ok": True, "choice": "預けたい", "text": "預けたい"},
                    {"ok": True, "choice": "はい", "text": "はい"},
                    {"ok": True, "text": "佐藤"},
                    {"ok": True, "choice": "はい", "text": "はい"},
                ])
                res_reg = run_cloak_voice_turn(
                    vs=self.vision,
                    st=st,
                    mc=mc,
                    listen_fn=lambda _p, _c: next(responses),
                    listen_text_fn=lambda _p: next(responses),
                    speak_fn=lambda _t: None,
                )
                self.assertEqual(res_reg, "registered")
                self.assertEqual(mc.commands, ["PUT:1:42.5"])

                # 2. Duplicate face registration rejected -> NO PUT
                dup_responses = iter([
                    {"ok": True, "choice": "預けたい", "text": "預けたい"},
                    {"ok": True, "choice": "はい", "text": "はい"},
                    {"ok": True, "text": "別人"},
                    {"ok": True, "choice": "はい", "text": "はい"},
                ])
                res_dup = run_cloak_voice_turn(
                    vs=self.vision,
                    st=st,
                    mc=mc,
                    listen_fn=lambda _p, _c: next(dup_responses),
                    listen_text_fn=lambda _p: next(dup_responses),
                    speak_fn=lambda _t: None,
                )
                self.assertEqual(res_dup, "aborted")
                self.assertEqual(mc.commands, ["PUT:1:42.5"])

                # 3. Face retrieval A -> GET:1
                get_responses = iter([
                    {"ok": True, "choice": "返して", "text": "返して"},
                    {"ok": True, "choice": "はい", "text": "はい"},
                ])
                res_get = run_cloak_voice_turn(
                    vs=self.vision,
                    st=st,
                    mc=mc,
                    listen_fn=lambda _p, _c: next(get_responses),
                    listen_text_fn=lambda _p: next(get_responses),
                    speak_fn=lambda _t: None,
                )
                self.assertEqual(res_get, "retrieved")
                self.assertEqual(mc.commands, ["PUT:1:42.5", "GET:1"])

            # 4. Unregistered face B -> NO GET
            with self._patch_vision_capture(self.face_b, 40.0), contextlib.redirect_stdout(io.StringIO()):
                unreg_responses = iter([
                    {"ok": True, "choice": "返して", "text": "返して"},
                    {"ok": True, "choice": "はい", "text": "はい"},
                ])
                run_cloak_voice_turn(
                    vs=self.vision,
                    st=st,
                    mc=mc,
                    listen_fn=lambda _p, _c: next(unreg_responses),
                    listen_text_fn=lambda _p: next(unreg_responses),
                    speak_fn=lambda _t: None,
                )
                self.assertEqual(mc.commands, ["PUT:1:42.5", "GET:1"])

            # 5. Delete A -> hanger 1 freed, subsequent face retrieval gives NO GET
            with self._patch_vision_capture(self.face_a, 42.5), contextlib.redirect_stdout(io.StringIO()):
                del_responses = iter([
                    {"ok": True, "choice": "削除", "text": "削除"},
                    {"ok": True, "text": "佐藤"},
                    {"ok": True, "choice": "はい", "text": "はい"},
                ])
                res_del = run_cloak_voice_turn(
                    vs=self.vision,
                    st=st,
                    mc=mc,
                    listen_fn=lambda _p, _c: next(del_responses),
                    listen_text_fn=lambda _p: next(del_responses),
                    speak_fn=lambda _t: None,
                )
                self.assertEqual(res_del, "deleted")
                self.assertEqual(st.free_count(), 4)

                post_del_responses = iter([
                    {"ok": True, "choice": "返して", "text": "返して"},
                    {"ok": True, "choice": "はい", "text": "はい"},
                ])
                run_cloak_voice_turn(
                    vs=self.vision,
                    st=st,
                    mc=mc,
                    listen_fn=lambda _p, _c: next(post_del_responses),
                    listen_text_fn=lambda _p: next(post_del_responses),
                    speak_fn=lambda _t: None,
                )
                self.assertEqual(mc.commands, ["PUT:1:42.5", "GET:1"])

    def test_cloak_mode_cancel_and_voice_failure_emit_no_commands(self):
        mc = _RecordingPrintMachine()
        with tempfile.TemporaryDirectory() as tmp:
            st = Store(Path(tmp) / "people.json", hanger_count=4)
            with contextlib.redirect_stdout(io.StringIO()):
                res_cancel = run_cloak_voice_turn(
                    vs=self.vision,
                    st=st,
                    mc=mc,
                    listen_fn=lambda _p, _c: {"ok": True, "choice": "キャンセル", "text": "やめる"},
                    listen_text_fn=lambda _p: {"ok": False, "message": "unused"},
                    speak_fn=lambda _t: None,
                )
                res_fail = run_cloak_voice_turn(
                    vs=self.vision,
                    st=st,
                    mc=mc,
                    listen_fn=lambda _p, _c: {"ok": False, "message": "timeout"},
                    listen_text_fn=lambda _p: {"ok": False, "message": "timeout"},
                    speak_fn=lambda _t: None,
                )
        self.assertEqual(res_cancel, "canceled")
        self.assertEqual(res_fail, "aborted")
        self.assertEqual(mc.commands, [])
        self.assertEqual(len(st.people), 0)

    def test_home_mode_real_body_flow_with_azure_voice_adapter_and_print_machine(self):
        mc = _RecordingPrintMachine()
        mc.on_event = body_home.make_dry_handler(mc)

        # 最初の「動かしてください」は、つないだときの幅のゼロ調整の確認（服 1 枚ごとの循環。home_cycle.py）
        # 「サイズ」は幅の決め方の質問への答え（Issue #13 で、幅の決め方を 4 つから選ぶようになった）
        spoken_texts = iter(["動かしてください", "掛ける", "サイズ", "エムサイズ", "動かしてください", "乾いた", "終わり"])
        vc = body_home.Voice(ROOT / "voice" / "voice.py")
        self.assertIsNone(vc.load_error)
        voice_globals = vc.listen_fn.__globals__

        with (
            patch.dict(
                os.environ,
                {
                    "AZURE_SPEECH_KEY": "k",
                    "AZURE_SPEECH_REGION": "japaneast",
                    "VOICE_READY_BEEP": "0",
                },
            ),
            patch.dict(
                voice_globals,
                {
                    "_get_worker": lambda _t: None,
                    "_speak": lambda _text, _d=None: None,
                    "_recognize_mic": lambda _d, phrases=None: (next(spoken_texts), False),
                },
            ),
            patch.object(config, "VOICE_FILE", ROOT / "voice" / "voice.py"),
            patch.object(body_home, "Voice", return_value=vc),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            body_home.run_home(config, mc)

        # ゼロ戻しのあとは、動き終わるまで STATUS を聞き直す（home_cycle.wait_done）。動かす命令だけを比べる
        self.assertEqual([c for c in mc.commands if c != "STATUS"], ["ZERO:1", "PUT:1:42.0", "DROP:1"])

    def test_home_mode_cancel_and_negation_emit_no_put_command(self):
        mc = _RecordingPrintMachine()
        mc.on_event = body_home.make_dry_handler(mc)

        # Negation "動かさない" must fail strict matching and NEVER emit PUT
        with (
            patch.dict(
                os.environ,
                {
                    "AZURE_SPEECH_KEY": "k",
                    "AZURE_SPEECH_REGION": "japaneast",
                    "VOICE_READY_BEEP": "0",
                },
            ),
            patch.object(self.voice_mod, "_get_worker"),
            patch.object(self.voice_mod, "_speak"),
            patch.object(
                self.voice_mod,
                "_recognize_mic",
                side_effect=[("動かさない", False), ("動かさない", False)],
            ),
        ):
            neg_reply = self.voice_mod.listen("確認", ["動かして", "やめる"])
        self.assertFalse(neg_reply["ok"])

        # Cancel flow inside real body/home.py do_hang emits no PUT
        with contextlib.redirect_stdout(io.StringIO()):
            fake_vc = type(
                "CancelVoice",
                (),
                {"ask": staticmethod(lambda _p, choices: "S" if "S" in choices else "やめる"),
                 "say": staticmethod(lambda _t: None)},   # #39 から本体は vc.say で案内する
            )()
            body_home.do_hang(config, fake_vc, mc)
        self.assertEqual(mc.commands, [])
        self.assertIsInstance(open_machine(config), PrintMachine)


if __name__ == "__main__":
    unittest.main()
