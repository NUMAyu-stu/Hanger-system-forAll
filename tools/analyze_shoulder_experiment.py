"""Validate and summarize shoulder-width experiment CSV files.

Usage:
    python tools/analyze_shoulder_experiment.py experiments/shoulder-width/data
    python tools/analyze_shoulder_experiment.py data/session01.csv --output summary.md

Only the Python standard library is used so the analysis can run on Windows,
Raspberry Pi, and CI-like environments without extra packages.
"""
from __future__ import annotations

import argparse
import csv
import math
import re
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence


REQUIRED_COLUMNS = [
    "recorded_at",
    "session_id",
    "subject_initials",
    "subject_role",
    "garment_type",
    "garment_id",
    "trial",
    "condition",
    "actual_shoulder_cm",
    "estimated_shoulder_cm",
    "flat_garment_shoulder_cm",
    "position_offset_cm",
    "angle_deg",
    "calibration_subject_initials",
    "calibration_factor",
    "success",
    "failure_reason",
    "excluded",
    "exclusion_reason",
    "notes",
]

INITIALS_RE = re.compile(r"^[A-Z]\.[A-Z](?:-\d+)?$")
SUBJECT_ROLES = {"calibration", "evaluation"}
CONDITIONS = {"baseline", "position_offset", "angle"}
THIN_GARMENTS = {"t_shirt", "shirt", "knit"}
TRUE_VALUES = {"true", "1", "yes"}
FALSE_VALUES = {"false", "0", "no", ""}


@dataclass(frozen=True)
class Trial:
    source: str
    line_number: int
    recorded_at: str
    session_id: str
    subject_initials: str
    subject_role: str
    garment_type: str
    garment_id: str
    trial: int
    condition: str
    actual_shoulder_cm: float | None
    estimated_shoulder_cm: float | None
    flat_garment_shoulder_cm: float | None
    position_offset_cm: float | None
    angle_deg: float | None
    calibration_subject_initials: str
    calibration_factor: float | None
    success: bool
    failure_reason: str
    excluded: bool
    exclusion_reason: str
    notes: str

    @property
    def usable_for_error(self) -> bool:
        return (
            self.success
            and not self.excluded
            and self.actual_shoulder_cm is not None
            and self.estimated_shoulder_cm is not None
        )

    @property
    def error_cm(self) -> float:
        if not self.usable_for_error:
            raise ValueError("error is defined only for usable trials")
        assert self.actual_shoulder_cm is not None
        assert self.estimated_shoulder_cm is not None
        return self.estimated_shoulder_cm - self.actual_shoulder_cm


class CsvValidationError(ValueError):
    """Raised when an experiment CSV does not follow the documented schema."""


def _parse_bool(value: str, *, source: str, line: int, column: str) -> bool:
    normalized = value.strip().lower()
    if normalized in TRUE_VALUES:
        return True
    if normalized in FALSE_VALUES:
        return False
    raise CsvValidationError(
        f"{source}:{line}: {column} must be true/false, got {value!r}"
    )


