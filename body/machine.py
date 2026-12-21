# machine.py
# ハンガー側の ESP32 へ命令を送り、ESP32 からの知らせを受け取る。
#
# つながり方
#   ラズパイ5 ──Bluetooth Classic（SPP）──▶ ESP32（無印）
#   ラズパイからは ESP32 が /dev/rfcomm0 というシリアルポートに見える（docs/setup-esp32.md 参照）。
#   命令の決まりは docs/esp32-commands.md。ESP32 側は esp32/hanger_esp32/bt_command.cpp。
#
# 送る命令（1 行 1 命令、ASCII、最後に改行）
#   PING         → つながっているかの確認。ESP32 は PONG を返す
#   GET:3        → 3 番のハンガーを取り出す（クロークモード）
#   PUT:3:42.5   → 3 番の幅を 42.5cm に合わせる（両方のモード）
#   DROP:1       → 1 番のロック解除を依頼する（家庭モード。DRY:1 への返事）
#   STATUS       → 円盤の準備状態を聞く（動かない）。返事は STATUS:… の 1 行
#   SET:3        → 「円盤は今 3 番の位置にある」と申告する（動かない。人が目で確かめてから）
#   INIT         → 円盤を 1 番へ戻して準備完了にする（動く。人が確かめてから。自動では送らない）
#   STATUS / SET / INIT は PR #27 の提案（チームの合意前）。知らない古いスケッチは ERR:UNKNOWN を返すので、
#   そのときは「準備確認の仕組みなし（UNSUPPORTED）」として、今までどおり命令を送る。
#
# ESP32 からの返事（1 行）
#   PONG / OK:<受け取った命令> / ERR:<理由>:<命令> / STATUS:<状態>
#   send() は Ticket を返す。呼ぶ側は ticket.wait() で、OK / ERR / 返事なし などの結果を受け取れる。
#
# ESP32 から自分で送ってくる知らせ（1 行）
#   DRY:3        → 3 番のハンガーの服が乾いた。on_event(行) に渡す（落とすかどうかは呼ぶ側が決める）
#   WEIGHT:482.50:1.30:1:0 → 重さの様子（1 分ごと）。on_event(行) に渡す（表示は weight_report.py）
#   STATUS:READY:1 など    → 円盤の状態。rack_status に覚え、on_event(行) にも渡す（表示は rack.py）
#   それ以外の行（デバッグ表示・遅れて届いた OK など）は読み捨てる
#
# 送受信は別スレッドで行うので、通信待ちで入力が止まらない。
# 命令を送っていない間も受信を続け、ESP32 からの知らせを受け取る。
# Bluetooth は切れることがあるので、切れたら自動でつなぎ直す（何も送っていない間も retry_sec ごとに試す）。
#   - つながったかどうかは PING に PONG が返るかで決める（返らなければ、つながっていない扱い）
#   - 接続ごとに命令を区別し、切断前の命令は破棄する。書き込み失敗時も自動再送しない
#   - ただし、命令してから expire_sec より古くなった命令は送らずに捨てる（警告を出す）
#   - 書き込めたが OK が来ない命令 → 送り直さない（届いていたら 2 回動いてしまうため）。警告だけ出す
#   命令は 1 件ずつ順に送る（前の命令の OK を待ってから次を送る）

import queue
import threading
import time

EVENT_PREFIXES = ("DRY:", "WEIGHT:")

# 円盤の状態（rack_status）のうち、ESP32 が STATUS で返すもの以外
STATUS_UNKNOWN = "UNKNOWN"          # まだ分からない（つながっていない・返事がない）
STATUS_UNSUPPORTED = "UNSUPPORTED"  # STATUS を知らない古いスケッチ（準備確認なしで今までどおり動かす）

# ERR:<理由> を利用者向けの言葉に直す（docs/esp32-commands.md。PR #27 の提案を含む）
ERR_TEXT = {
    # NOT_READY の原因は円盤の初期化前だけではない（幅の校正前の PUT:1、解除が許可されていない DROP、
    # 伸縮の復旧待ちなど。PR #27）。原因を決めつけず、status で確かめるよう案内する
    "NOT_READY": "ハンガーの準備ができていません（円盤の初期化前、幅の校正前、復旧待ち、解除が許可されていないときなど）。"
                 "status で状態を確かめてください",
    "BUSY": "ほかの動作や点検の最中です",
    "QUEUE_FULL": "命令がたまりすぎています。少し待ってからやり直してください",
    "RANGE": "番号か幅が、受け付けられる範囲の外です",
    "CALIBRATION_REQUIRED": "位置や幅の記録が分かりません。点検と位置の登録が必要です",
    "STORAGE": "ESP32 の記録の保存に失敗しています",
    "INIT_FAILED": "ESP32 の起動時の準備に失敗しています",
    "UNSUPPORTED": "この番号のハンガーには、その動きの仕組みがありません",
    "BAD": "命令の形が正しくありません",
    "UNKNOWN": "ESP32 がこの命令を知りません",
    "TOO_LONG": "命令が長すぎます",
}


