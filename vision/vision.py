# -*- coding: utf-8 -*-
"""PBL Camera Model 1: independent image-processing plugin for hanger_system_v8.

Only public integration API: measure(want_shoulder, known) -> JSON-compatible dict.
No import of body/* and no production fake-success path.

Model roles: YuNet face detection, SFace face descriptor, YOLO11 Pose shoulders,
OpenCV HSV yellow tape (50-mm long edge) on background wall.

CLI:
    python vision/vision.py preview
    python vision/vision.py calibrate 42.0
    python vision/vision.py once
The 'calibrate' CLI writes vision/calibration.json AFTER a real camera observation.
"""
from __future__ import annotations

import atexit
from contextlib import contextmanager
from contextvars import ContextVar
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
_MODELS = _ROOT / "models"
_CALIBRATION = _ROOT / "calibration.json"
_FACE_ID = "sface-2021dec"
_FACE_DIM = 128
_TAPE_MM = 50.0


def _int_env(key: str, default: int) -> int:
    try:
        return int(os.environ.get(key, default))
    except ValueError:
        return default


def _float_env(key: str, default: float) -> float:
    try:
        return float(os.environ.get(key, default))
    except ValueError:
        return default


# These are private settings. The parent body/config.py must not know them.
_CAMERA_TYPE = os.environ.get("VISION_CAMERA", "usb").strip().lower()
_CAMERA_INDEX = _int_env("VISION_CAMERA_INDEX", 0)
_CAMERA_WIDTH = _int_env("VISION_WIDTH", 1280)
_CAMERA_HEIGHT = _int_env("VISION_HEIGHT", 720)
_POSE_IMG_SIZE = _int_env("VISION_POSE_IMGSZ", 416)
_TARGET_SAMPLES = max(3, _int_env("VISION_SAMPLES", 5))
_MIN_SAMPLES = max(2, _int_env("VISION_MIN_SAMPLES", 3))
_BUDGET_SEC = min(18.0, max(3.0, _float_env("VISION_CAPTURE_BUDGET_SEC", 11.0)))
_FACE_THRESHOLD = _float_env("VISION_FACE_THRESHOLD", 0.45)
_FACE_GRAY = _float_env("VISION_FACE_GRAY_MARGIN", 0.06)
_FACE_TIE_MARGIN = _float_env("VISION_FACE_TIE_MARGIN", 0.05)
_FACE_MIN_WIDTH = _int_env("VISION_FACE_MIN_PX", 50)
_SHOULDER_CONF = _float_env("VISION_SHOULDER_CONF", 0.52)
_TAPE_MIN_PX = _float_env("VISION_TAPE_MIN_PX", 20.0)
_POSE_MODEL = _MODELS / "yolo11n-pose.pt"
_YUNET_MODEL = _MODELS / "face_detection_yunet_2023mar.onnx"
_SFACE_MODEL = _MODELS / "face_recognition_sface_2021dec.onnx"


def _models_dir() -> Path:
    raw = os.environ.get("VISION_MODELS_DIR", "").strip()
    return Path(raw).expanduser() if raw else _MODELS


def _model_path(default_path: Path) -> Path:
    raw = os.environ.get("VISION_MODELS_DIR", "").strip()
    if raw:
        return Path(raw).expanduser() / default_path.name
    return default_path


def _calibration_path() -> Path:
    raw = os.environ.get("VISION_CALIBRATION_FILE", "").strip()
    return Path(raw).expanduser() if raw else _CALIBRATION


def _tape_mode() -> str:
    """Default to automatic full-frame detection, even with old ROI env present."""
    mode = os.environ.get("VISION_TAPE_MODE", "auto").lower().strip()
    if mode not in ("auto", "manual"):
        raise ValueError("VISION_TAPE_MODE は auto または manual のみです")
    return mode


def _tape_roi() -> tuple[float, float, float, float] | None:
    """Only used in explicit VISION_TAPE_MODE=manual (debug fallback)."""
    if _tape_mode() != "manual":
        return None
    val = os.environ.get("VISION_TAPE_ROI", "").strip()
    if not val:
        raise ValueError("manualモードでは VISION_TAPE_ROI を指定してください")
    try:
        parts = tuple(float(p.strip()) for p in val.split(","))
        if len(parts) != 4:
            raise ValueError("four values required")
        x0, y0, x1, y1 = parts
        if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1):
            raise ValueError("fraction range must be 0..1 and increasing")
        return x0, y0, x1, y1
    except ValueError as e:
        raise ValueError(f"VISION_TAPE_ROI が不正です: {e}") from e


def _roi_bounds(image: Any) -> tuple[int, int, int, int]:
    h, w = image.shape[:2]
    roi = _tape_roi()
    if roi is None:
        return 0, 0, w, h
    x0, y0, x1, y1 = roi
    return max(0, int(x0 * w)), max(0, int(y0 * h)), min(w, int(x1 * w)), min(h, int(y1 * h))


