# fake_voice.py
# 音声の「仮実装」。マイクもスピーカーも認識サービスも使わず、キーボードで代わりに入力する（Python 標準ライブラリだけ）。
# 本体担当が、本物の音声がなくても両モードを開発・テストするためのもの。
# 本物と同じく VOICE_PROTOCOL.md の約束（listen / listen_text / speak）だけを守る。
# 本体の config.py の VOICE_FILE をこのファイルにすれば使える（今の既定）。
#
# 入力はすべて半角英数字（body/keyboard_keys.py の決まり。日本語入力に切り替えなくてよい）
#
# listen（選択肢を聞く）
#   選択肢の半角英語（hang / yes など）か番号を入力 → その言葉を言った想定で成功（大文字・小文字は区別しない）
#   何も入れずに Enter    → 「聞き取れなかった」失敗（本体がキーボード入力に切り替える）
#   それ以外の言葉        → 聞き取れたが choices のどれでもない（choice = None）
# listen_text（自由な言葉を聞く）
#   半角英数字で入力      → その言葉を言った想定で成功（例: sato、44）
#   何も入れずに Enter    → 「聞き取れなかった」失敗
# speak（読み上げ）
#   何もしない（本体が同じ文を画面に出しているので）

import importlib.util
from pathlib import Path


def _load_keys():
    """本体の keyboard_keys.py を読み込む（このファイルはパスで読み込まれるので、パッケージの import に頼らない）"""
    path = Path(__file__).resolve().parents[1] / "body" / "keyboard_keys.py"
    spec = importlib.util.spec_from_file_location("hanger_keyboard_keys", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


keys = _load_keys()


def listen(prompt, choices):
    # 問いかけ（prompt）は本体が画面に出すので、ここでは選択肢だけ見せる
    pairs = keys.keys_for(choices)
    text = keys.read_half_width(f"  （仮の音声）言う言葉を半角英語で入力 [{keys.describe(pairs)}]: ")
    if not text:
        return {"ok": False, "message": "聞き取れませんでした（仮：何も言わなかった想定）"}
    choice = keys.match(text, pairs)
    return {"ok": True, "choice": choice, "text": choice or text}


def listen_text(prompt):
    text = keys.read_half_width("  （仮の音声）言う言葉を半角英数字で入力: ")
    if not text:
        return {"ok": False, "message": "聞き取れませんでした（仮：何も言わなかった想定）"}
    return {"ok": True, "text": text}


def speak(text):
    pass
