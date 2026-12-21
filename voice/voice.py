"""Minimal cross-platform voice interface built directly on Azure Speech SDK."""

from __future__ import annotations

import atexit
import json
import math
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
import unicodedata


class VoiceProcessError(RuntimeError):
    pass


class VoiceProcessTimeout(VoiceProcessError):
    pass


_AUDIO_LOCK = threading.RLock()
_WORKER_LOCK = threading.Lock()
_WORKER: _AzureSdkWorker | None = None

# VOICE_TIMEOUT_SEC は「問いかけの読み上げ完了後、答える時間」の上限。
# 読み上げ自体は VOICE_TTS_TIMEOUT_SEC で別に制限し、この期限には数えない。
_DEFAULT_TIMEOUT_SECONDS = 25.0
_MAX_TIMEOUT_SECONDS = 30.0
_MAX_DIAGNOSTIC_TIMEOUT_SECONDS = 60.0
_TIMEOUT_CLEANUP_RESERVE_SEC = 0.35
_MIN_RETRY_REMAINING_SEC = 5.0
_DEFAULT_TTS_VOICE = "ja-JP-NanamiNeural"
_MAX_ATTEMPTS = 2
_RETRY_PROMPT = "もう一度どうぞ。"


def _timeout_seconds() -> float:
    value = float(os.environ.get("VOICE_TIMEOUT_SEC", _DEFAULT_TIMEOUT_SECONDS))
    maximum = (
        _MAX_DIAGNOSTIC_TIMEOUT_SECONDS
        if os.environ.get("VOICE_DIAGNOSTIC_MODE") == "1"
        else _MAX_TIMEOUT_SECONDS
    )
    if not math.isfinite(value) or not 1.0 <= value <= maximum:
        raise ValueError(f"VOICE_TIMEOUT_SEC は1から{maximum:g}の範囲です")
    return value


def _tts_timeout_seconds() -> float:
    value = float(os.environ.get("VOICE_TTS_TIMEOUT_SEC", "14"))
    if not math.isfinite(value) or value <= 0:
        raise ValueError("VOICE_TTS_TIMEOUT_SEC は有限の正数にしてください")
    return value


def _phrase_weight() -> float:
    try:
        weight = float(os.environ.get("AZURE_SPEECH_PHRASE_WEIGHT", "1.0"))
    except ValueError as error:
        raise VoiceProcessError("Azure Speech Phrase List weight is invalid") from error
    if not math.isfinite(weight) or not 0.0 <= weight <= 2.0:
        raise VoiceProcessError(
            "Azure Speech Phrase List weight must be between 0 and 2"
        )
    return weight


def _noise_guard_enabled() -> bool:
    return os.environ.get("VOICE_NOISE_GUARD", "1").strip() != "0"


def _min_confidence() -> float:
    raw = os.environ.get("VOICE_MIN_CONFIDENCE", "0.60").strip()
    if not raw:
        return 0.60
    try:
        val = float(raw)
    except ValueError as error:
        raise VoiceProcessError("VOICE_MIN_CONFIDENCE が不正です") from error
    if not math.isfinite(val) or not 0.0 <= val <= 1.0:
        raise VoiceProcessError("VOICE_MIN_CONFIDENCE は 0.0〜1.0 の範囲です")
    return val


def _min_text_confidence() -> float:
    raw = os.environ.get("VOICE_TEXT_MIN_CONFIDENCE", "0.40").strip()
    if not raw:
        return 0.40
    try:
        val = float(raw)
    except ValueError as error:
        raise VoiceProcessError("VOICE_TEXT_MIN_CONFIDENCE が不正です") from error
    if not math.isfinite(val) or not 0.0 <= val <= 1.0:
        raise VoiceProcessError("VOICE_TEXT_MIN_CONFIDENCE は 0.0〜1.0 の範囲です")
    return val


def _min_snr_db() -> float | None:
    raw = os.environ.get("VOICE_MIN_SNR", "").strip()
    if not raw:
        return None
    try:
        val = float(raw)
    except ValueError as error:
        raise VoiceProcessError("VOICE_MIN_SNR が不正です") from error
    if not math.isfinite(val):
        raise VoiceProcessError("VOICE_MIN_SNR は有限数にしてください")
    return val


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise VoiceProcessTimeout("音声処理が設定した時間制限内に完了しませんでした")
    return remaining


