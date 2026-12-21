# home_width.py
# 家庭モードで、伸縮ハンガーの幅（cm）を決める方法（Issue #13。代表の提案 2026-12-09）。
#
# 本番でどれを使うかは、実機で使いやすさと精度を比べてから決める。それまでは 4 つとも試せるようにしておく。
#
#   size   声で S / M / L を言う      → config.HOME_SIZE_CM で cm に直す
#   cm     声で数を言う（「42 センチ」）→ 文から数を取り出す（parse_cm）
#   person 登録済みの人を選ぶ          → クロークモードの登録データ（people.json）の肩幅を使う
#   camera その場でカメラで測る         → 画像処理の measure(True, {}) の肩幅を使う
#
# どの方法を使うかは config.HOME_WIDTH_METHOD（None なら毎回声で選ぶ）。
# どの方法でも、決まった幅は decide() が範囲（config.HOME_WIDTH_RANGE_CM）を確かめてから返す。
# このあと home.do_hang が、幅を読み上げて確認の言葉を聞いてから PUT を送る（ここでは送らない）。

import math
import re
import unicodedata

from .store import Store, StoreError
from .vision_client import Vision, VisionError

CANCEL = "やめる"

# 方法の名前（config）と、声で選ぶときの言葉
METHOD_WORDS = {
    "size": "サイズ",
    "cm": "センチ",
    "person": "登録した人",
    "camera": "カメラ",
}


class Width:
    """決まった幅と、確認のときに読み上げる説明"""

    def __init__(self, cm, how):
        self.cm = cm
        self.how = how   # 例: 「M サイズ」「佐藤さんの肩幅」


def decide(cfg, vc, vision_cache=None):
    """方法を選び（または設定どおりに）、幅を決める。決まらなければ None（理由は案内済み）

    vision_cache: 画像処理を 1 回だけ読み込むための dict（呼ぶ側が持ち回す）
    """
    method = choose_method(cfg, vc)
    if method is None:
        return None
    getter = {"size": by_size, "cm": by_cm, "person": by_person, "camera": by_camera}[method]
    width = getter(cfg, vc, vision_cache if vision_cache is not None else {})
    if width is None:
        return None
    low, high = cfg.HOME_WIDTH_RANGE_CM
    if not (isinstance(width.cm, (int, float)) and math.isfinite(width.cm) and low <= width.cm <= high):
        cm_text = f"{width.cm:g}" if isinstance(width.cm, (int, float)) else str(width.cm)
        vc.say(f"{width.how}は {cm_text} センチで、受け付けられる範囲（{low:g}〜{high:g} センチ）の外です。"
               "ハンガーは動かしません")
        return None
    width.cm = round(float(width.cm), 1)
    return width


def choose_method(cfg, vc):
    """使う方法を決める。設定で 1 つに決まっていればそれ。なければ声で選ぶ"""
    methods = [m for m in cfg.HOME_WIDTH_METHODS if m in METHOD_WORDS]
    fixed = cfg.HOME_WIDTH_METHOD
    if fixed is not None:
        if fixed not in methods:
            vc.say(f"幅の決め方の設定（{fixed}）が正しくありません")
            return None
        return fixed
    if len(methods) == 1:
        return methods[0]
    words = [METHOD_WORDS[m] for m in methods]
    answer = vc.ask("幅の決め方を選んでください（" + "・".join(words) + "）", words + [CANCEL])
    if answer not in words:   # None・キャンセル・（ないはずだが）選択肢にない言葉
        vc.say("やめました")
        return None
    return methods[words.index(answer)]


# ---- 4 つの方法 ----

def by_size(cfg, vc, _cache):
    sizes = list(cfg.HOME_SIZE_CM)
    size = vc.ask("服のサイズを言ってください", sizes + [CANCEL])
    if size is None or size == CANCEL:
        vc.say("やめました")
        return None
    return Width(float(cfg.HOME_SIZE_CM[size]), f"{size} サイズ")


