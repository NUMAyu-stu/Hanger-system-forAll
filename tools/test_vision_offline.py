r"""Offline tests for the team vision contract and its manual checker.

Run with:
    .\.venv\Scripts\python.exe -B -m unittest discover -s tools -p "test_vision_offline.py" -v

The tests use synthetic descriptors and mocked frame/calibration boundaries.
They never open a camera, load model files, access the real face database, or
send hardware commands.
"""
from __future__ import annotations

import ast
import contextlib
import copy
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
VISION_PATH = ROOT / "vision" / "vision.py"
CLIENT_PATH = ROOT / "body" / "vision_client.py"
CHECKER_PATH = ROOT / "tools" / "check_vision.py"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class VisionContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = load_module("offline_vision_client", CLIENT_PATH)

    def setUp(self):
        self.vision = self.client.Vision(VISION_PATH)
        self.assertIsNone(self.vision.load_error)
        self.globals = self.vision.measure_fn.__globals__
        self.real_load_calibration = self.globals["_load_calibration"]

        self.face = np.zeros(128, dtype=np.float32)
        self.face[0] = 1.0
        self.other = np.zeros(128, dtype=np.float32)
        self.other[1] = 1.0
        self.samples = max(5, int(self.globals["_MIN_SAMPLES"]))
        self.calibration = {"factor": 1.0, "tape_px_median": 50.0}
        self.collect = Mock(return_value=(
            [self.face.copy() for _ in range(self.samples)],
            [42.0] * self.samples,
            [50.0] * self.samples,
            {},
        ))
        self.load_calibration = Mock(return_value=self.calibration)
        self.patches = patch.dict(self.globals, {
            "_collect": self.collect,
            "_load_calibration": self.load_calibration,
            "_FACE_THRESHOLD": 0.45,
            "_FACE_GRAY": 0.06,
            "_FACE_TIE_MARGIN": 0.05,
        })
        self.patches.start()
        self.addCleanup(self.patches.stop)

    @staticmethod
    def packed(vector):
        return {"model": "sface-2021dec", "v": vector.tolist()}

    def test_contract_and_json_roundtrip(self):
        scan = self.vision.scan(True, {})
        self.assertEqual(scan.shoulder_cm, 42.0)
        self.assertIsNone(scan.match)
        json.dumps(scan.face, allow_nan=False)
        self.load_calibration.assert_called_once()

    def test_known_person(self):
        known = {"synthetic-a": self.packed(self.face)}
        before = copy.deepcopy(known)
        scan = self.vision.scan(False, known)
        self.assertEqual(scan.match, "synthetic-a")
        self.assertIsNone(scan.shoulder_cm)
        self.assertEqual(known, before)
        self.load_calibration.assert_not_called()

    def test_unknown_person(self):
        scan = self.vision.scan(False, {"synthetic-b": self.packed(self.other)})
        self.assertIsNone(scan.match)

    def test_old_or_broken_template_is_skipped(self):
        known = {
            "old": {"model": "obsolete", "v": [1]},
            "broken": {"model": "sface-2021dec", "v": [1]},
            "synthetic-a": self.packed(self.face),
        }
        scan = self.vision.scan(False, known)
        self.assertEqual(scan.match, "synthetic-a")
        self.assertTrue(scan.note)

    def test_ambiguous_identity_fails_closed(self):
        known = {
            "synthetic-a": self.packed(self.face),
            "synthetic-b": self.packed(self.face),
        }
        with self.assertRaises(self.client.VisionError):
            self.vision.scan(False, known)

    def test_uncalibrated_shoulder_fails_before_capture(self):
        self.load_calibration.side_effect = ValueError("synthetic missing calibration")
        with self.assertRaises(self.client.VisionError):
            self.vision.scan(True, {})
        self.collect.assert_not_called()

    def test_missing_and_corrupt_calibration_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "calibration.json"
            with patch.dict(self.globals, {"_CALIBRATION": path}):
                with self.assertRaises(ValueError):
                    self.real_load_calibration()
                path.write_text("{", encoding="utf-8")
                with self.assertRaises(ValueError):
                    self.real_load_calibration()

    def test_insufficient_face_frames(self):
        self.collect.return_value = ([], [], [], {"NO_FACE": 1})
        with self.assertRaises(self.client.VisionError):
            self.vision.scan(False, {})

    def test_insufficient_shoulder_frames(self):
        self.collect.return_value = (
            [self.face.copy() for _ in range(self.samples)], [], [], {})
        with self.assertRaises(self.client.VisionError):
            self.vision.scan(True, {})

    def test_unstable_tape_fails_closed(self):
        self.collect.return_value = (
            [self.face.copy() for _ in range(self.samples)],
            [42.0] * self.samples,
            [50.0, 70.0, 50.0, 70.0, 50.0],
            {},
        )
        with self.assertRaises(self.client.VisionError):
            self.vision.scan(True, {})

    def test_capture_exception_is_reported_as_failure(self):
        self.collect.side_effect = RuntimeError("synthetic camera failure")
        with self.assertRaises(self.client.VisionError):
            self.vision.scan(False, {})

    def test_late_result_is_rejected_without_preempting_collection(self):
        fake_time = SimpleNamespace(monotonic=Mock(side_effect=[0.0, 21.0]))
        with patch.dict(self.globals, {"time": fake_time}):
            reply = self.vision.measure_fn(False, {})
        self.assertIs(reply["ok"], False)
        self.assertIn("20秒", reply["message"])
        self.collect.assert_called_once()

    def test_mixed_identity_frames_fail_closed(self):
        mixed = [self.face.copy() for _ in range(self.samples)]
        mixed[-1] = self.other.copy()
        self.collect.return_value = (mixed, [], [], {})
        with self.assertRaises(self.client.VisionError):
            self.vision.scan(False, {})

    def test_extreme_legacy_template_does_not_break_valid_match(self):
        known = {
            "bad": {"model": "sface-2021dec", "v": [10 ** 400] * 128},
            "synthetic-a": self.packed(self.face),
        }
        scan = self.vision.scan(False, known)
        self.assertEqual(scan.match, "synthetic-a")
        self.assertTrue(scan.note)

    def test_high_magnitude_template_normalization_is_finite(self):
        result = self.globals["_face_unpack"]({
            "model": "sface-2021dec",
            "v": [3e38] * 128,
        })
        self.assertTrue(
            result is None
            or (
                np.isfinite(result).all()
                and abs(float(np.linalg.norm(result)) - 1.0) < 1e-5
            )
        )

    def test_consistent_frames_with_small_variation(self):
        varied = self.face.copy()
        varied[1] = 0.05
        vectors = [self.face.copy() for _ in range(self.samples)]
        vectors[-1] = varied
        self.collect.return_value = (vectors, [], [], {})
        scan = self.vision.scan(
            False, {"synthetic-a": self.packed(self.face)})
        self.assertEqual(scan.match, "synthetic-a")

    def test_measure_signature_and_no_body_import(self):
        tree = ast.parse(VISION_PATH.read_text(encoding="utf-8"))
        functions = [
            node for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "measure"
        ]
        self.assertEqual(len(functions), 1)
        self.assertEqual(
            [argument.arg for argument in functions[0].args.args],
            ["want_shoulder", "known"],
        )
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.assertFalse(any(alias.name.split(".")[0] == "body"
                                     for alias in node.names))
            elif isinstance(node, ast.ImportFrom):
                self.assertNotEqual((node.module or "").split(".")[0], "body")

    def scan_with_reply(self, reply, known=None, want_shoulder=False):
        self.vision.measure_fn = lambda _want_shoulder, _known: reply
        return self.vision.scan(want_shoulder, known or {})

    def test_missing_match_is_rejected(self):
        with self.assertRaises(self.client.VisionError):
            self.scan_with_reply({"ok": True, "face": []})

    def test_match_with_invalid_type_is_rejected(self):
        try:
            self.scan_with_reply(
                {"ok": True, "face": [], "match": []},
                known={"synthetic-person": []},
            )
        except Exception as error:
            self.assertIsInstance(error, self.client.VisionError)
        else:
            self.fail("A non-string match must be rejected")

    def test_unknown_match_is_rejected(self):
        with self.assertRaises(self.client.VisionError):
            self.scan_with_reply(
                {"ok": True, "face": [], "match": "unknown"})

    def test_nan_shoulder_is_rejected(self):
        with self.assertRaises(self.client.VisionError):
            self.scan_with_reply(
                {"ok": True, "face": [], "match": None,
                 "shoulder_cm": float("nan")},
                want_shoulder=True,
            )

    def test_infinite_shoulder_is_rejected(self):
        with self.assertRaises(self.client.VisionError):
            self.scan_with_reply(
                {"ok": True, "face": [], "match": None,
                 "shoulder_cm": float("inf")},
                want_shoulder=True,
            )

    def test_non_json_face_payload_is_rejected(self):
        with self.assertRaises(self.client.VisionError):
            self.scan_with_reply({
                "ok": True,
                "face": self.face,
                "match": None,
            })

    def test_live_capture_preview_show_result_works_without_display_module(self):
        frame = np.zeros((240, 320, 3), dtype=np.uint8)
        fake_cv2 = SimpleNamespace(
            WINDOW_NORMAL=0,
            WND_PROP_VISIBLE=0,
            FONT_HERSHEY_SIMPLEX=0,
            LINE_AA=16,
            COLOR_BGR2RGB=4,
            COLOR_RGB2BGR=4,
            namedWindow=lambda *_a, **_k: None,
            resizeWindow=lambda *_a, **_k: None,
            rectangle=lambda *_a, **_k: None,
            putText=lambda *_a, **_k: None,
            imshow=lambda *_a, **_k: None,
            destroyWindow=lambda *_a, **_k: None,
            getWindowProperty=lambda *_a, **_k: 1,
            waitKey=lambda *_a, **_k: 32,
            cvtColor=lambda img, _code: img,
            error=RuntimeError,
        )
        preview_cls = self.globals["_LiveCapturePreview"]
        with patch.dict(sys.modules, {"cv2": fake_cv2}):
            preview = preview_cls("TEST")
            preview._last_frame = frame
            preview._last_face_box = (40, 100, 80, 80)
            preview.show_result("被験者A", outcome="MATCH", score=0.72)
            preview.close()

    def test_store_face_lifecycle_register_match_duplicate_restart_delete(self):
        from body.store import Store

        packed_a = self.globals["_face_pack"](self.face)
        match_fn = self.globals["_face_match"]

        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "people.json"
            st = Store(db_path, hanger_count=4)
            p_a = st.register("被験者A", 42.0, packed_a)
            self.assertEqual(p_a.hanger, 1)

            match_a, score_a, skipped, ambiguous = match_fn(self.face, st.faces())
            self.assertEqual(match_a, "被験者A")
            self.assertGreater(score_a, 0.99)
            self.assertEqual(skipped, 0)
            self.assertFalse(ambiguous)

            match_b, _, _, _ = match_fn(self.other, st.faces())
            self.assertIsNone(match_b)

            st_reloaded = Store(db_path, hanger_count=4)
            match_reloaded, _, _, _ = match_fn(self.face, st_reloaded.faces())
            self.assertEqual(match_reloaded, "被験者A")

            removed = st_reloaded.remove("被験者A")
            self.assertIsNotNone(removed)
            match_after_del, _, _, _ = match_fn(self.face, st_reloaded.faces())
            self.assertIsNone(match_after_del)


class VisionCheckerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.checker = load_module("offline_check_vision", CHECKER_PATH)

    @staticmethod
    def successful_shoulder_reply():
        return {
            "ok": True,
            "face": {"synthetic": True},
            "shoulder_cm": 42.0,
            "match": None,
        }

    def run_checker(self, replies):
        module = SimpleNamespace(measure=Mock(side_effect=replies))
        output = io.StringIO()
        with (
            patch.object(self.checker, "load", return_value=module),
            patch.object(self.checker.sys, "argv",
                         ["check_vision.py", "synthetic_vision.py"]),
            contextlib.redirect_stdout(output),
        ):
            result = self.checker.main()
        return result, output.getvalue()

    def test_second_measurement_failure_makes_overall_check_fail(self):
        failure_reply = {
            "ok": False,
            "message": "synthetic re-identification failure",
        }
        self.assertEqual(
            self.checker.check_reply(
                failure_reply, 0.0, False, {"synthetic-person": []}),
            [],
        )
        result, output = self.run_checker([
            self.successful_shoulder_reply(),
            failure_reply,
        ])
        self.assertFalse(result)
        self.assertIn("仕様に適合した失敗応答", output)
        self.assertIn("NG あり", output)

    def test_second_measurement_exception_makes_overall_check_fail(self):
        result, output = self.run_checker([
            self.successful_shoulder_reply(),
            RuntimeError("synthetic camera failure"),
        ])
        self.assertFalse(result)
        self.assertIn("NG あり", output)

    def test_failed_identity_recheck_makes_overall_check_fail(self):
        result, output = self.run_checker([
            self.successful_shoulder_reply(),
            {"ok": True, "face": {"synthetic": True}, "match": None},
        ])
        self.assertFalse(result)
        self.assertIn("NG あり", output)

    def test_successful_identity_recheck_makes_overall_check_pass(self):
        result, output = self.run_checker([
            self.successful_shoulder_reply(),
            {"ok": True, "face": {"synthetic": True}, "match": "本人"},
        ])
        self.assertTrue(result)
        self.assertIn("すべてOK", output)

    def test_exception_after_deadline_is_flagged_as_checker_failure(self):
        clock = {"seconds": 0.0}

        def late_exception(_want_shoulder, _known):
            clock["seconds"] = 21.0
            raise RuntimeError("synthetic late camera failure")

        output = io.StringIO()
        with (
            patch.object(self.checker.time, "monotonic",
                         side_effect=lambda: clock["seconds"]),
            contextlib.redirect_stdout(output),
        ):
            result = self.checker.step(
                1, "synthetic delayed exception", late_exception, True, {})

        self.assertGreater(clock["seconds"], self.checker.TIME_LIMIT)
        self.assertFalse(result.contract_ok)
        self.assertFalse(result.functional_ok)

    def test_checker_rejects_malformed_and_nonfinite_replies_without_crashing(self):
        cases = [
            ([], 0.0, True),
            ({"ok": False, "message": None}, 0.0, True),
            ({"ok": 1, "face": [], "match": None}, 0.0, True),
            ({"ok": True, "match": None}, 0.0, True),
            ({"ok": True, "face": [], "match": []}, 0.0, True),
            ({"ok": True, "face": [], "match": None,
              "shoulder_cm": float("nan")}, 0.0, True),
            ({"ok": True, "face": [], "match": None,
              "shoulder_cm": float("inf")}, 0.0, True),
            ({"ok": True, "face": [], "match": None,
              "score": float("nan")}, 0.0, False),
            ({"ok": True, "face": [], "match": None,
              "score": float("inf")}, 0.0, False),
            ({"ok": True, "face": [], "match": None,
              "score": 10 ** 400}, 0.0, False),
            ({"ok": True, "face": [], "match": None}, float("nan"), False),
        ]
        for reply, elapsed, want_shoulder in cases:
            with self.subTest(reply=reply, elapsed=elapsed):
                problems = self.checker.check_reply(
                    reply, elapsed, want_shoulder, {"synthetic-person": []})
                self.assertTrue(problems)

    def test_application_starts_with_fake_vision_and_print_machine(self):
        from body import config, main as main_module

        self.assertEqual(config.VISION_FILE.name, "fake_vision.py")
        self.assertEqual(config.VOICE_FILE.name, "fake_voice.py")
        self.assertEqual(config.MACHINE_MODE, "print")
        with tempfile.TemporaryDirectory() as directory:
            data_file = Path(directory) / "people.json"
            output = io.StringIO()
            with (
                patch.object(config, "DATA_FILE", data_file),
                patch.object(main_module.machine, "open_machine",
                             return_value=Mock()),
                patch("builtins.input", side_effect=["list", "quit"]),
                contextlib.redirect_stdout(output),
            ):
                main_module.main([])
        self.assertIn("fake_vision.py", output.getvalue())
        self.assertIn("登録: なし", output.getvalue())
        self.assertFalse(data_file.exists())

    def test_home_mode_starts_with_fake_voice_and_exits_cleanly(self):
        from body import config, main as main_module

        machine = Mock()
        output = io.StringIO()
        self.assertEqual(config.VOICE_FILE.name, "fake_voice.py")
        # 家庭モードは工程の記録（home_cycle.json）を登録データと同じフォルダに書くので、一時フォルダにする
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(config, "DATA_FILE", Path(directory) / "people.json"),
            patch.object(main_module.machine, "open_machine",
                         return_value=machine),
            patch("builtins.input", side_effect=["quit"]),
            contextlib.redirect_stdout(output),
        ):
            main_module.main(["--mode", "home"])

        self.assertIn("家庭モード / 音声: fake_voice.py", output.getvalue())
        machine.close.assert_called_once_with()

    def test_home_mode_routes_weight_to_display_and_dry_to_drop(self):
        from body import config, main as main_module

        machine = SimpleNamespace(on_event=None, send=Mock(), close=Mock())
        output = io.StringIO()

        def inject_events(_cfg, active_machine, cycle):
            active_machine.on_event("WEIGHT:482.50:1.30:1:1")
            active_machine.send.assert_not_called()
            # DROP は「服を掛けた」工程のときだけ送る（home_cycle.py）。その工程にしてから乾燥を知らせる
            cycle.set("hanging", 42.0)
            active_machine.on_event("DRY:1")
            # 返事の処理は別のスレッドで行う。落としたあとの処理（自動のゼロ戻し）が終わるまで待つ
            import time
            for _ in range(100):
                if not cycle.drop_pending:
                    break
                time.sleep(0.02)
            with cycle.lock:   # 記録はロックを持ったまま書くので、ロックが取れれば書き終わっている
                pass

        self.assertTrue(config.SHOW_WEIGHT_REPORT)
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(config, "DATA_FILE", Path(directory) / "people.json"),
            patch.object(main_module.machine, "open_machine",
                         return_value=machine),
            patch.object(main_module, "run_home", side_effect=inject_events),
            contextlib.redirect_stdout(output),
        ):
            main_module.main(["--mode", "home"])

        self.assertIn("乾燥: 完了", output.getvalue())
        # DROP は 1 回だけ。落とし終わったら自動で幅をゼロ位置へ戻す（docs/design-and-flow.md 6 章）
        self.assertEqual([c.args[0] for c in machine.send.call_args_list], ["DROP:1", "ZERO:1"])
        machine.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main(verbosity=2)
