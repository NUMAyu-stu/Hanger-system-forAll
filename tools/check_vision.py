# check_vision.py
# 画像処理のファイルが PROTOCOL.md の約束どおりか確かめる。
# Python 標準ライブラリだけで動き、本体のコードは import しない。
#
# 使い方（カメラの前に 1 人立った状態で）
#   python3 tools/check_vision.py vision/vision.py
#   python3 tools/check_vision.py tools/fake_vision.py

import importlib.util
import json
import math
import sys
import time
from pathlib import Path
from typing import NamedTuple

TIME_LIMIT = 20.0


class StepResult(NamedTuple):
    reply: object
    contract_ok: bool
    functional_ok: bool


def load(path):
    path = Path(path).resolve()
    sys.path.append(str(path.parent))
    spec = importlib.util.spec_from_file_location("vision_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _is_finite_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False


def _time_problem(sec):
    if not _is_finite_number(sec) or sec < 0:
        return "測定時間が有限の0以上の数ではありません"
    if sec > TIME_LIMIT:
        return f"{TIME_LIMIT:.0f} 秒を超えました（{sec:.1f} 秒）"
    return None


def check_reply(reply, sec, want_shoulder, known):
    """問題点のリスト（空なら OK）"""
    problems = []
    time_error = _time_problem(sec)
    if time_error:
        problems.append(time_error)
    try:
        json.dumps(reply, allow_nan=False)
    except (TypeError, ValueError, OverflowError, RecursionError) as e:
        problems.append(f"戻り値に基本の型でないものが入っています（{e}）。numpy は .tolist() / float() で直す")
    if not isinstance(reply, dict):
        return problems + ["戻り値が dict ではありません"]
    ok = reply.get("ok")
    if ok is False:
        if not isinstance(reply.get("message"), str) or not reply["message"]:
            problems.append("失敗なのに message（文字列）がありません")
        return problems
    if ok is not True:
        return problems + ["ok が True / False ではありません"]
    if "face" not in reply:
        problems.append("face がありません")
    if "match" not in reply:
        problems.append("match がありません（いなければ None を入れる）")
    else:
        match = reply["match"]
        if match is not None and not isinstance(match, str):
            problems.append("match が str / None ではありません")
        elif match is not None and match not in known:
            problems.append(f"match に known にないキーが入っています（{match}）")
    if want_shoulder:
        cm = reply.get("shoulder_cm")
        if not _is_finite_number(cm):
            problems.append("shoulder_cm（数）がありません")
        elif not 20 <= cm <= 80:
            problems.append(f"shoulder_cm が人の肩幅らしくありません（{cm}）")
    if "score" in reply and not _is_finite_number(reply["score"]):
        problems.append("score が有限の数ではありません")
    if "note" in reply and not isinstance(reply["note"], str):
        problems.append("note が文字列ではありません")
    return problems


def step(no, title, measure, want_shoulder, known):
    print(f"[{no}] {title}")
    start = time.monotonic()
    reply = None
    error = None
    try:
        reply = measure(want_shoulder, known)
    except Exception as e:
        error = e
    sec = time.monotonic() - start

    if error is not None:
        time_error = _time_problem(sec)
        if time_error:
            print("  NG:", time_error)
            print(f"  例外: {type(error).__name__}: {error}")
            return StepResult(None, False, False)
        print(f"  OK（例外は仕様上許容。ただし機能試験は失敗）{type(error).__name__}: {error}")
        return StepResult(None, True, False)

    problems = check_reply(reply, sec, want_shoulder, known)
    for p in problems:
        print("  NG:", p)
    if problems:
        return StepResult(reply, False, False)
    if reply["ok"] is False:
        print(f"  OK（仕様に適合した失敗応答。機能試験は失敗）{reply['message']}  {sec:.1f} 秒")
        if reply.get("note"):
            print("      note:", reply["note"])
        return StepResult(reply, True, False)

    extra = f"肩幅 {reply['shoulder_cm']} cm  " if want_shoulder else ""
    print(f"  OK  {extra}match={reply['match']}  {sec:.1f} 秒")
    if reply.get("note"):
        print("      note:", reply["note"])
    return StepResult(reply, True, True)


def main():
    if len(sys.argv) != 2:
        print("使い方: python3 tools/check_vision.py <画像処理のファイル>")
        return False
    print(f"[0] {sys.argv[1]} を読み込みます")
    try:
        module = load(sys.argv[1])
    except Exception as e:
        print(f"  NG: 読み込めません（{type(e).__name__}: {e}）")
        return False
    measure = getattr(module, "measure", None)
    if not callable(measure):
        print("  NG: measure 関数がありません")
        return False
    print("  OK  measure 関数があります")

    first = step(1, "肩＋顔を測る（登録者なし）", measure, True, {})
    all_ok = first.contract_ok and first.functional_ok

    if (first.contract_ok and first.functional_ok
            and isinstance(first.reply, dict)
            and first.reply.get("ok") is True):
        known = {"本人": json.loads(json.dumps(first.reply["face"], allow_nan=False)),
                 "読めない顔1": [1, 2, 3], "読めない顔2": "abc", "読めない顔3": None}
        second = step(2, "顔だけ測る（同じ人＋読めない顔が混ざった登録者）", measure, False, known)
        matched_person = (
            second.contract_ok
            and second.functional_ok
            and isinstance(second.reply, dict)
            and second.reply.get("ok") is True
            and second.reply.get("match") == "本人"
        )
        if not matched_person:
            print("  NG: 本人との再照合に成功しませんでした（match は「本人」が必要）")
        all_ok = all_ok and second.contract_ok and second.functional_ok and matched_person
    else:
        print("[2] 1 が機能試験に成功しなかったので再照合を飛ばします")

    print("結果:", "すべてOK" if all_ok else "NG あり")
    return all_ok


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
