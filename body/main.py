# main.py
# 本体の入口。起動時にモードを選ぶ。
#
#   python3 run.py                 ← config.MODE のモード（既定はクロークモード）
#   python3 run.py --mode cloak    ← クロークモード（このファイル）
#   python3 run.py --mode home     ← 家庭モード（home.py）
#   python3 run.py --mode rack     ← 円盤の点検（キーボードだけ。status / set / init。rack.py）
#
# クロークモードのコマンド:
#   reg <名前>     カメラの前の人を測って登録し、ハンガーを割り当てる
#   get <名前>     名前でハンガーを呼び出す
#   face           カメラの前の人を顔で判定してハンガーを呼び出す
#   del <名前>     登録を消してハンガーを空ける
#   list           登録状況を表示
#   status         円盤の準備状態を聞き直す
#   set <番号>     円盤の今の位置を申告する（目で確かめてから。円盤は動かない）
#   init           円盤を 1 番へ戻して準備完了にする（目で確かめてから。円盤が回る）
#   quit           終了
#
# 動かす命令（GET / PUT）は、円盤の準備ができているときだけ送る（rack.check_ready）。
# 送ったあとは ESP32 の返事を待ち、受け付けられたか・断られたかを案内する（rack.report）。
# 断られても登録は取り消さない（取り消すかどうかはチームで検討中）。そのことを案内する。
#
# 起動: リポジトリのフォルダで  python3 run.py
#
# 画像処理は config.VISION_FILE のファイルの measure 関数だけを使う（PROTOCOL.md）。
# 画像処理が読み込めなくても get / del / list は使える。
#
# 利用者への案内は vc.say で画面に出し、音声（config.VOICE_FILE）があれば読み上げる（voice_client.py）。
# 下の do_ 関数は vc を省略できる（省略すると画面に出すだけ）。

import argparse

from . import cloak_voice, config, machine, profile, rack
from .keyboard_keys import read_half_width
from .home import make_dry_handler, open_cycle, parse_dry, run_home
from .store import Store, StoreError, StoreSaveError
from .voice_client import Voice
from .vision_client import Vision, VisionError
from .weight_report import make_weight_handler

MODES = ("cloak", "home", "rack")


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
    # 測ってから断られると「登録はされたのに動かない」になるので、先に確かめる
    ready = rack.check_ready(mc, lambda t: say(vc, t))
    if not ready:
        return

    say(vc, "カメラの正面に立ってください。測定します")
    s = measure(vs, st, want_shoulder=True, vc=vc)
    if s is None:
        return
    if s.match is not None:
        say(vc, f"この顔は {s.match} さんとして登録済みです")
        show_score(s)
        return

    try:
        p = st.register(name, s.shoulder_cm, s.face)
    except StoreSaveError as e:
        # 保存できなければ登録もしていない（メモリも元のまま）。ハンガーにも命令を送らない
        say(vc, "登録データを保存できなかったので、登録しませんでした")
        print(f"  （{e}）")
        return
    if p is None:
        say(vc, "空いているハンガーがありません")
        return
    say(vc, f"{p.name} さんを登録しました。ハンガー {p.hanger} 番です")
    print(f"  （肩幅 {p.shoulder_cm} cm）")
    # 測っている間に接続が変わったら、送らずに取り消す（確かめたのは前の接続の状態なので）
    rack.report(rack.send_checked(mc, f"PUT:{p.hanger}:{p.shoulder_cm}", ready), mc, lambda t: say(vc, t),
                ok_text="",
                fail_tail=f"登録は残っています。やり直すときは del {p.name} で消してから登録してください",
                unknown_tail="登録は残っています")


def call_hanger(mc, p, vc=None):
    """GET を送り、受け付けられたら案内する"""
    ready = rack.check_ready(mc, lambda t: say(vc, t))
    if not ready:
        return
    rack.report(rack.send_checked(mc, f"GET:{p.hanger}", ready), mc, lambda t: say(vc, t),
                ok_text=f"{p.name} さんのハンガー {p.hanger} 番を呼び出します")


def do_get_by_name(st, mc, name, vc=None):
    p = st.find(name)
    if p is None:
        say(vc, f"{name} さんは登録されていません")
        return
    call_hanger(mc, p, vc)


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
    say(vc, f"{p.name} さんと判定しました")
    call_hanger(mc, p, vc)


