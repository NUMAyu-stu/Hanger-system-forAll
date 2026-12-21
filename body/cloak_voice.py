# cloak_voice.py
# クロークモードを声だけで使う（Issue #38）。画面とキーボードがなくても、預ける・返すを最後まで行える。
#
#   本番（live）では、クロークモードはいつもこの声の操作になる。開発（dev）では --voice で使う
#   （何も付けなければ、今までどおりキーボードのコマンド）。
#
# 流れ（言葉は tools/mock_cloak_voice_bridge.py と同じにしてある。音声が聞き取る言葉を増やさないため）
#
#   「ご用件をどうぞ」 ─ 預けたい ─ 名前を聞く → 復唱して「はい / いいえ / キャンセル」（いいえで聞き直し、2 回まで）
#                    │            → カメラで肩幅と顔を測る → 登録 → ハンガーへの命令（PUT）→ 案内
#                    │              1 番（伸縮ハンガー）: 幅が動くので、登録の前に確認の言葉（「動かして」）を聞く
#                    │              2〜4 番（固定）     : 動かないので確認なし。「n 番に掛けてください」
#                    └ 返して   ─ 顔か名前で探す → ハンガーを出す命令（GET）→「受け取りましたか？」
#                                  → はい: 登録を消してハンガーを空ける / いいえ: 登録はそのまま
#
# 「キャンセル」・無音・聞き取れない・否定は、どの段階でも、登録・削除・ハンガーへの命令をせずに最初に戻る。
# ハンガーの状態の細かい管理（予約中・使用中・返却中など）は Issue #13 で扱う（ここでは登録の有無だけ）。

import math
import time
import unicodedata

from . import rack
from .store import StoreSaveError
from .vision_client import VisionError

DEPOSIT = "預けたい"
GIVE_BACK = "返して"
CANCEL = "キャンセル"
QUIT = "終わり"          # 開発のときだけ。本番では終わらない（キーボードで止める手段がないため）
YES = "はい"
NO = "いいえ"
BY_FACE = "顔"
BY_NAME = "名前"
NAME_TRIES = 3            # 名前を聞く回数（最初の 1 回＋言い直し 2 回）
NAME_MAX_LEN = 20

# 名前の前後につきやすい言葉（「佐藤です」→「佐藤」）
_NAME_PREFIXES = ("私の名前は", "わたしの名前は", "名前は", "私は", "わたしは", "僕は", "ぼくは")
_NAME_SUFFIXES = ("と申します", "といいます", "と言います", "です", "でーす", "さん")


def run(cfg, st, vs, vc, mc, allow_quit, sleep=time.sleep):
    """声の受付をくり返す。allow_quit が偽（本番）なら、終わらずに受付を続ける

    本番で誰も話さない（無音・タイムアウト）ときは、間隔をあけてまた聞く。無音が続くほど間隔を延ばす
    （idle_wait。誰もいない間に音声認識を呼び続けないため）。sleep は試験で差し替える
    """
    vc.say("クロークです")
    ask = getattr(vc, "ask_waiting", vc.ask)   # 待ち受けは 1 回だけ聞く（本番でも聞き直さない）
    silences = 0
    while True:
        choices = [DEPOSIT, GIVE_BACK, CANCEL] + ([QUIT] if allow_quit else [])
        answer = ask("ご用件をどうぞ。「預けたい」か「返して」と言ってください", choices)
        if answer == QUIT:
            vc.say("終わります")
            return
        if answer is None:
            if allow_quit:
                return              # 開発で入力が終わった（Ctrl+Z / Ctrl+D）
            silences += 1           # 本番: 誰も話さなかった。間隔をあけて、また受付に戻る
            wait = idle_wait(cfg, silences)
            if silences == cfg.CLOAK_IDLE_AFTER:
                print(f"  （無音が {silences} 回続いたので、聞く間隔を延ばします）")
            sleep(wait)
            continue
        silences = 0
        if answer == CANCEL:
            vc.say("キャンセルしました")
        elif answer == DEPOSIT:
            deposit(cfg, st, vs, vc, mc)
        elif answer == GIVE_BACK:
            give_back(cfg, st, vs, vc, mc)


