"""Tests for the shoulder-width experiment CSV analyzer.

Run with:
    python -B -m unittest discover -s tools -p "test_analyze_shoulder_experiment.py" -v
"""
from __future__ import annotations

import csv
import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
ANALYZER_PATH = ROOT / "tools" / "analyze_shoulder_experiment.py"


def load_analyzer():
    spec = importlib.util.spec_from_file_location(
        "analyze_shoulder_experiment", ANALYZER_PATH
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {ANALYZER_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


analyzer = load_analyzer()


def base_row(**overrides):
    row = {
        "recorded_at": "2026-12-22T10:30:00+09:00",
        "session_id": "2026-12-22_session01",
        "subject_initials": "A.B",
        "subject_role": "evaluation",
        "garment_type": "t_shirt",
        "garment_id": "t-shirt-01",
        "trial": "1",
        "condition": "baseline",
        "actual_shoulder_cm": "42.0",
        "estimated_shoulder_cm": "42.5",
        "flat_garment_shoulder_cm": "",
        "position_offset_cm": "0",
        "angle_deg": "0",
        "calibration_subject_initials": "M.Y",
        "calibration_factor": "1.02",
        "success": "true",
        "failure_reason": "",
        "excluded": "false",
        "exclusion_reason": "",
        "notes": "",
    }
    row.update(overrides)
    return row


class ShoulderExperimentAnalyzerTests(unittest.TestCase):
    def write_csv(self, rows, name="session01.csv"):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        path = Path(temp_dir.name) / name
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=analyzer.REQUIRED_COLUMNS)
            writer.writeheader()
            writer.writerows(rows)
        return path

    def test_error_stats_exclude_failures_and_excluded_trials(self):
        path = self.write_csv(
            [
                base_row(trial="1", estimated_shoulder_cm="42.5"),
                base_row(trial="2", estimated_shoulder_cm="41.0"),
                base_row(
                    trial="3",
                    estimated_shoulder_cm="50.0",
                    excluded="true",
                    exclusion_reason="立ち位置を間違えた",
                ),
                base_row(
                    trial="4",
                    estimated_shoulder_cm="",
                    success="false",
                    failure_reason="肩点が検出できなかった",
                ),
            ]
        )
        _, trials = analyzer.load_trials([path])
        stats = analyzer.error_stats(trials)

        self.assertEqual(stats.n, 2)
        self.assertAlmostEqual(stats.mean_error_cm, -0.25)
        self.assertAlmostEqual(stats.mean_absolute_error_cm, 0.75)
        self.assertAlmostEqual(stats.max_absolute_error_cm, 1.0)
        self.assertEqual(stats.within_1cm_rate, 1.0)
        self.assertEqual(stats.within_2cm_rate, 1.0)

    def test_coat_shift_and_correction_candidate(self):
        path = self.write_csv(
            [
                base_row(trial="1", estimated_shoulder_cm="42.0"),
                base_row(trial="2", estimated_shoulder_cm="42.4"),
                base_row(
                    trial="1",
                    garment_type="coat",
                    garment_id="coat-01",
                    estimated_shoulder_cm="44.2",
                    flat_garment_shoulder_cm="48.0",
                ),
                base_row(
                    trial="2",
                    garment_type="coat",
                    garment_id="coat-01",
                    estimated_shoulder_cm="44.6",
                    flat_garment_shoulder_cm="48.0",
                ),
            ]
        )
        _, trials = analyzer.load_trials([path])

        self.assertAlmostEqual(analyzer.coat_shifts(trials)["A.B"], 2.2)
        candidates = analyzer.correction_candidates(trials)
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].garment_type, "coat")
        self.assertEqual(candidates[0].n, 2)
        self.assertAlmostEqual(candidates[0].correction_cm, 1.1)

    def test_summary_uses_only_independent_baseline_for_main_result(self):
        path = self.write_csv(
            [
                base_row(
                    subject_initials="M.Y",
                    subject_role="calibration",
                    estimated_shoulder_cm="42.0",
                ),
                base_row(trial="1", estimated_shoulder_cm="43.0"),
                base_row(
                    trial="1",
                    condition="position_offset",
                    position_offset_cm="10",
                    estimated_shoulder_cm="45.0",
                ),
            ]
        )
        files, trials = analyzer.load_trials([path])
        summary = analyzer.render_summary(files, trials)

        self.assertIn("| 独立被験者・通常条件 | 1 | 1.00 |", summary)
        self.assertIn("| position_offset | 1 | 3.00 |", summary)
        self.assertIn("服種別補正値の候補", summary)

    def test_rejects_full_name_in_subject_initials(self):
        path = self.write_csv([base_row(subject_initials="Yuki Morono")])
        with self.assertRaisesRegex(
            analyzer.CsvValidationError, "subject_initials must be initials"
        ):
            analyzer.load_trials([path])

    def test_failure_requires_reason(self):
        path = self.write_csv(
            [
                base_row(
                    estimated_shoulder_cm="",
                    success="false",
                    failure_reason="",
                )
            ]
        )
        with self.assertRaisesRegex(
            analyzer.CsvValidationError, "failure_reason is required"
        ):
            analyzer.load_trials([path])

    def test_cli_writes_summary_file(self):
        csv_path = self.write_csv([base_row()])
        output_path = csv_path.parent / "summary.md"

        result = analyzer.main([str(csv_path), "--output", str(output_path)])

        self.assertEqual(result, 0)
        self.assertIn("肩幅推定実験 集計結果", output_path.read_text("utf-8"))


if __name__ == "__main__":
    unittest.main()