def error_reason(reply):
    """'ERR:NOT_READY:GET:2' → 'NOT_READY'、'ERR:TOO_LONG' → 'TOO_LONG'"""
    if not reply.startswith("ERR:"):
        return ""
    return reply[4:].split(":", 1)[0]


def explain_error(reply):
    """ERR の返事を利用者向けの一文にする"""
    reason = error_reason(reply)
    return ERR_TEXT.get(reason, f"ESP32 がエラーを返しました（{reply}）")


def is_unknown_command(reply):
    """古いスケッチが知らない命令を断った返事か（今の main のスケッチは STATUS / INIT に ERR:BAD を返す）"""
    return error_reason(reply) in ("UNKNOWN", "BAD")


def reply_matcher(text):
    """命令 text への返事に当たる行かどうかを決める関数を返す。ほかの命令への遅れた返事は当てない"""
    def is_err(r):
        return r.startswith("ERR:") and (r.endswith(":" + text) or r == "ERR:TOO_LONG")
    if text == "STATUS":
        return lambda r: r.startswith("STATUS:") or is_err(r)
    return lambda r: r == f"OK:{text}" or is_err(r)


class Ticket:
    """送った命令 1 件の結果。wait() で受け取る

    result の値:
      "OK"                     ESP32 が受け付けた（動作完了ではない）
      "ERR:<理由>:<命令>"      ESP32 が断った
      "STATUS:<状態>"          STATUS への返事
      "NO_REPLY"               結果不明: 返事がない、または書き込みの途中・直後に通信エラー（届いたかもしれない。送り直さない）
      "DISCARDED"              送らずに捨てた（切断前の命令・期限切れ）
      "NOT_READY_PI"           送る直前の STATUS で準備ができていなかったので、ラズパイが送らなかった
    """

    def __init__(self, text):
        self.text = text
        self.result = None
        self._done = threading.Event()

    def finish(self, result):
        self.result = result
        self._done.set()

    def wait(self, timeout):
        """結果を待つ。時間内に決まらなければ None"""
        self._done.wait(timeout)
        return self.result

    @property
    def ok(self):
        return self.result == "OK" or (self.result or "").startswith("STATUS:")


MOTION_COMMANDS = ("GET:", "PUT:", "DROP:", "ZERO:")   # 機構を動かす命令（ZERO は提案中。home_cycle.py）


def is_motion(text):
    return text.startswith(MOTION_COMMANDS)


def status_allows_motion(status, require_status):
    """この円盤の状態で、動かす命令を送ってよいか

    READY のときだけ送る。STATUS を知らない古いスケッチ（UNSUPPORTED）には、
    require_status が False のときだけ送る（config.RACK_REQUIRE_STATUS）。
    """
    if not isinstance(status, str):
        return False
    if status.startswith("READY:"):
        return True
    return status == STATUS_UNSUPPORTED and not require_status


def open_machine(cfg):
    if cfg.MACHINE_MODE == "bt":
        return BtMachine(cfg.BT_PORT, cfg.BT_BAUD, cfg.BT_ACK_TIMEOUT, cfg.BT_RETRY_SEC,
                         cfg.BT_CMD_EXPIRE_SEC, cfg.RACK_REQUIRE_STATUS)
    return PrintMachine()


def log(text):
    print(f"  [機械] {text}", flush=True)


def call_handler(handler, line):
    """ESP32 からの知らせを呼ぶ側に渡す。呼ぶ側でエラーが起きても通信は止めない"""
    if handler is None:
        return
    try:
        handler(line)
    except Exception as e:
        log(f"{line} の処理でエラーが起きました（{type(e).__name__}: {e}）")


