# home_cycle.py
# 家庭モードの「服 1 枚ごとの循環」と、その工程の記録（ラズパイ側）。
# 基準の設計: docs/design-and-flow.md（PR #45）の 4 章・6 章。違うところは、その文書にも書いてある。
#
#   チームの共通認識（2026-12-21）:
#     音声登録 → 1 番の幅調整（PUT:1）→ 乾燥して落とす（DRY → DROP:1）→ 幅をゼロ位置へ戻す → 最初から
#     服は 1 枚ずつ、手順を最初から通す。接続したら幅のゼロ調整をする。
#     切断して再接続したら、手順をリセットするか、記録した工程を案内して機械を合わせ、そこから続ける。
#
# 工程（stage）
#
#   need_zero ── ZERO:1 受付 ──▶ zeroing ── STATUS が READY ──▶ idle
#       ▲                                                        │「掛ける」→ 幅を決めて「動かして」→ PUT:1 受付
#       │                                                        ▼
#       │（自動）落とし終わったら（STATUS が READY）ZERO:1   hanging（服を掛けて乾くのを待つ）
#       └──────────────────── dropping ◀── DRY → DROP:1 受付 ──┘
#
#   - DROP は hanging のときに 1 回だけ送る（同じ服に 2 回送らない）。受け付けられたら dropping
#   - 落とし終わったら（DROP のあと STATUS が READY に戻ったら）、案内してから自動で幅をゼロ位置へ戻す
#     （人の声のきっかけがない動きなので、落とす動きと同じく確認の言葉は聞かない。「手を近づけないでください」と案内する）
#   - DROP の結果が分からない（返事なし）ときは自動で戻さず、次の「掛ける」で服が残っていないか確かめてから戻す
#   - 手順の始まり（PUT:1 の受付）が「次の服に替えた」の合図になる（Issue #36 の衣類交換の確認の代わりの案）
#   - ゼロに戻り終わる（idle）まで、次の「掛ける」は受け付けない
#   - 人が操作して動かすとき（接続したときのゼロ調整・幅調整・再開の合わせ直し）は、確認の言葉（「動かして」）を聞く
#
# 接続・再接続（新しい接続を見つけたとき。起動時の最初の接続も含む）
#   記録がない（初めて）・need_zero・zeroing → ゼロ調整（「動かして」を聞いてから ZERO:1）
#   idle（PUT の前）→ 動かさない。「掛ける」から（設計 6.2）
#   hanging → config.HOME_RECONNECT
#               "resume"（既定）: 「接続が切れていました。服を乾かす工程から続けます」→「動かして」→
#                                 ゼロ位置 → 記録した幅（PUT:1）→ 乾燥待ちに戻る。受け付けられなければリセット
#               "reset"         : リセット
#   dropping → 「落とす工程のあとから続けます」→「動かして」→ ゼロ位置 → idle
#   記録が壊れている・食い違う → リセット
#   リセット: 「最初からやり直します」→ 服が残っていたら外してもらう →「動かして」→ ゼロ位置 → idle
#
# 幅をゼロに戻す命令（ZERO:1）は、ESP32 にまだない（提案。docs/home-cycle.md と PR #27）。
# ESP32 が知らない命令として断ったら（ERR:UNKNOWN / ERR:BAD）、「ゼロに戻す命令がない」と案内して次へ進む
# （次の幅調整の PUT で幅は決まるため）。

import json
import math
import threading
import time
from datetime import datetime

from . import rack
from .machine import STATUS_UNSUPPORTED, is_unknown_command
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