def _long_edge_angle(box: Any) -> float:
    """Acute angle of the longer rectangle edge to the image horizontal axis."""
    import numpy as np

    edges = [box[(i + 1) % 4] - box[i] for i in range(4)]
    edge = max(edges, key=lambda v: float(np.dot(v, v)))
    angle = abs(math.degrees(math.atan2(float(edge[1]), float(edge[0])))) % 180
    return min(angle, 180 - angle)


def _find_yellow_tape(
    image: Any,
    *,
    roi: tuple[int, int, int, int] | None = None,
    min_length_px: float = 20.0,
) -> tuple[float | None, Any | None, str]:
    """Full-frame marker search by default. Refuse uncertain/multiple candidates.

    A strong, clearly dominant candidate is accepted if other noise rectangles
    exist, but never calls the physical 50 mm dimension 'verified'.
    """
    import cv2
    import numpy as np

    if image is None or len(image.shape) != 3 or image.shape[2] != 3:
        return None, None, 'INVALID_IMAGE'
    h, w = image.shape[:2]
    if roi is None:
        x0, y0, x1, y1 = 0, 0, w, h
    else:
        x0, y0, x1, y1 = roi
    if not (0 <= x0 < x1 <= w and 0 <= y0 < y1 <= h):
        return None, None, 'ROI_EMPTY'
    crop = image[y0:y1, x0:x1]
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)

    # Old >=50 HSV saturation cut off pale-yellow 50-mm paper/tape. 30 allows
    # low-saturation markers without treating neutral grey as yellow.
    min_s = int(os.environ.get('VISION_YELLOW_MIN_S', '30'))
    min_s = min(130, max(20, min_s))
    mask = cv2.inRange(hsv, (18, min_s, 135), (45, 255, 255))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))

    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    candidates: list[tuple[float, Any, float]] = []
    total_area = float(w * h)
    for contour in contours:
        area = float(cv2.contourArea(contour))
        if not (max(45.0, total_area * 0.00003) <= area <= total_area * 0.05):
            continue
        rect = cv2.minAreaRect(contour)
        short, length = sorted(float(x) for x in rect[1])
        if short < 3.0 or length < min_length_px:
            continue
        aspect = length / short
        fill = area / max(length * short, 1.0)
        if not (2.4 <= aspect <= 18.0 and fill >= 0.64):
            continue
        box = cv2.boxPoints(rect)
        # The physical reference is installed horizontally on the wall.
        if _long_edge_angle(box) > 24.0:
            continue
        contour_mask = np.zeros(mask.shape, np.uint8)
        cv2.drawContours(contour_mask, [contour], -1, 255, thickness=-1)
        sat = float(cv2.mean(hsv[:, :, 1], mask=contour_mask)[0])
        if sat < min_s + 4:
            continue
        box[:, 0] += x0
        box[:, 1] += y0
        score = area * fill * min(2.0, max(0.2, sat / 55.0))
        candidates.append((length, box, score))

    if not candidates:
        return None, None, 'TAPE_NOT_FOUND'
    candidates.sort(key=lambda c: c[2], reverse=True)
    if len(candidates) > 1 and candidates[0][2] < 3.0 * candidates[1][2]:
        return None, None, 'MULTIPLE_YELLOW_CANDIDATES'
    best = candidates[0]
    return best[0], best[1], 'TAPE_FOUND_UNVERIFIED'


def _yellow_tape(image: Any) -> tuple[float | None, Any, str]:
    """Automatic full-frame detection; manual ROI remains opt-in for debugging."""
    roi = _roi_bounds(image) if _tape_mode() == "manual" else None
    return _find_yellow_tape(image, roi=roi, min_length_px=_TAPE_MIN_PX)


def _load_calibration() -> dict[str, Any]:
    cal_path = _calibration_path()
    if not cal_path.exists():
        raise ValueError("未校正です。先に python vision/vision.py calibrate <実測肩幅cm> を実行")
    try:
        item = json.loads(cal_path.read_text(encoding="utf-8"))
        factor = float(item["factor"])
        base_px = float(item["tape_px_median"])
        if item.get("version") != 2:
            raise ValueError("旧方式の校正情報です。自動検出方式で再校正してください")
        if item.get("reference_mm") != _TAPE_MM or not (0.5 <= factor <= 1.5):
            raise ValueError("calibration values are incompatible")
        if not (15 <= base_px < 10000):
            raise ValueError("bad marker size")
        for key, actual in [
            ("camera_type", _CAMERA_TYPE),
            ("camera_index", _CAMERA_INDEX),
            ("camera_width", _CAMERA_WIDTH),
            ("camera_height", _CAMERA_HEIGHT),
            ("tape_mode", _tape_mode()),
            ("tape_roi", list(_tape_roi()) if _tape_roi() else None),
        ]:
            if item.get(key) != actual:
                raise ValueError(f"撮影条件が校正時と違います: {key}")
        return item
    except (OSError, TypeError, KeyError, ValueError, json.JSONDecodeError) as e:
        raise ValueError(f"校正情報を使えません: {e}") from e


