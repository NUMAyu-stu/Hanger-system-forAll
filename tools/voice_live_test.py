from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys
import time
import unicodedata

ROOT = Path(__file__).resolve().parents[1]
VOICE_DIR = ROOT / "voice"
if str(VOICE_DIR) not in sys.path:
    sys.path.insert(0, str(VOICE_DIR))

from voice import close, listen, listen_text, speak

_MAIN_CHOICES = [
    "預けたい",
    "預けたいです",
    "服を預けたいです",
    "預ける",
    "お預け",
    "返して",
    "受け取りたいです",
    "受け取る",
    "お受け取り",
    "キャンセル",
]
_CONFIRM_CHOICES = ["はい", "いいえ", "キャンセル"]
_OPERATION_BY_UTTERANCE = {
    "預けたい": "預入",
    "預けたいです": "預入",
    "服を預けたいです": "預入",
    "預ける": "預入",
    "お預け": "預入",
    "返して": "返却",
    "受け取りたいです": "返却",
    "受け取る": "返却",
    "お受け取り": "返却",
}
_MAIN_PROMPT = "いらっしゃいませ。お預けですか、お受け取りですか？"
_OPERATION_PROMPTS = {
    "預入": "お預けですね。「はい」「いいえ」「キャンセル」でどうぞ。",
    "返却": "お受け取りですね。「はい」「いいえ」「キャンセル」でどうぞ。",
}
_TTS_BENCH_TEXTS = (
    "いらっしゃいませ。お預けですか、お受け取りですか？",
    "お名前をお願いします。",
    "お預けですね？「はい」「いいえ」「キャンセル」でお答えください。",
    "服のサイズを言ってください。",
    "ありがとうございます。音声試験を終了します。",
)


def _timed(label: str, action):
    print(f"{label} 開始", flush=True)
    started_at = time.monotonic()
    result = action()
    elapsed = time.monotonic() - started_at
    print(f"{label}: {elapsed:.2f}秒", flush=True)
    if isinstance(result, dict):
        if "text" in result:
            print(f"認識原文: {result['text']}", flush=True)
        if result.get("ok"):
            print(f"判定: {result.get('choice', '自由発話を認識')}", flush=True)
        else:
            print(f"判定: 失敗 ({result.get('message', '詳細なし')})", flush=True)
    return result, elapsed


def _speak_timed(text: str) -> float:
    _, elapsed = _timed("音声案内", lambda: speak(text))
    return elapsed


def _run_p0_tts() -> int:
    _speak_timed("こんにちは。Azure公式音声合成の単体確認です。")
    return 0


def _run_p0_stt() -> int:
    result, _ = _timed(
        "P0単体音声認識",
        lambda: listen_text("テスト発話をどうぞ。"),
    )
    return 0 if result.get("ok") else 1


def _run_tts_bench() -> int:
    durations: list[float] = []
    for index, text in enumerate(_TTS_BENCH_TEXTS, start=1):
        _, elapsed = _timed(f"TTS再生[{index}/5]", lambda text=text: speak(text))
        durations.append(elapsed)
    warm = durations[1:]
    warm_avg = sum(warm) / len(warm)
    print(
        f"TTS比較: 初回={durations[0]:.2f}秒 / 2〜5回目平均={warm_avg:.2f}秒",
        flush=True,
    )
    return 0


_NAME_MAX_LEN = 20
_NAME_TRIM_CHARS = "。、.,!！?？ 　"
_NAME_PREFIXES = ("私の名前は", "わたしの名前は", "名前は", "私は", "わたしは", "僕は", "ぼくは")
_NAME_SUFFIXES = (
    "と申します",
    "といいます",
    "と言います",
    "っていいます",
    "って言います",
    "です",
    "でーす",
    "さん",
    "様",
    "さま",
)


def _normalize_name(text: str) -> str:
    """PR #44 body/cloak_voice.py と同等の名前抽出。抽出不能なら空文字。"""
    t = unicodedata.normalize("NFKC", str(text)).strip(_NAME_TRIM_CHARS)
    for prefix in _NAME_PREFIXES:
        if t.startswith(prefix):
            t = t[len(prefix):].strip(_NAME_TRIM_CHARS)
            break
    changed = True
    while changed:
        changed = False
        for suffix in _NAME_SUFFIXES:
            if t.endswith(suffix) and len(t) > len(suffix):
                t = t[: -len(suffix)].strip(_NAME_TRIM_CHARS)
                changed = True
    t = t.strip(_NAME_TRIM_CHARS)
    if not t or t in _NAME_PREFIXES or t in _NAME_SUFFIXES or len(t) > _NAME_MAX_LEN:
        return ""
    return t