# _zero() の結果
ZERO_DONE = "done"                # ゼロに戻り終わった（idle）
ZERO_UNSUPPORTED = "unsupported"  # ESP32 にゼロに戻す命令がない（idle にして進む）
ZERO_FAILED = "failed"            # 送らなかった・断られた・終わったか分からない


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
        self.notices = []            # 別のスレッドから、次の受付のときに読み上げる案内
        self._told_dry_stage = None  # DRY を無視した案内を、工程ごとに 1 回だけ出す
        self.progressed = False      # この起動のなかで工程を進めたか（最初の接続を再接続と取り違えないため）
        self.resuming = False        # 再開の確認・合わせ直しの途中（その間に来た DRY では落とさない）
        self.broken_copy = None      # 壊れた記録の写し（あれば）
        if path is not None and path.exists():
            self._load()

    def _load(self):
        raw = None
        try:
            raw = self.path.read_bytes()
            data = json.loads(raw.decode("utf-8"))
            stage, width = data.get("stage"), data.get("width_cm")
            problem = self.check(stage, width, data.get("version"), data.get("hanger"))
        except (OSError, ValueError, AttributeError) as e:
            problem = f"読めません（{e}）"
        if problem:
            self.problem = problem
            self.stage, self.width_cm = "need_zero", None
            if raw is not None:
                self._keep_broken_copy(raw)
            return
        self.stage, self.width_cm = stage, width
        self.has_record = True

    def _keep_broken_copy(self, raw):
        """壊れた・食い違う記録の写しを残す（このあと最初からやり直して上書きするため。store.py と同じ）"""
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        kept = self.path.with_name(f"{self.path.name}.broken-{stamp}")
        try:
            kept.write_bytes(raw)
            private_file(kept)
            self.broken_copy = kept
        except OSError as e:
            print(f"  [家庭モード] 壊れた工程の記録の写しを残せませんでした（{e}）", flush=True)

    def check(self, stage, width, version=1, hanger=None):
        """記録が正しいか。おかしければ理由の文字列"""
        if version != 1:
            return f"記録の形（version {version!r}）が分かりません"
        if hanger is not None and hanger != self.hanger:
            return f"記録のハンガー番号 {hanger!r} が、設定のハンガー {self.hanger} 番と違います"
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
            self.progressed = True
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

    def notice(self, text):
        """別のスレッドからの案内。画面にはすぐ出し、読み上げは次の受付のときに行う"""
        print(f"\n  [家庭モード] {text}", flush=True)
        with self.lock:
            self.notices.append(text)

    def pop_notices(self):
        with self.lock:
            out, self.notices = self.notices, []
        return out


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
    """接続した（起動時の最初の接続も含む）。工程の記録に合わせて、リセットするか続きから合わせる

    first: この起動で初めての接続。前回の記録から続けるときは「前回の記録」、そうでなければ「接続が切れていました」と案内する
    """
    with cycle.lock:
        problem, cycle.problem = cycle.problem, None
        stage, progressed = cycle.stage, cycle.progressed
    if problem:
        print(f"  （工程の記録: {problem}）")
        if cycle.broken_copy is not None:
            print(f"  （記録の写し: {cycle.broken_copy}）")
        reset_to_start(cfg, vc, mc, cycle, "工程の記録が読めないので、最初からやり直します")
        return

    if first and progressed and stage in ("idle", "hanging", "dropping"):
        # 起動したあと Bluetooth が後からつながり、その接続で工程を進めていた（受付の確認と接続の間の行き違い）。
        # 切断からの再接続ではないので、機械を合わせ直さない
        print("  （この起動のなかで進めた工程なので、そのまま続けます）")
        return

    lead = "前回の記録があります" if first else "接続が切れていました"
    if stage in ("need_zero", "zeroing"):
        # 接続したら幅のゼロ調整（記録がないとき＝初めてのときも need_zero から始まる）
        if not first:
            vc.say(f"{lead}。幅をゼロに戻すところから続けます")
        cycle.set("need_zero")
        ensure_zero(cfg, vc, mc, cycle)
        return

    if stage == "idle":
        # 幅を決める前（PUT の前）: 動かさない。「掛ける」から（設計 6.2）
        if not first:
            vc.say(f"{lead}。次の服を掛けるところから続けます")
        return

    if stage == "dropping":
        vc.say(f"{lead}。服を落とす工程のあとから続けます")
        cycle.set("need_zero")
        ensure_zero(cfg, vc, mc, cycle)
        return

    # hanging: 服が掛かっている記録
    if getattr(cfg, "HOME_RECONNECT", "resume") == "reset":
        reset_to_start(cfg, vc, mc, cycle, f"{lead}。最初からやり直します")
        return
    resume_hanging(cfg, vc, mc, cycle, lead)