def idle_wait(cfg, silences):
    """無音が silences 回続いたあと、次に聞くまでの秒数（config の CLOAK_IDLE_*）"""
    after = max(1, int(cfg.CLOAK_IDLE_AFTER))
    if silences < after:
        return float(cfg.CLOAK_IDLE_RETRY_SEC)
    return float(min(cfg.CLOAK_IDLE_WAIT_SEC * 2 ** (silences - after), cfg.CLOAK_IDLE_WAIT_MAX_SEC))


# ---- 預ける ----

def deposit(cfg, st, vs, vc, mc):
    """名前を聞き、測って登録し、ハンガーへ命令を送る。途中でやめたら何もしない"""
    if st.free_count() <= 0:
        vc.say("空いているハンガーがありません。申し訳ありません")
        return
    # 測ってから断られると「登録したのに動かない」になるので、先に確かめる
    ready = rack.check_ready(mc, vc.say)
    if not ready:
        return
    name = ask_name(vc, "お名前を言ってください")
    if name is None:
        vc.say("キャンセルしました。登録していません")
        return
    if st.find(name) is not None:
        vc.say(f"{name} さんは、もうお預かりしています。受け取るときは「返して」と言ってください")
        return

    vc.say("カメラの正面に立ってください。肩幅と顔を測ります")
    s = measure(cfg, vs, st, True, vc)
    if s is None:
        vc.say("登録していません")
        return
    if s.match is not None:
        vc.say(f"この顔は {s.match} さんとして、もうお預かりしています")
        return

    n = st.first_free()
    if n is None:
        vc.say("空いているハンガーがありません。申し訳ありません")
        return
    width_hanger = n in cfg.WIDTH_HANGERS
    if width_hanger:
        # 1 番は伸縮ハンガー: 幅が動くので、手を離したことを声で確かめてから（家庭モードと同じ）
        word = cfg.HOME_CONFIRM_WORD
        ok = vc.ask(f"ハンガー {n} 番の幅を、肩幅の {s.shoulder_cm:g} センチに合わせます。"
                    f"ハンガーから手を離して「{word}」と言ってください", [word, CANCEL])
        if ok != word:
            vc.say("キャンセルしました。登録していません。ハンガーは動かしていません")
            return

    try:
        p = st.register(name, s.shoulder_cm, s.face)
    except StoreSaveError as e:
        vc.say("登録データを保存できなかったので、登録しませんでした")
        print(f"  （{e}）")
        return
    if p is None:
        vc.say("空いているハンガーがありません。申し訳ありません")
        return

    keep = f"登録は残っています。困ったときは係の人に伝えてください"
    if width_hanger:
        result = rack.report(rack.send_checked(mc, f"PUT:{p.hanger}:{p.shoulder_cm}", ready), mc, vc.say,
                             ok_text=f"{p.name} さんを登録しました。ハンガー {p.hanger} 番の幅を合わせます")
        if result == rack.DONE:
            vc.say("幅が変わって止まったら、服を掛けてください")
        elif result == rack.UNKNOWN:
            vc.say(f"幅が変わったか分かりません。動きが止まったのを確かめてから、服を掛けてください。{keep}")
        else:
            vc.say(f"ハンガーの幅は変わりません。{keep}")
    else:
        result = rack.report(rack.send_checked(mc, f"PUT:{p.hanger}:{p.shoulder_cm}", ready), mc, vc.say,
                             ok_text=f"{p.name} さんを登録しました")
        if result == rack.DONE:
            vc.say(f"ハンガー {p.hanger} 番に服を掛けてください。このハンガーは幅が変わりません")
        else:
            vc.say(keep)


# ---- 返す ----

