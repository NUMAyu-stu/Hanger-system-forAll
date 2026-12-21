# home.py
# 家庭モード。音声でサイズを言って伸縮ハンガーの幅を合わせ、乾いたら落とす。
#
#   1. 「掛ける」と言う
#   2. 幅を決める（home_width.py。Issue #13）       → 声で S/M/L・声で数・登録した人の肩幅・カメラの 4 つから
#   3. ハンガーから手を離して「動かして」と言う      → ここで初めてハンガーを動かす（PUT:番号:幅）
#   4. 幅が変わったら、服を掛ける
#   5. ESP32 が乾いたことを知らせてくる（DRY:番号）→ 落とす命令を返す（DROP:番号）
#
# ハンガーが動くのは、幅と確認の言葉の 2 つを聞いたあとだけ。聞き間違い 1 回では動かない。
# 範囲外の幅（config.HOME_WIDTH_RANGE_CM の外）では、確認まで進まない。
#
# 画像処理（measure）は、幅を「カメラ」で決めるときだけ使う。GET は送らない。
# ただし PR #27 の ESP32 は、円盤の初期化前は PUT:1 / DROP:1 も断る（落とす前に円盤を 1 番へ回すため）。
# そこで起動時に円盤の状態を表示し、準備ができていなければハンガーを動かさずに案内する（rack.check_ready）。
# 初期化は音声では受け付けない。キーボードの「python run.py --mode rack」で行う（家庭モードでの初期化の方法はチームで検討中）。
# 音声で聞き取れないときは、キーボード入力に切り替える。案内は vc.say で画面に出し、音声があれば読み上げる（voice_client.py）。
# ESP32 は自分の判断では落とさない。落とすかどうかはラズパイがモードを見て決める（docs/esp32-commands.md）。

import time

from . import home_width, rack
from .voice_client import Voice

CANCEL = "やめる"
CMD_HANG = "掛ける"
CMD_QUIT = "終わり"
CMD_FAKE_DRY = "乾いた"   # 機械なし（print）で試すときだけ使える。ESP32 の乾燥の通知の代わり


def run_home(cfg, mc):
    vc = Voice(cfg.VOICE_FILE)
    vision_cache = {}   # 幅を「カメラ」で決めるときに、画像処理を 1 回だけ読み込む
    print(f"家庭モード / 音声: {vc.path.name} / 機械: {cfg.MACHINE_MODE} / ハンガー {cfg.HOME_HANGER}")
    if vc.load_error:
        print("  注意:", vc.load_error, "（キーボード入力だけで動きます）")
    print(f"  [円盤] {rack.describe(mc.rack_status)}")
    if not rack.is_ready(mc.rack_status) and mc.connected:
        print("  （初期化は、家庭モードを終えて python run.py --mode rack で行います）")

    live = getattr(cfg, "PROFILE", "dev") == "live"
    commands = [CMD_HANG, CMD_QUIT]
    # 仮の「乾いた」は、機械なしで試すときだけ。本番（live）では使わない（Issue #31）
    if cfg.MACHINE_MODE == "print" and not live:
        commands.insert(1, CMD_FAKE_DRY)

    while True:
        cmd = vc.ask("何をしますか？", commands)
        if cmd is None and live:
            # 本番では、聞き取れなくても終わらず、また聞く（キーボードで終わらせる手段がないため）
            time.sleep(1.0)
            continue
        if cmd is None or cmd == CMD_QUIT:
            break
        if cmd == CMD_HANG:
            do_hang(cfg, vc, mc, vision_cache)
        elif cmd == CMD_FAKE_DRY:
            mc.simulate(f"DRY:{cfg.HOME_HANGER}")


def do_hang(cfg, vc, mc, vision_cache=None):
    n = cfg.HOME_HANGER
    # 幅を聞く前に確かめる（答えてから「動かせません」にならないように）
    ready = rack.check_ready(mc, vc.say)
    if not ready:
        return
    # 幅を決める（声で S/M/L・声で数・登録した人・カメラ。Issue #13。範囲外ならここで止まる）
    width = home_width.decide(cfg, vc, vision_cache)
    if width is None:
        return
    cm = width.cm

    word = cfg.HOME_CONFIRM_WORD
    ok = vc.ask(f"ハンガー {n} の幅を、{width.how}の {cm:g} センチに合わせます。"
                f"ハンガーから手を離して「{word}」と言ってください", [word, CANCEL])
    if ok != word:
        vc.say("やめました。ハンガーは動かしていません")
        return

    # ESP32 が受け付けたときだけ「幅が変わったら掛けて」と案内する（断られたのに待たせないように）。
    # 確かめてから送るまでの間（音声で答えている間）に接続が変わったら、送らずに取り消す
    result = rack.report(rack.send_checked(mc, f"PUT:{n}:{cm}", ready), mc, vc.say,
                         ok_text=f"ハンガー {n} の幅を {cm} センチに合わせます")
    if result == rack.NOT_DONE:
        vc.say("ハンガーの幅は変わりません")
        return
    if result == rack.UNKNOWN:
        # 返事がないだけで、届いて動いているかもしれない。「変わりません」とは言わない
        vc.say("幅が変わったか分かりません。動きが止まったのを確かめてから、服を掛けてください")
        return
    vc.say("幅が変わったら、服を掛けてください。乾燥の通知を受けたらロック解除を依頼します")
    if cfg.MACHINE_MODE == "print":
        print(f"  （機械なしで試すときは「{CMD_FAKE_DRY}」で、乾いたことにできます）")


def make_dry_handler(mc):
    """家庭モード: ESP32 から DRY:番号 が来たら DROP:番号 を返す

    受信の途中で呼ばれるので、ここでは読み上げ（vc.say）も、返事待ち（ticket.wait）もしない。
    受信が止まらないように。ESP32 が断ったときは machine.py が理由を表示する。

    DROP も、ほかの動かす命令と同じく、円盤の準備ができているときだけ送る（PR #40 レビュー）。
    その確認は machine.py が送る直前に最新の STATUS で行う（ここで覚えている状態は古いことがあるため）。
    準備ができていなければ送らず、machine.py が理由を表示する（同じ表示は繰り返さない）。
    ESP32 も DROP の前に自分で確かめる。
    """
    def handle(line):
        n = parse_dry(line)
        if n is None:
            return
        print(f"\n  ハンガー {n} が乾きました → 解除を依頼します", flush=True)
        mc.send(f"DROP:{n}")
    return handle


def parse_dry(line):
    """'DRY:3' → 3。形が違えば None"""
    kind, _, num = line.partition(":")
    if kind != "DRY" or not num.isdigit():
        return None
    return int(num)