def by_cm(cfg, vc, _cache):
    for _ in range(2):
        text = vc.ask_text("幅を何センチにするか言ってください（例: 42 センチ）")
        if text is None:
            vc.say("やめました")
            return None
        if CANCEL in text:
            vc.say("やめました")
            return None
        cm = parse_cm(text)
        if cm is not None:
            return Width(cm, "言われた幅")
        vc.say("数が分かりませんでした。もう一度言ってください")
    vc.say("数が分からなかったので、やめました")
    return None


def by_person(cfg, vc, cache):
    # 登録データは毎回読み直す（クロークモードで登録が増えるため）。ただし壊れていると分かったら、
    # この起動の間は読み直さない（読むたびに .broken の写しを作ってしまうため。Issue #32）
    if "store_error" in cache:
        vc.say("登録データを読めないので、この方法は使えません")
        print(f"  （{cache['store_error']}。直すときは docs/data-recovery.md。直したら起動し直してください）")
        return None
    try:
        st = Store(cfg.DATA_FILE, cfg.HANGER_COUNT)
    except (StoreError, OSError) as e:
        if isinstance(e, StoreError):
            cache["store_error"] = e
        vc.say("登録データを読めないので、この方法は使えません")
        print(f"  （{e}）")
        return None
    people = {name: p for name, p in st.people.items() if p.shoulder_cm is not None}
    if not people:
        vc.say("肩幅が登録されている人がいません。クロークモードで登録するか、ほかの方法を選んでください")
        return None
    names = sorted(people)
    name = vc.ask("誰の肩幅を使いますか？", names + [CANCEL])
    if name is None or name == CANCEL:
        vc.say("やめました")
        return None
    return Width(float(people[name].shoulder_cm), f"{name} さんの肩幅")


def by_camera(cfg, vc, cache):
    if "vision" not in cache:
        cache["vision"] = Vision(cfg.VISION_FILE)
    vs = cache["vision"]
    if vs.load_error:
        vc.say("画像処理を読み込めないので、この方法は使えません")
        print(f"  （{vs.load_error}）")
        return None
    vc.say("カメラの正面に立ってください。肩幅を測ります")
    try:
        s = vs.scan(True, {})
    except VisionError as e:
        vc.say("肩幅を測れませんでした")
        print(f"  （{e}）")
        return None
    if s.note:
        print("  画像処理より:", s.note)
    return Width(float(s.shoulder_cm), "カメラで測った肩幅")


# ---- 声の文から数を取り出す ----

_KANJI_DIGITS = {"〇": 0, "零": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
                 "六": 6, "七": 7, "八": 8, "九": 9}
_KANJI_NUMBER = re.compile(r"[〇零一二三四五六七八九十百]+(?:点[〇零一二三四五六七八九]+)?")


def parse_cm(text):
    """「42センチ」「42.5 cm」「四十二センチ」「四十二点五」などから数を取り出す。なければ None

    数が 2 つ以上あるとき（言い直しなど）は、決めつけずに None を返す（聞き直す）。
    """
    if not isinstance(text, str):
        return None
    t = unicodedata.normalize("NFKC", text)   # 全角の数字・記号を半角に
    digits = re.findall(r"\d+(?:\.\d+)?", t)
    kanji = [k for k in _KANJI_NUMBER.findall(t)]
    found = [float(d) for d in digits] + [v for v in (kanji_to_number(k) for k in kanji) if v is not None]
    if len(found) != 1:
        return None
    return found[0]


def kanji_to_number(text):
    """「四十二」→ 42、「百」→ 100、「四十二点五」→ 42.5。読めなければ None"""
    whole, _, frac = text.partition("点")
    value, current = 0, 0
    for ch in whole:
        if ch in _KANJI_DIGITS:
            current = current * 10 + _KANJI_DIGITS[ch] if current else _KANJI_DIGITS[ch]
        elif ch == "十":
            value += (current or 1) * 10
            current = 0
        elif ch == "百":
            value += (current or 1) * 100
            current = 0
        else:
            return None
    value += current
    if frac:
        if not all(ch in _KANJI_DIGITS for ch in frac):
            return None
        value += float("0." + "".join(str(_KANJI_DIGITS[ch]) for ch in frac))
    return float(value)
