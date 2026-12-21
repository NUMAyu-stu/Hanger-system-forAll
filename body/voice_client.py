# voice_client.py
# 音声のファイルを読み込み、聞き取り・読み上げを頼む（家庭モードとクロークモードで使う）。
#
# 約束は VOICE_PROTOCOL.md だけ。本体から使う入口は次の 3 つ:
#
#   vc.ask(問いかけ, 選択肢)   選択肢のどれかを聞く         … 音声の listen を使う
#   vc.ask_text(問いかけ)      名前など、自由な言葉を聞く   … 音声の listen_text を使う
#   vc.say(文)                 案内を伝える                 … 音声の speak を使う
#   vc.ask_waiting(問いかけ, 選択肢)  受付の待ち受け。ask と同じだが、本番でも聞き直さない（1 回だけ聞く）
#
# 音声がだめなとき（関数がない・失敗した・読み込めない）は、ask / ask_text はキーボード入力に、
# say は画面の表示だけに切り替わる。音声がどうなっていても本体は止まらない。
# 画面には、どの入口も必ず文字を出す（音声だけに頼らない）。
#
# ただし本番（環境 live。Issue #31）では、キーボード入力に切り替えない。
# 「もう一度言ってください」と音声で LIVE_RETRIES 回まで聞き直し、だめなら None（やめた扱い）を返す。
#
# キーボードの入力は、すべて半角英数字（keyboard_keys.py）。選択肢は hang / yes などの半角英語か番号で答える。
# 音声で聞き取れずにキーボードに切り替わったときは、選択肢に onemore（もう一度音声で聞く）が加わる。

import importlib.util
import json
import sys
from pathlib import Path

from . import config
from .keyboard_keys import ONEMORE, describe, keys_for, match, normalize, read_half_width

LIVE_RETRIES = 3   # 本番で、聞き取れなかったときに聞き直す回数（最初の 1 回を含む）
AGAIN = object()   # キーボードで onemore と答えた（もう一度音声で聞く）


def keyboard_allowed():
    """キーボード入力に切り替えてよいか（本番 live では使わない）"""
    return config.PROFILE != "live"


class VoiceError(Exception):
    """聞き取れなかった。str(e) がそのまま利用者に見せる文"""


