"""登録データ（body/store.py）の堅牢化の試験（Issue #32）。Python 標準ライブラリだけで動く。

    python -m unittest tools.test_store

本物の body/data/people.json には触れず、一時フォルダだけを使う。
Issue #32 の完了条件 1〜4 に対応する試験をそろえている（条件 3 の権限は Linux / Pi のみ）。
"""

import json
import math
import os
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from body import store as store_mod                       # noqa: E402
from body.store import (Store, StoreConflictError, StoreError,  # noqa: E402
                        StoreSaveError, cmd_restore, file_lock)

FACE = {"model": "fake-1", "who": "x"}


def row(name, hanger, cm=42.0, face=FACE):
    return {"name": name, "hanger": hanger, "shoulder_cm": cm, "face": face}


class StoreTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.path = self.dir / "people.json"

    def tearDown(self):
        self._tmp.cleanup()

    def write(self, text):
        self.path.write_text(text, encoding="utf-8")

    def write_rows(self, rows):
        self.write(json.dumps({"people": rows}, ensure_ascii=False))

    def open(self):
        return Store(self.path, 4, width_hangers=(1,))


class Condition1Validation(StoreTestBase):
    """条件 1: 不正なデータは拒否し、2〜4 番の肩幅 null だけは正常に読む"""

    def assert_rejected(self, text):
        self.write(text)
        before = self.path.read_bytes()
        with self.assertRaises(StoreError):
            self.open()
        # 元のファイルは変えず、写しを残す
        self.assertEqual(self.path.read_bytes(), before)
        self.assertTrue(list(self.dir.glob("people.json.broken-*")))

    def test_broken_json(self):
        self.assert_rejected('{"people": [{"name": "A", "hanger": 1')

    def test_empty_file(self):
        self.assert_rejected("")

    def test_wrong_top_level(self):
        self.assert_rejected("[]")

    def test_duplicate_hanger(self):
        self.assert_rejected(json.dumps({"people": [row("A", 2), row("B", 2)]}))

    def test_duplicate_name(self):
        self.assert_rejected(json.dumps({"people": [row("A", 2), row("A", 3)]}))

    def test_hanger_out_of_range(self):
        for n in (0, 5, -1):
            with self.subTest(n=n):
                self.assert_rejected(json.dumps({"people": [row("A", n)]}))

    def test_hanger_not_int(self):
        for n in ("1", 1.0, True, None):
            with self.subTest(n=n):
                self.assert_rejected(json.dumps({"people": [row("A", n)]}))

    def test_non_finite_or_string_shoulder(self):
        for cm in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(cm=cm):
                self.assert_rejected('{"people": [{"name": "A", "hanger": 2, "shoulder_cm": %s}]}' % cm)
        for cm in ("42", True, -3.0, 0, 200.0):
            with self.subTest(cm=cm):
                self.assert_rejected(json.dumps({"people": [row("A", 2, cm)]}))

    def test_null_shoulder_required_on_width_hanger(self):
        # 1 番は伸縮ハンガー: 肩幅が必須（条件 1 の⑥）
        self.assert_rejected(json.dumps({"people": [row("A", 1, None)]}))

    def test_missing_name(self):
        self.assert_rejected(json.dumps({"people": [{"hanger": 2, "shoulder_cm": 42.0}]}))
        self.assert_rejected(json.dumps({"people": [row("  ", 2)]}))

    def test_face_wrong_type(self):
        self.assert_rejected(json.dumps({"people": [row("A", 2, face="abc")]}))

    def test_null_shoulder_on_fixed_hangers_is_normal(self):
        # 2〜4 番は固定ハンガー: 肩幅 null は正常（条件 1 の⑤）
        self.write_rows([row("B", 2, None), row("C", 3, None), row("D", 4, None), row("A", 1, 41.5)])
        st = self.open()
        self.assertEqual(len(st.people), 4)
        self.assertIsNone(st.find("B").shoulder_cm)
        self.assertFalse(list(self.dir.glob("people.json.broken-*")))

    def test_old_format_face_list_is_kept(self):
        # 第 1 版の顔（数のリスト）は形として受け入れる（照合から外すのは画像処理の仕事）
        self.write_rows([row("A", 2, face=[0.1] * 128)])
        self.assertEqual(self.open().find("A").face, [0.1] * 128)

    def test_register_rejects_bad_value(self):
        st = self.open()
        with self.assertRaises(StoreSaveError):
            st.register("A", math.nan, FACE)
        with self.assertRaises(StoreSaveError):
            st.register("B", None, FACE)   # 空いている 1 番は伸縮ハンガー
        self.assertEqual(st.people, {})
        self.assertFalse(self.path.exists())


