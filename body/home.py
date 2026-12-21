# home.py
# 家庭モード。音声でサイズを言って伸縮ハンガーの幅を合わせ、乾いたら落とす。
#
#   1. 「掛ける」と言う
#   2. 服のサイズ（S / M / L）を言う                 → config.HOME_SIZE_CM で幅（cm）に直す
#   3. ハンガーから手を離して「動かして」と言う      → ここで初めてハンガーを動かす（PUT:番号:幅）
#   4. 幅が変わったら、服を掛ける
#   5. ESP32 が乾いたことを知らせてくる（DRY:番号）→ 落とす命令を返す（DROP:番号）
#
# ハンガーが動くのは、サイズと確認の言葉の 2 つを聞いたあとだけ。聞き間違い 1 回では動かない。
#
# 画像処理（measure）は使わない。GET は送らない。
# ただし PR #27 の ESP32 は、円盤の初期化前は PUT:1 / DROP:1 も断る（落とす前に円盤を 1 番へ回すため）。
# そこで起動時に円盤の状態を表示し、準備ができていなければハンガーを動かさずに案内する（rack.check_ready）。
# 初期化は音声では受け付けない。キーボードの「python run.py --mode rack」で行う（家庭モードでの初期化の方法はチームで検討中）。
# 音声で聞き取れないときは、キーボード入力に切り替える。案内は vc.say で画面に出し、音声があれば読み上げる（voice_client.py）。
# ESP32 は自分の判断では落とさない。落とすかどうかはラズパイがモードを見て決める（docs/esp32-commands.md）。

from . import rack
from .voice_client import Voice

CANCEL = "やめる"
CMD_HANG = "掛ける"
CMD_QUIT = "終わり"
CMD_FAKE_DRY = "乾いた"   # 機械なし（print）で試すときだけ使える。ESP32 の乾燥の通知の代わり


def run_home(cfg, mc):
    vc = Voice(cfg.VOICE_FILE)
    print(f"家庭モード / 音声: {vc.path.name} / 機械: {cfg.MACHINE_MODE} / ハンガー {cfg.HOME_HANGER}")
    if vc.load_error:
        print("  注意:", vc.load_error, "（キーボード入力だけで動きます）")
    print(f"  [円盤] {rack.describe(mc.rack_status)}")
    if not rack.is_ready(mc.rack_status) and mc.connected:
        print("  （初期化は、家庭モードを終えて python run.py --mode rack で行います）")

    commands = [CMD_HANG, CMD_QUIT]
    if cfg.MACHINE_MODE == "print":
        commands.insert(1, CMD_FAKE_DRY)

    while True:
        cmd = vc.ask("何をしますか？", commands)
        if cmd is None or cmd == CMD_QUIT:
            break
        if cmd == CMD_HANG:
            do_hang(cfg, vc, mc)
        elif cmd == CMD_FAKE_DRY:
            mc.simulate(f"DRY:{cfg.HOME_HANGER}")


def do_hang(cfg, vc, mc):
    n = cfg.HOME_HANGER
    # サイズを聞く前に確かめる（答えてから「動かせません」にならないように）
    ready = rack.check_ready(mc, vc.say)
    if not ready:
        return
    sizes = list(cfg.HOME_SIZE_CM)
    size = vc.ask("服のサイズを言ってください", sizes + [CANCEL])
    if size is None or size == CANCEL:
        vc.say("やめました")
        return
    cm = float(cfg.HOME_SIZE_CM[size])

    word = cfg.HOME_CONFIRM_WORD
    ok = vc.ask(f"ハンガー {n} の幅を {size}（{cm} cm）に合わせます。"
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

    DROP も、ほかの動かす命令と同じく、円盤の準備ができているときだけ送る（PR #40 レビュー③）。
    ESP32 も DROP の前に自分で確かめるが、ラズパイ側でも準備ができていないのに解除を依頼しない。
    ESP32 は乾燥が続く間 DRY を送り直すので、準備ができれば次の DRY で依頼する。
    準備ができていない案内は、状態が変わったときだけ出す（DRY は 10 秒ごとに届くため）。
    """
    told = {"status": None}

    def handle(line):
        n = parse_dry(line)
        if n is None:
            return
        status = rack.status_of(mc)
        if not rack.is_ready(status):
            if told["status"] != status:
                told["status"] = status
                print(f"\n  ハンガー {n} が乾きましたが、円盤の準備ができていないので解除を依頼しません"
                      f"（{rack.describe(status)}）", flush=True)
            return
        told["status"] = None
        print(f"\n  ハンガー {n} が乾きました → 解除を依頼します", flush=True)
        mc.send(f"DROP:{n}")
    return handle


def parse_dry(line):
    """'DRY:3' → 3。形が違えば None"""
    kind, _, num = line.partition(":")
    if kind != "DRY" or not num.isdigit():
        return None
    return int(num)
