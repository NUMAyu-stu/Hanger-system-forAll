# home_cycle.py
# 家庭モードの「服 1 枚ごとの循環」と、その工程の記録（ラズパイ側）。
#
#   チームの共通認識（2026-12-21）:
#     音声登録 → 1 番の幅調整（PUT:1）→ 乾燥して落とす（DRY → DROP:1）→ 幅をゼロ位置へ戻す → 最初から
#     服は 1 枚ずつ、手順を最初から通す。接続したら幅のゼロ調整をする。
#     切断して再接続したら、手順をリセットするか、記録した工程を案内して機械を合わせ、そこから続ける。
#
# 工程（stage）
#
#   need_zero ──「動かして」→ ZERO:1 受付 ──▶ zeroing ── STATUS が READY ──▶ idle
#       ▲                                                                     │「掛ける」→ 幅を決めて「動かして」→ PUT:1 受付
#       │                                                                     ▼
#       │ 次の「掛ける」で: 服が残っていないか確かめて「動かして」     hanging（服を掛けて乾くのを待つ）
#       └────────────────────────────── dropping ◀── DRY → DROP:1 受付 ──────┘
#
#   - DROP は hanging のときに 1 回だけ送る（同じ服に 2 回送らない）。受け付けられたら dropping
#   - 手順の始まり（PUT:1 の受付）が「次の服に替えた」の合図になる（Issue #36 の衣類交換の確認の代わりの案）
#   - ゼロに戻り終わる（zeroing → idle）まで、次の「掛ける」は受け付けない
#   - ハンガーが動く命令（ZERO / PUT / 合わせ直しの PUT）は、どれも確認の言葉（「動かして」）を聞いてから送る
#
# 接続・再接続（新しい接続を見つけたとき。起動時の最初の接続も含む）
#   need_zero / zeroing / idle → need_zero にして、ゼロ調整をする（「接続したらゼロ調整」）
#   hanging  → config.HOME_RECONNECT
#                "resume"（既定）: 記録（幅）を案内し、確かめてから同じ幅の PUT:1 を送り直して、乾燥待ちを続ける
#                "reset"         : 手順をリセット。服を外してもらってから need_zero
#   dropping → 落ちたか分からない。服が残っていないか確かめてもらってから need_zero（どちらの設定でも同じ）
#   記録が壊れている・食い違う → リセット（need_zero）。安全側に倒す
#
# 幅をゼロに戻す命令（ZERO:1）は、ESP32 にまだない（提案。docs/pi-esp32-handling.md と PR #27）。
# ESP32 が知らない命令として断ったら（ERR:UNKNOWN / ERR:BAD）、「ゼロに戻す命令がない」と案内して次へ進む
# （次の幅調整の PUT で幅は決まるため）。

import json
import math
import threading
import time
from datetime import datetime

from . import rack
from .machine import is_unknown_command
from .store import private_file, write_atomic

STAGES = ("need_zero", "zeroing", "idle", "hanging", "dropping")
STAGE_TEXT = {
    "need_zero": "幅をゼロに戻す前",
    "zeroing": "幅をゼロに戻している途中",
    "idle": "次の服を待っている",
    "hanging": "服を掛けて乾くのを待っている",
    "dropping": "服を落とす依頼をしたあと",
}
YES = "はい"
NO = "いいえ"
CANCEL = "やめる"


