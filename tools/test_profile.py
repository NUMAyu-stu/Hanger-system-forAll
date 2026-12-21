"""環境（dev / test / live）の切り替えと起動時の検査の試験（Issue #31）。Python 標準ライブラリだけで動く。

    python -m unittest tools.test_profile

HANGER_STATE_DIR を一時フォルダに向けるので、本物の登録データには触れない。
Issue #31 の完了条件 1〜4 に対応する試験をそろえている（ESP32 の USB 試験の命令と、
画像処理の校正ファイルの切り替えは、それぞれの担当なので対象外）。
"""

import contextlib
import hashlib
import importlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from body import config, profile  # noqa: E402


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class ProfileTestBase(unittest.TestCase):
    """HANGER_STATE_DIR を一時フォルダにし、config を元の値に戻す"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.state = Path(self._tmp.name)
        self._env = patch.dict(os.environ, {"HANGER_STATE_DIR": str(self.state)})
        self._env.start()
        os.environ.pop("HANGER_DATA_DIR", None)
        os.environ.pop("HANGER_ENV", None)
        # 前の保存先（body/data/people.json）は一時フォルダの場所に差し替える。
        # 本物のリポジトリにそのファイルがある PC でも、試験の結果が変わらないように
        self.legacy = self.state / "old-repo" / "body" / "data" / "people.json"
        self._legacy = patch.object(profile, "legacy_data_file", lambda: self.legacy)
        self._legacy.start()
        self._saved = {k: getattr(config, k) for k in
                       ("PROFILE", "DATA_FILE", "MACHINE_MODE", "VISION_FILE", "VOICE_FILE", "CLOAK_INPUT",
                        "HOME_WIDTH_METHOD", "HOME_WIDTH_METHODS")}

    def tearDown(self):
        self._legacy.stop()
        for k, v in self._saved.items():
            setattr(config, k, v)
        self._env.stop()
        self._tmp.cleanup()

    def use(self, env, **settings):
        profile.apply(env)
        for k, v in settings.items():
            setattr(config, k, v)


class Condition1Separation(ProfileTestBase):
    """条件 1: 環境ごとに登録データの場所が重ならず、リポジトリの中に勝手に書かない"""

    def test_each_profile_has_its_own_place_outside_repo(self):
        places = {}
        for env in config.PROFILES:
            self.use(env)
            places[env] = Path(config.DATA_FILE).resolve()
            self.assertFalse(profile.inside(places[env], config.REPO), env)
        self.assertEqual(len(set(places.values())), 3)

    def test_default_profile_is_dev_and_main_defaults_are_kept(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HANGER_ENV", None)
            fresh = importlib.reload(config)
        try:
            self.assertEqual(fresh.PROFILE, "dev")
            # main の安全な既定（仮の画像処理・仮の音声・表示だけの機械）は変えない（完了条件の 4 項目め）
            self.assertEqual(fresh.VISION_FILE.name, "fake_vision.py")
            self.assertEqual(fresh.VOICE_FILE.name, "fake_voice.py")
            self.assertEqual(fresh.MACHINE_MODE, "print")
        finally:
            importlib.reload(config)

    def test_data_dir_override(self):
        other = self.state / "elsewhere"
        with patch.dict(os.environ, {"HANGER_DATA_DIR": str(other)}):
            self.use("dev")
            self.assertEqual(Path(config.DATA_FILE).parent, other)


class Condition3StartupCheck(ProfileTestBase):
    """条件 3: おかしな組み合わせは、理由を出して起動しない（機械にも登録データにも触らない）"""

    def run_main(self, argv):
        from body import main as main_module
        out = io.StringIO()
        with patch.object(main_module.machine, "open_machine") as opened, \
                patch.object(main_module, "Store") as store, contextlib.redirect_stdout(out):
            code = main_module.main(argv)
        return code, out.getvalue(), opened, store

    def test_live_with_fake_parts_is_refused(self):
        code, out, opened, store = self.run_main(["--env", "live", "--mode", "home"])
        self.assertEqual(code, 2)
        self.assertIn("MACHINE_MODE", out)
        self.assertIn("仮の音声", out)
        opened.assert_not_called()
        store.assert_not_called()

    def test_live_cloak_with_real_parts_is_allowed(self):
        # クロークモードは live では声で操作する（#38）。本物の部品がそろい、CLOAK_INPUT が voice なら起動してよい
        self.use("live", MACHINE_MODE="bt", VOICE_FILE=ROOT / "voice" / "voice.py",
                 VISION_FILE=ROOT / "vision" / "vision.py", CLOAK_INPUT="voice")
        self.assertEqual(profile.check("cloak"), [])

    def test_live_cloak_with_keyboard_is_refused(self):
        # おかしな組み合わせは止める（#42 の決まり）。黙って声に切り替えない
        self.use("live", MACHINE_MODE="bt", VOICE_FILE=ROOT / "voice" / "voice.py",
                 VISION_FILE=ROOT / "vision" / "vision.py", CLOAK_INPUT="keyboard")
        self.assertTrue(any("CLOAK_INPUT" in p for p in profile.check("cloak")))
        code, out, opened, store = self.run_main(["--mode", "cloak"])
        self.assertEqual(code, 2)
        opened.assert_not_called()
        store.assert_not_called()
        # 家庭モードと点検モードには関係しない
        self.assertEqual(profile.check("home"), [])
        self.assertEqual(profile.check("rack"), [])

    def test_live_keyboard_setting_with_voice_flag_is_allowed(self):
        self.use("live", MACHINE_MODE="bt", VOICE_FILE=ROOT / "voice" / "voice.py",
                 VISION_FILE=ROOT / "vision" / "vision.py", CLOAK_INPUT="keyboard")
        self.assertEqual(profile.check("cloak", "voice"), [])
        self.assertEqual(self.cloak_calls(["--mode", "cloak", "--voice"]), [True])

    def test_unknown_cloak_input_is_refused(self):
        for env in config.PROFILES:
            with self.subTest(env=env):
                self.use(env, CLOAK_INPUT="mouse")
                self.assertTrue(any("CLOAK_INPUT" in p for p in profile.check("cloak")))

    def test_cloak_input_setting_and_voice_flag(self):
        # 既定は keyboard（今の dev の動き）。config で voice にでき、--voice はその場だけ voice にする
        self.use("dev")
        self.assertEqual(config.CLOAK_INPUT, "keyboard")
        self.assertEqual(self.cloak_calls(["--mode", "cloak"]), [False])
        self.assertEqual(self.cloak_calls(["--mode", "cloak", "--voice"]), [True])
        self.use("dev", CLOAK_INPUT="voice")
        self.assertEqual(self.cloak_calls(["--mode", "cloak"]), [True])

    def cloak_calls(self, argv):
        from body import main as main_module
        calls = []
        with patch.object(main_module.machine, "open_machine"), \
                patch.object(main_module, "run_cloak", lambda mc, voice=False: calls.append(voice)), \
                contextlib.redirect_stdout(io.StringIO()):
            main_module.main(argv)
        return calls

    def test_live_cloak_with_fake_vision_is_refused(self):
        self.use("live", MACHINE_MODE="bt", VOICE_FILE=ROOT / "voice" / "voice.py")
        self.assertTrue(any("仮の画像処理" in p for p in profile.check("cloak")))

    def test_live_cloak_uses_voice_not_keyboard(self):
        self.use("live", MACHINE_MODE="bt", VOICE_FILE=ROOT / "voice" / "voice.py",
                 VISION_FILE=ROOT / "vision" / "vision.py", CLOAK_INPUT="voice")
        self.assertEqual(self.cloak_calls(["--mode", "cloak"]), [True])

    def test_live_home_with_real_parts_is_allowed(self):
        self.use("live", MACHINE_MODE="bt", VOICE_FILE=ROOT / "voice" / "voice.py",
                 VISION_FILE=ROOT / "vision" / "vision.py")
        self.assertEqual(profile.check("home"), [])

    def test_live_home_camera_with_fake_vision_is_refused(self):
        # 家庭モードでも、幅をカメラで決められる設定なら、仮の画像処理では起動しない（レビュー 5）
        for method in (None, "camera"):
            with self.subTest(method=method):
                self.use("live", MACHINE_MODE="bt", VOICE_FILE=ROOT / "voice" / "voice.py",
                         HOME_WIDTH_METHOD=method)
                self.assertTrue(any("カメラ" in p for p in profile.check("home")))

    def test_live_home_without_camera_allows_fake_vision(self):
        for method in ("size", "cm", "person"):
            with self.subTest(method=method):
                self.use("live", MACHINE_MODE="bt", VOICE_FILE=ROOT / "voice" / "voice.py",
                         HOME_WIDTH_METHOD=method)
                self.assertEqual(profile.check("home"), [])
        self.use("live", MACHINE_MODE="bt", VOICE_FILE=ROOT / "voice" / "voice.py",
                 HOME_WIDTH_METHOD=None, HOME_WIDTH_METHODS=("size", "cm"))
        self.assertEqual(profile.check("home"), [])

    def test_live_data_inside_repo_is_refused(self):
        with patch.dict(os.environ, {"HANGER_DATA_DIR": str(ROOT / "body" / "data")}):
            self.use("live", MACHINE_MODE="bt", VOICE_FILE=ROOT / "voice" / "voice.py")
            self.assertTrue(any("リポジトリの中" in p for p in profile.check("home")))

    def test_test_must_not_drive_machine(self):
        self.use("test", MACHINE_MODE="bt")
        self.assertTrue(any("機械を動かしません" in p for p in profile.check("home")))

    def test_dev_or_test_pointing_at_live_data_is_refused(self):
        live_dir = config.default_data_dir("live")
        for env in ("dev", "test"):
            with self.subTest(env=env), patch.dict(os.environ, {"HANGER_DATA_DIR": str(live_dir)}):
                self.use(env)
                self.assertTrue(any("本番（live）" in p for p in profile.check("cloak")))

    def test_unknown_profile_is_refused(self):
        self.use("prod")
        self.assertTrue(profile.check("cloak"))

    def test_dev_defaults_start(self):
        self.use("dev")
        self.assertEqual(profile.check("cloak"), [])
        self.assertEqual(profile.check("home"), [])


class LegacyDataMigration(ProfileTestBase):
    """前の保存先（body/data/people.json）の登録データが引き継がれていないとき（レビュー 6）

    本物のリポジトリの body/data は使わない。前の保存先を一時フォルダのファイルに差し替える。
    """

    def setUp(self):
        super().setUp()
        self.legacy.parent.mkdir(parents=True)
        self.legacy.write_text('{"people": []}', encoding="utf-8")

    def live_ready(self):
        self.use("live", MACHINE_MODE="bt", VOICE_FILE=ROOT / "voice" / "voice.py",
                 VISION_FILE=ROOT / "vision" / "vision.py")

    def test_dev_warns_and_starts(self):
        self.use("dev")
        self.assertTrue(profile.needs_migration())
        self.assertEqual(profile.check("home"), [])
        self.assertTrue(any("前の保存先" in line for line in profile.migration_notice()))
        out = io.StringIO()
        from body import main as main_module
        with patch.object(main_module.machine, "open_machine"), \
                patch.object(main_module, "run_home"), contextlib.redirect_stdout(out):
            main_module.main(["--mode", "home"])
        self.assertIn("注意: 前の保存先", out.getvalue())
        self.assertTrue(self.legacy.exists())                     # 勝手に移さない
        self.assertFalse(Path(config.DATA_FILE).exists())

    def test_live_refuses_until_migrated(self):
        self.live_ready()
        self.assertTrue(any("前の保存先" in p for p in profile.check("home")))
        self.assertEqual(profile.check("rack"), [])               # 点検モードには関係しない
        Path(config.DATA_FILE).parent.mkdir(parents=True, exist_ok=True)
        Path(config.DATA_FILE).write_text('{"people": []}', encoding="utf-8")
        self.assertFalse(profile.needs_migration())
        self.assertFalse(any("前の保存先" in p for p in profile.check("home")))

    def test_no_legacy_file_no_notice(self):
        self.legacy.unlink()
        self.use("dev")
        self.assertEqual(profile.migration_notice(), [])


class Condition2LiveDataUnchanged(ProfileTestBase):
    """条件 2: dev / test で動かしても、本番の登録データは 1 バイトも変わらない"""

    def test_dev_and_test_runs_do_not_touch_live_data(self):
        from body import main as main_module
        live = config.default_data_dir("live") / "people.json"
        live.parent.mkdir(parents=True)
        live.write_text('{"people": [{"name": "本番の人", "hanger": 2, "shoulder_cm": 45.0, "face": null}]}',
                        encoding="utf-8")
        before = (sha(live), live.stat().st_mtime_ns)
        with patch.dict(os.environ, {"HANGER_DATA_DIR": str(self.state / "testdata")}):
            for env in ("dev", "test"):
                with self.subTest(env=env):
                    steps = iter(["reg shiken", "shiken", "list", "del shiken", "quit"])
                    with patch("builtins.input", lambda _p="": next(steps)), \
                            contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(main_module.main(["--env", env, "--mode", "cloak"]), 0)
        self.assertEqual((sha(live), live.stat().st_mtime_ns), before)
        self.assertFalse((live.parent / "people.json.bak").exists())


class Condition4LiveBlocksTestPaths(ProfileTestBase):
    """条件 4: 本番ではキーボード入力・仮の「乾いた」が動かない"""

    def test_voice_failure_does_not_fall_back_to_keyboard_in_live(self):
        from body import voice_client
        self.use("live")
        vc = voice_client.Voice(ROOT / "tools" / "fake_voice.py")
        vc.listen_fn = lambda prompt, choices: {"ok": False, "message": "聞き取れません（試験）"}
        with patch("builtins.input", side_effect=AssertionError("キーボードを使った")), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(vc.ask("何をしますか？", ["掛ける", "終わり"]))

    def test_voice_failure_falls_back_to_keyboard_in_dev(self):
        from body import voice_client
        self.use("dev")
        vc = voice_client.Voice(ROOT / "tools" / "fake_voice.py")
        vc.listen_fn = lambda prompt, choices: {"ok": False, "message": "聞き取れません（試験）"}
        with patch("builtins.input", return_value="hang"), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(vc.ask("何をしますか？", ["掛ける", "終わり"]), "掛ける")

    def test_fake_dry_is_not_offered_in_live(self):
        from body import home
        self.use("live", MACHINE_MODE="print")   # 起動時の検査を通らない設定だが、念のため home 単体でも確かめる
        offered = []

        class Vc:
            path = Path("voice.py")
            load_error = None

            def ask(self, prompt, choices):
                offered.append(list(choices))
                return "終わり"

        class Mc:
            rack_status = "READY:1"
            connected = True

        with patch.object(home, "Voice", lambda _p: Vc()), contextlib.redirect_stdout(io.StringIO()):
            home.run_home(config, Mc())
        self.assertNotIn(home.CMD_FAKE_DRY, offered[0])


if __name__ == "__main__":
    unittest.main()