class Condition2Rollback(StoreTestBase):
    """条件 2: 保存に失敗しても、メモリとファイルが食い違わず、元のファイルも壊れない"""

    def test_register_failure_keeps_memory_and_file(self):
        st = self.open()
        st.register("A", 42.0, FACE)
        before = self.path.read_bytes()
        with patch.object(store_mod, "write_atomic", side_effect=OSError("ディスクがいっぱい（試験）")):
            with self.assertRaises(StoreSaveError):
                st.register("B", 43.0, FACE)
        self.assertEqual(set(st.people), {"A"})
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(set(self.open().people), {"A"})

    def test_remove_failure_keeps_memory_and_file(self):
        st = self.open()
        st.register("A", 42.0, FACE)
        before = self.path.read_bytes()
        with patch.object(store_mod, "write_atomic", side_effect=PermissionError("書き込み不可（試験）")):
            with self.assertRaises(StoreSaveError):
                st.remove("A")
        self.assertIn("A", st.people)
        self.assertEqual(self.path.read_bytes(), before)

    def test_backup_keeps_previous_generation(self):
        st = self.open()
        st.register("A", 42.0, FACE)
        st.register("B", 43.0, FACE)
        bak = json.loads((self.dir / "people.json.bak").read_text(encoding="utf-8"))
        self.assertEqual([r["name"] for r in bak["people"]], ["A"])


class Condition3SingleWriter(StoreTestBase):
    """条件 3: 書き込みは 1 人ずつ。ほかのプログラムの書き換えを上書きしない。ファイルは持ち主だけ"""

    def test_conflicting_writer_is_refused(self):
        st1 = self.open()
        st2 = self.open()           # 同じファイルを開いた 2 つめのプログラムのつもり
        st1.register("A", 42.0, FACE)
        before = self.path.read_bytes()
        with self.assertRaises(StoreConflictError):
            st2.register("B", 43.0, FACE)
        self.assertEqual(self.path.read_bytes(), before)   # A の登録は消されない
        self.assertEqual(st2.people, {})

    def test_lock_held_by_other_writer(self):
        st = self.open()
        lock = self.dir / "people.json.lock"
        held, release = threading.Event(), threading.Event()

        def other():
            with file_lock(lock):
                held.set()
                release.wait(5)

        t = threading.Thread(target=other)
        t.start()
        held.wait(5)
        try:
            with patch.object(store_mod, "LOCK_WAIT_SEC", 0.3):
                with self.assertRaises(StoreSaveError):
                    st.register("A", 42.0, FACE)
            self.assertEqual(st.people, {})
        finally:
            release.set()
            t.join()
        st.register("A", 42.0, FACE)   # 閉められていなければ保存できる
        self.assertIn("A", self.open().people)

    @unittest.skipIf(os.name == "nt", "権限（0600）は Linux / Pi のみ")
    def test_files_are_private(self):
        st = self.open()
        st.register("A", 42.0, FACE)
        st.register("B", 43.0, FACE)
        for name in ("people.json", "people.json.bak"):
            mode = stat.S_IMODE((self.dir / name).stat().st_mode)
            self.assertEqual(mode, 0o600, name)


class Condition4Recovery(StoreTestBase):
    """条件 4: 壊れたとき・消えたときに空のデータで始めない。復旧は現物と照らし合わせ、消した人を勝手に戻さない"""

    def test_missing_file_with_backup_stops(self):
        st = self.open()
        st.register("A", 42.0, FACE)
        st.register("B", 43.0, FACE)
        self.path.unlink()
        with self.assertRaises(StoreError):
            self.open()

    def test_restore_only_confirmed_people(self):
        st = self.open()
        st.register("A", 42.0, FACE)
        st.register("B", 43.0, FACE)
        st.register("C", 44.0, FACE)   # .bak には A と B
        self.write('{"people": [')     # 壊れた
        answers = iter(["no", "yes", "yes"])   # A の服は返した（no）、B はある（yes）、書き直す（yes）
        self.assertEqual(cmd_restore(self.path, ask=lambda _q: next(answers)), 0)
        st2 = self.open()
        self.assertEqual(set(st2.people), {"B"})
        self.assertTrue(list(self.dir.glob("people.json.replaced-*")))

    def test_restore_cancel_changes_nothing(self):
        st = self.open()
        st.register("A", 42.0, FACE)
        st.register("B", 43.0, FACE)
        before = self.path.read_bytes()
        answers = iter(["yes", "no"])   # A はある、でも書き直さない
        self.assertEqual(cmd_restore(self.path, ask=lambda _q: next(answers)), 1)
        self.assertEqual(self.path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