def _parse_float(
    value: str,
    *,
    source: str,
    line: int,
    column: str,
    required: bool = False,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float | None:
    text = value.strip()
    if not text:
        if required:
            raise CsvValidationError(f"{source}:{line}: {column} is required")
        return None
    try:
        number = float(text)
    except ValueError as exc:
        raise CsvValidationError(
            f"{source}:{line}: {column} must be numeric, got {value!r}"
        ) from exc
    if not math.isfinite(number):
        raise CsvValidationError(f"{source}:{line}: {column} must be finite")
    if minimum is not None and number < minimum:
        raise CsvValidationError(
            f"{source}:{line}: {column} must be >= {minimum}, got {number}"
        )
    if maximum is not None and number > maximum:
        raise CsvValidationError(
            f"{source}:{line}: {column} must be <= {maximum}, got {number}"
        )
    return number


def _validate_initials(value: str, *, source: str, line: int, column: str) -> str:
    text = value.strip()
    if not INITIALS_RE.fullmatch(text):
        raise CsvValidationError(
            f"{source}:{line}: {column} must be initials like M.Y, got {value!r}"
        )
    return text


def read_csv(path: Path) -> list[Trial]:
    source = str(path)
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            raise CsvValidationError(f"{source}: CSV header is missing")
        missing = [c for c in REQUIRED_COLUMNS if c not in reader.fieldnames]
        if missing:
            raise CsvValidationError(
                f"{source}: missing required columns: {', '.join(missing)}"
            )

        trials: list[Trial] = []
        for line_number, row in enumerate(reader, start=2):
            if not any((value or "").strip() for value in row.values()):
                continue

            def get(column: str) -> str:
                return (row.get(column) or "").strip()

            subject_initials = _validate_initials(
                get("subject_initials"),
                source=source,
                line=line_number,
                column="subject_initials",
            )
            calibration_initials = _validate_initials(
                get("calibration_subject_initials"),
                source=source,
                line=line_number,
                column="calibration_subject_initials",
            )
            subject_role = get("subject_role")
            if subject_role not in SUBJECT_ROLES:
                raise CsvValidationError(
                    f"{source}:{line_number}: subject_role must be one of "
                    f"{sorted(SUBJECT_ROLES)}, got {subject_role!r}"
                )
            condition = get("condition")
            if condition not in CONDITIONS:
                raise CsvValidationError(
                    f"{source}:{line_number}: condition must be one of "
                    f"{sorted(CONDITIONS)}, got {condition!r}"
                )
            try:
                trial_number = int(get("trial"))
            except ValueError as exc:
                raise CsvValidationError(
                    f"{source}:{line_number}: trial must be an integer"
                ) from exc
            if trial_number < 1:
                raise CsvValidationError(
                    f"{source}:{line_number}: trial must be >= 1"
                )

            success = _parse_bool(
                get("success"), source=source, line=line_number, column="success"
            )
            excluded = _parse_bool(
                get("excluded"), source=source, line=line_number, column="excluded"
            )
            failure_reason = get("failure_reason")
            exclusion_reason = get("exclusion_reason")
            if not success and not failure_reason:
                raise CsvValidationError(
                    f"{source}:{line_number}: failure_reason is required "
                    "when success=false"
                )
            if excluded and not exclusion_reason:
                raise CsvValidationError(
                    f"{source}:{line_number}: exclusion_reason is required "
                    "when excluded=true"
                )

            actual = _parse_float(
                get("actual_shoulder_cm"),
                source=source,
                line=line_number,
                column="actual_shoulder_cm",
                required=True,
                minimum=10,
                maximum=100,
            )
            estimated = _parse_float(
                get("estimated_shoulder_cm"),
                source=source,
                line=line_number,
                column="estimated_shoulder_cm",
                required=success,
                minimum=10,
                maximum=100,
            )
            flat = _parse_float(
                get("flat_garment_shoulder_cm"),
                source=source,
                line=line_number,
                column="flat_garment_shoulder_cm",
                minimum=10,
                maximum=120,
            )
            position_offset = _parse_float(
                get("position_offset_cm"),
                source=source,
                line=line_number,
                column="position_offset_cm",
                minimum=-100,
                maximum=100,
            )
            angle = _parse_float(
                get("angle_deg"),
                source=source,
                line=line_number,
                column="angle_deg",
                minimum=-180,
                maximum=180,
            )
            calibration_factor = _parse_float(
                get("calibration_factor"),
                source=source,
                line=line_number,
                column="calibration_factor",
                minimum=0.1,
                maximum=10,
            )

            if condition == "position_offset" and position_offset is None:
                raise CsvValidationError(
                    f"{source}:{line_number}: position_offset_cm is required "
                    "for condition=position_offset"
                )
            if condition == "angle" and angle is None:
                raise CsvValidationError(
                    f"{source}:{line_number}: angle_deg is required "
                    "for condition=angle"
                )

            trials.append(
                Trial(
                    source=source,
                    line_number=line_number,
                    recorded_at=get("recorded_at"),
                    session_id=get("session_id"),
                    subject_initials=subject_initials,
                    subject_role=subject_role,
                    garment_type=get("garment_type"),
                    garment_id=get("garment_id"),
                    trial=trial_number,
                    condition=condition,
                    actual_shoulder_cm=actual,
                    estimated_shoulder_cm=estimated,
                    flat_garment_shoulder_cm=flat,
                    position_offset_cm=position_offset,
                    angle_deg=angle,
                    calibration_subject_initials=calibration_initials,
                    calibration_factor=calibration_factor,
                    success=success,
                    failure_reason=failure_reason,
                    excluded=excluded,
                    exclusion_reason=exclusion_reason,
                    notes=get("notes"),
                )
            )
    return trials


def expand_inputs(inputs: Sequence[Path]) -> list[Path]:
    files: list[Path] = []
    for item in inputs:
        if item.is_dir():
            files.extend(sorted(item.glob("*.csv")))
        elif item.is_file():
            files.append(item)
        else:
            raise CsvValidationError(f"input does not exist: {item}")
    # The header-only template is documentation, not experiment data.
    return [path for path in files if path.name != "template.csv"]


def load_trials(inputs: Sequence[Path]) -> tuple[list[Path], list[Trial]]:
    files = expand_inputs(inputs)
    trials: list[Trial] = []
    for path in files:
        trials.extend(read_csv(path))
    return files, trials


@dataclass(frozen=True)
class ErrorStats:
    n: int
    mean_error_cm: float | None
    mean_absolute_error_cm: float | None
    sd_error_cm: float | None
    max_absolute_error_cm: float | None
    within_1cm_rate: float | None
    within_2cm_rate: float | None


def error_stats(trials: Iterable[Trial]) -> ErrorStats:
    errors = [trial.error_cm for trial in trials if trial.usable_for_error]
    if not errors:
        return ErrorStats(0, None, None, None, None, None, None)
    absolute = [abs(error) for error in errors]
    return ErrorStats(
        n=len(errors),
        mean_error_cm=statistics.fmean(errors),
        mean_absolute_error_cm=statistics.fmean(absolute),
        sd_error_cm=statistics.stdev(errors) if len(errors) > 1 else None,
        max_absolute_error_cm=max(absolute),
        within_1cm_rate=sum(value <= 1.0 for value in absolute) / len(errors),
        within_2cm_rate=sum(value <= 2.0 for value in absolute) / len(errors),
    )


def _fmt(value: float | None, digits: int = 2) -> str:
    return "n/a" if value is None else f"{value:.{digits}f}"


def _fmt_rate(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def _stats_row(label: str, trials: Sequence[Trial]) -> str:
    stats = error_stats(trials)
    return (
        f"| {label} | {stats.n} | {_fmt(stats.mean_error_cm)} | "
        f"{_fmt(stats.mean_absolute_error_cm)} | {_fmt(stats.sd_error_cm)} | "
        f"{_fmt(stats.max_absolute_error_cm)} | "
        f"{_fmt_rate(stats.within_1cm_rate)} | "
        f"{_fmt_rate(stats.within_2cm_rate)} |"
    )


def _grouped(trials: Sequence[Trial], key: str) -> dict[str, list[Trial]]:
    groups: dict[str, list[Trial]] = defaultdict(list)
    for trial in trials:
        groups[str(getattr(trial, key))].append(trial)
    return dict(sorted(groups.items()))


def coat_shifts(trials: Sequence[Trial]) -> dict[str, float]:
    """Mean estimated-width shift from thin clothing to a coat, by subject."""
    baseline = [
        trial
        for trial in trials
        if trial.usable_for_error and trial.condition == "baseline"
    ]
    result: dict[str, float] = {}
    for subject, subject_trials in _grouped(baseline, "subject_initials").items():
        thin = [
            trial.estimated_shoulder_cm
            for trial in subject_trials
            if trial.garment_type in THIN_GARMENTS
            and trial.estimated_shoulder_cm is not None
        ]
        coat = [
            trial.estimated_shoulder_cm
            for trial in subject_trials
            if trial.garment_type == "coat"
            and trial.estimated_shoulder_cm is not None
        ]
        if thin and coat:
            result[subject] = statistics.fmean(coat) - statistics.fmean(thin)
    return result


@dataclass(frozen=True)
class CorrectionCandidate:
    garment_type: str
    n: int
    correction_cm: float
    sd_cm: float | None
    sessions: tuple[str, ...]


def correction_candidates(trials: Sequence[Trial]) -> list[CorrectionCandidate]:
    """Calculate provisional corrections from flat-garment measurements.

    correction = mean((flat_garment_shoulder_cm - 2.5)
                      - estimated_shoulder_cm)

    These are candidates derived from the supplied data, not final values.
    Final values must be checked on separate validation trials.
    """
    values: dict[str, list[float]] = defaultdict(list)
    sessions: dict[str, set[str]] = defaultdict(set)
    for trial in trials:
        if (
            trial.usable_for_error
            and trial.condition == "baseline"
            and trial.flat_garment_shoulder_cm is not None
            and trial.estimated_shoulder_cm is not None
        ):
            values[trial.garment_type].append(
                (trial.flat_garment_shoulder_cm - 2.5)
                - trial.estimated_shoulder_cm
            )
            if trial.session_id:
                sessions[trial.garment_type].add(trial.session_id)

    result: list[CorrectionCandidate] = []
    for garment_type in sorted(values):
        garment_values = values[garment_type]
        result.append(
            CorrectionCandidate(
                garment_type=garment_type,
                n=len(garment_values),
                correction_cm=statistics.fmean(garment_values),
                sd_cm=(
                    statistics.stdev(garment_values)
                    if len(garment_values) > 1
                    else None
                ),
                sessions=tuple(sorted(sessions[garment_type])),
            )
        )
    return result


def render_summary(files: Sequence[Path], trials: Sequence[Trial]) -> str:
    total = len(trials)
    failures = sum(not trial.success for trial in trials)
    excluded = sum(trial.excluded for trial in trials)
    usable = sum(trial.usable_for_error for trial in trials)

    main_trials = [
        trial
        for trial in trials
        if trial.subject_role == "evaluation" and trial.condition == "baseline"
    ]
    sensitivity_trials = [
        trial for trial in trials if trial.subject_role == "evaluation"
    ]

    lines: list[str] = [
        "# 肩幅推定実験 集計結果",
        "",
        "> このファイルは `tools/analyze_shoulder_experiment.py` で生成する。",
        "> 手作業で数値を書き換えず、CSVを修正して再生成すること。",
        "",
        "## 入力データ",
        "",
    ]
    if files:
        lines.extend(f"- `{path}`" for path in files)
    else:
        lines.append("- （CSVなし）")
    lines.extend(
        [
            "",
            f"- 全試行: {total}",
            f"- 測定失敗: {failures}",
            f"- 除外: {excluded}",
            f"- 誤差集計に使用: {usable}",
            "",
            "## 主結果（独立被験者・通常条件）",
            "",
            "校正に使った被験者と、立ち位置・角度を変えた感度条件は主結果に含めない。",
            "",
            "| 区分 | n | 平均誤差 cm | 平均絶対誤差 cm | SD cm | 最大絶対誤差 cm | ±1cm以内 | ±2cm以内 |",
            "|---|---:|---:|---:|---:|---:|---:|---:|",
            _stats_row("独立被験者・通常条件", main_trials),
            "",
            "### 被験者別",
            "",
            "| 被験者 | n | 平均誤差 cm | 平均絶対誤差 cm | SD cm | 最大絶対誤差 cm | ±1cm以内 | ±2cm以内 |",
            "|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    subject_groups = _grouped(main_trials, "subject_initials")
    if subject_groups:
        lines.extend(
            _stats_row(subject, group) for subject, group in subject_groups.items()
        )
    else:
        lines.append("| （データなし） | 0 | n/a | n/a | n/a | n/a | n/a | n/a |")

    lines.extend(
        [
            "",
            "### 服種別",
            "",
            "| 服種 | n | 平均誤差 cm | 平均絶対誤差 cm | SD cm | 最大絶対誤差 cm | ±1cm以内 | ±2cm以内 |",
            "|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    garment_groups = _grouped(main_trials, "garment_type")
    if garment_groups:
        lines.extend(
            _stats_row(garment, group) for garment, group in garment_groups.items()
        )
    else:
        lines.append("| （データなし） | 0 | n/a | n/a | n/a | n/a | n/a | n/a |")

    lines.extend(
        [
            "",
            "## 感度条件（独立被験者）",
            "",
            "| 条件 | n | 平均誤差 cm | 平均絶対誤差 cm | SD cm | 最大絶対誤差 cm | ±1cm以内 | ±2cm以内 |",
            "|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    condition_groups = _grouped(sensitivity_trials, "condition")
    if condition_groups:
        lines.extend(
            _stats_row(condition, group)
            for condition, group in condition_groups.items()
        )
    else:
        lines.append("| （データなし） | 0 | n/a | n/a | n/a | n/a | n/a | n/a |")

    lines.extend(["", "## コート着衣による推定値のズレ", ""])
    shifts = coat_shifts(trials)
    if shifts:
        lines.extend(
            [
                "| 被験者 | コート平均 − 薄手平均 cm |",
                "|---|---:|",
            ]
        )
        lines.extend(
            f"| {subject} | {shift:+.2f} |" for subject, shift in shifts.items()
        )
    else:
        lines.append("薄手とコートの両方がある被験者のデータがまだない。")

    lines.extend(
        [
            "",
            "## 服種別補正値の候補",
            "",
            "候補値 = 平均（（服の平置き肩幅 − 2.5cm）− 着衣時の推定肩幅）。",
            "これは入力データから求めた候補であり、確定値ではない。確定前に、補正値の決定に使っていない検証用試行で評価する。",
            "",
        ]
    )
    candidates = correction_candidates(trials)
    if candidates:
        lines.extend(
            [
                "| 服種 | n | 補正候補 cm | SD cm | 使用セッション |",
                "|---|---:|---:|---:|---|",
            ]
        )
        for candidate in candidates:
            sessions = ", ".join(candidate.sessions) or "n/a"
            lines.append(
                f"| {candidate.garment_type} | {candidate.n} | "
                f"{candidate.correction_cm:+.2f} | {_fmt(candidate.sd_cm)} | "
                f"{sessions} |"
            )
    else:
        lines.append("平置き肩幅を含む通常条件のデータがまだない。")

    lines.append("")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Validate and summarize shoulder-width experiment CSV files."
    )
    parser.add_argument(
        "inputs",
        nargs="*",
        type=Path,
        default=[Path("experiments/shoulder-width/data")],
        help="CSV files or directories containing CSV files",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="write Markdown summary to this path instead of stdout",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        files, trials = load_trials(args.inputs)
        summary = render_summary(files, trials)
    except (CsvValidationError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(summary, encoding="utf-8")
    else:
        print(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
