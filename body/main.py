# main.py
# 本体の入口。起動時にモードを選ぶ。
#
#   python3 run.py                 ← config.MODE のモード（既定はクロークモード）
#   python3 run.py --mode cloak    ← クロークモード（このファイル）
#   python3 run.py --mode home     ← 家庭モード（home.py）
#
# クロークモードのコマンド:
#   reg <名前>     カメラの前の人を測って登録し、ハンガーを割り当てる
#   get <名前>     名前でハンガーを呼び出す
#   face           カメラの前の人を顔で判定してハンガーを呼び出す
#   del <名前>     登録を消してハンガーを空ける
#   list           登録状況を表示
#   quit           終了
#
# 起動: リポジトリのフォルダで  python3 run.py
#
# 画像処理は config.VISION_FILE のファイルの measure 関数だけを使う（PROTOCOL.md）。
# 画像処理が読み込めなくても get / del / list は使える。
#
# 利用者への案内は vc.say で画面に出し、音声（config.VOICE_FILE）があれば読み上げる（voice_client.py）。
# 下の do_ 関数は vc を省略できる（省略すると画面に出すだけ）。

import argparse

from . import config, machine
from .home import make_dry_handler, parse_dry, run_home
from .store import Store
from .voice_client import Voice
from .vision_client import Vision, VisionError
from .weight_report import make_weight_handler

MODES = ("cloak", "home")


def say(vc, text):
    """案内を出す。vc がなければ画面に出すだけ"""
    if vc is None:
        print(f"  {text}")
    else:
        vc.say(text)


def measure(vs, st, want_shoulder, vc=None):
    """画像処理に測ってもらう。だめなら理由を表示して None"""
    try:
        s = vs.scan(want_shoulder, st.faces())
    except VisionError as e:
        print("  測定失敗:", e)
        return None
    if s.note:
        print("  画像処理より:", s.note)
    if want_shoulder and not config.SHOULDER_MIN_CM <= s.shoulder_cm <= config.SHOULDER_MAX_CM:
        say(vc, f"肩幅 {s.shoulder_cm} センチは範囲外です。もう一度測ってください")
        return None
    return s


def score_text(s):
    return f"（類似度 {s.score:.2f}）" if s.score is not None else ""


def show_score(s):
    """類似度を画面にだけ出す（読み上げない）"""
    if s.score is not None:
        print(f"  {score_text(s)}")


def do_register(vs, st, mc, name, vc=None):
    if st.find(name) is not None:
        say(vc, f"{name} さんはすでに登録されています")
        print("  （del で消してから登録し直してください）")
        return
    if st.free_count() == 0:
        say(vc, "空いているハンガーがありません")
        return

    say(vc, "カメラの正面に立ってください。測定します")
    s = measure(vs, st, want_shoulder=True, vc=vc)
    if s is None:
        return
    if s.match is not None:
        say(vc, f"この顔は {s.match} さんとして登録済みです")
        show_score(s)
        return

    p = st.register(name, s.shoulder_cm, s.face)
    say(vc, f"{p.name} さんを登録しました。ハンガー {p.hanger} 番です")
    print(f"  （肩幅 {p.shoulder_cm} cm）")
    mc.send(f"PUT:{p.hanger}:{p.shoulder_cm}")


def do_get_by_name(st, mc, name, vc=None):
    p = st.find(name)
    if p is None:
        say(vc, f"{name} さんは登録されていません")
        return
    say(vc, f"{p.name} さんのハンガー {p.hanger} 番を呼び出します")
    mc.send(f"GET:{p.hanger}")


def do_get_by_face(vs, st, mc, vc=None):
    if not st.faces():
        say(vc, "顔が登録されている人がいません")
        return
    say(vc, "カメラの正面を向いてください。顔を確認します")
    s = measure(vs, st, want_shoulder=False, vc=vc)
    if s is None:
        return
    if s.match is None:
        say(vc, "登録された人が見つかりません")
        show_score(s)
        return
    p = st.find(s.match)
    show_score(s)
    say(vc, f"{p.name} さんと判定しました。ハンガー {p.hanger} 番を呼び出します")
    mc.send(f"GET:{p.hanger}")


def do_delete(st, name, vc=None):
    p = st.remove(name)
    if p is None:
        say(vc, f"{name} さんは登録されていません")
        return
    say(vc, f"{p.name} さんの登録を消しました。ハンガー {p.hanger} 番が空きました")


def make_cloak_dry_handler():
    """クロークモード: ESP32 から DRY:番号 が来ても落とさない（知らせるのはハンガーごとに 1 回だけ）"""
    told = set()

    def handle(line):
        n = parse_dry(line)
        if n is None or n in told:
            return
        told.add(n)
        print(f"\n  [機械] ハンガー {n} から乾燥の知らせが来ました（クロークモードなので落としません）", flush=True)
    return handle


def main(argv=None):
    parser = argparse.ArgumentParser(description="ハンガー管理システム")
    parser.add_argument("--mode", choices=MODES, default=config.MODE,
                        help="cloak: クロークモード / home: 家庭モード（既定は body/config.py の MODE）")
    args = parser.parse_args(argv)

    mc = machine.open_machine(config)
    if args.mode == "home":
        on_dry = make_dry_handler(mc)
    else:
        on_dry = make_cloak_dry_handler()
    on_weight = make_weight_handler(config.SHOW_WEIGHT_REPORT)

    def on_event(line):
        """ESP32 からの知らせを振り分ける（docs/esp32-commands.md）"""
        if line.startswith("WEIGHT:"):
            on_weight(line)
        else:
            on_dry(line)
    mc.on_event = on_event

    try:
        if args.mode == "home":
            run_home(config, mc)
        else:
            run_cloak(mc)
    except KeyboardInterrupt:
        pass
    finally:
        mc.close()


def run_cloak(mc):
    st = Store(config.DATA_FILE, config.HANGER_COUNT)
    vs = Vision(config.VISION_FILE)
    vc = Voice(config.VOICE_FILE)
    print(f"クロークモード / 画像処理: {vs.path.name} / 音声: {vc.path.name} / 機械: {config.MACHINE_MODE}")
    if vs.load_error:
        print("  注意:", vs.load_error)
    if vc.load_error:
        print("  注意:", vc.load_error, "（画面の表示だけで動きます）")
    print("コマンド: reg <名前> / get <名前> / face / del <名前> / list / quit")

    while True:
        try:
            line = input("> ").strip()
        except EOFError:
            break
        cmd, _, arg = line.partition(" ")
        arg = arg.strip()

        if cmd in ("reg", "get", "del") and arg == "":
            print(f"  使い方: {cmd} <名前>")
        elif cmd == "reg":
            do_register(vs, st, mc, arg, vc=vc)
        elif cmd == "get":
            do_get_by_name(st, mc, arg, vc=vc)
        elif cmd == "face":
            do_get_by_face(vs, st, mc, vc=vc)
        elif cmd == "del":
            do_delete(st, arg, vc=vc)
        elif cmd == "list":
            st.show()
        elif cmd == "quit":
            break
        elif cmd != "":
            print("  reg / get / face / del / list / quit のどれかを入力してください")

