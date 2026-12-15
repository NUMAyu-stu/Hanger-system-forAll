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
# 画像処理（measure）は使わない。円盤も使わない（GET は送らない）。
# 音声で聞き取れないときは、キーボード入力に切り替える。案内は vc.say で画面に出し、音声があれば読み上げる（voice_client.py）。
# ESP32 は自分の判断では落とさない。落とすかどうかはラズパイがモードを見て決める（docs/esp32-commands.md）。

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

    vc.say(f"ハンガー {n} の幅を {cm} センチに合わせます")
    mc.send(f"PUT:{n}:{cm}")
    vc.say("幅が変わったら、服を掛けてください。乾いたら自動で落とします")
    if cfg.MACHINE_MODE == "print":
        print(f"  （機械なしで試すときは「{CMD_FAKE_DRY}」で、乾いたことにできます）")


def make_dry_handler(mc):
    """家庭モード: ESP32 から DRY:番号 が来たら DROP:番号 を返す

    受信の途中で呼ばれるので、ここでは読み上げ（vc.say）をしない。読み上げで受信が止まらないように。
    """
    def handle(line):
        n = parse_dry(line)
        if n is None:
            return
        print(f"\n  ハンガー {n} が乾きました → 落とします", flush=True)
        mc.send(f"DROP:{n}")
    return handle


def parse_dry(line):
    """'DRY:3' → 3。形が違えば None"""
    kind, _, num = line.partition(":")
    if kind != "DRY" or not num.isdigit():
        return None
    return int(num)
