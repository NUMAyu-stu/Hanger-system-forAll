from __future__ import annotations

import os
import re
import sys
import time

import azure.cognitiveservices.speech as speechsdk


def _sanitize(text: str, key: str) -> str:
    cleaned = text.replace(key, "[REDACTED]") if key else text
    cleaned = re.sub(
        r"(?i)(ocp-apim-subscription-key|subscription(?:_?key)?|authorization|bearer)\s*[:=]\s*[^\s,;\"']+",
        r"\1=[REDACTED]",
        cleaned,
    )
    return " ".join(cleaned.split())[:300]


def main() -> int:
    key = os.environ.get("AZURE_SPEECH_KEY", "").strip()
    region = os.environ.get("AZURE_SPEECH_REGION", "").strip()
    if not key or not region:
        print("AZURE_SPEECH_KEY と AZURE_SPEECH_REGION を設定してください。", file=sys.stderr)
        return 2

    speech_config = speechsdk.SpeechConfig(subscription=key, region=region)
    speech_config.speech_recognition_language = "ja-JP"
    audio_config = speechsdk.audio.AudioConfig(use_default_microphone=True)
    recognizer = speechsdk.SpeechRecognizer(
        speech_config=speech_config,
        audio_config=audio_config,
    )

    try:
        import winsound

        winsound.Beep(880, 120)
    except (ImportError, RuntimeError):
        pass

    print(">>> 【公式最小STT】ビープ音のあとにお話しください（ja-JP）...", flush=True)
    started = time.perf_counter()
    result = recognizer.recognize_once_async().get()
    elapsed = time.perf_counter() - started
    print(f"公式最小STT所要時間: {elapsed:.2f}秒", flush=True)

    if result.reason == speechsdk.ResultReason.RecognizedSpeech:
        print(f"認識結果: {result.text}", flush=True)
        return 0
    if result.reason == speechsdk.ResultReason.NoMatch:
        details = speechsdk.NoMatchDetails(result)
        print(f"NoMatch: {details.reason}", flush=True)
        return 1
    if result.reason == speechsdk.ResultReason.Canceled:
        details = result.cancellation_details
        print(f"Canceled reason: {details.reason}", flush=True)
        print(f"Canceled error_code: {details.error_code}", flush=True)
        if details.error_details:
            print(f"Canceled error_details: {_sanitize(details.error_details, key)}", flush=True)
        return 1
    print(f"未対応の結果: {result.reason}", flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