def do_delete(st, name, vc=None):
    try:
        p = st.remove(name)
    except StoreSaveError as e:
        say(vc, "登録データを保存できなかったので、消しませんでした")
        print(f"  （{e}）")
        return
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
    parser.add_argument("--env", choices=config.PROFILES,
                        help="dev: 開発 / test: 試験 / live: 本番（既定は環境変数 HANGER_ENV。なければ dev）")
    parser.add_argument("--voice", action="store_true",
                        help="クロークモードを、その場だけ声で操作する（既定は body/config.py の CLOAK_INPUT。cloak_voice.py）")
    args = parser.parse_args(argv)

    # ESP32 にも登録データにも触る前に、環境と設定の組み合わせを確かめる（Issue #31）
    if args.env:
        profile.apply(args.env)
    print(profile.describe())
    # クロークモードの操作のしかた。config.CLOAK_INPUT を、--voice のときだけその場で上書きする
    cloak_input = "voice" if args.voice else config.CLOAK_INPUT
    problems = profile.check(args.mode, cloak_input)
    if problems:
        print("この設定では起動できません:")
        for p in problems:
            print(f"  - {p}")
        print("  （環境の決まりは docs/profiles.md）")
        return 2
    for line in profile.migration_notice():   # dev / test では案内だけして続ける（live は上で止まる）
        print(f"  注意: {line}")

    mc = machine.open_machine(config)
    cycle = None
    if args.mode == "home":
        # 家庭モードの工程の記録（服 1 枚ごとの循環。home_cycle.py）。DRY → DROP もこれを見て 1 回だけ
        cycle = open_cycle(config)
        on_dry = make_dry_handler(mc, cycle, config)
    else:
        on_dry = make_cloak_dry_handler()
    on_weight = make_weight_handler(config.SHOW_WEIGHT_REPORT)
    on_status = rack.make_status_handler()

    def on_event(line):
        """ESP32 からの知らせを振り分ける（docs/esp32-commands.md）"""
        if line.startswith("WEIGHT:"):
            on_weight(line)
        elif line.startswith("STATUS:"):
            on_status(line)
        else:
            on_dry(line)
    mc.on_event = on_event

    code = 0
    try:
        if args.mode == "home":
            run_home(config, mc, cycle)
        elif args.mode == "rack":
            run_rack(mc)
        else:
            # live で "keyboard" のときは、上の profile.check で止めている（Issue #38）
            code = run_cloak(mc, voice=cloak_input == "voice") or 0
    except KeyboardInterrupt:
        pass
    finally:
        mc.close()
    return code


def run_cloak(mc, voice=False):
    """クロークモード。登録データを安全に使えないときは起動せずに 1 を返す

    voice が真なら声で操作する（cloak_voice.py）。偽ならキーボードのコマンド（開発用）
    """
    try:
        st = Store(config.DATA_FILE, config.HANGER_COUNT)
    except StoreError as e:
        # 壊れた登録データを空のデータとして扱って、勝手に新しく割り当てを始めない（Issue #32）
        print("クロークモードを起動できません。")
        print(f"  {e}")
        return 1
    except OSError as e:
        print(f"クロークモードを起動できません。登録データを読めません（{e}）")
        return 1
    vs = Vision(config.VISION_FILE)
    vc = Voice(config.VOICE_FILE)
    print(f"クロークモード / 画像処理: {vs.path.name} / 音声: {vc.path.name} / 機械: {config.MACHINE_MODE}")
    if vs.load_error:
        print("  注意:", vs.load_error)
    if vc.load_error:
        print("  注意:", vc.load_error, "（画面の表示だけで動きます）")
    if voice:
        print(f"  声で操作します / [円盤] {rack.describe(mc.rack_status)}")
        cloak_voice.run(config, st, vs, vc, mc, allow_quit=config.PROFILE != "live")
        return None
    print("コマンド（半角英数字。名前も sato のように半角）: reg <名前> / get <名前> / face / del <名前> / list / status / set <番号> / init / quit")
    print(f"  [円盤] {rack.describe(mc.rack_status)}")

    while True:
        line = read_half_width("> ")
        if line is None:
            break
        cmd, _, arg = line.partition(" ")
        cmd, arg = cmd.lower(), arg.strip()

        if run_rack_command(mc, cmd, arg):
            continue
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
            print("  reg / get / face / del / list / status / set / init / quit のどれかを入力してください")


def run_rack_command(mc, cmd, arg):
    """円盤の点検のコマンドなら実行して True"""
    if cmd == "status":
        rack.do_status(mc)
    elif cmd == "set":
        rack.do_set(mc, arg, config.HANGER_COUNT)
    elif cmd == "init":
        rack.do_init(mc)
    else:
        return False
    return True


def run_rack(mc):
    """円盤の点検モード（キーボードだけ）。家庭モードの前に初期化するときなどに使う"""
    print(f"円盤の点検 / 機械: {config.MACHINE_MODE}")
    print("コマンド: status / set <番号> / init / quit")
    print(f"  [円盤] {rack.describe(mc.rack_status)}")
    while True:
        line = read_half_width("> ")
        if line is None:
            break
        cmd, _, arg = line.partition(" ")
        cmd = cmd.lower()
        if cmd == "quit":
            break
        if not run_rack_command(mc, cmd, arg.strip()) and cmd != "":
            print("  status / set <番号> / init / quit のどれかを入力してください")