def give_back(cfg, st, vs, vc, mc):
    """顔か名前で探し、ハンガーを出す。受け取ったと言われたら登録を消す"""
    if not st.people:
        vc.say("お預かりしている服はありません")
        return
    how = vc.ask("顔で確かめますか、名前で探しますか？「顔」か「名前」と言ってください", [BY_FACE, BY_NAME, CANCEL])
    if how in (None, CANCEL):
        vc.say("キャンセルしました")
        return
    ready = rack.check_ready(mc, vc.say)
    if not ready:
        return

    if how == BY_FACE:
        if not st.faces():
            vc.say("顔が登録されている人がいません。「名前」で探してください")
            return
        vc.say("カメラの正面を向いてください。顔を確かめます")
        s = measure(cfg, vs, st, False, vc)
        if s is None:
            return
        if s.match is None:
            vc.say("登録された人が見つかりませんでした")
            return
        p = st.find(s.match)
        vc.say(f"{p.name} さんですね")
    else:
        name = ask_name(vc, "お名前を言ってください")
        if name is None:
            vc.say("キャンセルしました")
            return
        p = st.find(name)
        if p is None:
            vc.say(f"{name} さんは登録されていません")
            return

    result = rack.report(rack.send_checked(mc, f"GET:{p.hanger}", ready), mc, vc.say,
                         ok_text=f"ハンガー {p.hanger} 番を出します")
    if result != rack.DONE:
        vc.say("登録はそのままです")
        return
    answer = vc.ask("服を受け取ったら「はい」と言ってください。受け取らないときは「いいえ」", [YES, NO])
    if answer != YES:
        vc.say("登録はそのままです")
        return
    try:
        st.remove(p.name)
    except StoreSaveError as e:
        vc.say("登録データを保存できなかったので、登録はそのままです。係の人に伝えてください")
        print(f"  （{e}）")
        return
    vc.say(f"ありがとうございました。ハンガー {p.hanger} 番が空きました")


# ---- 部品 ----

def ask_name(vc, prompt):
    """名前を聞き、復唱して確かめる。確かめられた名前を返す。やめた・分からなければ None"""
    for _ in range(NAME_TRIES):
        text = vc.ask_text(prompt)
        if not text or CANCEL in text:
            return None
        name = normalize_name(text)
        if not name:
            vc.say("お名前が分かりませんでした")
            prompt = "もう一度、お名前だけを言ってください"
            continue
        answer = vc.ask(f"{name} さんですね？「はい」「いいえ」「キャンセル」でお答えください", [YES, NO, CANCEL])
        if answer == YES:
            return name
        if answer in (None, CANCEL):
            return None
        prompt = "もう一度、お名前を言ってください"
    vc.say("お名前を確かめられませんでした")
    return None


def normalize_name(text):
    """聞き取った文から名前を取り出す。「私は佐藤です。」→「佐藤」。取り出せなければ空文字"""
    t = unicodedata.normalize("NFKC", str(text)).strip()
    t = t.strip("。、.,!！?？ 　")
    for prefix in _NAME_PREFIXES:
        if t.startswith(prefix):
            t = t[len(prefix):].strip()
    changed = True
    while changed:
        changed = False
        for suffix in _NAME_SUFFIXES:
            if t.endswith(suffix) and len(t) > len(suffix):
                t = t[: -len(suffix)].strip()
                changed = True
    t = t.strip("。、.,!！?？ 　")
    if not t or len(t) > NAME_MAX_LEN:
        return ""
    return t


def measure(cfg, vs, st, want_shoulder, vc):
    """画像処理に測ってもらう。だめなら理由を案内して None"""
    if getattr(vs, "load_error", None):
        vc.say("カメラの準備ができていません。係の人に伝えてください")
        print(f"  （{vs.load_error}）")
        return None
    try:
        s = vs.scan(want_shoulder, st.faces())
    except VisionError as e:
        vc.say("うまく測れませんでした。もう一度最初からお願いします")
        print(f"  （{e}）")
        return None
    if s.note:
        print("  画像処理より:", s.note)
    if want_shoulder:
        cm = s.shoulder_cm
        if not (isinstance(cm, (int, float)) and math.isfinite(cm)
                and cfg.SHOULDER_MIN_CM <= cm <= cfg.SHOULDER_MAX_CM):
            vc.say("肩幅をうまく測れませんでした。もう一度最初からお願いします")
            print(f"  （肩幅 {cm} cm は範囲外）")
            return None
    return s