def resume_hanging(cfg, vc, mc, cycle, lead="接続が切れていました"):
    """続きから: 案内 →「動かして」→ ゼロ位置 → 記録した幅 → 乾燥待ちに戻る。合わせられなければリセット

    確認と合わせ直しの間は cycle.resuming を立て、そのあいだに来た DRY では落とさない（二重に進まないため）。
    """
    with cycle.lock:
        cycle.resuming = True
    try:
        ok = _resume_hanging(cfg, vc, mc, cycle, lead)
    finally:
        with cycle.lock:
            cycle.resuming = False
    if ok:
        vc.say("乾いたら、自動で落とします")


def _resume_hanging(cfg, vc, mc, cycle, lead):
    n, cm = cycle.hanger, cycle.width_cm
    vc.say(f"{lead}。服を乾かす工程から続けます。ハンガー {n} 番の幅は {cm:g} センチの記録です")
    ready = rack.check_ready(mc, vc.say)
    if not ready:
        reset_to_start(cfg, vc, mc, cycle, "機械の準備ができていないので、最初からやり直します")
        return False
    word = cfg.HOME_CONFIRM_WORD
    ok = vc.ask(f"幅をいったんゼロ位置に戻してから、{cm:g} センチに合わせ直します。"
                f"ハンガーから手を離して「{word}」と言ってください", [word, CANCEL])
    if ok != word:
        reset_to_start(cfg, vc, mc, cycle, "合わせ直さないので、最初からやり直します")
        return False
    result = _zero(cfg, mc, cycle, vc.say, keep_stage=True)
    if result == ZERO_FAILED:
        reset_to_start(cfg, vc, mc, cycle, "ゼロ位置に戻せなかったので、最初からやり直します")
        return False
    t = rack.send_checked(mc, f"PUT:{n}:{cm}", rack.check_ready(mc, vc.say))
    if rack.report(t, mc, vc.say, ok_text=f"幅を {cm:g} センチに合わせ直します") != rack.DONE:
        reset_to_start(cfg, vc, mc, cycle, "幅を合わせ直せなかったので、最初からやり直します")
        return False
    cycle.set("hanging", cm)
    return True


def reset_to_start(cfg, vc, mc, cycle, reason):
    """リセット: 案内 → 服が残っていたら外してもらう → ゼロ位置 → idle"""
    vc.say(reason)
    cycle.set("need_zero")
    if confirm_empty(vc, cycle.hanger):
        ensure_zero(cfg, vc, mc, cycle)


def confirm_empty(vc, n):
    """ハンガーに服が残っていないか、人に確かめてもらう"""
    answer = vc.ask(f"ハンガー {n} 番に服が残っていたら外して、外したら「{YES}」と言ってください", [YES, NO])
    if answer != YES:
        vc.say("あとで確かめてください。それまで次の服は掛けられません")
        return False
    return True


# ---- ゼロに戻す ----

def ensure_zero(cfg, vc, mc, cycle):
    """人の操作で幅をゼロに戻す（「動かして」を聞いてから）。idle になれば True"""
    n = cycle.hanger
    with cycle.lock:
        stage = cycle.stage
    if stage == "idle":
        return True
    if stage not in ("need_zero", "zeroing"):
        return False
    if not cycle.zero_supported:
        cycle.set("idle")
        return True
    if not rack.check_ready(mc, vc.say):
        vc.say("幅をゼロに戻せないので、まだ次の服は掛けられません")
        return False
    word = cfg.HOME_CONFIRM_WORD
    ok = vc.ask(f"ハンガー {n} 番の幅をゼロの位置に戻します。ハンガーから手を離して「{word}」と言ってください",
                [word, CANCEL])
    if ok != word:
        vc.say("やめました。幅をゼロに戻すまで、次の服は掛けられません")
        return False
    return _zero(cfg, mc, cycle, vc.say) != ZERO_FAILED


