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
#   DROP:3       → 3 番のハンガーの服を落とす（家庭モード。DRY:3 への返事として送る）
#
# ESP32 からの返事（1 行）
#   PONG / OK:<受け取った命令> / ERR:<理由>...
#
# ESP32 から自分で送ってくる知らせ（1 行）
#   DRY:3        → 3 番のハンガーの服が乾いた。on_event(行) に渡す（落とすかどうかは呼ぶ側が決める）
#   WEIGHT:482.50:1.30:1:0 → 重さの様子（1 分ごと）。on_event(行) に渡す（表示は weight_report.py）
#   それ以外の行（デバッグ表示・遅れて届いた OK など）は読み捨てる
#
# 送受信は別スレッドで行うので、通信待ちで入力が止まらない。
# 命令を送っていない間も受信を続け、ESP32 からの知らせを受け取る。
# Bluetooth は切れることがあるので、切れたら自動でつなぎ直す（何も送っていない間も retry_sec ごとに試す）。
#   - つながったかどうかは PING に PONG が返るかで決める（返らなければ、つながっていない扱い）
#   - 書き込めなかった命令 → つながってから送り直す（まだ届いていないので安全）
#   - ただし、命令してから expire_sec より古くなった命令は送らずに捨てる（警告を出す）
#   - 書き込めたが OK が来ない命令 → 送り直さない（届いていたら 2 回動いてしまうため）。警告だけ出す
#   命令は 1 件ずつ順に送る（前の命令の OK を待ってから次を送る）

import queue
import threading
import time

EVENT_PREFIXES = ("DRY:", "WEIGHT:")


def open_machine(cfg):
    if cfg.MACHINE_MODE == "bt":
        return BtMachine(cfg.BT_PORT, cfg.BT_BAUD, cfg.BT_ACK_TIMEOUT, cfg.BT_RETRY_SEC,
                         cfg.BT_CMD_EXPIRE_SEC)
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
    """機械なしで開発するとき用。送る内容を表示するだけ"""

    def __init__(self):
        self.on_event = None   # ESP32 からの知らせ（DRY:3 など）を受け取る関数

    def send(self, text):
        log(f"送信（表示のみ） {text}")

    def simulate(self, line):
        """ESP32 から知らせが来たことにする（機械なしで試すとき用）"""
        log(f"受信（仮） {line}")
        call_handler(self.on_event, line)

    def close(self):
        pass


class BtMachine:
    """Bluetooth の無線シリアルポート越しに ESP32 とやりとりする"""

    def __init__(self, port, baud, ack_timeout, retry_sec, expire_sec=30.0):
        import serial   # pip install pyserial
        self.serial = serial
        self.port_name = port
        self.baud = baud
        self.ack_timeout = ack_timeout
        self.retry_sec = retry_sec
        self.expire_sec = expire_sec

        self.on_event = None   # ESP32 からの知らせ（DRY:3 など）を受け取る関数
        self.ser = None
        self.rx = b""
        self.last_try = 0.0
        self.quiet = False   # つながらない警告を出し済みなら True（同じ警告を繰り返さない）
        self.box = queue.Queue()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()
        self.box.put(("CONNECT", None))   # 起動時に一度つないでおく

    # ---- 呼ぶ側から使うもの ----

    def send(self, text):
        """命令を待ち行列に入れるだけ（すぐ戻る）。入れた時刻も一緒に持つ（古い命令を捨てるため）"""
        self.box.put(("SEND", (text, time.time())))

    def simulate(self, line):
        """ESP32 から知らせが来たことにする（試験用）"""
        call_handler(self.on_event, line)

    def close(self):
        self.box.put(("QUIT", None))
        self.thread.join(timeout=self.ack_timeout + 2)
        self.stop.set()
        self.disconnect()

    # ---- ここから下は送受信スレッドの中 ----

    def loop(self):
        while True:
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
            if time.time() - self.last_try >= self.retry_sec:
                self.connect()
            return
        self.read_once()

    def deliver(self, text, queued_at):
        waiting = False
        while not self.stop.is_set():
            age = time.time() - queued_at
            if age > self.expire_sec:
                log(f"{text} は {age:.0f} 秒前の命令なので、送らずに捨てます"
                    "（つながらない間に古くなったため。必要ならもう一度操作してください）")
                return
            if self.ser is None and not self.connect():
                if not waiting:
                    log(f"{text} はつながってから送ります（{self.retry_sec:g} 秒ごとに試します）")
                    waiting = True
                self.stop.wait(self.retry_sec)
                continue
            try:
                self.write_line(text)
            except (self.serial.SerialException, OSError) as e:
                log(f"送れませんでした（{e}）。つなぎ直します")
                self.disconnect()
                continue

            reply = self.wait_reply(lambda r: r == f"OK:{text}" or r.startswith("ERR:"))
            if reply is None:
                log(f"{text} の返事がありません（届いたか不明なので送り直しません）")
            elif reply.startswith("ERR:"):
                log(f"{text} → ESP32 がエラーを返しました: {reply[4:]}")
            else:
                log(f"{text} → 受け付けられました")
            return

    def connect(self):
        if self.ser is not None:
            return True
        self.last_try = time.time()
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
        time.sleep(0.5)   # つないだ直後は少し待つ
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
        log(f"{self.port_name} で ESP32 につながりました")
        self.quiet = False
        return True

    def disconnect(self):
        if self.ser is not None:
            try:
                self.ser.close()
            except Exception:
                pass
        self.ser = None
        self.rx = b""

    def write_line(self, text):
        # 受信バッファは消さない（ESP32 からの知らせ DRY:… が入っているかもしれないため）
        self.ser.write((text + "\n").encode("ascii"))
        self.ser.flush()

    def wait_reply(self, wanted):
        """wanted(行) が True になる行が来るまで待つ。時間切れ・切断なら None"""
        deadline = time.time() + self.ack_timeout
        while time.time() < deadline:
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
            if wanted is not None and wanted(line):
                return line
            self.other(line)
        return None

    def other(self, line):
        """返事を待っていない行。ESP32 からの知らせなら呼ぶ側に渡し、それ以外は読み捨てる"""
        if line.startswith(EVENT_PREFIXES):
            call_handler(self.on_event, line)