def _require_credentials() -> None:
    for name in ("AZURE_SPEECH_KEY", "AZURE_SPEECH_REGION"):
        if not os.environ.get(name, "").strip():
            raise VoiceProcessError(f"{name} 環境変数を設定してください")


def _log_timing(timings: dict[str, object], field: str, label: str) -> None:
    value = timings.get(field)
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        print(f"Azure Speech {label}: {value:.2f}秒", flush=True)


class _AzureSdkWorker:
    def __init__(self, timeout: float, worker_path: Path | None = None):
        path = worker_path or Path(__file__).with_name("azure_sdk_worker.py")
        started_at = time.perf_counter()
        try:
            self.process = subprocess.Popen(
                [sys.executable, "-B", str(path), "--serve"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
        except OSError as error:
            raise VoiceProcessError("Azure Speech worker could not be started") from error

        self._responses: queue.Queue[bytes | None] = queue.Queue()
        self._request_lock = threading.Lock()
        self._reader = threading.Thread(
            target=self._read_responses,
            name="azure-sdk-worker-output",
            daemon=True,
        )
        self._reader.start()

        response = self._receive(timeout, phase="SDK initialization")
        if response.get("status") != "ready":
            error_type = response.get("error_type")
            if not isinstance(error_type, str):
                error_type = "unknown"
            print(f"Azure Speech SDK startup failed ({error_type})", flush=True)
            self.close()
            raise VoiceProcessError(f"Azure Speech SDK startup failed ({error_type})")

        if os.environ.get("VOICE_DIAGNOSTICS") == "1":
            elapsed = time.perf_counter() - started_at
            print(f"Azure Speech worker process start: {elapsed:.2f}秒", flush=True)
            timings = response.get("timings")
            if isinstance(timings, dict):
                _log_timing(timings, "sdk_import_seconds", "SDK import")
                _log_timing(timings, "speech_config_seconds", "SpeechConfig init")

    def _read_responses(self) -> None:
        stdout = self.process.stdout
        if stdout is None:
            self._responses.put(None)
            return
        try:
            for line in stdout:
                self._responses.put(line)
        finally:
            self._responses.put(None)

    def _receive(
        self,
        timeout: float,
        *,
        phase: str = "Azure Speech response",
    ) -> dict[str, object]:
        try:
            line = self._responses.get(timeout=timeout)
        except queue.Empty as error:
            self.close(force=True)
            raise VoiceProcessTimeout(f"Azure Speech timed out during {phase}") from error
        if line is None:
            self.close()
            raise VoiceProcessError("Azure Speech worker exited without a response")
        try:
            response = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            self.close()
            raise VoiceProcessError(
                "Azure Speech worker returned invalid UTF-8 JSON"
            ) from error
        if not isinstance(response, dict):
            self.close()
            raise VoiceProcessError("Azure Speech worker returned an invalid response")
        return response

    def request(
        self,
        payload: dict[str, object],
        timeout: float,
    ) -> dict[str, object]:
        if not math.isfinite(timeout) or timeout <= 0:
            raise VoiceProcessTimeout("音声処理が設定した時間制限内に完了しませんでした")

        with self._request_lock:
            if self.process.poll() is not None or self.process.stdin is None:
                raise VoiceProcessError("Azure Speech worker is no longer running")
            try:
                encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n"
                self.process.stdin.write(encoded)
                self.process.stdin.flush()
            except OSError as error:
                self.close()
                raise VoiceProcessError("Azure Speech worker request failed") from error

            deadline = time.monotonic() + timeout
            phase = "worker setup"
            phase_rank = 0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.close(force=True)
                    raise VoiceProcessTimeout(f"Azure Speech timed out during {phase}")
                response = self._receive(remaining, phase=phase)
                if response.get("event") != "progress":
                    return response

                stage = response.get("stage")
                seconds = response.get("seconds")
                if not isinstance(stage, str):
                    continue
                ranks = {
                    "stt_recognizer_init": 1,
                    "stt_connection_open_started": 2,
                    "stt_connection_established": 3,
                    "stt_recognition_started": 4,
                    "stt_speech_detected": 4,
                    "stt_recognition_completed": 5,
                    "tts_synthesizer_init": 1,
                    "tts_connection_open_started": 2,
                    "tts_connection_established": 3,
                    "tts_synthesis_started": 4,
                    "tts_playback_completed": 5,
                }
                rank = ranks.get(stage, 0)
                if rank >= phase_rank:
                    phase_rank = rank
                    if stage.startswith("tts_"):
                        if rank <= 1:
                            phase = "TTS synthesizer setup"
                        elif rank <= 2:
                            phase = "TTS connection/authentication"
                        else:
                            phase = "TTS synthesis/playback"
                    else:
                        if rank <= 1:
                            phase = "STT recognizer setup"
                        elif rank <= 2:
                            phase = "STT connection/authentication"
                        else:
                            phase = "STT recognition"
                if stage == "stt_recognition_started":
                    print(
                        ">>> 【発話タイミング】マイク待受開始。今お話しください。",
                        flush=True,
                    )
                if os.environ.get("VOICE_DIAGNOSTICS") == "1":
                    if isinstance(seconds, (int, float)) and seconds > 0:
                        print(f"Azure Speech phase {stage}: {seconds:.2f}秒", flush=True)
                    else:
                        print(f"Azure Speech phase: {stage}", flush=True)

    def close(self, *, force: bool = False) -> None:
        if self.process.poll() is None:
            if force:
                self.process.kill()
                try:
                    self.process.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    pass
            else:
                if self.process.stdin is not None:
                    try:
                        self.process.stdin.close()
                    except OSError:
                        pass
                try:
                    self.process.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
        if self._reader is not threading.current_thread():
            self._reader.join(timeout=0.05 if force else 0.5)
        for stream in (self.process.stdin, self.process.stdout):
            if stream is not None and not stream.closed:
                try:
                    stream.close()
                except OSError:
                    pass


def _get_worker(timeout: float) -> _AzureSdkWorker:
    global _WORKER
    with _WORKER_LOCK:
        if _WORKER is not None and _WORKER.process.poll() is None:
            return _WORKER
        _WORKER = _AzureSdkWorker(timeout)
        return _WORKER


def close() -> None:
    global _WORKER
    with _WORKER_LOCK:
        worker = _WORKER
        _WORKER = None
    if worker is not None:
        worker.close()


atexit.register(close)


def _sanitize_text(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    text = raw.strip()
    key = os.environ.get("AZURE_SPEECH_KEY", "").strip()
    if key:
        text = text.replace(key, "[REDACTED]")
    return text


def _raise_for_error_status(result: dict[str, object], *, operation: str) -> None:
    status = result.get("status")
    details = _sanitize_text(result.get("error_details", ""))
    detail_suffix = f" ({details})" if details else ""
    if status == "canceled":
        reason = result.get("reason")
        if not isinstance(reason, str):
            reason = "unknown"
        error_code = result.get("error_code")
        if not isinstance(error_code, str):
            error_code = "unknown"
        print(
            f"Azure Speech {operation} canceled (reason={reason}, error_code={error_code}){detail_suffix}",
            flush=True,
        )
        raise VoiceProcessError(
            f"Azure Speech {operation} canceled ({reason}/{error_code}){detail_suffix}"
        )
    if status == "authentication_error":
        error_code = result.get("error_code")
        if not isinstance(error_code, str):
            error_code = "unknown"
        print(f"Azure Speech authentication failed ({error_code}){detail_suffix}", flush=True)
        raise VoiceProcessError(
            f"Azure Speech authentication failed ({error_code}){detail_suffix}"
        )
    if status == "communication_error":
        error_code = result.get("error_code")
        if not isinstance(error_code, str):
            error_code = "unknown"
        print(f"Azure Speech communication failed ({error_code}){detail_suffix}", flush=True)
        raise VoiceProcessError(
            f"Azure Speech communication failed ({error_code}){detail_suffix}"
        )
    if status == "error":
        error_type = result.get("error_type")
        if not isinstance(error_type, str):
            error_type = "unknown"
        print(f"Azure Speech request failed ({error_type})", flush=True)
        raise VoiceProcessError(f"Azure Speech {operation} failed ({error_type})")
    print("Azure Speech response: invalid status or payload", flush=True)
    raise VoiceProcessError("Azure Speech returned an invalid status or payload")


def _parse_tts_response(result: dict[str, object]) -> None:
    if not isinstance(result, dict) or not isinstance(result.get("status"), str):
        raise VoiceProcessError("Azure Speech returned an invalid response shape")

    status = result["status"]
    if status == "synthesized" and result.get("playback_completed") is True:
        if os.environ.get("VOICE_DIAGNOSTICS") == "1":
            print(
                f"Azure TTS完了: voice={result.get('voice_name')} "
                f"call={result.get('call_index')} "
                f"reused={result.get('synthesizer_reused')}",
                flush=True,
            )
            timings = result.get("timings")
            if isinstance(timings, dict):
                _log_timing(timings, "synthesizer_init_seconds", "TTS synthesizer init")
                _log_timing(timings, "connection_open_seconds", "TTS connection open")
                _log_timing(timings, "synthesis_first_byte_seconds", "TTS first byte")
                _log_timing(timings, "synthesis_finish_seconds", "TTS synthesis finish")
                _log_timing(timings, "sdk_call_seconds", "TTS SDK call")
                _log_timing(timings, "audio_duration_seconds", "TTS audio duration")
                _log_timing(timings, "playback_wait_seconds", "TTS playback wait")
                _log_timing(timings, "post_playback_guard_seconds", "TTS post-playback guard")
                _log_timing(timings, "total_seconds", "TTS total")
        return
    if status == "synthesized":
        raise VoiceProcessError("Azure TTS playback completion was not confirmed")
    _raise_for_error_status(result, operation="synthesis")


def _parse_stt_response(result: dict[str, object], *, free_text: bool = False) -> tuple[str, bool]:
    if not isinstance(result, dict) or not isinstance(result.get("status"), str):
        raise VoiceProcessError("Azure Speech returned an invalid response shape")

    if os.environ.get("VOICE_DIAGNOSTICS") == "1":
        print(
            f"Azure STT呼出: call={result.get('call_index')} "
            f"reused={result.get('recognizer_reused')} "
            f"phrases={result.get('phrase_count')} weight={result.get('phrase_weight')}",
            flush=True,
        )
        timings = result.get("timings")
        if isinstance(timings, dict):
            _log_timing(timings, "recognizer_init_seconds", "STT recognizer init")
            _log_timing(timings, "connection_open_seconds", "STT connection open")
            _log_timing(timings, "phrase_setup_seconds", "STT phrase setup")
            _log_timing(timings, "recognition_seconds", "STT recognition")
            _log_timing(timings, "total_seconds", "STT total")

    status = result["status"]
    if status == "recognized" and isinstance(result.get("text"), str):
        truncated = result.get("truncated_suspected") is True
        candidates = result.get("candidates")
        raw_conf = result.get("confidence")
        if (
            (isinstance(raw_conf, bool) or not isinstance(raw_conf, (int, float)) or not math.isfinite(raw_conf))
            and isinstance(candidates, list)
            and candidates
            and isinstance(candidates[0], dict)
        ):
            raw_conf = candidates[0].get("confidence")
        top_conf = (
            float(raw_conf)
            if not isinstance(raw_conf, bool)
            and isinstance(raw_conf, (int, float))
            and math.isfinite(raw_conf)
            else None
        )
        raw_snr = result.get("snr")
        snr_val = (
            float(raw_snr)
            if not isinstance(raw_snr, bool)
            and isinstance(raw_snr, (int, float))
            and math.isfinite(raw_snr)
            else None
        )
        if os.environ.get("VOICE_DIAGNOSTICS") == "1":
            snr_str = f"{snr_val:.1f}dB" if snr_val is not None else "n/a"
            conf_str = f"{top_conf:.3f}" if top_conf is not None else "n/a"
            print(
                f"Azure Speech result: recognized (truncated_suspected={truncated}, "
                f"confidence={conf_str}, snr={snr_str})",
                flush=True,
            )
            if isinstance(candidates, list) and candidates:
                for index, candidate in enumerate(candidates, start=1):
                    if not isinstance(candidate, dict):
                        continue
                    cand_text = candidate.get("text")
                    confidence = candidate.get("confidence")
                    if not isinstance(cand_text, str):
                        continue
                    conf_text = (
                        f"{confidence:.3f}"
                        if isinstance(confidence, (int, float))
                        and not isinstance(confidence, bool)
                        else "n/a"
                    )
                    print(
                        f"Azure NBest {index}: {cand_text} (confidence={conf_text})",
                        flush=True,
                    )
        if _noise_guard_enabled():
            min_conf = _min_text_confidence() if free_text else _min_confidence()
            if top_conf is not None and top_conf < min_conf:
                print(
                    f"Azure Speech noise guard: rejected low confidence ({top_conf:.3f} < {min_conf:.3f})",
                    flush=True,
                )
                return "", False
            min_snr = _min_snr_db()
            if min_snr is not None and snr_val is not None and snr_val < min_snr:
                print(
                    f"Azure Speech noise guard: rejected low SNR ({snr_val:.1f}dB < {min_snr:.1f}dB)",
                    flush=True,
                )
                return "", False
        return result["text"].strip(), truncated

    if status == "no_match":
        print(
            f"Azure Speech recognition failed: no match "
            f"(reason={result.get('no_match_reason', 'unknown')})",
            flush=True,
        )
        return "", False

    _raise_for_error_status(result, operation="recognition")
    return "", False


def _speak(text: str, deadline: float | None = None) -> None:
    _require_credentials()
    tts_timeout = _tts_timeout_seconds()
    init_timeout = min(
        tts_timeout,
        _remaining(deadline) if deadline is not None else _MAX_TIMEOUT_SECONDS,
    )
    voice_name = (
        os.environ.get("AZURE_SPEECH_TTS_VOICE", _DEFAULT_TTS_VOICE).strip()
        or _DEFAULT_TTS_VOICE
    )
    started_at = time.perf_counter()
    try:
        worker = _get_worker(init_timeout)
        timeout = min(
            tts_timeout,
            _remaining(deadline) if deadline is not None else _MAX_TIMEOUT_SECONDS,
        )
        response = worker.request(
            {
                "action": "speak",
                "text": text,
                "voice_name": voice_name,
            },
            timeout,
        )
    except VoiceProcessTimeout as error:
        print("Azure TTS process timed out", flush=True)
        raise VoiceProcessTimeout("Azure TTS process timed out") from error
    finally:
        if os.environ.get("VOICE_DIAGNOSTICS") == "1":
            print(
                f"音声処理時間 Azure TTS全体: {time.perf_counter() - started_at:.2f}秒",
                flush=True,
            )
    _parse_tts_response(response)


def _recognize_mic(
    deadline: float,
    phrases: list[str] | None = None,
    *,
    free_text: bool = False,
) -> tuple[str, bool]:
    _require_credentials()
    weight = _phrase_weight()
    started_at = time.perf_counter()
    try:
        worker = _get_worker(_remaining(deadline))
        timeout = _remaining(deadline)
        response = worker.request(
            {
                "action": "recognize_mic",
                "phrases": phrases or [],
                "phrase_weight": weight,
            },
            timeout,
        )
    except VoiceProcessTimeout as error:
        print("Azure STT process timed out", flush=True)
        raise VoiceProcessTimeout("Azure STT process timed out") from error
    finally:
        if os.environ.get("VOICE_DIAGNOSTICS") == "1":
            print(
                f"音声処理時間 Azure STT全体: {time.perf_counter() - started_at:.2f}秒",
                flush=True,
            )
    return _parse_stt_response(response, free_text=free_text)


def speak(text: str) -> None:
    if not isinstance(text, str) or not text.strip():
        raise ValueError("音声案内の文が空です")
    with _AUDIO_LOCK:
        _speak(text)


def _normalize_choice(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold().strip()
    return "".join(
        character
        for character in text
        if not character.isspace() and character not in "、,。.!?！？「」『』"
    )


def _build_size_aliases(stems: tuple[str, ...]) -> frozenset[str]:
    suffixes = ("", "サイズ", "さいず")
    endings = (
        "",
        "で",
        "です",
        "お願いします",
        "でお願いします",
        "にして",
        "にしてください",
        "にします",
    )
    return frozenset(
        _normalize_choice(f"{stem}{suffix}{ending}")
        for stem in stems
        for suffix in suffixes
        for ending in endings
    )


_CANCEL_ALIASES = frozenset(
    _normalize_choice(phrase)
    for phrase in (
        "やめる",
        "やめます",
        "やめて",
        "やめてください",
        "止める",
        "止めます",
        "止めて",
        "止めてください",
        "キャンセル",
        "キャンセルします",
        "キャンセルで",
        "キャンセルです",
        "キャンセルしてください",
        "キャンセルお願いします",
        "中止",
        "中止します",
        "中止してください",
    )
)

_CHOICE_ALIASES: dict[str, frozenset[str]] = {
    "s": _build_size_aliases(("s", "えす", "エス")),
    "m": _build_size_aliases(("m", "えむ", "エム")),
    "l": _build_size_aliases(("l", "える", "エル")),
    "動かして": frozenset(
        _normalize_choice(phrase)
        for phrase in (
            "動かして",
            "うごかして",
            "動かしてください",
            "うごかしてください",
            "動かして下さい",
            "うごかして下さい",
            "動かしてお願いします",
            "うごかしてお願いします",
        )
    ),
    "やめる": _CANCEL_ALIASES,
    "キャンセル": _CANCEL_ALIASES,
    "掛ける": frozenset(
        _normalize_choice(phrase)
        for phrase in (
            "掛ける",
            "かける",
            "掛けたい",
            "かけたい",
            "掛けたいです",
            "かけたいです",
            "掛けます",
            "かけます",
            "服を掛ける",
            "服をかける",
            "服を掛けたい",
            "服をかけたい",
            "服を掛けたいです",
            "服をかけたいです",
        )
    ),
    "終わり": frozenset(
        _normalize_choice(phrase)
        for phrase in (
            "終わり",
            "おわり",
            "終わります",
            "おわります",
            "終了",
            "終了します",
            "終了してください",
        )
    ),
    "はい": frozenset(
        _normalize_choice(phrase)
        for phrase in (
            "はい",
            "はいです",
            "はいお願いします",
        )
    ),
    "いいえ": frozenset(
        _normalize_choice(phrase)
        for phrase in (
            "いいえ",
            "いいえです",
            "違います",
            "ちがいます",
        )
    ),
    "預けたい": frozenset(
        _normalize_choice(phrase)
        for phrase in (
            "預けたい",
            "預けたいです",
            "服を預けたい",
            "服を預けたいです",
            "預ける",
            "預けます",
            "お預け",
            "お預けしたい",
            "お預けしたいです",
            "お預けします",
            "預けお願いします",
        )
    ),
    "返して": frozenset(
        _normalize_choice(phrase)
        for phrase in (
            "返して",
            "返してください",
            "返して下さい",
            "受け取り",
            "受け取りたい",
            "受け取りたいです",
            "受け取る",
            "受け取ります",
            "お受け取り",
            "お受け取りしたい",
            "お受け取りしたいです",
            "取り出したい",
            "取り出して",
        )
    ),
    "顔": frozenset(
        _normalize_choice(phrase)
        for phrase in (
            "顔",
            "顔で",
            "顔です",
            "顔お願いします",
            "顔でお願いします",
            "顔認証",
            "顔認証で",
        )
    ),
    "名前": frozenset(
        _normalize_choice(phrase)
        for phrase in (
            "名前",
            "名前で",
            "名前です",
            "名前お願いします",
            "名前でお願いします",
            "お名前",
            "お名前で",
        )
    ),
    "サイズ": frozenset(
        _normalize_choice(phrase)
        for phrase in (
            "サイズ",
            "サイズで",
            "サイズです",
            "サイズでお願いします",
            "服のサイズ",
        )
    ),
    "センチ": frozenset(
        _normalize_choice(phrase)
        for phrase in (
            "センチ",
            "センチで",
            "センチです",
            "センチでお願いします",
            "数値",
            "数値で",
        )
    ),
    "登録した人": frozenset(
        _normalize_choice(phrase)
        for phrase in (
            "登録した人",
            "登録した人で",
            "登録済み",
            "登録済みの人",
            "登録の人",
        )
    ),
    "カメラ": frozenset(
        _normalize_choice(phrase)
        for phrase in (
            "カメラ",
            "カメラで",
            "カメラです",
            "カメラでお願いします",
            "カメラ測定",
        )
    ),
}


def _match_choice(text: str, choices: list[str]) -> str | None:
    normalized = _normalize_choice(text)
    if not normalized:
        return None

    direct_matches = [
        choice
        for choice in choices
        if (
            (candidate := _normalize_choice(choice)) == normalized
            or (
                len(candidate) >= 2
                and len(normalized) == len(candidate) * 2
                and candidate * 2 == normalized
            )
        )
    ]
    if direct_matches:
        return direct_matches[0] if len(direct_matches) == 1 else None

    alias_matches = [
        choice
        for choice in choices
        if normalized in _CHOICE_ALIASES.get(_normalize_choice(choice), ())
    ]
    return alias_matches[0] if len(alias_matches) == 1 else None


def _play_ready_beep() -> None:
    if os.environ.get("VOICE_READY_BEEP", "0").strip() != "1":
        return
    try:
        import winsound

        winsound.Beep(880, 120)
    except (ImportError, RuntimeError):
        pass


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

    last_text = ""
    started_at = time.perf_counter()
    try:
        timeout_sec = _timeout_seconds()
        reserve = min(_TIMEOUT_CLEANUP_RESERVE_SEC, timeout_sec * 0.15)
        with _AUDIO_LOCK:
            _get_worker(_MAX_TIMEOUT_SECONDS)
            # 問いかけの読み上げは答える時間に数えない。
            # 読み上げ完了時点から timeout_sec を数える。
            _speak(prompt)
            deadline = time.monotonic() + timeout_sec - reserve

            for attempt in range(_MAX_ATTEMPTS):
                _play_ready_beep()
                if choices is None:
                    text, truncated = _recognize_mic(deadline, phrases=None, free_text=True)
                else:
                    text, truncated = _recognize_mic(deadline, phrases=choices)
                if text:
                    last_text = text

                if not truncated and text and choices is None:
                    if os.environ.get("VOICE_DIAGNOSTICS") == "1":
                        print(
                            f"音声処理時間 合計: {time.perf_counter() - started_at:.2f}秒",
                            flush=True,
                        )
                    return {"ok": True, "text": text}

                if not truncated and text and choices is not None:
                    choice = _match_choice(text, choices)
                    if choice is not None:
                        if os.environ.get("VOICE_DIAGNOSTICS") == "1":
                            print(
                                f"音声処理時間 合計: {time.perf_counter() - started_at:.2f}秒",
                                flush=True,
                            )
                        return {"ok": True, "choice": choice, "text": text}

                if attempt + 1 < _MAX_ATTEMPTS:
                    if deadline - time.monotonic() < _MIN_RETRY_REMAINING_SEC:
                        break
                    # 再案内の読み上げ中も答える時間は進めない。
                    retry_started_at = time.monotonic()
                    _speak(_RETRY_PROMPT)
                    deadline += time.monotonic() - retry_started_at

        if os.environ.get("VOICE_DIAGNOSTICS") == "1":
            print(
                f"音声処理時間 合計: {time.perf_counter() - started_at:.2f}秒",
                flush=True,
            )
        result: dict[str, object] = {
            "ok": False,
            "message": "音声を確認できませんでした。操作を中断してください",
        }
        if last_text:
            result["text"] = last_text
        return result
    except (VoiceProcessError, OSError, ValueError) as error:
        if os.environ.get("VOICE_DIAGNOSTICS") == "1":
            print(
                f"音声処理時間 合計: {time.perf_counter() - started_at:.2f}秒",
                flush=True,
            )
        result = {"ok": False, "message": f"音声処理に失敗しました: {error}"}
        if last_text:
            result["text"] = last_text
        return result


def listen(prompt: str, choices: list[str]) -> dict[str, object]:
    if not isinstance(choices, list):
        raise ValueError("choices は文字列のリストにしてください")
    return _listen(prompt, list(choices))


def listen_text(prompt: str) -> dict[str, object]:
    return _listen(prompt, None)