class PrintMachine:
    """機械なしで開発するとき用。送る内容を表示するだけ。どの命令も受け付けられたことにする

    円盤は最初から準備完了（READY:1）のふりをする（誰の PC でもすぐ試せるように）。
    SET / INIT を試すと、状態だけ ESP32 と同じように変わる。
    """

    reply_timeout = 1.0
    _SESSION = object()   # 機械なしでは接続は切れないので、目印はずっと同じ

    def __init__(self):
        self.on_event = None   # ESP32 からの知らせ（DRY:3 など）を受け取る関数
        self.rack_status = "READY:1"
        self.connected = True

    def session_token(self):
        return self._SESSION

    def send(self, text, session=None):
        log(f"送信（表示のみ） {text}")
        t = Ticket(text)
        if text == "STATUS":
            t.finish("STATUS:" + self.rack_status)
            return t
        if text.startswith("SET:"):
            self.rack_status = "INIT_REQUIRED:" + text[4:]
        elif text == "INIT":
            self.rack_status = "READY:1"
        t.finish("OK")
        return t

    def simulate(self, line):
        """ESP32 から知らせが来たことにする（機械なしで試すとき用）"""
        log(f"受信（仮） {line}")
        call_handler(self.on_event, line)

    def close(self):
        pass


class BtMachine:
    """Bluetooth の無線シリアルポート越しに ESP32 とやりとりする"""

    def __init__(self, port, baud, ack_timeout, retry_sec, expire_sec=30.0, require_status=False):
        import serial   # pip install pyserial
        self.serial = serial
        self.require_status = require_status
        self._last_refused = None   # 準備ができていないと送らなかった最後の (命令, 状態)。同じ表示を繰り返さない
        self.port_name = port
        self.baud = baud
        self.ack_timeout = ack_timeout
        self.retry_sec = retry_sec
        self.expire_sec = expire_sec

        self.on_event = None   # ESP32 からの知らせ（DRY:3 など）を受け取る関数
        self.ser = None
        self.rx = b""
        self.last_try = float("-inf")
        self.quiet = False   # つながらない警告を出し済みなら True（同じ警告を繰り返さない）
        self.box = queue.Queue()
        self.stop = threading.Event()
        self._session_lock = threading.Lock()
        self._session = None  # PONG の後に接続ごとに異なる目印を発行する
        self.rack_status = STATUS_UNKNOWN   # 円盤の状態（最後に受け取った STATUS:… の中身）
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()
        self.box.put(("CONNECT", None))   # 起動時に一度つないでおく

    # ---- 呼ぶ側から使うもの ----

    def session_token(self):
        """接続をまたぐ操作を失効させるための目印。通信前は None。"""
        with self._session_lock:
            return None if self.stop.is_set() else self._session

    @property
    def connected(self):
        return self.session_token() is not None

    @property
    def reply_timeout(self):
        """ticket.wait() で待つ目安。前の命令の返事待ちを 1 件分見込む"""
        return self.ack_timeout * 2 + 1.0

    def send(self, text, session=None):
        """現在の接続だけで有効な依頼。Ticket を返す。つながっていなければ送らずに None

        session を渡すと、その接続のままのときだけ送る。人が確認している間や、準備を確かめてから
        送るまでの間に切断・再接続があったら、送らずに取り消す（結果は DISCARDED）。
        確認したのは前の接続の状態なので、新しい接続でその確認を使わないため。
        """
        current = self.session_token()
        if current is None:
            log(f"{text} を破棄しました。接続を確認してから操作し直してください")
            return None
        ticket = Ticket(text)
        if session is not None and session is not current:
            log(f"確かめてから送るまでの間に接続が変わったので、{text} を取り消しました")
            ticket.finish("DISCARDED")
            return ticket
        self.box.put(("SEND", (ticket, time.monotonic(), current)))
        return ticket

    def simulate(self, line):
        """ESP32 から知らせが来たことにする（試験用）"""
        call_handler(self.on_event, line)

    def close(self):
        # QUIT より先に残件を無効化し、終了時にキューを実行し切らない。
        self.stop.set()
        self.box.put(("QUIT", None))
        self.thread.join(timeout=self.ack_timeout + 3)
        if self.thread.is_alive():
            log("通信スレッドの終了待ちです。新しい命令は送信しません")

    # ---- ここから下は送受信スレッドの中 ----

    def loop(self):
        try:
            self._run()
        finally:
            self.disconnect()

    def _run(self):
        while not self.stop.is_set():
            try:
                kind, text = self.box.get(timeout=0.2)
            except queue.Empty:
                self.idle()
                continue
            if kind == "QUIT":
                return
            if kind == "CONNECT":
                self.connect()
            else:
                self.deliver(*text)

    def idle(self):
        """送る命令がない間: 受信を続ける。切れていればときどきつなぎ直す"""
        if self.ser is None:
            if time.monotonic() - self.last_try >= self.retry_sec:
                self.connect()
            return
        self.read_once()

    def deliver(self, ticket, queued_at, session):
        # 送受信スレッドだけが接続を開閉する。送るために再接続してはならない。
        text = ticket.text
        if session is None or session is not self.session_token() or self.ser is None:
            log(f"前の接続で受けた {text} を破棄しました")
            ticket.finish("DISCARDED")
            return
        if time.monotonic() - queued_at > self.expire_sec:
            log(f"{text} を期限切れで破棄しました")
            ticket.finish("DISCARDED")
            return
        if is_motion(text):
            # 前に動かす命令を送ったあとなどは、覚えている READY が古いかもしれない。
            # 送る直前に STATUS を聞き直し、READY のときだけ送る（PR #40 レビュー）
            verdict = self.check_motion_ready()
            if verdict == "DISCONNECTED":
                ticket.finish("DISCARDED")
                return
            if verdict != "OK":
                if self._last_refused != (text, self.rack_status):
                    log(f"円盤の準備ができていないので {text} を送りません（状態: {self.rack_status}）")
                    self._last_refused = (text, self.rack_status)
                ticket.finish("NOT_READY_PI")
                return
            self._last_refused = None
        try:
            self.write_line(text)
        except (self.serial.SerialException, OSError) as e:
            # 書き込みの途中や直後のエラーでも、ESP32 に届いているかもしれない → 結果不明（送り直さない）
            log(f"{text} の書き込み中に通信エラー（{e}）。届いたか分からないので、結果不明とします。再送しません")
            self.disconnect()
            ticket.finish("NO_REPLY")
            return

        reply = self.wait_reply(reply_matcher(text))
        if reply is None:
            log(f"{text} の返信が不明です。再送せず、残りの命令も無効にします")
            self.disconnect()
            ticket.finish("NO_REPLY")
        elif reply.startswith("ERR:"):
            if text == "STATUS" and is_unknown_command(reply):
                self.set_status(STATUS_UNSUPPORTED)
            log(f"{text} → ESP32 が断りました: {explain_error(reply)}（{reply}）")
            ticket.finish(reply)
        elif reply.startswith("STATUS:"):
            ticket.finish(reply)
        else:
            log(f"{text} → ESP32 で受け付けられました（動作完了は未確認）")
            ticket.finish("OK")

    def check_motion_ready(self):
        """動かす命令の直前に、最新の STATUS で確かめる。送受信スレッドの中で呼ぶ

        戻り値: "OK"（送ってよい）/ "NOT_READY"（送らない）/ "DISCONNECTED"（通信が切れた。送らない）
        STATUS を知らない古いスケッチ（UNSUPPORTED）には聞き直さず、設定で決める。
        """
        if self.rack_status == STATUS_UNSUPPORTED:
            return "OK" if status_allows_motion(self.rack_status, self.require_status) else "NOT_READY"
        try:
            self.write_line("STATUS")
        except (self.serial.SerialException, OSError) as e:
            log(f"STATUS を送れませんでした（{e}）")
            self.disconnect()
            return "DISCONNECTED"
        reply = self.wait_reply(reply_matcher("STATUS"))
        if self.ser is None:
            return "DISCONNECTED"
        if reply is None or reply.startswith("ERR:"):
            return "NOT_READY"   # 状態が分からないときは動かさない
        return "OK" if status_allows_motion(self.rack_status, self.require_status) else "NOT_READY"

    def set_status(self, status):
        """円盤の状態を覚え、呼ぶ側（表示）に STATUS:… の形で知らせる"""
        self.rack_status = status
        call_handler(self.on_event, "STATUS:" + status)

    def ask_status(self):
        """つないだ直後に円盤の状態を聞く（STATUS は円盤を動かさない）。送受信スレッドの中で呼ぶ"""
        try:
            self.write_line("STATUS")
        except (self.serial.SerialException, OSError) as e:
            log(f"STATUS を送れませんでした（{e}）")
            self.disconnect()
            return
        reply = self.wait_reply(reply_matcher("STATUS"))
        if reply is None:
            log("STATUS の返事がありません。円盤の状態は不明のままです（status で聞き直せます）")
        elif is_unknown_command(reply):
            log("この ESP32 のスケッチは STATUS を知りません（円盤の準備確認の仕組みなし）")
            self.set_status(STATUS_UNSUPPORTED)
        elif reply.startswith("ERR:"):
            log(f"STATUS → {explain_error(reply)}（{reply}）")

    def connect(self):
        if self.stop.is_set():
            return False
        if self.ser is not None:
            return True
        self.last_try = time.monotonic()
        if not self.quiet:
            log(f"{self.port_name} につないでいます…")
        try:
            # ポートを開いた時点で、ラズパイが ESP32 に Bluetooth でつなぎにいく
            self.ser = self.serial.serial_for_url(
                self.port_name, baudrate=self.baud, timeout=0.2, write_timeout=2)
        except (self.serial.SerialException, OSError, ValueError) as e:
            if not self.quiet:
                log(f"ESP32 につながりません（{e}）。"
                    "ESP32 の電源・ペアリング・rfcomm の設定を確認してください")
                self.quiet = True
            self.ser = None
            return False

        self.rx = b""
        if self.stop.wait(0.5):
            self.disconnect()
            return False
        try:
            self.write_line("PING")
        except (self.serial.SerialException, OSError) as e:
            log(f"ESP32 につながりません（{e}）")
            self.disconnect()
            return False
        if self.wait_reply(lambda r: r == "PONG") is None:
            # Bluetooth はつながったが、ESP32 のスケッチが返事をしない → つながっていない扱いにする
            # （返事をしない相手に命令を送っても、受け取られたか分からないため）
            if not self.quiet:
                log("ESP32 にはつながりましたが PONG が返りません。つながっていない扱いにします"
                    "（esp32/hanger_esp32 が書き込まれているか確認）")
                self.quiet = True
            self.disconnect()
            return False
        with self._session_lock:
            self._session = object()
        log(f"{self.port_name} で ESP32 につながりました")
        self.quiet = False
        self.ask_status()   # 再接続のたびに聞き直す（ESP32 が再起動していれば状態が変わっているため）
        return self.ser is not None

    def disconnect(self):
        with self._session_lock:
            self._session = None
        self.rack_status = STATUS_UNKNOWN   # 切れている間に ESP32 が再起動するかもしれない
        if self.ser is not None:
            try:
                self.ser.close()
            except Exception:
                pass
        self.ser = None
        self.rx = b""

    def write_line(self, text):
        # 受信バッファは消さない（ESP32 からの知らせ DRY:… が入っているかもしれないため）
        data = (text + "\n").encode("ascii")
        if self.stop.is_set() or self.ser.write(data) != len(data):
            raise OSError("送信が中断されました")
        self.ser.flush()

    def wait_reply(self, wanted):
        """wanted(行) が True になる行が来るまで待つ。時間切れ・切断なら None"""
        deadline = time.monotonic() + self.ack_timeout
        while not self.stop.is_set() and time.monotonic() < deadline:
            if self.ser is None:
                return None
            line = self.read_once(wanted)
            if line is not None:
                return line
        return None

    def read_once(self, wanted=None):
        """少しだけ受信して行に分ける。wanted に合う行が来たらそれを返す。
        それ以外の行は other に回す（ESP32 からの知らせはここで呼ぶ側に渡る）"""
        try:
            self.rx += self.ser.read(64)
        except (self.serial.SerialException, OSError) as e:
            log(f"受信中に切れました（{e}）")
            self.disconnect()
            return None
        while b"\n" in self.rx:
            raw, self.rx = self.rx.split(b"\n", 1)
            line = raw.decode("ascii", "replace").strip()
            if not line:
                continue
            if line.startswith("STATUS:"):
                # 返事として待っていても、知らせとして届いても、円盤の状態を覚える
                self.set_status(line[len("STATUS:"):])
            if wanted is not None and wanted(line):
                return line
            if not line.startswith("STATUS:"):
                self.other(line)
        return None

    def other(self, line):
        """返事を待っていない行。ESP32 からの知らせなら呼ぶ側に渡し、それ以外は読み捨てる"""
        if line.startswith("DRY:") and self.session_token() is None:
            # PONG より前の通知では駆動しない。次回の有効な通知を待つ。
            return
        if line.startswith(EVENT_PREFIXES):
            call_handler(self.on_event, line)
