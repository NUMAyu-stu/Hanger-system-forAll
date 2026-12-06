# voice_client.py
# 音声認識のファイルを読み込み、「利用者の言葉を聞き取って」と頼む（家庭モードだけで使う）。
#
# 約束は VOICE_PROTOCOL.md だけ。音声認識のファイルからは listen 関数しか使わない。
# 聞き取れなかったときは、キーボード入力に切り替える（音声がだめでも止まらない）。

import importlib.util
import json
import sys
from pathlib import Path


class VoiceError(Exception):
    """聞き取れなかった。str(e) がそのまま利用者に見せる文"""


class Voice:
    def __init__(self, path):
        """音声認識のファイルを読み込む。読み込めなくてもキーボード入力で動く"""
        self.path = Path(path).resolve()
        self.listen_fn = None
        self.load_error = None
        try:
            self.listen_fn = load_listen(self.path)
        except Exception as e:
            self.load_error = f"音声認識を読み込めません（{self.path.name}: {e}）"

    def listen(self, prompt, choices):
        """1 回聞き取ってもらう。choices のどれか（なければ None）を返す。失敗したら VoiceError"""
        if self.listen_fn is None:
            raise VoiceError(self.load_error)
        try:
            reply = self.listen_fn(str(prompt), list(choices))
        except KeyboardInterrupt:
            raise
        except Exception as e:
            raise VoiceError(f"音声認識でエラーが起きました（{type(e).__name__}: {e}）")

        # 音声認識の持ち物を本体に持ち込まないよう、JSON に一度通して写しにする
        try:
            reply = json.loads(json.dumps(reply, ensure_ascii=False))
        except (TypeError, ValueError) as e:
            raise VoiceError(f"音声認識の戻り値が基本の型ではありません（{e}）")
        if not isinstance(reply, dict):
            raise VoiceError("音声認識の戻り値が dict ではありません")
        if reply.get("ok") is not True:
            raise VoiceError(str(reply.get("message") or "聞き取れませんでした"))
        if reply.get("note"):
            print("  音声認識より:", reply["note"])

        choice = reply.get("choice")
        if choice is not None and choice not in choices:
            raise VoiceError(f"音声認識が選択肢にない言葉（{choice}）を返しました")
        text = reply.get("text")
        if text:
            print(f"  （聞き取り: {text}）")
        return choice

    def ask(self, prompt, choices):
        """音声で聞き、だめならキーボードで聞く。choices のどれかを返す（入力が終わったら None）"""
        print(f"  {prompt}")
        try:
            choice = self.listen(prompt, choices)
        except VoiceError as e:
            print("  音声:", e)
            choice = None
        if choice is not None:
            return choice
        return ask_keyboard(choices)


def ask_keyboard(choices):
    """キーボードで choices のどれかを入力してもらう。入力が終わったら（Ctrl+Z / Ctrl+D）None"""
    while True:
        try:
            text = input(f"  キーボードで入力してください [{' / '.join(choices)}]: ").strip()
        except EOFError:
            return None
        for c in choices:
            if text.lower() == c.lower():
                return c
        print("  選択肢のどれかを入力してください")


def load_listen(path):
    """ファイルを読み込んで listen 関数を取り出す"""
    if not path.exists():
        raise FileNotFoundError("ファイルがありません")
    # 音声認識のファイルが自分のフォルダの別ファイルを import できるようにする
    folder = str(path.parent)
    if folder not in sys.path:
        sys.path.insert(0, folder)
    spec = importlib.util.spec_from_file_location("hanger_voice", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    fn = getattr(module, "listen", None)
    if not callable(fn):
        raise AttributeError("listen 関数がありません")
    return fn