def _unit_face(value: Any) -> Any | None:
    """Safely normalize one 128-dimensional descriptor without float32 overflow."""
    import numpy as np
    try:
        vec = np.asarray(value, dtype=np.float64)
        if vec.shape != (_FACE_DIM,) or not np.isfinite(vec).all():
            return None
        scale = float(np.max(np.abs(vec)))
        if scale < 1e-10:
            return None
        # Scale before the norm so even extreme finite numbers cannot overflow.
        scaled = vec / scale
        norm = float(np.linalg.norm(scaled))
        if not math.isfinite(norm) or norm <= 0.0:
            return None
        return (scaled / norm).astype(np.float32)
    except (TypeError, ValueError, OverflowError):
        return None


def _face_unpack(face: Any) -> Any | None:
    if not isinstance(face, dict) or face.get("model") != _FACE_ID:
        return None
    return _unit_face(face.get("v"))


def _face_pack(vec: Any) -> dict[str, Any]:
    return {"model": _FACE_ID, "v": [round(float(v), 6) for v in vec]}


def _face_average(vectors: list[Any]) -> Any:
    import numpy as np
    normalized = [u for vec in vectors if (u := _unit_face(vec)) is not None]
    if len(normalized) < _MIN_SAMPLES:
        raise ValueError("顔特徴量の有効サンプルが不足しています")
    # Conservative provisional within-capture gate, NOT a validated identity
    # threshold. Reject inconsistent samples instead of averaging identities.
    # All pairs, not just the mean: a minority outlier must not disappear.
    for i, left in enumerate(normalized):
        for right in normalized[i + 1:]:
            if float(np.dot(left, right)) < 0.55:
                raise ValueError("フレーム間の顔特徴量が不一致です。同じ人で測り直してください")
    mean = _unit_face(np.mean(normalized, axis=0, dtype=np.float64))
    if mean is None:
        raise ValueError("顔特徴量を統合できません")
    return mean


def _face_match(vec: Any, known: Any) -> tuple[str | None, float, int, bool]:
    """Highest cosine score PER PERSON, not per template.

    Existing PROTOCOL.md descriptors remain accepted unchanged. Internal
    local registry can also supply up to 32 legacy descriptors in 'templates'.
    A person's own samples must not be treated as rival identities.
    """
    import numpy as np
    if not isinstance(known, dict):
        known = {}
    scores = []
    skipped = 0
    for key, value in known.items():
        if not isinstance(value, dict):
            skipped += 1
            continue
        candidates = [value]
        extras = value.get('templates', [])
        if extras:
            if not isinstance(extras, list) or len(extras) > 32:
                skipped += 1
                continue
            candidates.extend(extras)
        best_score = None
        for item in candidates:
            old = _face_unpack(item)
            if old is None:
                skipped += 1
                continue
            score = float(np.dot(vec, old))
            if best_score is None or score > best_score:
                best_score = score
        if best_score is not None:
            scores.append((best_score, key))
    if not scores:
        return None, 0.0, skipped, False
    scores.sort(key=lambda item: item[0], reverse=True)
    score, best = scores[0]
    runner_up = scores[1][0] if len(scores) > 1 else -1.0
    if score >= _FACE_THRESHOLD:
        if runner_up >= _FACE_THRESHOLD and score - runner_up < _FACE_TIE_MARGIN:
            return None, score, skipped, True
        return best, score, skipped, False
    if score >= _FACE_THRESHOLD - _FACE_GRAY:
        return None, score, skipped, True
    return None, score, skipped, False


def _raw_width_cm(shoulder_px: float, tape_px: float) -> float:
    if not (math.isfinite(shoulder_px) and math.isfinite(tape_px)):
        raise ValueError("測定値が有限数ではありません")
    if tape_px < _TAPE_MIN_PX or shoulder_px <= 0:
        raise ValueError("基準テープが小さすぎるか肩幅が検出できません")
    return (_TAPE_MM / 10.0) * shoulder_px / tape_px


class _CaptureCancelled(RuntimeError):
    """The person explicitly cancelled the local camera capture."""


