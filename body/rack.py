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
#   3. 準備ができていなければ、動かす命令（GET / PUT / DROP）を送らずに案内する（check_ready / is_ready）
#   4. 円盤が回る INIT と、位置を申告する SET は、キーボードで yes と答えたときだけ送る。音声では受け付けない
#      （聞き間違いで円盤が回らないように）。自動では送らない。返事がなくても送り直さない
#   5. 確かめてから送るまでの間に、切断・再接続や状態の変化があったら、送らずに取り消して確認し直してもらう
#      （確かめたのは前の接続・前の状態なので）。準備の確認も同じ: 確かめたときの接続でしか送らない
#   6. 返事がないとき・書き込み中に通信エラーが起きたときは「動いたかどうか分からない」として案内する
#      （動かなかったとは言わない）
#   7. 動かす命令は、送る直前に machine.py が STATUS を聞き直し、READY のときだけ送る
#      （前の命令のあとなどで、覚えている READY が古いことがあるため）
#
# STATUS を知らない古いスケッチ（今の main のスケッチ）に動かす命令を送るかは、config.RACK_REQUIRE_STATUS で決める。

import time

from . import config
from .keyboard_keys import normalize
from .machine import STATUS_UNKNOWN, STATUS_UNSUPPORTED, explain_error, status_allows_motion

INIT_POLL_SEC = 1.0      # 初期化中に STATUS を聞き直す間隔
INIT_LIMIT_SEC = 30.0    # 初期化の完了をこの秒数まで待つ（過ぎても INIT は送り直さない）

# report() の結果
DONE = "done"            # ESP32 が受け付けた（動作完了ではない）
NOT_DONE = "not_done"    # 送らなかった・断られた（動いていない）
UNKNOWN = "unknown"      # 返事がない（届いて動いているかもしれない）


def as_status(status):
    """状態を文字列にそろえる（試験用の偽の機械などで文字列でなければ「不明」）"""
    return status if isinstance(status, str) else STATUS_UNKNOWN


def status_of(mc):
    """機械の円盤の状態。状態を持たない機械（試験用の偽物など）は「準備確認の仕組みなし」"""
    return as_status(getattr(mc, "rack_status", STATUS_UNSUPPORTED))


def session_of(mc):
    """今の接続の目印。持たない機械は None（接続の確認なしで送る）"""
    fn = getattr(mc, "session_token", None)
    return fn() if callable(fn) else None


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
        if config.RACK_REQUIRE_STATUS:
            return ("この ESP32 は円盤の準備確認（STATUS）に対応していないので、動かす命令は送りません"
                    "（PR #27 以降のスケッチを書き込んでください）")
        return "この ESP32 には円盤の準備確認の仕組みがありません（今までどおり動かします）"
    if status == STATUS_UNKNOWN:
        return "円盤の状態がまだ分かりません（ESP32 につながっていないか、返事がありません）"
    return f"円盤の状態: {status}"


def is_ready(status):
    """動かす命令（GET / PUT / DROP）を送ってよい状態か（machine.py と同じ決まり）"""
    return status_allows_motion(as_status(status), config.RACK_REQUIRE_STATUS)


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


class Ready:
    """check_ready の結果。送ってよいときは真。session は確かめたときの接続の目印"""

    def __init__(self, ok, session=None):
        self.ok = ok
        self.session = session

    def __bool__(self):
        return self.ok


def check_ready(mc, say):
    """動かす命令の前に呼ぶ。送ってよければ真の Ready（その接続の目印つき）。だめなら理由を案内して偽

    送るときは mc.send(命令, session=ready.session) とする。確かめてから送るまでの間に
    切断・再接続があったら、その命令は送られずに取り消される（machine.send）。
    """
    if not getattr(mc, "connected", True):
        say("ESP32 につながっていません。電源と Bluetooth を確かめてください")
        return Ready(False)
    status = status_of(mc)
    if not is_ready(status) and status != STATUS_UNSUPPORTED:
        # 覚えている状態が古いだけかもしれない（動作が終わって READY に戻ったなど）。聞き直してから決める
        t = mc.send("STATUS")
        if t is not None:
            t.wait(getattr(mc, "reply_timeout", 5.0))
        status = status_of(mc)
    # ここで READY でも、送る直前に machine.py がもう一度 STATUS で確かめる
    if is_ready(status):
        return Ready(True, session_of(mc))
    say("ハンガーの準備ができていないので、動かせません")
    print(f"  （{describe(status)}）")
    return Ready(False)


def send_checked(mc, text, ready):
    """check_ready で確かめた接続のときだけ送る"""
    if ready.session is None:
        return mc.send(text)
    return mc.send(text, session=ready.session)


