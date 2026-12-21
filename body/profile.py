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
        if mode == "cloak" and cloak_input == "keyboard":
            problems.append("live ではクロークモードを声で操作します（キーボードのコマンドは使いません）。"
                            "CLOAK_INPUT を \"voice\" にするか、--voice を付けてください")
        if mode == "cloak" and Path(config.VISION_FILE).name == "fake_vision.py":
            problems.append("live で仮の画像処理（tools/fake_vision.py）は使えません。VISION_FILE を本物にしてください")
    return problems


def describe():
    """起動時に出す 1 行"""
    return f"環境: {config.PROFILE} / 登録データ: {config.DATA_FILE}"