class _LiveCapturePreview:
    """Local interactive preview; never saves frames or descriptors."""

    WINDOW = "PBL Face Capture | SPACE start | Q cancel"

    def __init__(self, mode: str) -> None:
        import cv2
        self.cv2 = cv2
        self.mode = mode
        self.started = False
        self.closed = False
        self._last_frame = None
        self._last_face_box = None
        cv2.namedWindow(self.WINDOW, cv2.WINDOW_NORMAL)
        cv2.resizeWindow(self.WINDOW, 960, 540)
        print("カメラプレビュー: SPACEで撮影開始 / Q・ESC・窓の×でキャンセル。写真は保存しません。")

    def show(self, frame: Any, face_box: Any | None, status: str,
             accepted: int, required: int) -> None:
        import numpy as np
        cv2 = self.cv2
        self._last_frame = frame.copy()
        self._last_face_box = None if face_box is None else tuple(face_box[:4])
        display = frame.copy()
        h, w = display.shape[:2]
        if face_box is not None:
            x, y, width, height = [int(v) for v in face_box[:4]]
            cv2.rectangle(display, (x, y), (x + width, y + height), (255, 0, 255), 2)
        # Keep text readable on a bright background; ASCII for OpenCV fonts.
        cv2.rectangle(display, (0, 0), (min(w, 950), min(h, 135)), (16, 16, 16), -1)
        heading = f"{self.mode} | " + ("CAPTURING" if self.started else "PREVIEW ONLY")
        lines = [
            heading,
            f"Face: {status} | valid samples: {accepted}/{required}",
            "SPACE: start capture  |  Q / ESC / X: cancel" if not self.started else
            "Capturing...  |  Q / ESC / X: cancel",
        ]
        for i, line in enumerate(lines):
            cv2.putText(display, line, (14, 33 + 42 * i),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2, cv2.LINE_AA)
        cv2.imshow(self.WINDOW, display)
        try:
            if cv2.getWindowProperty(self.WINDOW, cv2.WND_PROP_VISIBLE) < 1:
                raise _CaptureCancelled("撮影ウィンドウが閉じられました。保存していません")
            key = cv2.waitKey(30) & 0xFF
        except cv2.error as exc:
            raise _CaptureCancelled("撮影ウィンドウを利用できません。保存していません") from exc
        if key in (27, ord('q')):
            raise _CaptureCancelled("本人の操作で撮影を中止しました。保存していません")
        if key == 32 and not self.started:
            self.started = True
            print("[CAMERA] 撮影開始。Qで中止できます。")

    def show_result(self, name: str | None, *, outcome: str = "MATCH", score: float | None = None) -> None:
        """Show final recognition/registration label on the frozen captured frame.

        No new frames or descriptors are collected here. User must dismiss
        the result; this remains independent of headless measure() callers.
        """
        if self._last_frame is None or self.closed:
            return
        cv2 = self.cv2
        frame = self._last_frame.copy()
        x, y, w, h = (int(v) for v in self._last_face_box) if self._last_face_box is not None else (32, 130, 180, 150)
        cv2.rectangle(frame, (x, y), (x + w, y + h), (40, 225, 60) if name else (80, 190, 255), 2)
        if outcome == "REGISTERED":
            title = "登録完了: " + (name or "")
            ascii_title = "REGISTERED"
        elif outcome == "ALREADY_REGISTERED":
            title = "登録済み: " + (name or "")
            ascii_title = "ALREADY REGISTERED"
        elif outcome == "MATCH" and name:
            title = "認証結果: " + name
            ascii_title = "MATCH"
        else:
            title = "未登録 / Unknown"
            ascii_title = "UNKNOWN"
        frame = self._draw_badge(frame, title, ascii_title, x, max(90, y - 46), bool(name))
        cv2.rectangle(frame, (0, 0), (min(frame.shape[1], 900), 86), (16, 16, 16), -1)
        cv2.putText(frame, "RESULT - FROZEN FRAME", (12, 33),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2, cv2.LINE_AA)
        note = "SPACE / ENTER / Q: close (no video saved)"
        if score is not None:
            note = f"Similarity={score:.3f} | " + note
        cv2.putText(frame, note, (12, 66),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 1, cv2.LINE_AA)
        print("[CAMERA] 確定結果を画面に表示しました。SPACE / ENTER / Q で閉じます。")
        while True:
            try:
                cv2.imshow(self.WINDOW, frame)
                if cv2.getWindowProperty(self.WINDOW, cv2.WND_PROP_VISIBLE) < 1:
                    break
                key = cv2.waitKey(80) & 0xFF
                if key in (32, 13, 10, 27, ord('q')):
                    break
            except cv2.error:
                break

    @staticmethod
    def _draw_badge(frame: Any, label: str, ascii_fallback: str, x: int, y: int, matched: bool) -> Any:
        import cv2
        import numpy as np

        color = (40, 200, 60) if matched else (60, 170, 240)
        try:
            from PIL import Image, ImageDraw, ImageFont

            font = None
            for font_path in (
                "C:/Windows/Fonts/meiryo.ttc",
                "C:/Windows/Fonts/msgothic.ttc",
                "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
                "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
            ):
                if Path(font_path).is_file():
                    font = ImageFont.truetype(font_path, 24)
                    break
            if font is not None:
                pil_img = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
                draw = ImageDraw.Draw(pil_img)
                bbox = draw.textbbox((0, 0), label, font=font)
                tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
                bx0 = max(8, min(x, frame.shape[1] - tw - 24))
                by0 = max(90, min(y, frame.shape[0] - th - 16))
                draw.rectangle([bx0, by0, bx0 + tw + 16, by0 + th + 12], fill=(20, 20, 20), outline=color[::-1], width=2)
                draw.text((bx0 + 8, by0 + 4), label, font=font, fill=(255, 255, 255))
                return cv2.cvtColor(np.asarray(pil_img), cv2.COLOR_RGB2BGR)
        except Exception:
            pass
        cv2.rectangle(frame, (max(8, x), max(90, y)), (min(frame.shape[1] - 8, max(8, x) + 320), max(90, y) + 36), (20, 20, 20), -1)
        cv2.putText(frame, ascii_fallback, (max(14, x + 8), max(116, y + 26)), cv2.FONT_HERSHEY_SIMPLEX, 0.75, color, 2, cv2.LINE_AA)
        return frame

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self._last_frame = None
        self._last_face_box = None
        try:
            self.cv2.destroyWindow(self.WINDOW)
        except self.cv2.error:
            pass