def report(ticket, mc, say, ok_text, fail_tail="", unknown_tail=""):
    """送った命令の結果を待って案内する。DONE / NOT_DONE / UNKNOWN を返す

    ok_text      受け付けられたときの案内
    fail_tail    送らなかった・断られたときに足す一言（例: 登録は残っています）
    unknown_tail 返事がなかったときに足す一言
    """
    if ticket is None:
        say("ESP32 につながっていないので、命令を送れませんでした")
        if fail_tail:
            say(fail_tail)
        return NOT_DONE
    result = ticket.wait(getattr(mc, "reply_timeout", 5.0))
    if ticket.ok:
        if ok_text:
            say(ok_text)
        return DONE
    if result is None or result == "NO_REPLY":
        # 届いて動いているかもしれない。動かなかったとは言わず、送り直さず、手を近づけないよう案内する
        say("ESP32 から返事がありません。動いたかどうか分からないので、ハンガーに手を近づけないでください")
        print("  （status で状態を確かめてください。命令は送り直しません）")
        if unknown_tail:
            say(unknown_tail)
        return UNKNOWN
    if result == "DISCARDED":
        say("通信が切れた（つなぎ直した）ので、命令を取り消しました。状態を確かめてから、もう一度操作してください")
    elif result == "NOT_READY_PI":
        # 送る直前の STATUS で、準備ができていなかった（前の動作の途中など）。ESP32 には送っていない
        say("ハンガーの準備ができていないので、動かしませんでした。少し待ってから、もう一度操作してください")
        print(f"  （{describe(status_of(mc))}）")
    else:
        say(f"ハンガーが命令を受け付けませんでした。{explain_error(result)}")
        print(f"  （{result}）")
    if fail_tail:
        say(fail_tail)
    return NOT_DONE


def confirm(question):
    """キーボードで yes と入力したときだけ True（音声では受け付けない）"""
    try:
        answer = normalize(input(f"  {question}\n  よければ yes と入力してください: "))
    except EOFError:
        return False
    if answer != "yes":
        print("  やめました（何も送っていません）")
        return False
    return True


def confirmed_send(mc, text, question, status_before):
    """人に確かめてもらってから送る。確かめている間に接続か状態が変わったら、送らずに取り消す

    戻り値: 送った Ticket。送らなかったら None
    """
    session = session_of(mc)
    if not confirm(question):
        return None
    if session_of(mc) is not session or not getattr(mc, "connected", True):
        print("  確かめている間に通信が切れた（つなぎ直した）ので、取り消しました。"
              "status で状態を確かめてから、もう一度やり直してください")
        return None
    if status_of(mc) != status_before:
        print(f"  確かめている間に円盤の状態が変わったので、取り消しました（{describe(status_of(mc))}）。"
              "もう一度やり直してください")
        return None
    if session is None:
        return mc.send(text)
    return mc.send(text, session=session)


def do_status(mc):
    """STATUS を聞き直して表示する"""
    t = mc.send("STATUS")
    if t is None:
        print("  ESP32 につながっていません")
        return
    t.wait(mc.reply_timeout)
    print(f"  [円盤] {describe(status_of(mc))}")


def do_set(mc, arg, hanger_count):
    """今の円盤の位置を申告する（円盤は動かない）"""
    if not arg.isdigit() or not 1 <= int(arg) <= hanger_count:
        print(f"  使い方: set <番号>（1〜{hanger_count}）")
        return
    n = int(arg)
    status = status_of(mc)
    if status.split(":")[0] not in ("CALIBRATION_REQUIRED", "INIT_REQUIRED"):
        print(f"  今は位置を申告する必要がありません（{describe(status)}）")
        return
    t = confirmed_send(mc, f"SET:{n}",
                       f"円盤が {n} 番の位置でぴったり止まっていることを、目で確かめましたか？"
                       "（分からないときは推測で入力しないでください）", status)
    if t is None:
        return
    result = t.wait(mc.reply_timeout)
    if t.ok:
        print(f"  {n} 番として登録しました")
    elif result == "DISCARDED":
        print("  通信が切れたので取り消しました。status で状態を確かめてから、もう一度やり直してください")
    else:
        print(f"  登録できたか分かりません、または断られました: {result or '返事がありません'}"
              "（SET は送り直しません。status で確かめてください）")


def do_init(mc):
    """円盤を 1 番へ戻して準備完了にする（円盤が回る）"""
    status = status_of(mc)
    kind, _, num = status.partition(":")
    if kind == "READY":
        print(f"  もう準備ができています（今は {num} 番）。1 番へ戻すときは GET:1 を使います")
        return
    if kind != "INIT_REQUIRED":
        print(f"  今は初期化できません（{describe(status)}）")
        return
    session = session_of(mc)
    t = confirmed_send(mc, "INIT",
                       f"円盤が回ります。円盤が記録どおり {num} 番の位置にあること、"
                       "周りに手や物がないことを確かめましたか？", status)
    if t is None:
        return
    result = t.wait(mc.reply_timeout)
    if result == "DISCARDED":
        print("  通信が切れたので取り消しました。status で状態を確かめてから、もう一度やり直してください")
        return
    if not t.ok:
        # 返事がないときは、届いて回っているかもしれない
        print(f"  初期化が始まったか分かりません、または断られました: {result or '返事がありません'}"
              "（INIT は送り直しません。円盤に手を近づけず、status で確かめてください）")
        return
    print("  初期化を始めました")
    deadline = time.monotonic() + INIT_LIMIT_SEC
    while status_of(mc).startswith(("INITIALIZING", "INIT_REQUIRED")):
        if session_of(mc) is not session:
            print("  初期化の途中で通信が切れました。円盤に手を近づけず、つながってから status で確かめてください"
                  "（INIT は送り直しません）")
            return
        if time.monotonic() >= deadline:
            print("  初期化が終わったか確かめられません。status で確かめてください（INIT は送り直しません）")
            return
        time.sleep(INIT_POLL_SEC)
        t = mc.send("STATUS")
        if t is None:
            print("  通信が切れました。円盤に手を近づけず、つながってから status で確かめてください")
            return
        t.wait(mc.reply_timeout)
    print(f"  [円盤] {describe(status_of(mc))}")
