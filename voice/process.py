from __future__ import annotations

from collections.abc import Sequence
import math
from pathlib import Path
import subprocess


class ProcessError(RuntimeError):
    pass


class ProcessTimeout(ProcessError):
    pass


def run_command(args: Sequence[str], timeout: float) -> bytes:
    if not math.isfinite(timeout) or timeout <= 0:
        raise ProcessTimeout("外部コマンドの実行時間を超えました")

    try:
        process = subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as error:
        command = Path(args[0]).name if args else "外部コマンド"
        raise ProcessError(f"{command} を起動できません: {error}") from error

    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as error:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        process.communicate()
        command = Path(args[0]).name if args else "外部コマンド"
        raise ProcessTimeout(f"{command} が時間制限を超えました") from error

    if process.returncode:
        command = Path(args[0]).name if args else "外部コマンド"
        detail = stderr.decode("utf-8", errors="replace").strip()
        if detail:
            detail = f": {detail[:300]}"
        raise ProcessError(
            f"{command} が終了コード {process.returncode} で失敗しました{detail}"
        )
    return stdout