_live_preview: ContextVar[_LiveCapturePreview | None] = ContextVar("pbl_live_preview", default=None)


@contextmanager
def _visible_capture(mode: str):
    """CLI only: preview before SPACE, then release the camera on ALL exits.

    Does not change the public measure(want_shoulder, known) contract or
    headless hanger-system behavior. Do not use concurrently from threads.
    """
    session = _LiveCapturePreview(mode)
    token = _live_preview.set(session)
    try:
        yield session
    finally:
        _live_preview.reset(token)
        session.close()
        # Local registration must not keep the camera open invisibly at the '> ' prompt.
        global _runtime
        if _runtime is not None:
            _runtime.close()
            _runtime = None
        print("[CAMERA] プレビューを閉じ、カメラを解放しました。")


class _Camera:
    def __init__(self) -> None:
        import cv2
        self.cap = None
        self.pi = None
        if _CAMERA_TYPE == "picamera2":
            from picamera2 import Picamera2
            pi = Picamera2()
            try:
                cfg = pi.create_preview_configuration(main={"size": (_CAMERA_WIDTH, _CAMERA_HEIGHT), "format": "RGB888"})
                pi.configure(cfg)
                pi.start()
            except Exception:
                pi.close()
                raise
            self.pi = pi
        elif _CAMERA_TYPE == "usb":
            api = cv2.CAP_DSHOW if sys.platform == "win32" else cv2.CAP_ANY
            cap = cv2.VideoCapture(_CAMERA_INDEX, api)
            if not cap.isOpened():
                cap.release()
                raise RuntimeError("USBカメラを開けません。Zoom/Teamsを閉じ、カメラ番号を確認してください")
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, _CAMERA_WIDTH)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, _CAMERA_HEIGHT)
            self.cap = cap
        else:
            raise ValueError("VISION_CAMERA は usb / picamera2 のみ")

    def read(self) -> Any | None:
        if self.pi is not None:
            try:
                # Picamera2's RGB888 capture is BGR in standard OpenCV usage.
                return self.pi.capture_array()
            except Exception:
                return None
        ok, img = self.cap.read()
        return img if ok and img is not None else None

    def close(self) -> None:
        if self.pi is not None:
            self.pi.stop()
            self.pi.close()
            self.pi = None
        if self.cap is not None:
            self.cap.release()
            self.cap = None