def _zero(cfg, mc, cycle, say, keep_stage=False):
    """ZERO:1 を送り、STATUS が READY になるまで待つ（確認は呼ぶ側で済ませる）

    keep_stage が偽なら、工程を zeroing → idle と進める（ESP32 にない命令なら idle）。
    戻り値: ZERO_DONE / ZERO_UNSUPPORTED / ZERO_FAILED
    """
    n = cycle.hanger
    if not cycle.zero_supported:
        if not keep_stage:
            cycle.set("idle")
        return ZERO_UNSUPPORTED
    ready = rack.check_ready(mc, say)
    if not ready:
        return ZERO_FAILED
    t = rack.send_checked(mc, f"ZERO:{n}", ready)
    if t is not None:
        wait_result(cfg, mc, t)
        if isinstance(t.result, str) and t.result.startswith("ERR:") and is_unknown_command(t.result):
            cycle.zero_supported = False
            say("この ESP32 には、幅をゼロに戻す命令がありません。次の幅合わせで幅が決まります")
            print(f"  （{t.result}。ZERO:{n} は提案中の命令）")
            if not keep_stage:
                cycle.set("idle")
            return ZERO_UNSUPPORTED
    result = rack.report(t, mc, say, ok_text="幅をゼロの位置に戻します")
    if result != rack.DONE:
        if result == rack.UNKNOWN:
            say("ゼロに戻ったか分かりません。動きが止まったのを確かめてから、もう一度やり直してください")
        return ZERO_FAILED
    if not keep_stage:
        cycle.set("zeroing")
    if not wait_done(cfg, mc, getattr(cfg, "HOME_ZERO_WAIT_SEC", 30.0)):
        say("幅がゼロに戻り終わったか、まだ分かりません。少し待ってから「掛ける」と言ってください")
        return ZERO_FAILED
    if not keep_stage:
        cycle.set("idle")
        say("幅がゼロに戻りました。次の服を掛けられます")
    return ZERO_DONE


BUSY_STATUSES = ("MOVING", "INITIALIZING")   # 動いている・準備中（終わるのを待つ状態）


def wait_result(cfg, mc, ticket):
    """命令の結果が決まるまで待つ（ほかの命令が先に並んでいても、返事の待ち時間 1 回分で打ち切らない）

    machine.py は、どの命令も最後には OK / ERR / NO_REPLY / DISCARDED などで終える。
    HOME_REPLY_WAIT_SEC を過ぎても決まらなければ None（結果不明として扱う）
    """
    return ticket.wait(getattr(cfg, "HOME_REPLY_WAIT_SEC", 60.0))


def wait_done(cfg, mc, limit_sec):
    """動かす命令が受け付けられたあと、動き終わるまで待つ。時間内に終われば True

    覚えている状態（送る直前に聞いた READY）は見ない。毎回 STATUS を聞き直す。
      - MOVING / INITIALIZING を見たら、そのあと READY に戻ったところで終わりとする
      - 動いている状態を一度も見ずに READY が続くときは、HOME_MOTION_SETTLE_SEC 秒たってから終わりとする
        （すぐ終わる動き、または返事の間に終わった動きのため）
      - STATUS を知らないスケッチ（今の main）は終わりが分からないので、待たずに True（今までどおり）
    """
    poll = getattr(cfg, "HOME_POLL_SEC", 1.0)
    settle = getattr(cfg, "HOME_MOTION_SETTLE_SEC", 3.0)
    start = time.monotonic()
    saw_busy = False
    while True:
        if rack.status_of(mc) == STATUS_UNSUPPORTED:
            return True
        t = mc.send("STATUS")
        if t is None:
            return False
        result = t.wait(getattr(mc, "reply_timeout", 5.0))
        fresh = isinstance(result, str) and result.startswith("STATUS:")
        status = rack.status_of(mc)
        if status == STATUS_UNSUPPORTED:
            return True
        elapsed = time.monotonic() - start
        if fresh:
            if status.startswith(BUSY_STATUSES):
                saw_busy = True
            elif rack.is_ready(status) and (saw_busy or elapsed >= settle):
                return True
        if elapsed >= limit_sec:
            return False
        time.sleep(poll)