def _name_confirmation() -> bool | None:
    for _ in range(3):
        name_result, _ = _timed(
            "名前の聞き取り",
            lambda: listen_text("お名前をお願いします。"),
        )
        if not name_result.get("ok"):
            _speak_timed("操作を中止しました。")
            return None

        raw_name = str(name_result["text"])
        name = _normalize_name(raw_name)
        if not name:
            print(f"名前抽出失敗（再聞き取り）: raw={raw_name}", flush=True)
            _speak_timed("お名前を確認できませんでした。もう一度お願いします。")
            continue
        if name != raw_name:
            print(f"名前正規化: {raw_name} -> {name}", flush=True)
        confirmation, _ = _timed(
            "名前の確認",
            lambda: listen(
                f"{name}様ですね。「はい」「いいえ」「キャンセル」でどうぞ。",
                _CONFIRM_CHOICES,
            ),
        )
        if not confirmation.get("ok"):
            _speak_timed("操作を中止しました。")
            return None
        if confirmation["choice"] == "はい":
            print(f"確認済みの名前: {name}", flush=True)
            _speak_timed("ありがとうございます。音声試験を終了します。")
            return True
        if confirmation["choice"] == "キャンセル":
            _speak_timed("操作を中止しました。")
            return False

    _speak_timed("操作を中止しました。")
    return None


def _confirm_operation(operation: str) -> str:
    confirmation, _ = _timed(
        "操作の復唱確認",
        lambda: listen(_OPERATION_PROMPTS[operation], _CONFIRM_CHOICES),
    )
    if not confirmation.get("ok"):
        return "failed"
    if confirmation["choice"] == "はい":
        print(f"確認済みの操作: {operation}", flush=True)
        return "confirmed"
    if confirmation["choice"] == "いいえ":
        return "retry"
    return "canceled"


def _run_cloak_mode() -> int:
    for _attempt in range(2):
        choice, _ = _timed(
            "預入・返却の選択",
            lambda: listen(_MAIN_PROMPT, _MAIN_CHOICES),
        )
        if not choice.get("ok"):
            _speak_timed("操作を中止しました。")
            return 1
        utterance = choice["choice"]
        if utterance == "キャンセル":
            _speak_timed("操作を中止しました。")
            return 0

        operation = _OPERATION_BY_UTTERANCE[utterance]
        confirmation = _confirm_operation(operation)
        if confirmation == "confirmed":
            if operation == "返却":
                print("返却の選択を確認しました。実際の返却動作は行いません。", flush=True)
                _speak_timed("返却の選択を確認しました。試験を終了します。")
                return 0
            result = _name_confirmation()
            return 1 if result is None else 0
        if confirmation == "canceled":
            _speak_timed("操作を中止しました。")
            return 0
        if confirmation == "failed":
            _speak_timed("操作を中止しました。")
            return 1

    _speak_timed("操作を中止しました。")
    return 1


def _run_home_mode() -> int:
    command, _ = _timed(
        "家庭モード操作選択",
        lambda: listen("何をしますか？", ["掛ける", "終わり"]),
    )
    if not command.get("ok"):
        _speak_timed("操作を中止しました。")
        return 1
    if command["choice"] == "終わり":
        _speak_timed("操作を終了します。")
        return 0

    size_result, _ = _timed(
        "家庭モードサイズ選択",
        lambda: listen("服のサイズを言ってください。", ["S", "M", "L", "やめる"]),
    )
    if not size_result.get("ok"):
        _speak_timed("操作を中止しました。")
        return 1
    size = size_result["choice"]
    if size == "やめる":
        _speak_timed("操作を中止しました。")
        return 0

    confirm, _ = _timed(
        "家庭モード動作前確認",
        lambda: listen(
            f"{size}サイズです。手を離して「動かして」と言ってください。",
            ["動かして", "やめる"],
        ),
    )
    if not confirm.get("ok") or confirm["choice"] != "動かして":
        _speak_timed("操作を中止しました。")
        return 0 if confirm.get("ok") else 1

    print(f"家庭モード確認完了: size={size}（実機駆動は行いません）", flush=True)
    _speak_timed(f"{size}サイズで確認しました。実機は動かさず試験を終了します。")
    return 0


