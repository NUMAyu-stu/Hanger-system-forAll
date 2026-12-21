# rack.py
# 円盤（ラック）の準備状態の確認と、人が確かめてから行う初期化。ラズパイ側。
#
# ESP32 側の決まりは PR #27 の提案（docs/esp32-commands.md の「起動と円盤の初期化」。チームの合意前）:
#   - ESP32 は起動しても円盤を回さない。INIT を受け取るまで GET / PUT:1 / DROP:1 を NOT_READY で断る
#   - ESP32 は円盤の実際の角度を測れない。だから「人が目で位置を確かめてから」SET / INIT を送る
#
# ラズパイ側の方針:
#   1. つながったら自動で STATUS を聞く（STATUS は回さないので安全）。machine.py が行う
#   2. 状態を分かりやすい言葉で表示する（describe）
#   3. 準備ができていなければ、動かす命令を送らずに案内する（check_ready）
#   4. 円盤が回る INIT と、位置を申告する SET は、キーボードで yes と答えたときだけ送る。音声では受け付けない
#      （聞き間違いで円盤が回らないように）。自動では送らない。返事がなくても送り直さない
#
# STATUS を知らない古いスケッチ（今の main のスケッチ）には、準備の確認なしで今までどおり命令を送る。

import time

from .machine import STATUS_UNKNOWN, STATUS_UNSUPPORTED, explain_error

INIT_POLL_SEC = 1.0      # 初期化中に STATUS を聞き直す間隔
INIT_LIMIT_SEC = 30.0    # 初期化の完了をこの秒数まで待つ（過ぎても INIT は送り直さない）


def as_status(status):
    """状態を文字列にそろえる（試験用の偽の機械などで文字列でなければ「不明」）"""
    return status if isinstance(status, str) else STATUS_UNKNOWN


def describe(status):
    """円盤の状態を、利用者向けの一文にする"""
    status = as_status(status)
    kind, _, num = status.partition(":")
    if kind == "READY":
        return f"円盤の準備ができています（今は {num} 番）"
    if kind == "INIT_REQUIRED":
        return (f"円盤が初期化されていません。記録では {num} 番の位置です。"
                f"円盤が {num} 番で止まっているか目で確かめ、合っていれば init を入力してください")
    if kind == "CALIBRATION_REQUIRED":
        return ("円盤の位置が分かりません。円盤が何番の位置で止まっているか確かめて、"
                "set <番号> を入力してください（そのあと init）")
    if kind == "INITIALIZING":
        return "円盤を初期化しています。しばらく待ってください"
    if kind == "MOVING":
        return "円盤やハンガーが動作中か、点検・復旧待ちです。しばらく待ってから status で確かめてください"
    if kind == "STORAGE_ERROR":
        return "ESP32 の記録の保存に失敗しています。使うのをやめて、ESP32 担当に連絡してください"
    if kind == "INIT_FAILED":
        return "ESP32 の起動時の準備に失敗しています。使うのをやめて、ESP32 担当に連絡してください"
    if status == STATUS_UNSUPPORTED:
        return "この ESP32 には円盤の準備確認の仕組みがありません（今までどおり動かします）"
    if status == STATUS_UNKNOWN:
        return "円盤の状態がまだ分かりません（ESP32 につながっていないか、返事がありません）"
    return f"円盤の状態: {status}"


def is_ready(status):
    """動かす命令（GET / PUT / DROP）を送ってよい状態か"""
    status = as_status(status)
    return status.startswith("READY:") or status == STATUS_UNSUPPORTED


def make_status_handler():
    """STATUS:… の知らせを受け取って表示する関数。同じ状態が続くときは繰り返し表示しない"""
    last = {"status": None}

    def handle(line):
        status = line[len("STATUS:"):]
        if status == last["status"]:
            return
        last["status"] = status
        print(f"\n  [円盤] {describe(status)}", flush=True)
    return handle


def check_ready(mc, say):
    """動かす命令の前に呼ぶ。送ってよければ True。だめなら理由を案内して False"""
    if not mc.connected:
        say("ESP32 につながっていません。電源と Bluetooth を確かめてください")
        return False
    if is_ready(mc.rack_status):
        return True
    say("ハンガーの準備ができていないので、動かせません")
    print(f"  （{describe(mc.rack_status)}）")
    return False


