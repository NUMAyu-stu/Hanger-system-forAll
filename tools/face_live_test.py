"""Standalone Windows interactive test runner for face registration & auth.

Covers Section 8A requirements using vision/vision.py and body/store.py in an
isolated temporary directory so body/data/people.json is never modified and
no face images or raw vectors are persisted or printed.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from body.store import Store
from body.vision_client import Vision, VisionError


def _make_synthetic_stranger_face() -> dict[str, object]:
    """Deterministic unit vector orthogonal-ish dummy for DB swap testing."""
    vec = [0.0] * 128
    vec[0] = 1.0
    return {"model": "sface-2021dec", "v": vec}


def _run_capture(vs: Vision, want_shoulder: bool, known: dict[str, object], preview_mode: str):
    started = time.monotonic()
    visible_cap = (
        vs.measure_fn.__globals__.get("_visible_capture")
        if getattr(vs, "measure_fn", None) is not None
        else None
    )
    if callable(visible_cap):
        with visible_cap(preview_mode) as preview:
            try:
                scan = vs.scan(want_shoulder, known)
            except VisionError as err:
                return None, str(err), time.monotonic() - started
            if preview is not None:
                if scan.match is not None:
                    preview.show_result(scan.match, outcome="MATCH", score=scan.score)
                else:
                    preview.show_result(None, outcome="UNKNOWN", score=scan.score)
            return scan, None, time.monotonic() - started

    try:
        scan = vs.scan(want_shoulder, known)
        return scan, None, time.monotonic() - started
    except VisionError as err:
        return None, str(err), time.monotonic() - started


def _wait_step(title: str, instruction: str, *, allow_skip: bool = False) -> str:
    print()
    print("=" * 64)
    print(title)
    print(f"指示: {instruction}")
    prompt = "Enter で撮影開始 / s でスキップ / q で終了: " if allow_skip else "Enter で撮影開始 / q で終了: "
    while True:
        ans = input(prompt).strip().lower()
        if ans == "" or ans == "q" or (allow_skip and ans == "s"):
            return ans


def main() -> int:
    parser = argparse.ArgumentParser(description="Isolated face auth interactive runner")
    parser.add_argument(
        "--only-no-face",
        action="store_true",
        help="5番（顔なし/遮蔽拒否）のみを単体で再確認する",
    )
    args = parser.parse_args()

    vision_path = ROOT / "vision" / "vision.py"
    vs = Vision(vision_path)
    if vs.load_error:
        print(f"ERROR: {vs.load_error}")
        return 2

    if args.only_no_face:
        print("=== 顔なし/遮蔽拒否 単体再確認 ===")
        ans = _wait_step("5/8 顔なし/遮蔽への対応", "カメラを完全に手で覆うかフレーム外へ移動した状態で Enter → SPACE で撮影開始してください。")
        if ans == "q":
            return 0
        scan, err, elapsed = _run_capture(vs, False, {}, "NO FACE CHECK")
        if err is not None:
            print(f"  PASS: 安全に拒否: {err} ({elapsed:.2f}s)")
            return 0
        print(f"  FAIL: 顔なしを拒否できませんでした (match={getattr(scan, 'match', None)}, {elapsed:.2f}s)")
        return 1

    records: list[dict[str, str]] = []

    def log_row(name: str, status: str, match: str, score: str, elapsed: str, note: str = "") -> None:
        records.append({
            "step": name,
            "status": status,
            "match": match,
            "score": score,
            "elapsed": elapsed,
            "note": note,
        })

    print("=== 顔登録・顔認証 実操作テストランナー (隔離テストDB) ===")
    print("※ body/data/people.json には一切書き込みません。顔画像・特徴量も保存/表示しません。")
    print("※ 撮影ウィンドウが開いたら SPACE で撮影開始、Q/ESC でキャンセルできます。")

    with tempfile.TemporaryDirectory(prefix="pbl_face_live_") as tmp_dir:
        db_path = Path(tmp_dir) / "people.json"
        st = Store(db_path, hanger_count=4)
        subject_a = "被験者A"

        # 1. 新規顔登録 (want_shoulder=False so 50mm tape is not required for face-auth test)
        ans = _wait_step("1/8 新規顔登録", "カメラ正面を見て Enter → SPACE で撮影し、被験者Aとして登録します。")
        if ans == "q":
            return 0
        scan, err, elapsed = _run_capture(vs, False, st.faces(), "REGISTER A")
        if err or scan is None or scan.match is not None:
            msg = err or f"既に登録済みとして誤判定: match={scan.match}"
            print(f"  FAIL: {msg} ({elapsed:.2f}s)")
            log_row("1.新規顔登録", "FAIL", str(getattr(scan, "match", "-")), "-", f"{elapsed:.2f}s", msg)
            return 1
        person_a = st.register(subject_a, 42.0, scan.face)
        print(f"  PASS: {person_a.name} を登録 (ハンガー {person_a.hanger}) / {elapsed:.2f}s")
        log_row("1.新規顔登録", "PASS", person_a.name, "-", f"{elapsed:.2f}s")

        # 2. 本人の再認証 (別撮影)
        ans = _wait_step("2/8 本人の再認証（別撮影）", "少し姿勢を戻してから Enter → SPACE で再撮影します。")
        if ans == "q":
            return 0
        scan, err, elapsed = _run_capture(vs, False, st.faces(), "AUTH A")
        ok = err is None and scan is not None and scan.match == subject_a
        score_s = f"{scan.score:.3f}" if scan and scan.score is not None else "-"
        status = "PASS" if ok else "FAIL"
        print(f"  {status}: match={getattr(scan, 'match', None)} score={score_s} ({elapsed:.2f}s) {err or ''}")
        log_row("2.本人再認証", status, str(getattr(scan, "match", None)), score_s, f"{elapsed:.2f}s", err or "")

        # 3. 重複登録の防止
        ans = _wait_step("3/8 重複登録の防止", "同じ人物（被験者A）のまま別名で登録を試み、重複拒否されるか確認します。")
        if ans == "q":
            return 0
        scan, err, elapsed = _run_capture(vs, False, st.faces(), "DUPLICATE CHECK")
        if err is None and scan is not None and scan.match == subject_a:
            print(f"  PASS: 重複検知により登録拒否 (既登録={scan.match}, score={scan.score:.3f}) / {elapsed:.2f}s")
            log_row("3.重複登録防止", "PASS", str(scan.match), f"{scan.score:.3f}", f"{elapsed:.2f}s", "重複拒否")
        else:
            msg = err or f"重複を検知できず match={getattr(scan, 'match', None)}"
            print(f"  FAIL: {msg} ({elapsed:.2f}s)")
            log_row("3.重複登録防止", "FAIL", str(getattr(scan, "match", None)), "-", f"{elapsed:.2f}s", msg)

        # 4. 距離・角度を変えた認証
        ans = _wait_step("4/8 距離・角度を変えた認証", "少し離れるか顔を少し傾けた状態で Enter → SPACE で撮影します。", allow_skip=True)
        if ans == "q":
            return 0
        if ans == "s":
            log_row("4.距離角度変化", "SKIPPED", "-", "-", "-")
        else:
            scan, err, elapsed = _run_capture(vs, False, st.faces(), "ANGLE/DIST AUTH")
            ok = err is None and scan is not None and scan.match == subject_a
            score_s = f"{scan.score:.3f}" if scan and scan.score is not None else "-"
            status = "PASS" if ok else "FAIL"
            print(f"  {status}: match={getattr(scan, 'match', None)} score={score_s} ({elapsed:.2f}s) {err or ''}")
            log_row("4.距離角度変化", status, str(getattr(scan, "match", None)), score_s, f"{elapsed:.2f}s", err or "")

        # 5. 顔が映っていない状態への対応
        ans = _wait_step("5/8 顔なし/遮蔽への対応", "カメラを隠すかフレーム外へ移動した状態で Enter → SPACE で撮影開始してください。")
        if ans == "q":
            return 0
        scan, err, elapsed = _run_capture(vs, False, st.faces(), "NO FACE CHECK")
        ok = err is not None
        status = "PASS" if ok else "FAIL"
        if ok:
            print(f"  PASS: 安全に拒否: {err} ({elapsed:.2f}s)")
            log_row("5.顔なし拒否", status, "-", "-", f"{elapsed:.2f}s", err)
        else:
            match_val = getattr(scan, "match", None)
            score_val = f"{scan.score:.3f}" if scan and scan.score is not None else "-"
            detail = f"撮影中に顔が映り込んだか検出されました (match={match_val}, score={score_val})"
            print(f"  FAIL: 顔なしを拒否できませんでした — {detail} ({elapsed:.2f}s)")
            log_row("5.顔なし拒否", status, str(match_val), score_val, f"{elapsed:.2f}s", detail)

        # 6. 別人・未登録者の拒否
        ans = _wait_step(
            "6/8 別人・未登録者の拒否",
            "別の人がカメラ前に立てる場合は Enter。1人で確認する場合は s で別ベクトルDBとの未登録拒否へ切替えます。",
            allow_skip=True,
        )
        if ans == "q":
            return 0
        if ans == "s":
            dummy_known = {"ダミー他人": _make_synthetic_stranger_face()}
            print("  [補助確認] ダミー別人DBに対して本人を撮影し、他人と誤認されないか確認します。")
            scan, err, elapsed = _run_capture(vs, False, dummy_known, "STRANGER DB CHECK")
            ok = err is None and scan is not None and scan.match is None
            score_s = f"{scan.score:.3f}" if scan and scan.score is not None else "-"
            status = "PASS(DB)" if ok else "FAIL"
            print(f"  {status}: match={getattr(scan, 'match', None)} score={score_s} ({elapsed:.2f}s) ※実別人撮影は未実施")
            log_row("6.未登録者拒否", status, str(getattr(scan, "match", None)), score_s, f"{elapsed:.2f}s", "ダミーDB比較")
        else:
            scan, err, elapsed = _run_capture(vs, False, st.faces(), "UNREGISTERED PERSON")
            ok = err is None and scan is not None and scan.match is None
            score_s = f"{scan.score:.3f}" if scan and scan.score is not None else "-"
            status = "PASS" if ok else "FAIL"
            print(f"  {status}: match={getattr(scan, 'match', None)} score={score_s} ({elapsed:.2f}s) {err or ''}")
            log_row("6.未登録者拒否", status, str(getattr(scan, "match", None)), score_s, f"{elapsed:.2f}s", err or "")

        # 7. 再起動後の認証
        ans = _wait_step("7/8 再起動後の認証", "JSON から Store を再読込（再起動模擬）した後に Enter → SPACE で認証します。")
        if ans == "q":
            return 0
        st_restarted = Store(db_path, hanger_count=4)
        scan, err, elapsed = _run_capture(vs, False, st_restarted.faces(), "RESTART AUTH")
        ok = err is None and scan is not None and scan.match == subject_a
        score_s = f"{scan.score:.3f}" if scan and scan.score is not None else "-"
        status = "PASS" if ok else "FAIL"
        print(f"  {status}: match={getattr(scan, 'match', None)} score={score_s} ({elapsed:.2f}s) {err or ''}")
        log_row("7.再起動後認証", status, str(getattr(scan, "match", None)), score_s, f"{elapsed:.2f}s", err or "")

        # 8. 登録削除後の認証拒否
        ans = _wait_step("8/8 登録削除後の認証拒否", "被験者Aを削除した状態で Enter → SPACE で撮影し、未登録(None)になるか確認します。")
        if ans == "q":
            return 0
        removed = st_restarted.remove(subject_a)
        print(f"  削除実行: {removed.name if removed else None} / 残り登録数={len(st_restarted.faces())}")
        scan, err, elapsed = _run_capture(vs, False, st_restarted.faces(), "AFTER DELETE")
        ok = err is None and scan is not None and scan.match is None
        score_s = f"{scan.score:.3f}" if scan and scan.score is not None else "-"
        status = "PASS" if ok else "FAIL"
        print(f"  {status}: match={getattr(scan, 'match', None)} score={score_s} ({elapsed:.2f}s) {err or ''}")
        log_row("8.削除後拒否", status, str(getattr(scan, "match", None)), score_s, f"{elapsed:.2f}s", err or "")

    print()
    print("=== 顔認証 実操作テスト サマリ ===")
    print("※ 時間にはカメラプレビュー待機・結果確認ウィンドウ操作の人間待機時間を含みます。")
    print(f"{'項目':<16} | {'結果':<8} | {'match':<10} | {'類似度':<6} | {'時間':<7} | 備考")
    print("-" * 76)
    for r in records:
        print(f"{r['step']:<16} | {r['status']:<8} | {r['match']:<10} | {r['score']:<6} | {r['elapsed']:<7} | {r['note']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
