# config.py
# 本体側の設定。画像処理側の設定（カメラ番号・換算係数・しきい値など）は、ここには一切ない。

import os
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent


# ---- 環境（プロファイル）: dev / test / live（Issue #31。くわしくは docs/profiles.md）----
# 環境変数 HANGER_ENV か、起動時の --env で選ぶ。既定は dev（開発）
#   dev : 開発。仮の画像処理・仮の音声・表示だけの機械でよい
#   test: 試験。機械は動かさない（print のみ）。登録データは一時フォルダ
#   live: 本番。本物の画像処理・音声・ESP32 が必須。キーボード入力・仮の「乾いた」は使えない
# 登録データは、どの環境もリポジトリの外の、環境ごとに別のフォルダに置く（本番データを試験で壊さないため）
PROFILES = ("dev", "test", "live")
PROFILE = (os.environ.get("HANGER_ENV") or "dev").strip()


def state_root():
    """環境ごとのデータを置く親フォルダ。HANGER_STATE_DIR で変えられる

    Windows: %LOCALAPPDATA%\\hanger-system   Linux / Pi: ~/.local/state/hanger-system
    """
    if os.environ.get("HANGER_STATE_DIR"):
        return Path(os.environ["HANGER_STATE_DIR"]).expanduser()
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "hanger-system"
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "hanger-system"


def default_data_dir(profile):
    """環境の、決まった登録データのフォルダ（HANGER_DATA_DIR を見ない）"""
    if profile == "test":
        return Path(tempfile.gettempdir()) / "hanger-system" / "test"
    return state_root() / profile


def data_dir_for(profile):
    """環境の登録データのフォルダ。HANGER_DATA_DIR があればそちら"""
    if os.environ.get("HANGER_DATA_DIR"):
        return Path(os.environ["HANGER_DATA_DIR"]).expanduser()
    return default_data_dir(profile)



# ---- モード ----
# "cloak": クロークモード（カメラで肩幅と顔を測って登録し、名前か顔で呼び出す）
# "home" : 家庭モード（音声でサイズを言って伸縮ハンガーの幅を合わせ、乾いたら落とす）
# 起動時の引数でも選べる:  python run.py --mode home
MODE = "cloak"

# ---- クロークモードの操作のしかた ----
# "keyboard": キーボードのコマンド（reg / get / face / del など。開発用）
# "voice"   : 声で操作する（預けたい / 返して。body/cloak_voice.py。本番はこちら）
# 起動時の --voice で、その場だけ "voice" にできる（MODE に対する --mode と同じ）。
# live（本番）では "voice" でないと起動しない（キーボードのコマンドは本番で使わないため。docs/profiles.md）
CLOAK_INPUTS = ("keyboard", "voice")
CLOAK_INPUT = "keyboard"

# 声の受付（「ご用件をどうぞ」）で、誰も話さない（無音・タイムアウト）ときの聞く間隔（本番 live のとき）
# 誰もいない間も音声認識（Azure）を呼び続けないように、無音が続いたら間隔を延ばす（料金と誤認識を減らす）
#   無音 1〜(CLOAK_IDLE_AFTER - 1) 回目: CLOAK_IDLE_RETRY_SEC 秒あけて、また聞く
#   無音 CLOAK_IDLE_AFTER 回目から     : CLOAK_IDLE_WAIT_SEC 秒。続くたびに 2 倍、上限 CLOAK_IDLE_WAIT_MAX_SEC 秒
#   だれかが何か答えたら、最初の間隔に戻る
# 受付の待ち受けでは聞き直し（「もう一度言ってください」）をせず、1 回の受付で音声認識は 1 回だけ
CLOAK_IDLE_RETRY_SEC = 1.0
CLOAK_IDLE_AFTER = 3
CLOAK_IDLE_WAIT_SEC = 10.0
CLOAK_IDLE_WAIT_MAX_SEC = 30.0


# ---- ハンガーと保存先 ----
HANGER_COUNT = 4                       # esp32/hanger_esp32/bt_command.h の HANGER_COUNT と同じにする
# 登録データ。環境ごとのフォルダ（上の data_dir_for）。例: dev なら ~/.local/state/hanger-system/dev/people.json
DATA_FILE = data_dir_for(PROFILE) / "people.json"
# 肩幅が必須のハンガー（伸縮ハンガー）。ほかの番号（固定ハンガー）は肩幅なし（null）でも正常（Issue #32）
WIDTH_HANGERS = (1,)


# ---- 画像処理のファイル（measure 関数があるファイル）----
# 本物:  HERE.parent / "vision" / "vision.py"
# 仮:    HERE.parent / "tools" / "fake_vision.py"   ← カメラなしで開発するとき
VISION_FILE = HERE.parent / "tools" / "fake_vision.py"