class _Runtime:
    def __init__(self, want_shoulder: bool) -> None:
        import cv2
        self.camera = None
        self.pose = None
        self.face_det = None
        self.face_rec = None
        self.last_tape_center = None
        self.last_face_box = None
        try:
            yunet_model = _model_path(_YUNET_MODEL)
            sface_model = _model_path(_SFACE_MODEL)
            if not yunet_model.is_file():
                raise FileNotFoundError(f"モデル未配置: {yunet_model.name}")
            if not sface_model.is_file():
                raise FileNotFoundError(f"モデル未配置: {sface_model.name}")
            self.face_det = cv2.FaceDetectorYN.create(str(yunet_model), "", (320, 320), 0.85)
            self.face_rec = cv2.FaceRecognizerSF.create(str(sface_model), "")
            if want_shoulder:
                self.ensure_pose()
            self.camera = _Camera()
        except Exception:
            self.close()
            raise

    def ensure_pose(self) -> None:
        if self.pose is None:
            pose_model = _model_path(_POSE_MODEL)
            if not pose_model.is_file():
                raise FileNotFoundError(
                    f"モデル未配置: {pose_model.name}; docs/setup-raspi.md に従い配置し python tools/verify_models.py で確認してください"
                )
            from ultralytics import YOLO
            self.pose = YOLO(str(pose_model), task="pose")

    def close(self) -> None:
        if self.camera is not None:
            try:
                self.camera.close()
            finally:
                self.camera = None

    def detect_one(self, img: Any, want_shoulder: bool) -> tuple[Any | None, float | None, float | None, str]:
        """Only accepts exactly one face and one person in the SAME frame."""
        import numpy as np
        h, w = img.shape[:2]
        self.last_face_box = None
        self.face_det.setInputSize((w, h))
        _, faces = self.face_det.detect(img)
        if faces is None or len(faces) != 1:
            return None, None, None, "FACE_COUNT_NOT_ONE"
        face = faces[0]
        if float(face[2]) < _FACE_MIN_WIDTH or float(face[3]) < _FACE_MIN_WIDTH:
            return None, None, None, "FACE_TOO_SMALL"
        self.last_face_box = face[:4].copy()
        shoulder_px = None
        tape_px = None
        self.last_tape_center = None
        if want_shoulder:
            out = self.pose(img, imgsz=_POSE_IMG_SIZE, verbose=False)[0]
            if out.boxes is None or out.keypoints is None or len(out.boxes) != 1:
                return None, None, None, "PERSON_COUNT_NOT_ONE"
            key_xy = out.keypoints.xy[0].cpu().numpy()
            conf_data = out.keypoints.conf
            if conf_data is None:
                return None, None, None, "POSE_CONF_MISSING"
            conf = conf_data[0].cpu().numpy()
            if min(float(conf[5]), float(conf[6])) < _SHOULDER_CONF:
                return None, None, None, "SHOULDER_CONF_LOW"
            boxes = out.boxes.xyxy[0].cpu().numpy()
            cx = float(face[0] + face[2] / 2)
            cy = float(face[1] + face[3] / 2)
            if not (float(boxes[0]) - 8 <= cx <= float(boxes[2]) + 8 and
                    float(boxes[1]) - 8 <= cy <= float(boxes[3]) + 8):
                return None, None, None, "FACE_PERSON_UNLINKED"
            shoulder_px = float(np.linalg.norm(key_xy[5] - key_xy[6]))
            if shoulder_px < 45 or not math.isfinite(shoulder_px):
                return None, None, None, "SHOULDER_TOO_SMALL"
            tape_px, tape_box, marker_state = _yellow_tape(img)
            if tape_px is None:
                return None, None, None, marker_state
            self.last_tape_center = tuple(float(x) for x in np.mean(tape_box, axis=0))
        try:
            aligned = self.face_rec.alignCrop(img, face)
            vector = self.face_rec.feature(aligned).flatten().astype(np.float32)
        except Exception:
            return None, None, None, "FACE_DESCRIPTOR_FAILED"
        return vector, shoulder_px, tape_px, "OK"


_runtime: _Runtime | None = None


def _get_runtime(want_shoulder: bool) -> _Runtime:
    global _runtime
    if _runtime is None:
        _runtime = _Runtime(want_shoulder)
        atexit.register(_runtime.close)
    elif want_shoulder:
        _runtime.ensure_pose()
    return _runtime


