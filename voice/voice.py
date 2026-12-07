"""Offline Japanese STT/TTS plugin for Raspberry Pi.

The existing listen(prompt, choices) response remains unchanged. Optional
listen_text(prompt) and speak(text) functions are exposed for later integration.
"""

from __future__ import annotations

import math
import os
from pathlib import Path
import tempfile
import threading
import time
import unicodedata

if __package__:
    from . import alsa_audio
    from .process import ProcessError, ProcessTimeout, run_command
else:
    import alsa_audio
    from process import ProcessError, ProcessTimeout, run_command


_AUDIO_LOCK = threading.RLock()
_MAX_LISTEN_SECONDS = 15.0
_MAX_ATTEMPTS = 2
_RETRY_PROMPT = "聞き取れませんでした。もう一度お願いします。"


def _timeout_seconds() -> float:
    value = float(os.environ.get("VOICE_TIMEOUT_SEC", _MAX_LISTEN_SECONDS))
    if not 1.0 <= value <= _MAX_LISTEN_SECONDS:
        raise ValueError(f"VOICE_TIMEOUT_SEC は1から{_MAX_LISTEN_SECONDS:g}の範囲です")
    return value


def _max_capture_seconds() -> int:
    value = int(os.environ.get("VOICE_MAX_CAPTURE_SECONDS", "8"))
    if not 1 <= value <= 12:
        raise ValueError("VOICE_MAX_CAPTURE_SECONDS は1から12の範囲です")
    return value


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ProcessTimeout("音声認識が15秒以内に完了しませんでした")
    return remaining


def _required_path(name: str, *, directory: bool = False) -> Path:
    value = os.environ.get(name)
    if not value:
        raise ProcessError(f"{name} 環境変数を設定してください")
    path = Path(value).expanduser()
    valid = path.is_dir() if directory else path.is_file()
    if not valid:
        raise ProcessError(f"{name} のパスが見つかりません: {path}")
    return path


def _speak(text: str, deadline: float | None = None) -> None:
    dictionary = _required_path("OPEN_JTALK_DIC", directory=True)
    voice = _required_path("OPEN_JTALK_VOICE")
    tts_timeout = float(os.environ.get("VOICE_TTS_TIMEOUT_SEC", "10"))
    if not math.isfinite(tts_timeout) or tts_timeout <= 0:
        raise ValueError("VOICE_TTS_TIMEOUT_SEC は有限の正数にしてください")
    timeout = min(
        tts_timeout,
        _remaining(deadline) if deadline is not None else _MAX_LISTEN_SECONDS,
    )

    with tempfile.TemporaryDirectory(prefix="hanger-tts-") as directory:
        root = Path(directory)
        input_path = root / "text.txt"
        output_path = root / "speech.wav"
        input_path.write_text(text, encoding="utf-8")
        command = [
            os.environ.get("OPEN_JTALK_BIN", "open_jtalk"),
            "-x",
            str(dictionary),
            "-m",
            str(voice),
            "-ow",
            str(output_path),
            str(input_path),
        ]
        run_command(command, timeout)
        if not output_path.is_file() or output_path.stat().st_size <= 44:
            raise ProcessError("Open JTalk が音声データを生成しませんでした")

        timeout = min(
            tts_timeout,
            _remaining(deadline) if deadline is not None else _MAX_LISTEN_SECONDS,
        )
        alsa_audio.play_wav(output_path, timeout)


def speak(text: str) -> None:
    if not isinstance(text, str) or not text.strip():
        raise ValueError("音声案内の文が空です")
    with _AUDIO_LOCK:
        _speak(text)


def _transcribe(audio_path: Path, output_prefix: Path, deadline: float) -> str:
    model = _required_path("WHISPER_MODEL")
    command = [
        os.environ.get("WHISPER_CLI", "whisper-cli"),
        "-m",
        str(model),
        "-f",
        str(audio_path),
        "-l",
        "ja",
        "-nt",
        "-np",
        "-sns",
        "-nf",
        "-otxt",
        "-of",
        str(output_prefix),
    ]
    run_command(command, _remaining(deadline))
    transcript_path = output_prefix.with_suffix(".txt")
    if not transcript_path.is_file():
        raise ProcessError("Whisper が文字起こし結果を出力しませんでした")
    return transcript_path.read_text(encoding="utf-8").strip()


def _normalize_choice(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold().strip()
    return text.rstrip("。.!?！？")


def _match_choice(text: str, choices: list[str]) -> str | None:
    normalized = _normalize_choice(text)
    matches = [
        choice
        for choice in choices
        if _normalize_choice(choice) == normalized
    ]
    return matches[0] if len(matches) == 1 else None


def _listen(prompt: str, choices: list[str] | None) -> dict[str, object]:
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("音声入力のpromptが空です")
    if choices is not None and (
        not choices
        or any(
            not isinstance(choice, str) or not choice.strip()
            for choice in choices
        )
    ):
        raise ValueError("choices は空でない文字列のリストにしてください")

    try:
        deadline = time.monotonic() + _timeout_seconds()
        max_capture_seconds = _max_capture_seconds()
        with _AUDIO_LOCK:
            _speak(prompt, deadline)
            for attempt in range(_MAX_ATTEMPTS):
                with tempfile.TemporaryDirectory(prefix="hanger-stt-") as directory:
                    root = Path(directory)
                    audio_path = root / "input.wav"
                    output_prefix = root / "transcript"
                    try:
                        alsa_audio.record_wav(
                            audio_path,
                            max_capture_seconds,
                            _remaining(deadline),
                        )
                    except alsa_audio.NoSpeechDetected:
                        text = ""
                    else:
                        text = _transcribe(audio_path, output_prefix, deadline)

                if text and choices is None:
                    return {"ok": True, "text": text}
                if text and choices is not None:
                    choice = _match_choice(text, choices)
                    if choice is not None:
                        return {"ok": True, "choice": choice, "text": text}

                if attempt + 1 < _MAX_ATTEMPTS:
                    _speak(_RETRY_PROMPT, deadline)
        return {"ok": False, "message": "音声を確認できませんでした。操作を中断してください"}
    except (ProcessError, OSError, ValueError) as error:
        return {"ok": False, "message": f"音声処理に失敗しました: {error}"}


def listen(prompt: str, choices: list[str]) -> dict[str, object]:
    if not isinstance(choices, list):
        raise ValueError("choices は文字列のリストにしてください")
    return _listen(prompt, list(choices))


def listen_text(prompt: str) -> dict[str, object]:
    return _listen(prompt, None)