# 本体が受け入れる肩幅の範囲（本体側の安全確認。画像処理との約束ではない）
SHOULDER_MIN_CM = 20.0
SHOULDER_MAX_CM = 80.0


# ---- 家庭モード ----
# 音声のファイル（listen / listen_text / speak があるファイル。約束は VOICE_PROTOCOL.md）。家庭モードとクロークモードで使う
# 本物:  HERE.parent / "voice" / "voice.py"
# 仮:    HERE.parent / "tools" / "fake_voice.py"   ← マイクなしで開発するとき（キーボードで代わりに入力）
VOICE_FILE = HERE.parent / "tools" / "fake_voice.py"

HOME_HANGER = 1          # 家庭モードで使う伸縮ハンガーの番号
# 家庭モードで幅を決める方法（Issue #13。どれを本番で使うかは実機で比べてから決める。body/home_width.py）
#   "size": 声で S / M / L　"cm": 声で数（42 センチ）　"person": 登録した人の肩幅　"camera": その場でカメラで測る
HOME_WIDTH_METHODS = ("size", "cm", "person", "camera")
HOME_WIDTH_METHOD = None    # None: 毎回声で選ぶ。"size" などにすると、その方法だけを使う
# 家庭モードで受け付ける幅の範囲（cm）。仮の値（肩幅の範囲と同じ）。
# 1 番の機構で動かせる範囲は Issue #35 で決める（PR #27 の ESP32 は 40〜55cm を受け付ける案）
HOME_WIDTH_RANGE_CM = (SHOULDER_MIN_CM, SHOULDER_MAX_CM)
# 服のサイズ → 伸縮ハンガーの幅（cm）。値は仮。実物で確かめて直す
HOME_SIZE_CM = {
    "S": 38.0,
    "M": 42.0,
    "L": 46.0,
}
# ハンガーを動かす前に聞く確認の言葉（ハンガーから手を離したら言う）。
# サイズの言葉と聞き間違えにくい言葉にする（聞き間違い 1 回でハンガーが動かないように）
HOME_CONFIRM_WORD = "動かして"
# 家庭モードで、ESP32 とつなぎ直したとき、服が掛かっている記録があったらどうするか（body/home_cycle.py）
#   "resume": 記録（幅）を案内し、確かめてから同じ幅に合わせ直して、乾くのを待ち続ける
#   "reset" : 手順を最初からにする（服を外してもらってから、幅をゼロに戻す）
# どちらでも、記録が壊れている・食い違うときは "reset" と同じにする
HOME_RECONNECT = "resume"
HOME_ZERO_WAIT_SEC = 30.0   # 幅をゼロに戻す命令のあと、動き終わる（STATUS が READY になる）のを待つ秒数
HOME_DROP_WAIT_SEC = 30.0   # 落とす命令のあと、落とし終わる（STATUS が READY に戻る）のを待つ秒数。過ぎたら自動でゼロに戻さない
HOME_MOTION_SETTLE_SEC = 3.0  # 動いている状態（MOVING）を一度も見ないまま READY が続くとき、動き終わったとみなすまでの秒数
HOME_REPLY_WAIT_SEC = 60.0    # ZERO / DROP の返事を待つ最大の秒数（ほかの命令が先に並んでいる分も含む）
HOME_BUSY_WAIT_SEC = 20.0     # 落とす・自動でゼロに戻す途中に「掛ける」と言われたとき、終わるのを待つ最大の秒数


# ---- 機械（ラズパイ ─Bluetooth Classic─ ESP32）----
# "print": 画面に表示するだけ（機械なしで開発するとき）
# "bt"   : Bluetooth で ESP32 に送る
MACHINE_MODE = "print"

# ESP32 の無線シリアルポート。ラズパイでは rfcomm bind で作る（docs/setup-esp32.md 参照）
BT_PORT = "/dev/rfcomm0"
BT_BAUD = 9600           # Bluetooth のポートでは実質使われない
BT_ACK_TIMEOUT = 3.0     # 秒。ESP32 から OK が返るまで待つ時間
BT_RETRY_SEC = 5.0       # 秒。つながらないとき、次に試すまでの間隔
SHOW_WEIGHT_REPORT = True  # ESP32 から 1 分ごとに届く重さの知らせ（WEIGHT:…）を画面に表示するか
# 円盤の準備確認（STATUS）に対応していない ESP32 に、動かす命令（GET / PUT / DROP）を送るか
#   False: 送る（今の main の ESP32 スケッチは STATUS を知らないので、これまでどおり動かすため）
#   True : 送らない（PR #27 以降のスケッチだけを相手にする。統合版ではこちらにする案。チームで決める）
RACK_REQUIRE_STATUS = False
BT_CMD_EXPIRE_SEC = 30.0 # 秒。つながらないまま、これより古くなった命令は送らずに捨てる
                         # （何十秒も前の「取り出して」が、つながった瞬間に動き出さないように）