def _collect(want_shoulder: bool, start: float, deadline: float) -> tuple[list[Any], list[float], list[float], dict[str, int]]:
    import time as _time
    import numpy as np
    rt = _get_runtime(want_shoulder)
    preview = _live_preview.get()
    vectors: list[Any] = []
    raw_values: list[float] = []
    tape_values: list[float] = []
    tape_centers: list[tuple[float, float]] = []
    diagnostics: dict[str, int] = {}
    read_failures = 0
    while len(vectors) < _TARGET_SAMPLES:
        if (preview is None or preview.started) and _time.monotonic() >= deadline:
            break
        img = rt.camera.read()
        if img is None:
            read_failures += 1
            if read_failures >= 3:
                diagnostics["CAMERA_READ_FAILED"] = read_failures
                break
            continue
        read_failures = 0
        actual_h, actual_w = img.shape[:2]
        if (actual_w, actual_h) != (_CAMERA_WIDTH, _CAMERA_HEIGHT):
            diagnostics["CAMERA_RESOLUTION_MISMATCH"] = diagnostics.get("CAMERA_RESOLUTION_MISMATCH", 0) + 1
            break

        # The live preview is visible *before* face embeddings are computed.
        # SPACE starts an entirely new capture window; waiting is never counted.
        if preview is not None and not preview.started:
            rt.face_det.setInputSize((actual_w, actual_h))
            _, faces = rt.face_det.detect(img)
            is_one = faces is not None and len(faces) == 1
            is_large = is_one and float(faces[0][2]) >= _FACE_MIN_WIDTH and float(faces[0][3]) >= _FACE_MIN_WIDTH
            preview.show(img, faces[0][:4] if is_large else None,
                         "READY" if is_large else "ONE FACE REQUIRED", 0, _TARGET_SAMPLES)
            if preview.started:
                deadline = _time.monotonic() + _BUDGET_SEC
            continue

        vec, shoulder_px, tape_px, state = rt.detect_one(img, want_shoulder)
        if preview is not None:
            preview.show(img, getattr(rt, 'last_face_box', None), state, len(vectors), _TARGET_SAMPLES)
        if vec is None:
            diagnostics[state] = diagnostics.get(state, 0) + 1
            continue
        if want_shoulder:
            try:
                raw = _raw_width_cm(shoulder_px, tape_px)
            except ValueError:
                diagnostics["INVALID_RATIO"] = diagnostics.get("INVALID_RATIO", 0) + 1
                continue
            raw_values.append(raw)
            tape_values.append(tape_px)
            center = getattr(rt, 'last_tape_center', None)
            if center is not None:
                tape_centers.append(center)
        vectors.append(vec)
    if want_shoulder and len(tape_centers) >= _MIN_SAMPLES:
        # Reject a detector that jumps between yellow objects across frames.
        xs = [p[0] for p in tape_centers]
        ys = [p[1] for p in tape_centers]
        tolerance = max(12.0, float(np.median(tape_values)) * 0.23)
        if max(xs) - min(xs) > tolerance or max(ys) - min(ys) > tolerance:
            return [], [], [], {'TAPE_POSITION_UNSTABLE': len(tape_centers)}
    return vectors, raw_values, tape_values, diagnostics


def _check_tape_stability(tape_values: list[float], cal: dict[str, Any]) -> None:
    import numpy as np
    if len(tape_values) < _MIN_SAMPLES:
        raise ValueError("テープの有効フレーム数が不足しています")
    median_now = float(np.median(tape_values))
    if max(tape_values) - min(tape_values) > max(3.5, median_now * 0.12):
        raise ValueError("テープの検出幅がフレーム間で不安定です")
    baseline = float(cal["tape_px_median"])
    current = median_now
    if abs(current / baseline - 1.0) > 0.10:
        raise ValueError("壁のテープの見かけサイズが校正時から10%超変化。位置を戻すか再校正してください")


