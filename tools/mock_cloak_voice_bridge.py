"""Standalone mock bridge demonstrating Cloak voice + vision + PrintMachine.

Proves connection between voice/voice.py, vision/vision.py, and body/main.py
without modifying any file under body/.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
from typing import Callable
import unicodedata

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from body import main as body_main
from body.machine import PrintMachine
from body.store import Store
from body.vision_client import Vision

_MAIN_CHOICES = ["預けたい", "返して", "削除", "終わり", "キャンセル"]
_CONFIRM_CHOICES = ["はい", "いいえ", "キャンセル"]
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


def _load_voice_api(voice_path: Path):
    voice_dir = str(voice_path.parent)
    if voice_dir not in sys.path:
        sys.path.insert(0, voice_dir)
    import importlib.util

    spec = importlib.util.spec_from_file_location("hanger_voice_bridge", voice_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load voice module: {voice_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_cloak_voice_turn(
    *,
    vs: Vision,
    st: Store,
    mc: PrintMachine,
    listen_fn: Callable[[str, list[str]], dict[str, object]],
    listen_text_fn: Callable[[str], dict[str, object]],
    speak_fn: Callable[[str], None],
) -> str:
    """Execute one voice-driven Cloak operation without touching body/*.py.

    Returns one of: 'registered', 'retrieved', 'deleted', 'canceled', 'quit', 'aborted'.
    """
    cmd_res = listen_fn("ご希望の操作をお話しください。", _MAIN_CHOICES)
    if not cmd_res.get("ok"):
        speak_fn("操作を中断しました。")
        return "aborted"

    choice = cmd_res.get("choice")
    if choice in (None, "キャンセル"):
        speak_fn("キャンセルしました。")
        return "canceled"
    if choice == "終わり":
        speak_fn("終了します。")
        return "quit"

    if choice == "預けたい":
        confirm = listen_fn("お預けですね。「はい」「いいえ」「キャンセル」でお答えください。", _CONFIRM_CHOICES)
        if not confirm.get("ok") or confirm.get("choice") != "はい":
            speak_fn("お預けを取り消しました。")
            return "canceled"
        name_res = listen_text_fn("お名前をお願いします。")
        raw_name = str(name_res.get("text") or "").strip() if name_res.get("ok") else ""
        name = _normalize_name(raw_name) if raw_name else ""
        if not name:
            speak_fn("お名前を確認できませんでした。中断します。")
            return "aborted"
        name_ok = listen_fn(f"{name}様でよろしいですか？", _CONFIRM_CHOICES)
        if not name_ok.get("ok") or name_ok.get("choice") != "はい":
            speak_fn("登録を取り消しました。")
            return "canceled"
        before_count = len(st.people)
        body_main.do_register(vs, st, mc, name)
        return "registered" if len(st.people) > before_count else "aborted"

    if choice == "返して":
        confirm = listen_fn("お受け取りですね。「はい」「いいえ」「キャンセル」でお答えください。", _CONFIRM_CHOICES)
        if not confirm.get("ok") or confirm.get("choice") != "はい":
            speak_fn("お受け取りを取り消しました。")
            return "canceled"
        body_main.do_get_by_face(vs, st, mc)
        return "retrieved"

    if choice == "削除":
        name_res = listen_text_fn("登録を削除するお名前をお願いします。")
        raw_name = str(name_res.get("text") or "").strip() if name_res.get("ok") else ""
        name = _normalize_name(raw_name) if raw_name else ""
        if not name:
            speak_fn("お名前を確認できませんでした。")
            return "aborted"
        confirm = listen_fn(f"{name}様の登録を削除してよろしいですか？", _CONFIRM_CHOICES)
        if not confirm.get("ok") or confirm.get("choice") != "はい":
            speak_fn("削除を取り消しました。")
            return "canceled"
        before_count = len(st.people)
        body_main.do_delete(st, name)
        return "deleted" if len(st.people) < before_count else "aborted"

    return "aborted"


def _default_data_file() -> Path:
    raw = os.environ.get("HANGER_MOCK_DATA_FILE", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path(tempfile.gettempdir()) / "hanger-system" / "mock_people.json"


def main() -> int:
    from body import config

    voice_mod = _load_voice_api(ROOT / "voice" / "voice.py")
    vs = Vision(ROOT / "vision" / "vision.py")
    mc = PrintMachine()
    st = Store(_default_data_file(), config.HANGER_COUNT)
    outcome = run_cloak_voice_turn(
        vs=vs,
        st=st,
        mc=mc,
        listen_fn=voice_mod.listen,
        listen_text_fn=voice_mod.listen_text,
        speak_fn=voice_mod.speak,
    )
    print(f"Cloak voice turn outcome: {outcome}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