def ready_for_new_garment(cfg, vc, mc, cycle):
    """「掛ける」の前に呼ぶ。前の服の手順が終わっていて、幅がゼロにあれば True"""
    n = cycle.hanger
    # 落とす・自動でゼロに戻す途中なら、案内してから終わるのを待つ（すぐ断らない）
    if cycle.drop_pending:
        vc.say("前の服を落として、幅を戻しています。終わるまで少し待ちます")
        deadline = time.monotonic() + getattr(cfg, "HOME_BUSY_WAIT_SEC", 20.0)
        while cycle.drop_pending and time.monotonic() < deadline:
            time.sleep(0.1)
    for text in cycle.pop_notices():
        vc.say(text)
    with cycle.lock:
        stage, pending = cycle.stage, cycle.drop_pending
    if pending:
        # 落とす依頼の返事待ち・落とし終わるのを待っている・自動でゼロに戻している途中
        vc.say("前の服を落として、幅を戻している途中です。少し待ってから「掛ける」と言ってください")
        return False
    if stage == "hanging":
        vc.say(f"ハンガー {n} 番は、まだ服を乾かしています。乾いて落とすまで、次の服は掛けられません")
        print("  （手順を最初からにするときは「やり直す」）")
        return False
    if stage == "dropping":
        # ふつうは落とし終わったら自動でゼロに戻る。ここに来るのは、落とす依頼の結果が分からなかったとき
        vc.say("前の服を落としたか分かりません")
        if not confirm_empty(vc, n):
            return False
        cycle.set("need_zero")
    return ensure_zero(cfg, vc, mc, cycle)


def reset(cfg, vc, mc, cycle):
    """「やり直す」: 手順を最初からにする（服を外してもらってからゼロに戻す）"""
    reset_to_start(cfg, vc, mc, cycle, "手順を最初からにします")


# ---- 乾燥の知らせ → 落とす（1 枚に 1 回）→ 落とし終わったら自動でゼロへ ----

def make_drop_requester(mc, cycle, cfg=None):
    """DRY（ハンガー n 番）を受け取ったら、服を掛けた工程（hanging）のときだけ DROP を 1 回送る関数を作る

    受信の途中で呼ばれるので、読み上げも返事待ちもしない。返事は別のスレッドで待って工程を進める。
    """
    def handle(n):
        if n != cycle.hanger:
            # 家庭モードで落とすのは伸縮ハンガー（HOME_HANGER）だけ。ほかの番号の DRY では何も送らない
            print(f"\n  ハンガー {n} から乾燥の知らせが来ましたが、家庭モードのハンガーは {cycle.hanger} 番なので、"
                  "何もしません", flush=True)
            return
        with cycle.lock:
            if cycle.resuming:
                # 再開の確認・合わせ直しの途中。終わってから次の DRY で落とす（ESP32 は DRY を送り直す）
                print(f"\n  ハンガー {n} から乾燥の知らせが来ましたが、再開の途中なので、あとで落とします", flush=True)
                return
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
        threading.Thread(target=_after_drop, args=(mc, cycle, t, cfg), daemon=True).start()
    return handle


def _after_drop(mc, cycle, ticket, cfg):
    """DROP の返事を待つ。受け付けられたら、落とし終わるのを待って、自動で幅をゼロに戻す"""
    result = wait_result(cfg, mc, ticket) if cfg is not None else ticket.wait(getattr(mc, "reply_timeout", 5.0))
    with cycle.lock:
        if ticket.ok:
            cycle.set("dropping")
        elif result in (None, "NO_REPLY"):
            # 届いたかもしれない。同じ服に 2 回送らないよう dropping にする。落ちたか分からないので自動では戻さない
            cycle.set("dropping")
            cycle.drop_pending = False
            cycle.notice("落とす依頼の結果が分かりません。次の「掛ける」で、服が残っていないか確かめます")
            return
        else:
            # 断られた・送れなかった: hanging のまま。次の DRY でもう一度依頼する
            cycle.drop_pending = False
            return
    if cfg is None:
        with cycle.lock:
            cycle.drop_pending = False
        return
    try:
        # 落とし終わる（ESP32 の STATUS が READY に戻る）のを待ってから、ゼロ位置へ
        if not wait_done(cfg, mc, getattr(cfg, "HOME_DROP_WAIT_SEC", 30.0)):
            cycle.notice("落とし終わったか分かりません。次の「掛ける」で、服が残っていないか確かめます")
            return
        cycle.notice("服を落としました。幅をゼロ位置へ戻します。ハンガーに手を近づけないでください")
        if _zero(cfg, mc, cycle, cycle.notice) == ZERO_FAILED:
            cycle.set("need_zero")
            cycle.notice("幅をゼロに戻せませんでした。次の「掛ける」で、もう一度戻します")
    finally:
        with cycle.lock:
            cycle.drop_pending = False