def _calibrate(actual_cm: float) -> dict[str, Any]:
    import numpy as np
    if not (20.0 <= actual_cm <= 65.0):
        raise ValueError("実測肩幅は20〜65cmの範囲で入力してください。推測値ではなく実測値を入力")
    start = time.monotonic()
    vectors, raw, tapes, diag = _collect(True, start, start + _BUDGET_SEC)
    if len(raw) < _MIN_SAMPLES:
        return {"ok": False, "message": f"校正失敗：{len(raw)}/{_MIN_SAMPLES}フレーム。理由={diag}"}
    # Reject unstable tape dimensions before accepting calibration.
    tapes_median = float(np.median(tapes))
    if max(tapes) - min(tapes) > max(3.5, tapes_median * 0.12):
        return {"ok": False, "message": "校正失敗：黄色テープ検出がフレーム間で不安定です"}
    if max(raw) - min(raw) > 4.0:
        return {"ok": False, "message": "校正失敗：肩幅の推定がフレーム間で不安定です"}
    raw_median = float(np.median(raw))
    ratio = actual_cm / raw_median
    if not 0.5 <= ratio <= 1.5:
        return {"ok": False, "message": f"補正係数が不自然です k={ratio:.3f}。位置や実測値を確認してください"}
    content = {
        "version": 2, "reference_mm": _TAPE_MM, "actual_cm": actual_cm,
        "raw_cm_median": round(raw_median, 3), "factor": round(ratio, 7),
        "tape_px_median": round(float(np.median(tapes)), 3),
        "camera_type": _CAMERA_TYPE, "camera_index": _CAMERA_INDEX,
        "camera_width": _CAMERA_WIDTH, "camera_height": _CAMERA_HEIGHT,
        "tape_mode": _tape_mode(),
        "tape_roi": list(_tape_roi()) if _tape_roi() else None,
        "samples": len(raw), "note": "同一人物の校正は精度の実証ではありません。別の人物で検証してください。",
    }
    cal_path = _calibration_path()
    cal_path.parent.mkdir(parents=True, exist_ok=True)
    cal_path.write_text(json.dumps(content, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"ok": True, "calibration": content}


# ----------------------------------------------------------------------
# ONLY PUBLIC INTEGRATION ENTRYPOINT. All helper functions are private.
# ----------------------------------------------------------------------
def measure(want_shoulder: bool, known: dict[str, Any]) -> dict[str, Any]:
    """Measure ONE visitor (face always; body shoulders optionally).

    Returns exactly the PROTOCOL.md compatible JSON types. Never fabricates a
    successful shoulder width when there is no measured calibration.
    """
    import numpy as np
    start = time.monotonic()
    want = bool(want_shoulder)
    try:
        cal = _load_calibration() if want else None
        vectors, raw, tapes, diagnostics = _collect(want, start, start + _BUDGET_SEC)
        if _live_preview.get() is None and time.monotonic() - start >= 20:
            return {"ok": False, "message": "処理が20秒を超えました（初回ロード時間を含む）"}
        if len(vectors) < _MIN_SAMPLES:
            reason = max(diagnostics, key=diagnostics.get) if diagnostics else "NO_VALID_FRAME"
            return {"ok": False, "message": f"有効フレーム不足（{len(vectors)}/{_MIN_SAMPLES}）：{reason}"}
        face = _face_average(vectors)
        match, score, skipped, ambiguous = _face_match(face, known)
        if ambiguous:
            return {"ok": False, "message": "顔照合が曖昧です。本人確認をやり直してください"}
        result: dict[str, Any] = {"ok": True, "face": _face_pack(face), "match": match, "score": round(float(score), 3)}
        if want:
            if len(raw) < _MIN_SAMPLES:
                return {"ok": False, "message": "肩幅の有効データが不足しています"}
            _check_tape_stability(tapes, cal)
            corrected = float(np.median(raw)) * float(cal["factor"])
            if not (20.0 <= corrected <= 80.0 and math.isfinite(corrected)):
                return {"ok": False, "message": f"肩幅が範囲外です（推定 {corrected:.1f}cm）"}
            if max(raw) - min(raw) > 4.0:
                return {"ok": False, "message": "フレーム間の肩幅のばらつきが大きすぎます。姿勢を固定してください"}
            result["shoulder_cm"] = round(corrected, 1)
        if skipped:
            result["note"] = f"旧形式など{skipped}件の顔データは照合対象から除外しました"
        if _live_preview.get() is None and time.monotonic() - start >= 20:
            return {"ok": False, "message": "処理が20秒を超えました（顔照合・計算を含む）"}
        return result
    except (FileNotFoundError, RuntimeError, ValueError, ImportError, OSError) as e:
        return {"ok": False, "message": f"画像処理を実行できません：{type(e).__name__}: {e}"}
    except Exception as e:
        return {"ok": False, "message": f"予期しない画像処理エラー：{type(e).__name__}: {e}"}


def _preview() -> None:
    import cv2
    import numpy as np
    cam = _Camera()
    print("プレビュー: Q/ESCで終了。黄色50mmテープを全画面から自動検出します（物理寸法は未検証）。")
    try:
        while True:
            frame = cam.read()
            if frame is None:
                print("フレームが取得できません")
                break
            px, corners, msg = _yellow_tape(frame)
            vis = frame.copy()
            if _tape_mode() == "manual":
                x0,y0,x1,y1 = _roi_bounds(frame)
                cv2.rectangle(vis, (x0,y0), (x1-1,y1-1), (180, 200, 255), 2)
            if corners is not None:
                cv2.polylines(vis, [np.asarray(corners, dtype=np.int32)], True, (0, 255, 255), 3)
            cv2.putText(vis, f"50mm marker: {msg} / {px:.1f}px" if px is not None else msg,
                        (15, 35), cv2.FONT_HERSHEY_SIMPLEX, 0.75, (0, 255, 255), 2)
            cv2.imshow("PBL camera model1 | Q exit", vis)
            if cv2.waitKey(50) & 0xFF in (ord("q"), 27):
                break
    finally:
        cam.close()
        cv2.destroyAllWindows()


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="PBL camera model1 standalone")
    parser.add_argument("command", choices=["preview", "calibrate", "once"])
    parser.add_argument("actual_cm", nargs="?", type=float)
    args = parser.parse_args()
    if args.command == "preview":
        _preview()
    elif args.command == "calibrate":
        if args.actual_cm is None:
            parser.error("calibrate は肩幅実測値(cm)を必要とします")
        print(json.dumps(_calibrate(args.actual_cm), ensure_ascii=False, indent=2))
    else:
        output = measure(True, {})
        # Do not show the full face descriptor on screen.
        if output.get("ok"):
            output["face"] = "[顔特徴量は非表示]"
        print(json.dumps(output, ensure_ascii=False, indent=2))
