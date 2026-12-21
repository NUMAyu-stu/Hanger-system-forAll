"""Offline tests for recognition/bridge external path & data isolation (TASK-1068).

Does not touch tools/test_vision_offline.py (avoids conflict with open PR #46)
and never writes to body/data/people.json.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from body.store import Store
from body.vision_client import Vision
from tools import mock_cloak_voice_bridge


def _sha256_bytes(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class ProfileIsolationTests(unittest.TestCase):
    def setUp(self):
        self.vision = Vision(ROOT / "vision" / "vision.py")
        self.assertIsNone(self.vision.load_error)
        self.vg = self.vision.measure_fn.__globals__

    def test_calibration_file_env_loads_valid_and_rejects_missing_or_corrupt(self):
        load_cal = self.vg["_load_calibration"]
        with tempfile.TemporaryDirectory() as tmp:
            cal_path = Path(tmp) / "ext" / "calibration.json"
            with patch.dict(os.environ, {"VISION_CALIBRATION_FILE": str(cal_path)}):
                self.assertEqual(self.vg["_calibration_path"](), cal_path)
                with self.assertRaises(ValueError):
                    load_cal()

                cal_path.parent.mkdir(parents=True, exist_ok=True)
                cal_path.write_text("{corrupt json", encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_cal()

                valid_cal = {
                    "version": 2,
                    "reference_mm": 50.0,
                    "factor": 1.0,
                    "tape_px_median": 50.0,
                    "camera_type": self.vg["_CAMERA_TYPE"],
                    "camera_index": self.vg["_CAMERA_INDEX"],
                    "camera_width": self.vg["_CAMERA_WIDTH"],
                    "camera_height": self.vg["_CAMERA_HEIGHT"],
                    "tape_mode": self.vg["_tape_mode"](),
                    "tape_roi": list(self.vg["_tape_roi"]()) if self.vg["_tape_roi"]() else None,
                }
                cal_path.write_text(json.dumps(valid_cal), encoding="utf-8")
                loaded = load_cal()
                self.assertEqual(loaded["factor"], 1.0)
                self.assertEqual(loaded["tape_px_median"], 50.0)

    def test_models_dir_env_redirects_paths_and_fails_closed_when_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty_dir = Path(tmp) / "empty_models"
            empty_dir.mkdir()
            with patch.dict(os.environ, {"VISION_MODELS_DIR": str(empty_dir)}):
                self.assertEqual(self.vg["_models_dir"](), empty_dir)
                self.assertEqual(
                    self.vg["_model_path"](self.vg["_YUNET_MODEL"]),
                    empty_dir / "face_detection_yunet_2023mar.onnx",
                )
                self.assertEqual(
                    self.vg["_model_path"](self.vg["_POSE_MODEL"]),
                    empty_dir / "yolo11n-pose.pt",
                )
                runtime_cls = self.vg["_Runtime"]
                runtime = object.__new__(runtime_cls)
                runtime.pose = None
                with self.assertRaises(FileNotFoundError):
                    runtime.ensure_pose()
                with self.assertRaises(FileNotFoundError):
                    runtime_cls(want_shoulder=False)

    def test_isolated_store_operations_leave_live_like_db_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            live_db = Path(tmp) / "live" / "people.json"
            test_db = Path(tmp) / "test" / "people.json"
            live_db.parent.mkdir(parents=True)
            live_payload = {
                "people": [
                    {
                        "name": "ExistingUser",
                        "hanger": 1,
                        "shoulder_cm": 41.0,
                        "face": {"model": "sface-2021dec", "v": [1.0] + [0.0] * 127},
                    }
                ]
            }
            live_db.write_text(json.dumps(live_payload, ensure_ascii=False, indent=1), encoding="utf-8")
            before_hash = _sha256_bytes(live_db)

            test_store = Store(test_db, hanger_count=4)
            test_store.register("TempUser", 43.0, {"model": "sface-2021dec", "v": [0.0, 1.0] + [0.0] * 126})
            test_store.remove("TempUser")

            self.assertEqual(_sha256_bytes(live_db), before_hash)

    def test_mock_bridge_default_db_is_outside_repo_and_respects_env_override(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HANGER_MOCK_DATA_FILE", None)
            default_path = mock_cloak_voice_bridge._default_data_file().resolve()
            self.assertNotIn(ROOT.resolve(), default_path.parents)
            self.assertEqual(default_path.name, "mock_people.json")

        with tempfile.TemporaryDirectory() as tmp:
            override = Path(tmp) / "custom_mock.json"
            with patch.dict(os.environ, {"HANGER_MOCK_DATA_FILE": str(override)}):
                self.assertEqual(mock_cloak_voice_bridge._default_data_file(), override)


if __name__ == "__main__":
    unittest.main()