def _run_safety_mode() -> int:
    print("安全性試験: 否定（「動かさない」等）・曖昧（「たぶんM」等）・無音・復帰確認を発話してください。", flush=True)
    timeout_limit = float(os.environ.get("VOICE_TIMEOUT_SEC", "25"))
    cases = (
        ("否定/曖昧サイズ試験（例:「Sじゃない」「たぶんM」）", "サイズをどうぞ。", ["S", "M", "L", "やめる"]),
        ("否定確認試験（例:「動かさない」「やめて、動かして」）", "動かしますか？", ["動かして", "やめる"]),
        ("無音試験（何も話さず待機）", "無音試験です。話さずお待ちください。", ["はい", "いいえ", "キャンセル"]),
    )
    for label, prompt, choices in cases:
        result, elapsed = _timed(label, lambda p=prompt, c=choices: listen(p, c))
        if result.get("ok") and result.get("choice") not in ("やめる", "いいえ", "キャンセル"):
            print(f"警告: 想定外の一致が発生しました: {result}", flush=True)
            return 1
        if "無音試験" in label:
            # 読み上げは答える時間（VOICE_TIMEOUT_SEC）に数えないため、
            # 全体は読み上げ上限（VOICE_TTS_TIMEOUT_SEC、既定14秒）を足して判定する
            tts_limit = float(os.environ.get("VOICE_TTS_TIMEOUT_SEC", "14"))
            overall_limit = timeout_limit + tts_limit
            if elapsed <= overall_limit:
                print(f"回答期限確認: PASS ({elapsed:.2f}秒 <= 読み上げ上限{tts_limit:.0f}秒+回答{timeout_limit:.0f}秒)", flush=True)
            else:
                print(f"回答期限確認: FAIL ({elapsed:.2f}秒 > 読み上げ上限{tts_limit:.0f}秒+回答{timeout_limit:.0f}秒)", flush=True)
                return 1
    recovery, _ = _timed(
        "タイムアウト後復帰試験（「はい」と話してください）",
        lambda: listen("復帰確認です。「はい」と言ってください。", ["はい", "いいえ", "キャンセル"]),
    )
    if not (recovery.get("ok") and recovery.get("choice") == "はい"):
        print(f"警告: タイムアウト後の復帰に失敗しました: {recovery}", flush=True)
        return 1
    print("安全性試験完了: 誤った肯定はなく、制限時間内の終了と復帰を確認しました。", flush=True)
    return 0


def _run_noise_mode() -> int:
    print("耐騒音試験: 周囲会話あり/なしでの認識・無言時の誤起動防止・復帰を確認します。", flush=True)
    own_res, _ = _timed(
        "耐騒音 本人発話（「はい」と話してください）",
        lambda: listen("「はい」と言ってください。", ["はい", "いいえ", "キャンセル"]),
    )
    if not (own_res.get("ok") and own_res.get("choice") == "はい"):
        print(f"本人発話認識が成立しませんでした: {own_res}", flush=True)
        return 1
    bg_res, bg_sec = _timed(
        "耐騒音 無言監視（本人は無言・周囲会話のみで「動かして」が誤成立しないこと）",
        lambda: listen("本人は話さず待機してください。", ["動かして", "やめる"]),
    )
    if bg_res.get("ok") and bg_res.get("choice") == "動かして":
        print(f"警告: 本人無言時に周囲音声で「動かして」が誤成立しました: {bg_res}", flush=True)
        return 1
    print(f"無言監視結果: choice={bg_res.get('choice')} ok={bg_res.get('ok')} ({bg_sec:.2f}s)", flush=True)
    rec_res, _ = _timed(
        "耐騒音 復帰確認（「はい」と話してください）",
        lambda: listen("最後に「はい」と言ってください。", ["はい", "いいえ", "キャンセル"]),
    )
    if not (rec_res.get("ok") and rec_res.get("choice") == "はい"):
        print(f"復帰確認に失敗しました: {rec_res}", flush=True)
        return 1
    print("耐騒音試験完了: 本人無言時の誤命令はなく、復帰を確認しました。", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Azure Speech SDK PoC live test")
    parser.add_argument(
        "--mode",
        choices=("p0-tts", "p0-stt", "tts-bench", "cloak", "home", "safety", "noise"),
        default="cloak",
    )
    args = parser.parse_args(argv)

    region = os.environ.get("AZURE_SPEECH_REGION", "未設定")
    voice_name = (
        os.environ.get("AZURE_SPEECH_TTS_VOICE", "ja-JP-NanamiNeural").strip()
        or "ja-JP-NanamiNeural"
    )
    phrase_weight = os.environ.get("AZURE_SPEECH_PHRASE_WEIGHT", "1.0")
    timeout_sec = os.environ.get("VOICE_TIMEOUT_SEC", "25")
    print(
        f"Azure SDK PoC / region={region} / voice={voice_name} / "
        f"phrase_weight={phrase_weight} / timeout={timeout_sec}s",
        flush=True,
    )

    try:
        if args.mode == "p0-tts":
            return _run_p0_tts()
        if args.mode == "p0-stt":
            return _run_p0_stt()
        if args.mode == "tts-bench":
            return _run_tts_bench()
        if args.mode == "home":
            return _run_home_mode()
        if args.mode == "safety":
            return _run_safety_mode()
        if args.mode == "noise":
            return _run_noise_mode()
        return _run_cloak_mode()
    except (OSError, RuntimeError, ValueError) as error:
        print(f"音声試験に失敗しました: {error}", file=sys.stderr)
        return 1
    finally:
        close()


if __name__ == "__main__":
    raise SystemExit(main())