class HomeCycle:
    """工程の記録。path を渡すとファイルに残す（再起動・再接続のあとに続けるため）。None ならメモリだけ"""

    def __init__(self, path=None, hanger=1, width_range=(20.0, 80.0)):
        self.path = path
        self.hanger = hanger
        self.width_range = width_range
        self.lock = threading.RLock()
        self.stage = "need_zero"
        self.width_cm = None
        self.problem = None          # 記録が読めなかった理由（あればリセットする）
        self.has_record = False      # 前の記録があったか（起動時に続きを案内するため）
        self.drop_pending = False    # DROP の返事待ち（その間に来た DRY では送らない）
        self.zero_supported = True   # ESP32 が ZERO を知らないと分かったら False
        self.seen_session = None     # 最後に「接続した」と扱った接続の目印
        self._told_dry_stage = None  # DRY を無視した案内を、工程ごとに 1 回だけ出す
        if path is not None and path.exists():
            self._load()

    def _load(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            stage, width = data.get("stage"), data.get("width_cm")
            problem = self.check(stage, width)
        except (OSError, ValueError, AttributeError) as e:
            problem = f"読めません（{e}）"
        if problem:
            self.problem = problem
            self.stage, self.width_cm = "need_zero", None
            return
        self.stage, self.width_cm = stage, width
        self.has_record = True

    def check(self, stage, width):
        """記録が正しいか。おかしければ理由の文字列"""
        if stage not in STAGES:
            return f"工程 {stage!r} が分かりません"
        if stage == "hanging":
            low, high = self.width_range
            if not (isinstance(width, (int, float)) and not isinstance(width, bool)
                    and math.isfinite(width) and low <= width <= high):
                return f"服を掛けた工程なのに、幅の記録 {width!r} が正しくありません"
        return None

    def set(self, stage, width_cm=None):
        """工程を変えて記録する。記録に失敗しても工程は変える（画面に知らせる）"""
        with self.lock:
            width_cm = width_cm if stage == "hanging" else None
            changed = (stage, width_cm) != (self.stage, self.width_cm) or not self.has_record
            self.stage = stage
            self.width_cm = width_cm
            self._told_dry_stage = None
            if changed:   # 変わらないときは書かない（むだな書き込みをしない）
                self.save()
                self.has_record = True

    def save(self):
        if self.path is None:
            return
        data = {"version": 1, "hanger": self.hanger, "stage": self.stage, "width_cm": self.width_cm,
                "updated": datetime.now().isoformat(timespec="seconds")}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(self.path, json.dumps(data, ensure_ascii=False, indent=1))
            private_file(self.path)
        except OSError as e:
            print(f"  [家庭モード] 工程の記録を保存できませんでした（{e}）。再起動すると手順は最初からになります",
                  flush=True)

    def describe(self):
        text = STAGE_TEXT.get(self.stage, self.stage)
        if self.stage == "hanging" and self.width_cm is not None:
            text += f"（幅 {self.width_cm:g} センチ）"
        return text


# ---- 接続・再接続 ----

def watch_connection(cfg, vc, mc, cycle):
    """新しい接続を見つけたら、接続したときの手順を行う。受付の待ちに入るたびに呼ぶ"""
    session = rack.session_of(mc)
    if session is None or session is cycle.seen_session:
        return
    first = cycle.seen_session is None
    cycle.seen_session = session
    on_connect(cfg, vc, mc, cycle, first)


def on_connect(cfg, vc, mc, cycle, first):
    """接続した（起動時の最初の接続も含む）。工程の記録に合わせて、リセットするか続きから合わせる"""
    n = cycle.hanger
    if cycle.problem:
        vc.say("工程の記録が読めないので、手順を最初からにします")
        print(f"  （{cycle.problem}）")
        cycle.problem = None
        if not confirm_empty(vc, n):
            cycle.set("need_zero")
            return
        cycle.set("need_zero")
        ensure_zero(cfg, vc, mc, cycle)
        return

    stage = cycle.stage
    if not first:
        vc.say("ESP32 につなぎ直しました")
    if stage in ("need_zero", "zeroing", "idle"):
        # 接続したら幅のゼロ調整（ESP32 が再起動していれば、幅が分からないかもしれないため）
        cycle.set("need_zero")
        ensure_zero(cfg, vc, mc, cycle)
        return

    if stage == "dropping":
        vc.say(f"前の服を落とす依頼をしたあとで、接続が切れていました。落ちたかどうかは分かりません")
        if confirm_empty(vc, n):
            cycle.set("need_zero")
            ensure_zero(cfg, vc, mc, cycle)
        return

    # hanging: 服が掛かっている記録
    policy = getattr(cfg, "HOME_RECONNECT", "resume")
    if policy == "reset":
        vc.say("設定により、手順を最初からにします")
        if confirm_empty(vc, n):
            cycle.set("need_zero")
            ensure_zero(cfg, vc, mc, cycle)
        return
    resume_hanging(cfg, vc, mc, cycle)


def resume_hanging(cfg, vc, mc, cycle):
    """続きから: 記録の幅を案内し、確かめてから同じ幅の PUT を送り直して、乾燥待ちを続ける"""
    n, cm = cycle.hanger, cycle.width_cm
    vc.say(f"ハンガー {n} 番には、幅 {cm:g} センチで服を掛けた記録があります。続きから乾くのを待ちます")
    ready = rack.check_ready(mc, vc.say)
    if not ready:
        vc.say("幅は合わせ直していません。準備ができたら「やり直す」で手順を最初からにもできます")
        return
    word = cfg.HOME_CONFIRM_WORD
    ok = vc.ask(f"幅を {cm:g} センチに合わせ直します。ハンガーから手を離して「{word}」と言ってください。"
                f"合わせ直さないときは「{CANCEL}」", [word, CANCEL])
    if ok != word:
        vc.say("幅は合わせ直していません。記録どおり、乾くのを待ちます")
        return
    result = rack.report(rack.send_checked(mc, f"PUT:{n}:{cm}", ready), mc, vc.say,
                         ok_text=f"幅を {cm:g} センチに合わせ直します")
    if result == rack.DONE:
        vc.say("乾いたら、自動で落とします")
    else:
        vc.say("合わせ直せませんでした。記録はそのままです。困ったときは「やり直す」で手順を最初からにできます")


def confirm_empty(vc, n):
    """ハンガーに服が残っていないか、人に確かめてもらう"""
    answer = vc.ask(f"ハンガー {n} 番に服が残っていたら外して、外したら「{YES}」と言ってください", [YES, NO])
    if answer != YES:
        vc.say("あとで確かめてください。それまで次の服は掛けられません")
        return False
    return True


# ---- ゼロに戻す ----

def ensure_zero(cfg, vc, mc, cycle):
    """幅をゼロに戻して idle にする。idle になれば True"""
    n = cycle.hanger
    with cycle.lock:
        stage = cycle.stage
    if stage == "idle":
        return True
    if stage == "zeroing":
        return wait_zeroed(cfg, vc, mc, cycle)
    if stage != "need_zero":
        return False
    if not cycle.zero_supported:
        cycle.set("idle")
        return True
    ready = rack.check_ready(mc, vc.say)
    if not ready:
        vc.say("幅をゼロに戻せないので、まだ次の服は掛けられません")
        return False
    word = cfg.HOME_CONFIRM_WORD
    ok = vc.ask(f"ハンガー {n} 番の幅をゼロの位置に戻します。ハンガーから手を離して「{word}」と言ってください",
                [word, CANCEL])
    if ok != word:
        vc.say("やめました。幅をゼロに戻すまで、次の服は掛けられません")
        return False
    t = rack.send_checked(mc, f"ZERO:{n}", ready)
    if t is not None:
        t.wait(getattr(mc, "reply_timeout", 5.0))
        if isinstance(t.result, str) and t.result.startswith("ERR:") and is_unknown_command(t.result):
            cycle.zero_supported = False
            vc.say("この ESP32 には、幅をゼロに戻す命令がありません。次の幅合わせで幅が決まります")
            print(f"  （{t.result}。ZERO:{n} は提案中の命令）")
            cycle.set("idle")
            return True
    result = rack.report(t, mc, vc.say, ok_text="幅をゼロの位置に戻します")
    if result == rack.DONE:
        cycle.set("zeroing")
        return wait_zeroed(cfg, vc, mc, cycle)
    if result == rack.UNKNOWN:
        vc.say("ゼロに戻ったか分かりません。動きが止まったのを確かめてから、もう一度やり直してください")
    return False


def wait_zeroed(cfg, vc, mc, cycle):
    """ZERO を受け付けてもらったあと、STATUS が READY になる（動き終わる）のを待つ"""
    deadline = time.monotonic() + getattr(cfg, "HOME_ZERO_WAIT_SEC", 30.0)
    while not rack.is_ready(rack.status_of(mc)):
        if time.monotonic() >= deadline:
            vc.say("幅がゼロに戻り終わったか、まだ分かりません。少し待ってから「掛ける」と言ってください")
            return False
        time.sleep(1.0)
        t = mc.send("STATUS")
        if t is None:
            vc.say("通信が切れました。つながってから、続きを行います")
            return False
        t.wait(getattr(mc, "reply_timeout", 5.0))
    cycle.set("idle")
    vc.say("幅がゼロに戻りました。次の服を掛けられます")
    return True


def ready_for_new_garment(cfg, vc, mc, cycle):
    """「掛ける」の前に呼ぶ。前の服の手順が終わっていて、幅がゼロにあれば True"""
    n = cycle.hanger
    with cycle.lock:
        stage = cycle.stage
    if stage == "hanging":
        vc.say(f"ハンガー {n} 番は、まだ服を乾かしています。乾いて落とすまで、次の服は掛けられません")
        print("  （手順を最初からにするときは「やり直す」）")
        return False
    if stage == "dropping":
        # 落とす依頼は受け付けられたが、落ちたかは分からない。残っていないか確かめてからゼロに戻す
        vc.say("前の服を落としました")
        if not confirm_empty(vc, n):
            return False
        cycle.set("need_zero")
    return ensure_zero(cfg, vc, mc, cycle)


def reset(cfg, vc, mc, cycle):
    """「やり直す」: 手順を最初からにする（服を外してもらってからゼロに戻す）"""
    vc.say("手順を最初からにします")
    if not confirm_empty(vc, cycle.hanger):
        return
    cycle.set("need_zero")
    ensure_zero(cfg, vc, mc, cycle)


# ---- 乾燥の知らせ → 落とす（1 枚に 1 回）----

def make_drop_requester(mc, cycle):
    """DRY（ハンガー n 番）を受け取ったら、服を掛けた工程（hanging）のときだけ DROP を 1 回送る関数を作る

    受信の途中で呼ばれるので、読み上げも返事待ちもしない。返事は別のスレッドで待って工程を進める。
    """
    def handle(n):
        with cycle.lock:
            if cycle.stage != "hanging" or cycle.drop_pending:
                if cycle._told_dry_stage != cycle.stage and not cycle.drop_pending:
                    cycle._told_dry_stage = cycle.stage
                    print(f"\n  ハンガー {n} から乾燥の知らせが来ましたが、今は「{cycle.describe()}」なので、"
                          "解除を依頼しません", flush=True)
                return
            cycle.drop_pending = True
        print(f"\n  ハンガー {n} が乾きました → 解除を依頼します", flush=True)
        t = mc.send(f"DROP:{n}")
        if t is None:
            with cycle.lock:
                cycle.drop_pending = False
            return
        threading.Thread(target=_finish_drop, args=(mc, cycle, t), daemon=True).start()
    return handle


def _finish_drop(mc, cycle, ticket):
    result = ticket.wait(getattr(mc, "reply_timeout", 5.0))
    with cycle.lock:
        cycle.drop_pending = False
        if ticket.ok:
            cycle.set("dropping")
            print("  [家庭モード] 落とす依頼が受け付けられました。次の「掛ける」で、服が残っていないか確かめてから"
                  "幅をゼロに戻します", flush=True)
        elif result in (None, "NO_REPLY"):
            # 届いたかもしれない。同じ服に 2 回送らないよう、落とす依頼をしたあとの工程にする
            cycle.set("dropping")
            print("  [家庭モード] 落とす依頼の結果が分かりません。送り直しません", flush=True)
        # 断られた・送れなかった: hanging のまま。次の DRY でもう一度依頼する
