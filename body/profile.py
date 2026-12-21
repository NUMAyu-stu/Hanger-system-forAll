# profile.py
# 環境（dev / test / live）の切り替えと、起動時の設定の検査（Issue #31）。
#
# 起動の最初（ESP32 にも登録データにも触る前）に check() を呼び、問題があれば起動を止める。
#   live（本番）: 本物の画像処理・音声・ESP32 が必須。仮のものや「表示だけの機械」では起動しない
#                 登録データはリポジトリの外。クロークモードは声で操作する（cloak_voice.py。#38）
#   test（試験）: 機械を動かさない（MACHINE_MODE は print のみ）。本番の登録データを指していたら止める
#   dev （開発）: 本番の登録データを指していたら止める
#
# live で使えなくなるもの（ここ以外で止めている）:
#   - 音声がだめなときのキーボード入力（voice_client.py）
#   - 機械なしで試すための「乾いた」（home.py）
# ESP32 の USB 試験の命令（DRYTEST など）と、画像処理の校正ファイル（vision/calibration.json）の
# 環境ごとの切り替えは、それぞれの担当で行う（この検査の対象外）。

from pathlib import Path

from . import config


def apply(profile):
    """起動時の --env で環境を選び直す（環境変数 HANGER_ENV より優先）"""
    config.PROFILE = profile
    config.DATA_FILE = config.data_dir_for(profile) / "people.json"


def same_place(a, b):
    try:
        return Path(a).resolve() == Path(b).resolve()
    except OSError:
        return False


def inside(child, parent):
    try:
        Path(child).resolve().relative_to(Path(parent).resolve())
        return True
    except (ValueError, OSError):
        return False


def check(mode, cloak_input=None):
    """今の設定で、mode（cloak / home / rack）を起動してよいか。問題の一覧（空なら起動してよい）

    cloak_input はクロークモードの操作のしかた（起動時の --voice で上書きした値）。None なら config.CLOAK_INPUT
    """
    p = config.PROFILE
    if p not in config.PROFILES:
        return [f"環境 {p!r} は使えません（{' / '.join(config.PROFILES)} のどれか。HANGER_ENV か --env で選ぶ）"]
    problems = []
    data_dir = Path(config.DATA_FILE).parent
    live_dir = config.default_data_dir("live")

    if p in ("dev", "test") and same_place(data_dir, live_dir):
        problems.append(f"{p} なのに、本番（live）の登録データのフォルダ {live_dir} を指しています")
    if p == "test" and config.MACHINE_MODE != "print":
        problems.append("test では機械を動かしません。MACHINE_MODE は \"print\" にしてください")
    cloak_input = cloak_input or config.CLOAK_INPUT
    if mode == "cloak" and cloak_input not in config.CLOAK_INPUTS:
        problems.append(f"CLOAK_INPUT {cloak_input!r} は使えません（{' / '.join(config.CLOAK_INPUTS)} のどれか）")

    if p == "live":
        if inside(data_dir, config.REPO):
            problems.append(f"live の登録データ {data_dir} がリポジトリの中にあります。リポジトリの外にしてください")
        if inside(data_dir, config.default_data_dir("test").parent):
            problems.append(f"live の登録データ {data_dir} が、試験用の一時フォルダの中にあります")
        if config.MACHINE_MODE != "bt":
            problems.append("live では ESP32 につなぎます。MACHINE_MODE は \"bt\" にしてください")
        if mode in ("cloak", "home") and Path(config.VOICE_FILE).name == "fake_voice.py":
            problems.append("live で仮の音声（tools/fake_voice.py）は使えません。VOICE_FILE を本物にしてください")
        if mode in ("cloak", "home") and needs_migration():
            # 本番で空のデータから始めると、登録済みの人のハンガーを別の人に割り当ててしまうので止める
            problems.append(f"前の保存先 {legacy_data_file()} に登録データがあるのに、live の保存先にありません。"
                            "引き継いでから起動してください（docs/profiles.md の「前の保存先からの引き継ぎ」）")
        if mode == "home" and home_uses_camera() and Path(config.VISION_FILE).name == "fake_vision.py":
            problems.append("live の家庭モードで幅をカメラで決められる設定なのに、仮の画像処理（tools/fake_vision.py）です。"
                            "VISION_FILE を本物にするか、HOME_WIDTH_METHOD をカメラ以外に決めてください")
        if mode == "cloak" and cloak_input == "keyboard":
            problems.append("live ではクロークモードを声で操作します（キーボードのコマンドは使いません）。"
                            "CLOAK_INPUT を \"voice\" にするか、--voice を付けてください")
        if mode == "cloak" and Path(config.VISION_FILE).name == "fake_vision.py":
            problems.append("live で仮の画像処理（tools/fake_vision.py）は使えません。VISION_FILE を本物にしてください")
    return problems


def home_uses_camera():
    """家庭モードで、幅をカメラで決めることがあるか（HOME_WIDTH_METHOD が camera、または None で camera を選べる）"""
    method = getattr(config, "HOME_WIDTH_METHOD", None)
    methods = getattr(config, "HOME_WIDTH_METHODS", ())
    return method == "camera" or (method is None and "camera" in methods)


def legacy_data_file():
    """前の保存先（リポジトリの中の body/data/people.json）"""
    return config.REPO / "body" / "data" / "people.json"


def needs_migration():
    """前の保存先に登録データがあり、今の環境の保存先にまだない（引き継がれていない）か"""
    legacy, current = legacy_data_file(), Path(config.DATA_FILE)
    return legacy.exists() and not current.exists() and not same_place(legacy, current)


def migration_notice():
    """引き継ぎの案内（画面に出す行）。必要なければ空"""
    if not needs_migration():
        return []
    return [f"前の保存先 {legacy_data_file()} に登録データがあります。今の保存先 {config.DATA_FILE} にはまだありません。",
            "今までの登録を使うなら、プログラムを止めてから、前のファイルを今の保存先へ写してください"
            "（自動では移しません。移し方は docs/profiles.md の「前の保存先からの引き継ぎ」）。"]


def describe():
    """起動時に出す 1 行"""
    return f"環境: {config.PROFILE} / 登録データ: {config.DATA_FILE}"
