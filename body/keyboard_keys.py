# keyboard_keys.py
# キーボードで答えるときの決まり。キーボードの入力は、すべて半角英数字にする（日本語入力に切り替えなくてよい）。
#
#   選択肢を答えるとき: 声で言う言葉（日本語）ごとに決めた半角英語で答える（KEYS）
#       例: 掛ける → hang、はい → yes、S → s
#       表にない言葉（登録した人の名前など）は、画面に出る番号（1, 2, 3 …）で答える
#   自由な言葉（名前・センチ）を答えるとき: 半角英数字で入力する（例: sato、44）
#   全角で打っても、半角に直して受け付ける（ＨＡＮＧ → hang、４４ → 44）。日本語（かな・漢字）は受け付けない
#
#   onemore: 音声で聞き取れずにキーボードに切り替わったとき、もう一度音声で聞く（voice_client.py）
#
# 声で言う言葉（日本語）は変えない。音声との約束（VOICE_PROTOCOL.md）も変わらない。

import unicodedata

# 声で言う言葉 → キーボードで打つ半角英語
KEYS = {
    # 家庭モード
    "掛ける": "hang",
    "乾いた": "dry",
    "やり直す": "reset",
    "終わり": "quit",
    "動かして": "move",
    "やめる": "cancel",
    # 幅の決め方（家庭モード）
    "サイズ": "size",
    "センチ": "cm",
    "登録した人": "person",
    "カメラ": "camera",
    # クロークモード（声）
    "預けたい": "deposit",
    "返して": "return",
    "キャンセル": "cancel",
    "顔": "face",
    "名前": "name",
    # 共通
    "はい": "yes",
    "いいえ": "no",
}

ONEMORE = "onemore"   # もう一度音声で聞く（音声で聞き取れなかったあとだけ出す）


def normalize(text):
    """全角の英数字・記号を半角にし、前後の空白を取り、小文字にする"""
    return unicodedata.normalize("NFKC", text).strip().lower()


def is_half_width(text):
    """半角英数字・記号だけか（空白は可）"""
    return text.isascii()


def keys_for(choices):
    """選択肢それぞれに、キーボードで打つ半角英語を割り当てる。[(打つ言葉, 選択肢), …] の順

    表（KEYS）にない言葉は、もともと半角英数字ならそのまま（小文字）。そうでなければ番号（1, 2, 3 …）。
    同じ選択肢の中で打つ言葉が重なるときも、あとのほうを番号にする。
    """
    pairs, used = [], set()
    for i, choice in enumerate(choices, 1):
        key = KEYS.get(choice)
        if key is None and choice.isascii() and choice.strip() and " " not in choice.strip():
            key = choice.strip().lower()
        if key is None or key in used or key == ONEMORE or key.isdigit():
            key = str(i)
        used.add(key)
        pairs.append((key, choice))
    return pairs


def describe(pairs, extra=()):
    """画面に出す選択肢の一覧。例: hang=掛ける / s / 1=佐藤 / onemore=もう一度声で"""
    parts = [key if key == choice.lower() else f"{key}={choice}" for key, choice in pairs]
    return " / ".join(parts + list(extra))


def match(text, pairs):
    """打った言葉に合う選択肢。なければ None"""
    t = normalize(text)
    for key, choice in pairs:
        if t == key:
            return choice
    return None


def read_half_width(prompt):
    """半角英数字で 1 行入力してもらう（全角の英数字は半角に直す）。入力が終わったら（Ctrl+Z / Ctrl+D）None

    日本語（かな・漢字）が入っていたら、もう一度聞く。空の行はそのまま返す（呼ぶ側で扱う）。
    """
    while True:
        try:
            text = unicodedata.normalize("NFKC", input(prompt)).strip()
        except EOFError:
            return None
        if is_half_width(text):
            return text
        print("  半角英数字で入力してください（日本語は使えません）")
