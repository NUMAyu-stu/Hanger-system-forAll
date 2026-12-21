from __future__ import annotations

import argparse
from collections.abc import Mapping
import json
import math
import os
import re
import sys
import threading
import time

_OUTPUT_LOCK = threading.Lock()
_DEFAULT_TTS_VOICE = "ja-JP-NanamiNeural"
_DEFAULT_POST_PLAYBACK_GUARD_SECONDS = 0.5
_DEFAULT_INITIAL_SILENCE_MS = 5000
_DIAGNOSTIC_INITIAL_SILENCE_MS = 10000
_DEFAULT_SEGMENTATION_SILENCE_MS = 800
_DEFAULT_MAX_UTTERANCE_SECONDS = 8.0
_COMMUNICATION_ERROR_CODES = {
    "ConnectionFailure",
    "ServiceTimeout",
    "ServiceUnavailable",
}


def _validated_int_env(
    name: str,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    raw = os.environ.get(name)
    value = default if raw is None or not raw.strip() else int(raw)
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


def _post_playback_guard_seconds() -> float:
    raw = os.environ.get(
        "VOICE_TTS_POST_PLAYBACK_GUARD_SEC",
        str(_DEFAULT_POST_PLAYBACK_GUARD_SECONDS),
    )
    value = float(raw)
    if not math.isfinite(value) or not 0.0 <= value <= 2.0:
        raise ValueError(
            "VOICE_TTS_POST_PLAYBACK_GUARD_SEC must be between 0 and 2 seconds"
        )
    return value


def _sanitize_error_details(raw: object) -> str:
    if raw is None:
        return ""
    text = str(raw).strip()
    if not text:
        return ""
    key = os.environ.get("AZURE_SPEECH_KEY", "").strip()
    if key:
        text = text.replace(key, "[REDACTED]")
    text = re.sub(
        r"(?i)(ocp-apim-subscription-key|subscription(?:_?key)?|authorization|bearer)\s*[:=]\s*[^\s,;\"']+",
        r"\1=[REDACTED]",
        text,
    )
    text = " ".join(text.split())
    return text[:300]


def _classify_cancellation(details) -> dict[str, str]:
    reason_value = getattr(details, "reason", None)
    error_code_value = getattr(details, "error_code", None)
    reason = getattr(reason_value, "name", "unknown")
    error_code = getattr(error_code_value, "name", "unknown")
    error_details = _sanitize_error_details(getattr(details, "error_details", ""))
    if reason == "Error" and error_code == "AuthenticationFailure":
        status = "authentication_error"
    elif reason == "Error" and error_code in _COMMUNICATION_ERROR_CODES:
        status = "communication_error"
    else:
        status = "canceled"
    return {
        "status": status,
        "reason": reason,
        "error_code": error_code,
        "error_details": error_details,
    }


def _property_ms_to_seconds(result, speechsdk, property_name: str) -> float | None:
    property_id = getattr(getattr(speechsdk, "PropertyId", None), property_name, None)
    if property_id is None:
        return None
    properties = getattr(result, "properties", None)
    if properties is None:
        return None
    try:
        raw = properties.get(property_id)
    except (AttributeError, KeyError, TypeError):
        return None
    if raw is None or isinstance(raw, bool):
        return None
    try:
        ms = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(ms) or ms < 0.0:
        return None
    return ms / 1000.0


def _audio_duration_seconds(result) -> float:
    duration = getattr(result, "audio_duration", None)
    if duration is None:
        return 0.0
    if hasattr(duration, "total_seconds"):
        seconds = duration.total_seconds()
    elif isinstance(duration, (int, float)) and not isinstance(duration, bool):
        seconds = float(duration)
    else:
        return 0.0
    if not math.isfinite(seconds) or seconds < 0.0:
        return 0.0
    return seconds


def _recognition_duration_seconds(result) -> float:
    ticks = getattr(result, "duration", None)
    if isinstance(ticks, bool) or not isinstance(ticks, (int, float)):
        return 0.0
    seconds = float(ticks) / 10_000_000.0
    if not math.isfinite(seconds) or seconds < 0.0:
        return 0.0
    return seconds


def _detailed_metrics(
    result, speechsdk
) -> tuple[list[dict[str, object]], str, float | None, float | None]:
    property_id = getattr(
        getattr(speechsdk, "PropertyId", None),
        "SpeechServiceResponse_JsonResult",
        None,
    )
    if property_id is None:
        return [], "unavailable", None, None
    try:
        detailed_json = result.properties.get(property_id)
    except (AttributeError, KeyError, TypeError):
        return [], "unavailable", None, None
    if not detailed_json:
        return [], "unavailable", None, None

    try:
        payload = json.loads(detailed_json)
    except (TypeError, json.JSONDecodeError):
        return [], "invalid_json", None, None

    snr = payload.get("SNR") if isinstance(payload, dict) else None
    if isinstance(snr, bool) or not isinstance(snr, (int, float)) or not math.isfinite(snr):
        snr_val: float | None = None
    else:
        snr_val = float(snr)

    nbest = payload.get("NBest") if isinstance(payload, dict) else None
    if not isinstance(nbest, list):
        return [], "unavailable", snr_val, None

    candidates = []
    for candidate in nbest:
        if not isinstance(candidate, dict):
            continue
        text = candidate.get("Display")
        confidence = candidate.get("Confidence")
        if not isinstance(text, str):
            continue
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
            confidence = None
        elif not math.isfinite(confidence):
            confidence = None
        else:
            confidence = float(confidence)
        candidates.append({"text": text, "confidence": confidence})
    top_confidence = candidates[0]["confidence"] if candidates else None
    return candidates, "available", snr_val, top_confidence


def _detailed_candidates(result, speechsdk) -> tuple[list[dict[str, object]], str]:
    candidates, status, _snr, _conf = _detailed_metrics(result, speechsdk)
    return candidates, status


def _max_utterance_seconds() -> float:
    raw = os.environ.get(
        "VOICE_MAX_UTTERANCE_SEC",
        str(_DEFAULT_MAX_UTTERANCE_SECONDS),
    )
    value = float(raw)
    if not math.isfinite(value) or not 1.0 <= value <= 15.0:
        raise ValueError("VOICE_MAX_UTTERANCE_SEC must be between 1 and 15 seconds")
    return value


def _make_speech_config(speechsdk):
    key = os.environ.get("AZURE_SPEECH_KEY", "").strip()
    region = os.environ.get("AZURE_SPEECH_REGION", "").strip()
    if not key or not region:
        raise RuntimeError("Azure Speech credentials are not configured")

    initial_silence_default = (
        _DIAGNOSTIC_INITIAL_SILENCE_MS
        if os.environ.get("VOICE_DIAGNOSTIC_MODE") == "1"
        else _DEFAULT_INITIAL_SILENCE_MS
    )
    initial_silence_ms = _validated_int_env(
        "AZURE_SPEECH_INITIAL_SILENCE_MS",
        initial_silence_default,
        1000,
        15000,
    )
    segmentation_silence_ms = _validated_int_env(
        "AZURE_SPEECH_SEGMENTATION_SILENCE_MS",
        _DEFAULT_SEGMENTATION_SILENCE_MS,
        100,
        5000,
    )
    raw_max_segment = os.environ.get("AZURE_SPEECH_MAX_SEGMENT_MS", "").strip()
    max_segment_ms = None
    if raw_max_segment:
        max_segment_ms = _validated_int_env(
            "AZURE_SPEECH_MAX_SEGMENT_MS",
            20000,
            20000,
            70000,
        )

    config = speechsdk.SpeechConfig(subscription=key, region=region)
    config.speech_recognition_language = "ja-JP"
    config.speech_synthesis_voice_name = (
        os.environ.get("AZURE_SPEECH_TTS_VOICE", _DEFAULT_TTS_VOICE).strip()
        or _DEFAULT_TTS_VOICE
    )
    config.output_format = speechsdk.OutputFormat.Detailed

    property_id = getattr(speechsdk, "PropertyId", None)
    if property_id is not None:
        if hasattr(property_id, "SpeechServiceConnection_InitialSilenceTimeoutMs"):
            config.set_property(
                property_id.SpeechServiceConnection_InitialSilenceTimeoutMs,
                str(initial_silence_ms),
            )
        if hasattr(property_id, "Speech_SegmentationSilenceTimeoutMs"):
            config.set_property(
                property_id.Speech_SegmentationSilenceTimeoutMs,
                str(segmentation_silence_ms),
            )
        if max_segment_ms is not None and hasattr(
            property_id, "Speech_SegmentationMaximumTimeMs"
        ):
            config.set_property(
                property_id.Speech_SegmentationMaximumTimeMs,
                str(max_segment_ms),
            )
        if hasattr(property_id, "SpeechServiceResponse_RequestSnr"):
            config.set_property(
                property_id.SpeechServiceResponse_RequestSnr,
                "true",
            )
    return config


def _audio_input_config(speechsdk):
    audio_module = getattr(speechsdk, "audio", speechsdk)
    audio_cls = getattr(audio_module, "AudioConfig", None)
    if audio_cls is None:
        raise RuntimeError("AudioConfig is not available in Speech SDK")
    mic_device = os.environ.get("AZURE_SPEECH_MIC_DEVICE", "").strip()
    if mic_device:
        return audio_cls(device_name=mic_device)
    return audio_cls(use_default_microphone=True)


def _audio_output_config(speechsdk):
    audio_module = getattr(speechsdk, "audio", speechsdk)
    audio_output_cls = getattr(audio_module, "AudioOutputConfig", None)
    if audio_output_cls is None:
        raise RuntimeError("AudioOutputConfig is not available in Speech SDK")
    speaker_device = os.environ.get("AZURE_SPEECH_SPEAKER_DEVICE", "").strip()
    if speaker_device:
        return audio_output_cls(device_name=speaker_device)
    return audio_output_cls(use_default_speaker=True)


class _PersistentRecognizer:
    def __init__(self) -> None:
        self._recognizer = None
        self._call_count = 0
        self._on_session_started = None
        self._on_speech_detected = None
        self._has_session_started_signal = False

    def reset(self) -> None:
        self._recognizer = None
        self._on_session_started = None
        self._on_speech_detected = None
        self._has_session_started_signal = False

    @property
    def has_session_started_signal(self) -> bool:
        return self._has_session_started_signal

    def set_session_started_callback(self, callback) -> None:
        self._on_session_started = callback

    def set_speech_detected_callback(self, callback) -> None:
        self._on_speech_detected = callback

    def _connect_events(self, recognizer) -> None:
        self._has_session_started_signal = False
        started_signal = getattr(recognizer, "session_started", None)
        if started_signal is not None and hasattr(started_signal, "connect"):
            def _handle_started(_evt) -> None:
                cb = self._on_session_started
                if cb is not None:
                    cb()

            started_signal.connect(_handle_started)
            self._has_session_started_signal = True
        speech_signal = getattr(recognizer, "speech_start_detected", None)
        if speech_signal is not None and hasattr(speech_signal, "connect"):
            def _handle_speech(_evt) -> None:
                cb = self._on_speech_detected
                if cb is not None:
                    cb()

            speech_signal.connect(_handle_speech)

    def get_or_create(
        self,
        speechsdk,
        speech_config,
        *,
        progress=None,
    ) -> tuple[object, int, bool, float, float]:
        if self._recognizer is None:
            init_started = time.perf_counter()
            if progress is not None:
                progress("stt_recognizer_init", 0.0)
            audio_input = _audio_input_config(speechsdk)
            recognizer = speechsdk.SpeechRecognizer(
                speech_config=speech_config,
                audio_config=audio_input,
            )
            self._connect_events(recognizer)
            init_seconds = time.perf_counter() - init_started

            conn_seconds = 0.0
            connection_cls = getattr(speechsdk, "Connection", None)
            if connection_cls is not None and hasattr(connection_cls, "from_recognizer"):
                conn_started = time.perf_counter()
                if progress is not None:
                    progress("stt_connection_open_started", 0.0)
                connection = connection_cls.from_recognizer(recognizer)
                connection.open(False)
                conn_seconds = time.perf_counter() - conn_started
                if progress is not None:
                    progress("stt_connection_established", conn_seconds)

            self._recognizer = recognizer
            reused = False
        else:
            init_seconds = 0.0
            conn_seconds = 0.0
            reused = True

        self._call_count += 1
        return self._recognizer, self._call_count, reused, init_seconds, conn_seconds


class _PersistentSynthesizer:
    def __init__(self) -> None:
        self._synthesizer = None
        self._voice_name: str | None = None
        self._call_count = 0
        self.state: dict[str, object] = {}

    def reset(self) -> None:
        self._synthesizer = None
        self._voice_name = None
        self.state.clear()

    def _connect_events(self, synthesizer) -> None:
        started_signal = getattr(synthesizer, "synthesis_started", None)
        if started_signal is not None and hasattr(started_signal, "connect"):
            started_signal.connect(
                lambda _evt: self.state.update(started_at=time.perf_counter())
            )
        completed_signal = getattr(synthesizer, "synthesis_completed", None)
        if completed_signal is not None and hasattr(completed_signal, "connect"):
            completed_signal.connect(
                lambda _evt: self.state.update(
                    completed_at=time.perf_counter(),
                    completed=True,
                )
            )
        canceled_signal = getattr(synthesizer, "synthesis_canceled", None)
        if canceled_signal is not None and hasattr(canceled_signal, "connect"):
            canceled_signal.connect(
                lambda _evt: self.state.update(canceled=True)
            )

    def get_or_create(
        self,
        speechsdk,
        speech_config,
        voice_name: str,
        *,
        progress=None,
    ) -> tuple[object, int, bool, float, float]:
        if self._synthesizer is None or self._voice_name != voice_name:
            init_started = time.perf_counter()
            if progress is not None:
                progress("tts_synthesizer_init", 0.0)
            speech_config.speech_synthesis_voice_name = voice_name
            audio_output = _audio_output_config(speechsdk)
            synthesizer = speechsdk.SpeechSynthesizer(
                speech_config=speech_config,
                audio_config=audio_output,
            )
            self._connect_events(synthesizer)
            init_seconds = time.perf_counter() - init_started

            conn_seconds = 0.0
            connection_cls = getattr(speechsdk, "Connection", None)
            if connection_cls is not None and hasattr(
                connection_cls, "from_speech_synthesizer"
            ):
                conn_started = time.perf_counter()
                if progress is not None:
                    progress("tts_connection_open_started", 0.0)
                connection = connection_cls.from_speech_synthesizer(synthesizer)
                connection.open(True)
                conn_seconds = time.perf_counter() - conn_started
                if progress is not None:
                    progress("tts_connection_established", conn_seconds)

            self._synthesizer = synthesizer
            self._voice_name = voice_name
            reused = False
        else:
            init_seconds = 0.0
            conn_seconds = 0.0
            reused = True

        self._call_count += 1
        self.state.clear()
        return self._synthesizer, self._call_count, reused, init_seconds, conn_seconds


def _recognize_mic(
    phrases: list[str],
    phrase_weight: float,
    *,
    speechsdk=None,
    speech_config=None,
    recognizer_holder: _PersistentRecognizer | None = None,
    progress=None,
) -> dict[str, object]:
    if not isinstance(phrases, list) or any(
        not isinstance(phrase, str) or not phrase.strip() for phrase in phrases
    ):
        raise ValueError("phrase hints must be non-empty strings")
    if not math.isfinite(phrase_weight) or not 0.0 <= phrase_weight <= 2.0:
        raise ValueError("phrase weight must be between 0 and 2")

    if speechsdk is None:
        import azure.cognitiveservices.speech as speechsdk
    if speech_config is None:
        speech_config = _make_speech_config(speechsdk)
    if recognizer_holder is None:
        recognizer_holder = _PersistentRecognizer()

    max_utterance_seconds = _max_utterance_seconds()

    call_started = time.perf_counter()
    recognizer, call_index, reused, init_seconds, conn_seconds = (
        recognizer_holder.get_or_create(
            speechsdk,
            speech_config,
            progress=progress,
        )
    )

    phrase_started = time.perf_counter()
    phrase_list = speechsdk.PhraseListGrammar.from_recognizer(recognizer)
    phrase_list.clear()
    for phrase in phrases:
        phrase_list.addPhrase(phrase)
    if phrases:
        phrase_list.setWeight(phrase_weight)
    phrase_setup_seconds = time.perf_counter() - phrase_started

    recognition_started = time.perf_counter()
    started_notified = False
    speech_notified = False
    notify_lock = threading.Lock()

    def _notify_started() -> None:
        nonlocal started_notified
        with notify_lock:
            if started_notified:
                return
            started_notified = True
        if progress is not None:
            progress("stt_recognition_started", time.perf_counter() - recognition_started)

    def _notify_speech_detected() -> None:
        nonlocal speech_notified
        with notify_lock:
            if speech_notified:
                return
            speech_notified = True
        if progress is not None:
            progress("stt_speech_detected", time.perf_counter() - recognition_started)

    use_session_event = progress is not None and recognizer_holder.has_session_started_signal
    if use_session_event:
        recognizer_holder.set_session_started_callback(_notify_started)
    elif progress is not None:
        _notify_started()
    if progress is not None:
        recognizer_holder.set_speech_detected_callback(_notify_speech_detected)
    try:
        result = recognizer.recognize_once_async().get()
    except Exception:
        recognizer_holder.reset()
        raise
    finally:
        recognizer_holder.set_session_started_callback(None)
        recognizer_holder.set_speech_detected_callback(None)
    recognition_seconds = time.perf_counter() - recognition_started
    total_seconds = time.perf_counter() - call_started
    if progress is not None:
        progress("stt_recognition_completed", recognition_seconds)

    common = {
        "call_index": call_index,
        "recognizer_reused": reused,
        "phrase_count": len(phrases),
        "phrase_weight": phrase_weight,
        "timings": {
            "recognizer_init_seconds": init_seconds,
            "connection_open_seconds": conn_seconds,
            "phrase_setup_seconds": phrase_setup_seconds,
            "recognition_seconds": recognition_seconds,
            "total_seconds": total_seconds,
        },
    }

    if result.reason == speechsdk.ResultReason.RecognizedSpeech:
        candidates, detailed_status, snr, top_confidence = _detailed_metrics(result, speechsdk)
        audio_seconds = _recognition_duration_seconds(result)
        truncated_suspected = (
            audio_seconds > 0.0
            and audio_seconds >= max_utterance_seconds - 0.15
        )
        return {
            **common,
            "status": "recognized",
            "text": result.text.strip(),
            "candidates": candidates,
            "detailed_status": detailed_status,
            "snr": snr,
            "confidence": top_confidence,
            "audio_duration_seconds": audio_seconds,
            "truncated_suspected": truncated_suspected,
        }

    if result.reason == speechsdk.ResultReason.NoMatch:
        details = getattr(result, "no_match_details", None)
        if details is None and hasattr(speechsdk, "NoMatchDetails"):
            try:
                details = speechsdk.NoMatchDetails(result)
            except Exception:
                details = None
        no_match_reason = getattr(
            getattr(details, "reason", None),
            "name",
            "unknown",
        )
        return {
            **common,
            "status": "no_match",
            "no_match_reason": no_match_reason,
        }

    recognizer_holder.reset()
    if result.reason == speechsdk.ResultReason.Canceled:
        details = getattr(result, "cancellation_details", None)
        if details is None:
            details = speechsdk.CancellationDetails(result)
        return {
            **common,
            **_classify_cancellation(details),
        }

    raise RuntimeError("Azure Speech returned an unsupported result")


def _synthesize(
    text: str,
    voice_name: str = _DEFAULT_TTS_VOICE,
    *,
    speechsdk=None,
    speech_config=None,
    synthesizer_holder: _PersistentSynthesizer | None = None,
    progress=None,
    sleep_fn=time.sleep,
) -> dict[str, object]:
    if not isinstance(text, str) or not text.strip():
        raise ValueError("synthesis text must be a non-empty string")
    if not isinstance(voice_name, str) or not voice_name.strip():
        raise ValueError("voice_name must be a non-empty string")

    if speechsdk is None:
        import azure.cognitiveservices.speech as speechsdk
    if speech_config is None:
        speech_config = _make_speech_config(speechsdk)
    if synthesizer_holder is None:
        synthesizer_holder = _PersistentSynthesizer()

    call_started = time.perf_counter()
    synthesizer, call_index, reused, init_seconds, conn_seconds = (
        synthesizer_holder.get_or_create(
            speechsdk,
            speech_config,
            voice_name,
            progress=progress,
        )
    )

    synth_started = time.perf_counter()
    if progress is not None:
        progress("tts_synthesis_started", 0.0)
    try:
        result = synthesizer.speak_text_async(text).get()
    except Exception:
        synthesizer_holder.reset()
        raise
    sdk_call_seconds = time.perf_counter() - synth_started

    if result.reason == speechsdk.ResultReason.SynthesizingAudioCompleted:
        first_byte_seconds = _property_ms_to_seconds(
            result,
            speechsdk,
            "SpeechServiceResponse_SynthesisFirstByteLatencyMs",
        )
        finish_seconds = _property_ms_to_seconds(
            result,
            speechsdk,
            "SpeechServiceResponse_SynthesisFinishLatencyMs",
        )
        audio_duration_seconds = _audio_duration_seconds(result)

        if first_byte_seconds is not None:
            playback_start_offset = first_byte_seconds
        elif isinstance(synthesizer_holder.state.get("started_at"), float):
            playback_start_offset = max(
                0.0,
                float(synthesizer_holder.state["started_at"]) - synth_started,
            )
        else:
            playback_start_offset = 0.0

        expected_playback_end = (
            synth_started + playback_start_offset + audio_duration_seconds
        )
        playback_wait_seconds = max(0.0, expected_playback_end - time.perf_counter())
        guard_seconds = _post_playback_guard_seconds()
        total_wait = playback_wait_seconds + guard_seconds
        if total_wait > 0.0:
            sleep_fn(total_wait)

        total_seconds = time.perf_counter() - call_started
        if progress is not None:
            progress("tts_playback_completed", total_seconds)
        return {
            "status": "synthesized",
            "voice_name": voice_name,
            "call_index": call_index,
            "synthesizer_reused": reused,
            "playback_completed": True,
            "timings": {
                "synthesizer_init_seconds": init_seconds,
                "connection_open_seconds": conn_seconds,
                "synthesis_first_byte_seconds": first_byte_seconds,
                "synthesis_finish_seconds": finish_seconds,
                "sdk_call_seconds": sdk_call_seconds,
                "audio_duration_seconds": audio_duration_seconds,
                "playback_wait_seconds": playback_wait_seconds,
                "post_playback_guard_seconds": guard_seconds,
                "total_seconds": total_seconds,
            },
        }

    synthesizer_holder.reset()
    if result.reason == speechsdk.ResultReason.Canceled:
        details = getattr(result, "cancellation_details", None)
        if details is None:
            details = speechsdk.SpeechSynthesisCancellationDetails(result)
        return {
            "voice_name": voice_name,
            "call_index": call_index,
            "synthesizer_reused": reused,
            "playback_completed": False,
            "timings": {
                "synthesizer_init_seconds": init_seconds,
                "connection_open_seconds": conn_seconds,
                "sdk_call_seconds": sdk_call_seconds,
                "total_seconds": time.perf_counter() - call_started,
            },
            **_classify_cancellation(details),
        }

    raise RuntimeError("Azure Speech synthesis returned an unsupported result")


def _write_json_utf8(result: Mapping[str, object], output=None) -> None:
    stream = output if output is not None else sys.stdout.buffer
    payload = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    with _OUTPUT_LOCK:
        stream.write(payload.encode("utf-8") + b"\n")
        stream.flush()


def _serve() -> int:
    import_started = time.perf_counter()
    try:
        import azure.cognitiveservices.speech as speechsdk

        sdk_import_seconds = time.perf_counter() - import_started
        config_started = time.perf_counter()
        speech_config = _make_speech_config(speechsdk)
        config_seconds = time.perf_counter() - config_started
    except Exception as error:
        _write_json_utf8({
            "status": "startup_error",
            "error_type": type(error).__name__,
        })
        return 1

    _write_json_utf8({
        "status": "ready",
        "language": "ja-JP",
        "timings": {
            "sdk_import_seconds": sdk_import_seconds,
            "speech_config_seconds": config_seconds,
        },
    })

    recognizer_holder = _PersistentRecognizer()
    synthesizer_holder = _PersistentSynthesizer()

    for line in sys.stdin.buffer:
        action = None
        try:
            request = json.loads(line.decode("utf-8"))
            if not isinstance(request, dict):
                raise ValueError("request must be an object")
            action = request.get("action")
            if action == "shutdown":
                return 0
            if action == "ping":
                _write_json_utf8({"status": "ok"})
                continue

            def progress(stage: str, seconds: float) -> None:
                _write_json_utf8({
                    "event": "progress",
                    "stage": stage,
                    "seconds": seconds,
                })

            if action == "speak":
                text = request.get("text")
                voice_name = (
                    request.get("voice_name")
                    or os.environ.get("AZURE_SPEECH_TTS_VOICE")
                    or _DEFAULT_TTS_VOICE
                )
                if not isinstance(voice_name, str) or not voice_name.strip():
                    raise ValueError("voice_name must be a non-empty string")
                response = _synthesize(
                    text,
                    voice_name.strip(),
                    speechsdk=speechsdk,
                    speech_config=speech_config,
                    synthesizer_holder=synthesizer_holder,
                    progress=progress,
                )
            elif action == "recognize_mic":
                phrases = request.get("phrases", [])
                phrase_weight = float(request.get("phrase_weight", 1.0))
                response = _recognize_mic(
                    phrases,
                    phrase_weight,
                    speechsdk=speechsdk,
                    speech_config=speech_config,
                    recognizer_holder=recognizer_holder,
                    progress=progress,
                )
            else:
                raise ValueError("unsupported worker action")
        except Exception as error:
            if action == "speak":
                synthesizer_holder.reset()
            elif action == "recognize_mic":
                recognizer_holder.reset()
            status = (
                "communication_error"
                if isinstance(error, (ConnectionError, TimeoutError, OSError))
                else "error"
            )
            response = {"status": status, "error_type": type(error).__name__}
        _write_json_utf8(response)

    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--serve", action="store_true")
    args = parser.parse_args()
    if not args.serve:
        parser.error("--serve is required")
    return _serve()


if __name__ == "__main__":
    raise SystemExit(main())
