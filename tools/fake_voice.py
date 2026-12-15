# fake_voice.py
# 音声の「仮実装」。マイクもスピーカーも認識サービスも使わず、キーボードで代わりに入力する（Python 標準ライブラリだけ）。
# 本体担当が、本物の音声がなくても両モードを開発・テストするためのもの。
# 本物と同じく VOICE_PROTOCOL.md の約束（listen / listen_text / speak）だけを守る。
# 本体の config.py の VOICE_FILE をこのファイルにすれば使える（今の既定）。
#
# listen（選択肢を聞く）
#   choices のどれかを入力 → その言葉を言った想定で成功（大文字・小文字は区別しない）
#   何も入れずに Enter    → 「聞き取れなかった」失敗（本体がキーボード入力に切り替える）
#   それ以外の言葉        → 聞き取れたが choices のどれでもない（choice = None）
# listen_text（自由な言葉を聞く）
#   何か入力              → その言葉を言った想定で成功
#   何も入れずに Enter    → 「聞き取れなかった」失敗
# speak（読み上げ）
#   何もしない（本体が同じ文を画面に出しているので）


def listen(prompt, choices):
    # 問いかけ（prompt）は本体が画面に出すので、ここでは選択肢だけ見せる
    text = input(f"  （仮の音声）言う言葉を入力 [{' / '.join(choices)}]: ").strip()
    if text == "":
        return {"ok": False, "message": "聞き取れませんでした（仮：何も言わなかった想定）"}
    for c in choices:
        if text.lower() == c.lower():
            return {"ok": True, "choice": c, "text": text}
    return {"ok": True, "choice": None, "text": text}


def listen_text(prompt):
    text = input("  （仮の音声）言う言葉を入力: ").strip()
    if text == "":
        return {"ok": False, "message": "聞き取れませんでした（仮：何も言わなかった想定）"}
    return {"ok": True, "text": text}


def speak(text):
    pass