def report(ticket, mc, say, ok_text, fail_tail=""):
    """送った命令の結果を待って案内する。受け付けられたら True

    ok_text   受け付けられたときの案内
    fail_tail 断られたときに足す一言（例: 登録は残っています）
    """
    if ticket is None:
        say("ESP32 につながっていないので、命令を送れませんでした")
        if fail_tail:
            say(fail_tail)
        return False
    result = ticket.wait(mc.reply_timeout)
    if ticket.ok:
        if ok_text:
            say(ok_text)
        return True
    if result is None or result == "NO_REPLY":
        # 届いて動いているかもしれないので、送り直さない。手を近づけないよう案内する
        say("ESP32 から返事がありません。動くかどうか分からないので、ハンガーに手を近づけないでください")
        print("  （status で状態を確かめてください。命令は送り直しません）")
    elif result == "DISCARDED":
        say("通信が切れたので、命令を取り消しました。つながってから、もう一度操作してください")
    else:
        say(f"ハンガーが命令を受け付けませんでした。{explain_error(result)}")
        print(f"  （{result}）")
    if fail_tail:
        say(fail_tail)
    return False


def confirm(question):
    """キーボードで yes と入力したときだけ True（音声では受け付けない）"""
    try:
        answer = input(f"  {question}\n  よければ yes と入力してください: ").strip().lower()
    except EOFError:
        return False
    if answer != "yes":
        print("  やめました（何も送っていません）")
        return False
    return True


def do_status(mc):
    """STATUS を聞き直して表示する"""
    t = mc.send("STATUS")
    if t is None:
        print("  ESP32 につながっていません")
        return
    t.wait(mc.reply_timeout)
    print(f"  [円盤] {describe(mc.rack_status)}")


def do_set(mc, arg, hanger_count):
    """今の円盤の位置を申告する（円盤は動かない）"""
    if not arg.isdigit() or not 1 <= int(arg) <= hanger_count:
        print(f"  使い方: set <番号>（1〜{hanger_count}）")
        return
    n = int(arg)
    kind = mc.rack_status.split(":")[0]
    if kind not in ("CALIBRATION_REQUIRED", "INIT_REQUIRED"):
        print(f"  今は位置を申告する必要がありません（{describe(mc.rack_status)}）")
        return
    if not confirm(f"円盤が {n} 番の位置でぴったり止まっていることを、目で確かめましたか？"
                   "（分からないときは推測で入力しないでください）"):
        return
    t = mc.send(f"SET:{n}")
    if t is None:
        print("  ESP32 につながっていません")
        return
    result = t.wait(mc.reply_timeout)
    if t.ok:
        print(f"  {n} 番として登録しました")
    else:
        print(f"  登録できませんでした: {result or '返事がありません'}")


def do_init(mc):
    """円盤を 1 番へ戻して準備完了にする（円盤が回る）"""
    kind, _, num = mc.rack_status.partition(":")
    if kind == "READY":
        print(f"  もう準備ができています（今は {num} 番）。1 番へ戻すときは GET:1 を使います")
        return
    if kind != "INIT_REQUIRED":
        print(f"  今は初期化できません（{describe(mc.rack_status)}）")
        return
    if not confirm(f"円盤が回ります。円盤が記録どおり {num} 番の位置にあること、"
                   "周りに手や物がないことを確かめましたか？"):
        return
    t = mc.send("INIT")
    if t is None:
        print("  ESP32 につながっていません")
        return
    result = t.wait(mc.reply_timeout)
    if not t.ok:
        print(f"  初期化を始められませんでした: {result or '返事がありません'}（INIT は送り直しません）")
        return
    print("  初期化を始めました")
    deadline = time.monotonic() + INIT_LIMIT_SEC
    while mc.rack_status.startswith("INITIALIZING") or mc.rack_status.startswith("INIT_REQUIRED"):
        if time.monotonic() >= deadline:
            print("  初期化が終わったか確かめられません。status で確かめてください（INIT は送り直しません）")
            return
        time.sleep(INIT_POLL_SEC)
        t = mc.send("STATUS")
        if t is None:
            print("  通信が切れました。つながってから status で確かめてください")
            return
        t.wait(mc.reply_timeout)
    print(f"  [円盤] {describe(mc.rack_status)}")
