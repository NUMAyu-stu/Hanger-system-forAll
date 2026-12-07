from __future__ import annotations

from collections import deque
import math
import os
from pathlib import Path
import queue
import statistics
import struct
import subprocess
import threading
import time
import wave

if __package__:
    from .process import ProcessError, run_command
else:
    from process import ProcessError, run_command


_SAMPLE_RATE = 16000
_FRAME_SAMPLES = 480
_FRAME_BYTES = _FRAME_SAMPLES * 2
_CALIBRATION_FRAMES = 10
_PRE_ROLL_FRAMES = 8
_START_TIMEOUT_SECONDS = 5.0
_END_SILENCE_FRAMES = 20


class NoSpeechDetected(ProcessError):
    pass


def _read_frame(stream) -> bytes | None:
    data = bytearray()
    while len(data) < _FRAME_BYTES:
        chunk = stream.read(_FRAME_BYTES - len(data))
        if not chunk:
            if data:
                raise ProcessError("録音ストリームが音声フレームの途中で終了しました")
            return None
        data.extend(chunk)
    return bytes(data)


def _read_frames(stream, frames: queue.Queue) -> None:
    try:
        while True:
            frame = _read_frame(stream)
            frames.put(frame)
            if frame is None:
                return
    except (OSError, ValueError, ProcessError) as error:
        frames.put(error)


def _rms(frame: bytes) -> float:
    sample_count = len(frame) // 2
    if sample_count == 0:
        return 0.0
    total = sum(sample * sample for (sample,) in struct.iter_unpack("<h", frame))
    return math.sqrt(total / sample_count)


def _check_process_status(process: subprocess.Popen) -> None:
    return_code = process.poll()
    if return_code not in (None, 0):
        raise ProcessError(f"arecord が終了コード {return_code} で失敗しました")


def record_wav(path: Path, max_seconds: int, timeout: float) -> None:
    if max_seconds < 1:
        raise ValueError("最大録音時間は1秒以上にしてください")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ProcessError("録音の実行時間が不正です")

    command = [
        os.environ.get("ARECORD_BIN", "arecord"),
        "-q",
        "-D",
        os.environ.get("VOICE_ALSA_CAPTURE_DEVICE", "default"),
        "-t",
        "raw",
        "-f",
        "S16_LE",
        "-c",
        "1",
        "-r",
        str(_SAMPLE_RATE),
        "-d",
        str(max_seconds),
    ]

    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
    except OSError as error:
        raise ProcessError(f"arecord を起動できません: {error}") from error

    frames: queue.Queue = queue.Queue()
    reader = threading.Thread(
        target=_read_frames,
        args=(process.stdout, frames),
        daemon=True,
    )
    reader.start()
    captured_frames = []
    started_at = time.monotonic()
    capture_deadline = min(started_at + max_seconds, started_at + timeout)
    start_deadline = min(
        started_at + _START_TIMEOUT_SECONDS,
        capture_deadline,
    )
    completed = False
    max_frames = max_seconds * _SAMPLE_RATE // _FRAME_SAMPLES
    processed_frames = 0

    try:
        calibration = []
        for _ in range(_CALIBRATION_FRAMES):
            remaining = capture_deadline - time.monotonic()
            if remaining <= 0:
                raise ProcessError("環境音の測定が時間制限を超えました")
            try:
                frame = frames.get(timeout=remaining)
            except queue.Empty as error:
                raise ProcessError("環境音の測定が時間制限を超えました") from error
            if isinstance(frame, Exception):
                raise ProcessError(f"録音に失敗しました: {frame}") from frame
            if frame is None:
                _check_process_status(process)
                break
            calibration.append(frame)
            processed_frames += 1

        if not calibration:
            raise ProcessError("録音データがありません")

        noise_level = statistics.median(_rms(frame) for frame in calibration)
        threshold = max(350.0, noise_level * 2.5)
        pre_roll = deque(calibration[-_PRE_ROLL_FRAMES:], maxlen=_PRE_ROLL_FRAMES)
        loud_frames = 0
        quiet_frames = 0
        speech_started = False

        def consume(frame: bytes) -> bool:
            nonlocal loud_frames, quiet_frames, speech_started
            level = _rms(frame)
            if not speech_started:
                pre_roll.append(frame)
                loud_frames = loud_frames + 1 if level >= threshold else 0
                if loud_frames >= 2:
                    speech_started = True
                    captured_frames.extend(pre_roll)
                return False

            captured_frames.append(frame)
            quiet_frames = quiet_frames + 1 if level < threshold * 0.65 else 0
            return quiet_frames >= _END_SILENCE_FRAMES

        for frame in calibration:
            if processed_frames > max_frames:
                break
            if consume(frame):
                completed = True
                break

        while not completed and processed_frames < max_frames:
            now = time.monotonic()
            remaining = capture_deadline - now
            if remaining <= 0:
                break
            if not speech_started and now >= start_deadline:
                raise NoSpeechDetected("発話を検出できませんでした")
            try:
                frame = frames.get(timeout=min(remaining, 0.1))
            except queue.Empty:
                continue
            if isinstance(frame, Exception):
                raise ProcessError(f"録音に失敗しました: {frame}") from frame
            if frame is None:
                _check_process_status(process)
                break
            processed_frames += 1
            if consume(frame):
                completed = True

        if not speech_started:
            raise NoSpeechDetected("発話を検出できませんでした")
        if not completed:
            raise ProcessError("発話の終了前に録音上限へ達しました")

        with wave.open(str(path), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(_SAMPLE_RATE)
            output.writeframes(b"".join(captured_frames))
    finally:
        if process.poll() is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                process.wait()
        if process.stdout is not None:
            process.stdout.close()
        reader.join(timeout=0.5)


def play_wav(path: Path, timeout: float) -> None:
    command = [
        os.environ.get("APLAY_BIN", "aplay"),
        "-q",
        "-D",
        os.environ.get("VOICE_ALSA_PLAYBACK_DEVICE", "default"),
        str(path),
    ]
    run_command(command, timeout)
