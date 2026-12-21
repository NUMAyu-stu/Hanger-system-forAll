"""Verify locally placed recognition models against pinned size and SHA-256.

Standard library only (Windows / Raspberry Pi compatible).
Does not download models or modify any files.
"""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import sys

EXPECTED_MODELS: tuple[dict[str, object], ...] = (
    {
        "filename": "face_detection_yunet_2023mar.onnx",
        "role": "YuNet 顔検出",
        "size": 232589,
        "sha256": "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4",
    },
    {
        "filename": "face_recognition_sface_2021dec.onnx",
        "role": "SFace 顔特徴量",
        "size": 38696353,
        "sha256": "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79",
    },
    {
        "filename": "yolo11n-pose.pt",
        "role": "YOLO11 Pose",
        "size": 6255593,
        "sha256": "869e83fcdffdc7371fa4e34cd8e51c838cc729571d1635e5141e3075e9319dc0",
    },
)

_LFS_PREFIX = b"version https://git-lfs.github.com/spec/v1"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _detect_invalid_content(path: Path) -> str | None:
    with path.open("rb") as fh:
        head = fh.read(256)
    stripped = head.lstrip()
    if stripped.startswith(_LFS_PREFIX):
        return "LFS pointer"
    lowered = stripped.lower()
    if lowered.startswith(b"<!doctype html") or lowered.startswith(b"<html"):
        return "HTML"
    return None


def verify_models(models_dir: Path) -> list[dict[str, object]]:
    """Inspect all pinned models under models_dir and return per-file results."""
    results: list[dict[str, object]] = []
    for spec in EXPECTED_MODELS:
        filename = str(spec["filename"])
        expected_size = int(spec["size"])
        expected_sha256 = str(spec["sha256"]).lower()
        path = models_dir / filename

        if not path.is_file():
            results.append({
                "filename": filename,
                "status": "MISSING",
                "detail": f"ファイルが見つかりません: {path}",
            })
            continue

        invalid_kind = _detect_invalid_content(path)
        if invalid_kind is not None:
            results.append({
                "filename": filename,
                "status": "INVALID_CONTENT",
                "detail": f"INVALID_CONTENT ({invalid_kind}): モデル本体ではありません",
            })
            continue

        actual_size = path.stat().st_size
        if actual_size != expected_size:
            results.append({
                "filename": filename,
                "status": "SIZE_MISMATCH",
                "detail": f"size expected={expected_size} actual={actual_size}",
            })
            continue

        actual_sha256 = _sha256_file(path).lower()
        if actual_sha256 != expected_sha256:
            results.append({
                "filename": filename,
                "status": "HASH_MISMATCH",
                "detail": f"sha256 expected={expected_sha256} actual={actual_sha256}",
            })
            continue

        results.append({
            "filename": filename,
            "status": "OK",
            "detail": f"size={actual_size} sha256={actual_sha256.upper()}",
        })
    return results


def main(argv: list[str] | None = None) -> int:
    default_dir = Path(__file__).resolve().parents[1] / "vision" / "models"
    parser = argparse.ArgumentParser(
        description="Verify recognition model files (presence, size, SHA-256)."
    )
    parser.add_argument(
        "--models-dir",
        type=Path,
        default=default_dir,
        help="Directory containing model files (default: vision/models).",
    )
    args = parser.parse_args(argv)

    models_dir = args.models_dir.resolve()
    print(f"モデル検証対象: {models_dir}")
    results = verify_models(models_dir)
    all_ok = True
    for item in results:
        status = item["status"]
        if status != "OK":
            all_ok = False
        print(f"  [{status}] {item['filename']}: {item['detail']}")

    if all_ok:
        print("OK: 全3モデルが承認済サイズ・SHA-256と一致しました。")
        return 0

    print(
        "NG: docs/setup-raspi.md の手順に従い、承認済モデルを再配置してから再実行してください。",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