class Voice:
    def __init__(self, path):
        """音声のファイルを読み込む。読み込めなくてもキーボード入力と画面表示で動く"""
        self.path = Path(path).resolve()
        self.listen_fn = None
        self.listen_text_fn = None
        self.speak_fn = None
        self.load_error = None
        try:
            module = load_module(self.path)
        except Exception as e:
            self.load_error = f"音声を読み込めません（{self.path.name}: {e}）"
            return
        self.listen_fn = _function(module, "listen")
        self.listen_text_fn = _function(module, "listen_text")
        self.speak_fn = _function(module, "speak")
        if self.listen_fn is None:
            self.load_error = f"音声を読み込めません（{self.path.name}: listen 関数がありません）"

    # ---- 本体から使う入口 ----

    def ask(self, prompt, choices):
        """音声で聞き、だめならキーボードで聞く。choices のどれかを返す（入力が終わったら None）

        本番（live）ではキーボードに切り替えず、音声で聞き直す。それでもだめなら None
        """
        print(f"  {prompt}")
        while True:
            choice = self._retry(lambda: self.listen(prompt, choices))
            if choice is not None:
                return choice
            if not keyboard_allowed():
                break
            choice = ask_keyboard(choices, onemore=self.listen_fn is not None)
            if choice is not AGAIN:
                return choice
            print("  もう一度、声で聞きます")
        self.say("聞き取れませんでした")
        return None

    def ask_waiting(self, prompt, choices):
        """受付の待ち受け用。1 回だけ聞く。choices のどれかを返す（だめなら None）

        本番（live）でも聞き直さず、「聞き取れませんでした」とも言わない（誰もいないことが多いため。
        呼ぶ側が間隔をあけて、また聞く。cloak_voice.run）。開発では ask と同じく、だめならキーボードで聞く
        """
        print(f"  {prompt}")
        while True:
            try:
                choice = self.listen(prompt, choices)
            except VoiceError as e:
                print("  音声:", e)
                choice = None
            if choice is not None:
                return choice
            if not keyboard_allowed():
                return None
            choice = ask_keyboard(choices, onemore=self.listen_fn is not None)
            if choice is not AGAIN:
                return choice
            print("  もう一度、声で聞きます")

    def ask_text(self, prompt):
        """名前など自由な言葉を聞く。だめならキーボードで聞く。聞いた文を返す（入力が終わったら None）

        本番（live）ではキーボードに切り替えず、音声で聞き直す。それでもだめなら None
        """
        print(f"  {prompt}")
        while True:
            text = self._retry(lambda: self.listen_text(prompt))
            if text:
                return text
            if not keyboard_allowed():
                break
            text = ask_keyboard_text(onemore=self.listen_text_fn is not None)
            if text is not AGAIN:
                return text
            print("  もう一度、声で聞きます")
        self.say("聞き取れませんでした")
        return None

    def _retry(self, listen_once):
        """1 回聞く。本番（live）では、聞き取れなければ LIVE_RETRIES 回まで聞き直す"""
        tries = 1 if keyboard_allowed() else LIVE_RETRIES
        for i in range(tries):
            try:
                result = listen_once()
            except VoiceError as e:
                print("  音声:", e)
                result = None
            if result:
                return result
            if i < tries - 1:
                self.say("もう一度言ってください")
        return None

    def say(self, text):
        """案内を画面に出し、音声があれば読み上げる。読み上げに失敗しても止まらない"""
        text = str(text)
        print(f"  {text}")
        if self.speak_fn is None or not text.strip():
            return
        try:
            self.speak_fn(text)
        except KeyboardInterrupt:
            raise
        except Exception as e:
            print(f"  音声: 読み上げに失敗しました（{type(e).__name__}: {e}）")

    # ---- 音声に 1 回だけ頼む（失敗したら VoiceError）----

    def listen(self, prompt, choices):
        """1 回聞き取ってもらう。choices のどれか（なければ None）を返す"""
        if self.listen_fn is None:
            raise VoiceError(self.load_error)
        reply = self._call(self.listen_fn, str(prompt), list(choices))
        choice = reply.get("choice")
        if choice is not None and choice not in choices:
            raise VoiceError(f"音声が選択肢にない言葉（{choice}）を返しました")
        return choice

    def listen_text(self, prompt):
        """1 回聞き取ってもらう。聞き取った文を返す"""
        if self.listen_text_fn is None:
            raise VoiceError(self.load_error or "この音声は自由な言葉の聞き取り（listen_text）に対応していません")
        reply = self._call(self.listen_text_fn, str(prompt))
        text = reply.get("text")
        if not isinstance(text, str) or not text.strip():
            raise VoiceError("聞き取った文がありません")
        return text.strip()

    def _call(self, fn, *args):
        """音声の関数を呼び、約束どおりの成功の戻り値（dict）を返す"""
        try:
            reply = fn(*args)
        except KeyboardInterrupt:
            raise
        except Exception as e:
            raise VoiceError(f"音声でエラーが起きました（{type(e).__name__}: {e}）")

        # 音声の持ち物を本体に持ち込まないよう、JSON に一度通して写しにする
        try:
            reply = json.loads(json.dumps(reply, ensure_ascii=False))
        except (TypeError, ValueError) as e:
            raise VoiceError(f"音声の戻り値が基本の型ではありません（{e}）")
        if not isinstance(reply, dict):
            raise VoiceError("音声の戻り値が dict ではありません")
        if reply.get("ok") is not True:
            raise VoiceError(str(reply.get("message") or "聞き取れませんでした"))
        if reply.get("note"):
            print("  音声より:", reply["note"])
        text = reply.get("text")
        if text:
            print(f"  （聞き取り: {text}）")
        return reply


def ask_keyboard(choices, onemore=False):
    """キーボードで choices のどれかを、半角英語（hang / yes など）か番号で入力してもらう

    choices の言葉（日本語）を返す。入力が終わったら（Ctrl+Z / Ctrl+D）None。
    onemore が真なら、選択肢に onemore（もう一度音声で聞く）を加え、選ばれたら AGAIN を返す
    """
    pairs = keys_for(choices)
    extra = [f"{ONEMORE}=もう一度声で"] if onemore else []
    while True:
        text = read_half_width(f"  キーボードで入力してください [{describe(pairs, extra)}]: ")
        if text is None:
            return None
        if onemore and normalize(text) == ONEMORE:
            return AGAIN
        choice = match(text, pairs)
        if choice is not None:
            return choice
        print("  選択肢のどれかを、半角英語（= の左側）で入力してください")


def ask_keyboard_text(onemore=False):
    """キーボードで自由な言葉を半角英数字で入力してもらう。入力が終わったら（Ctrl+Z / Ctrl+D）None

    onemore が真なら、onemore と入力すると AGAIN を返す（もう一度音声で聞く）
    """
    hint = "。もう一度声で聞くなら onemore" if onemore else ""
    while True:
        text = read_half_width(f"  キーボードで入力してください（半角英数字{hint}）: ")
        if text is None:
            return None
        if onemore and normalize(text) == ONEMORE:
            return AGAIN
        if text:
            return text
        print("  何か入力してください")


def load_module(path):
    """音声のファイルを読み込む"""
    if not path.exists():
        raise FileNotFoundError("ファイルがありません")
    # 音声のファイルが自分のフォルダの別ファイルを import できるようにする
    folder = str(path.parent)
    if folder not in sys.path:
        sys.path.insert(0, folder)
    spec = importlib.util.spec_from_file_location("hanger_voice", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _function(module, name):
    fn = getattr(module, name, None)
    return fn if callable(fn) else None
