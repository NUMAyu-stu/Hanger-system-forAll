# fake_voice.py
# 音声認識の「仮実装」。マイクも AI も使わず、キーボードで代わりに入力する（Python 標準ライブラリだけ）。
# 本体担当が、本物の音声認識ができる前に家庭モードを開発・テストするためのもの。
# 本物と同じく VOICE_PROTOCOL.md の約束（listen 関数 1 つ）だけを守る。
# 本体の config.py の VOICE_FILE をこのファイルにすれば使える（今の既定）。
#
#   choices のどれかを入力 → その言葉を言った想定で成功（大文字・小文字は区別しない）
#   何も入れずに Enter    → 「聞き取れなかった」失敗（本体がキーボード入力に切り替える）
#   それ以外の言葉        → 聞き取れたが choices のどれでもない（choice = None）


def listen(prompt, choices):
    # 問いかけ（prompt）は本体が画面に出すので、ここでは選択肢だけ見せる
    text = input(f"  （仮の音声）言う言葉を入力 [{' / '.join(choices)}]: ").strip()
    if text == "":
        return {"ok": False, "message": "聞き取れませんでした（仮：何も言わなかった想定）"}
    for c in choices:
        if text.lower() == c.lower():
            return {"ok": True, "choice": c, "text": text}
    return {"ok": True, "choice": None, "text": text}
