// bt_command.cpp
// ラズパイから Bluetooth Classic（SPP）で命令を受け取り、返事をする（本体担当）。
//
//   ラズパイ5 ──Bluetooth Classic（SPP）──▶ ESP32
//
// ---- 受け取る命令（1 行 1 命令、改行で終わる）----
//   PING         → PONG を返す（つながっているかの確認）
//   STATUS       → 円盤の初期化状態・指令位置の確認
//   SET:3        → 停止位置が 3 番だと目視確認したときに登録（円盤を動かさない）
//   INIT         → 登録位置から 1 番へ低速で初期化。SET と INIT は OK に続き STATUS を返す
//   GET:3        → 3 番のハンガーを取り出す        → motorGet(3)
//   PUT:1:42.5   → 1 番の幅を 42.5cm に合わせる    → motorPut(1, 42.5)
//   DROP:1       → DRY:1 に対して 1 回だけ解除を登録する。重複は受付済みの OK を返す
//
// ---- 返す返事（1 行）----
//   PONG
//   OK:<受け取った命令そのまま>     例 OK:GET:3
//   ERR:<理由>:<命令>               例 ERR:RANGE:GET:25
//
// ---- 自分から送る知らせ（1 行）----
//   DRY:1        → 1 番の服が乾いた（hanger_esp32.ino から btSend で送る）
//   ESP32 は自分の判断では落とさない。ラズパイが DROP:1 を返したときだけ解除を受け付ける。
//
// 命令を増やす・変えるときは、ラズパイ側の body/machine.py も直す必要がある（チーム全員で決める）。

#include "BluetoothSerial.h"
#include "bt_command.h"
#include "motor.h"
#include "weight.h"
#include <atomic>
#include <cmath>
#include <cstdlib>

// 注意：#error の行は日本語にしない（読み飛ばされる行でもコンパイルエラーになるため）

#if !defined(CONFIG_BT_ENABLED) || !defined(CONFIG_BLUEDROID_ENABLED)
#error Bluetooth is not enabled. Check the board selection (ESP32 Wrover Module / ESP32 Dev Module).
#endif
#if !defined(CONFIG_BT_SPP_ENABLED)
#error Bluetooth Classic (SPP) is not available. Use the original ESP32 (not S2/S3/C3).
#endif

static const char *BT_NAME = "HANGER-ESP32";  // ラズパイの Bluetooth 一覧に出る名前
static const int CMD_MAX = 32;               // 1 行の最大文字数。これより長い行は捨てる
static const unsigned long WEIGHT_REPORT_INTERVAL_MS = 60UL * 1000UL;

static BluetoothSerial SerialBT;
static bool btReady = false;
static String line = "";
static bool overflow = false;
// SPP のコールバックは別タスク。サーボ操作・受信データの破棄は loop で行う。
static std::atomic<bool> dropLine{false};
static std::atomic<bool> closePending{false};
static bool draining = false;
static bool sentOnConnection = false;

static void handleCommand(const String &cmd);
static void sendWeightReport();

static void onBtEvent(esp_spp_cb_event_t event, esp_spp_cb_param_t *param) {
  if (event == ESP_SPP_SRV_OPEN_EVT) {
    Serial.println("[BT] ラズパイがつながりました");
    dropLine = true;
  } else if (event == ESP_SPP_CLOSE_EVT) {
    closePending = true;
    dropLine = true;
    Serial.println("[BT] ラズパイとの接続が切れました");
  }
}

void btSetup() {
  SerialBT.register_callback(onBtEvent);
  btReady = SerialBT.begin(BT_NAME);
  if (!btReady) {
    Serial.println("[BT] Bluetooth start failed");
    return;
  }
  Serial.print("[BT] 待ち受け開始: ");
  Serial.println(BT_NAME);
}

bool btSessionActive() {
  return btReady && !draining && !dropLine && !closePending && SerialBT.hasClient();
}

// 診断はオフライン時だけ。接続処理中・旧データ破棄中も許可しない。
bool btDiagnosticOffline() {
  return btReady && !draining && !dropLine && !closePending && !SerialBT.hasClient();
}

void btLoop() {
  if (!btReady) return;
  static bool hadClient = false;
  const bool closed = closePending.exchange(false);
  const bool changed = dropLine.exchange(false);
  const bool connected = SerialBT.hasClient();
  const bool lost = closed || (hadClient && (!connected || changed));
  hadClient = connected;
  if (changed || lost || !connected) {
    line = "";
    overflow = false;
    sentOnConnection = false;
  }
  if (lost) onBtDisconnect();
  if (lost || draining || !connected) {
    // 再接続までが短くても、前の接続の命令を受信 FIFO ごと破棄する。
    for (int i = 0; i < CMD_MAX && SerialBT.available(); ++i) SerialBT.read();
    draining = SerialBT.available() > 0;
    if (!draining && connected) sendWeightReport();
    return;
  }
  // 受信が続いても motorLoop に戻る。
  for (int i = 0; i < CMD_MAX && btSessionActive() && SerialBT.available(); ++i) {
    char ch = SerialBT.read();
    if (ch == '\n') {
      if (overflow) {
        btSend("ERR:TOO_LONG");
      } else {
        line.trim();
        if (line.length() > 0 && btSessionActive()) handleCommand(line);
      }
      line = "";
      overflow = false;
    } else if (ch != '\r') {
      if (line.length() < CMD_MAX) {
        line += ch;
      } else {
        overflow = true;
      }
    }
  }
  sendWeightReport();
}

static void sendWeightReport() {
  static unsigned long lastReportTime = 0;
  if (!SerialBT.hasClient()) {
    sentOnConnection = false;
    return;
  }

  const unsigned long now = millis();
  if (sentOnConnection && now - lastReportTime < WEIGHT_REPORT_INTERVAL_MS) {
    return;
  }

  // WEIGHT:<現在重量g>:<10分間の重量差g>:<定常状態>:<乾燥完了>
  // フラグは 1 / 0。計測できない値や判定に必要な履歴がない値は NA。
  const WeightStatus status = weightStatus();
  const bool hasWeight = std::isfinite(status.currentGrams);
  const bool hasRange = std::isfinite(status.rangeGrams);
  String message = "WEIGHT:";
  message += hasWeight ? String(status.currentGrams, 2) : String("NA");
  message += ':';
  message += hasRange ? String(status.rangeGrams, 2) : String("NA");
  message += ':';
  message += hasRange ? (status.steady ? "1" : "0") : "NA";
  message += ':';
  message += hasWeight ? (status.dry ? "1" : "0") : "NA";
  btSend(message);
  sentOnConnection = true;
  lastReportTime = now;
}

bool btSend(const String &text) {
  // println は CR と LF を加える。USB ログだけでは DRY を送った扱いにしない。
  // 書き込み成功はラズパイ側での受信確認を意味しない。
  const bool sent = btSessionActive() &&
                    SerialBT.println(text) == text.length() + 2 && btSessionActive();
  Serial.print("-> ");
  Serial.println(text);
  return sent;
}

static const char *motorResultReason(MotorCommandResult result) {
  switch (result) {
    case MotorCommandResult::NOT_READY:
      return "NOT_READY";
    case MotorCommandResult::QUEUE_FULL:
      return "QUEUE_FULL";
    case MotorCommandResult::UNSUPPORTED:
      return "UNSUPPORTED";
    case MotorCommandResult::INVALID_HANGER:
    case MotorCommandResult::INVALID_WIDTH:
      return "RANGE";
    case MotorCommandResult::BUSY:
      return "BUSY";
    case MotorCommandResult::CALIBRATION_REQUIRED:
      return "CALIBRATION_REQUIRED";
    case MotorCommandResult::STORAGE:
      return "STORAGE";
    case MotorCommandResult::INIT_FAILED:
      return "INIT_FAILED";
    case MotorCommandResult::ACCEPTED:
    case MotorCommandResult::ALREADY_ACCEPTED:
    case MotorCommandResult::FIXED_HANGER:
    default:
      return "UNKNOWN";
  }
}

static void replyMotorCommand(const String &cmd, MotorCommandResult result) {
  if (result == MotorCommandResult::ACCEPTED ||
      result == MotorCommandResult::ALREADY_ACCEPTED ||
      result == MotorCommandResult::FIXED_HANGER) {
    btSend("OK:" + cmd);
    return;
  }

  String response = "ERR:";
  response += motorResultReason(result);
  response += ':';
  response += cmd;
  btSend(response);
}

static void handleCommand(const String &cmd) {
  Serial.print("<- ");
  Serial.println(cmd);

  if (cmd == "PING") {
    btSend("PONG");
    return;
  }

  if (cmd == "STATUS") {
    btSend(motorStatus());
    return;
  }

  if (cmd == "INIT" || cmd.startsWith("SET:")) {
    MotorCommandResult result;
    if (cmd == "INIT") {
      result = motorInit();
    } else {
      if (cmd.length() != 5 || cmd[4] < '0' || cmd[4] > '9') {
        btSend("ERR:BAD:" + cmd);
        return;
      }
      result = motorSetPosition(cmd[4] - '0');
    }
    replyMotorCommand(cmd, result);
    if (result == MotorCommandResult::ACCEPTED) btSend(motorStatus());
    return;
  }

  if (cmd.startsWith("INIT:") || cmd.startsWith("STATUS:")) {
    btSend("ERR:BAD:" + cmd);
    return;
  }

  // 「種類:番号」または「種類:番号:肩幅」に分ける
  int p1 = cmd.indexOf(':');
  if (p1 < 0) {
    btSend("ERR:BAD:" + cmd);
    return;
  }
  String kind = cmd.substring(0, p1);
  if (kind != "GET" && kind != "PUT" && kind != "DROP") {
    btSend("ERR:UNKNOWN:" + cmd);
    return;
  }

  int p2 = cmd.indexOf(':', p1 + 1);
  String numText = (p2 < 0) ? cmd.substring(p1 + 1) : cmd.substring(p1 + 1, p2);
  if (numText.length() == 0) {
    btSend("ERR:BAD:" + cmd);
    return;
  }
  for (unsigned int i = 0; i < numText.length(); i++) {
    if (numText[i] < '0' || numText[i] > '9') {
      btSend("ERR:BAD:" + cmd);
      return;
    }
  }

  int hanger = 0;
  for (unsigned int i = 0; i < numText.length(); i++) {
    // 直前の値は HANGER_COUNT 以下なので、多桁入力でも int はあふれない。
    hanger = hanger * 10 + (numText[i] - '0');
    if (hanger > HANGER_COUNT) break;
  }
  if (hanger < 1 || hanger > HANGER_COUNT) {
    btSend("ERR:RANGE:" + cmd);
    return;
  }

  if (kind == "GET") {
    if (p2 >= 0) {
      btSend("ERR:BAD:" + cmd);
      return;
    }
    replyMotorCommand(cmd, motorGet(hanger));
  } else if (kind == "PUT") {
    if (p2 < 0 || p2 == static_cast<int>(cmd.length()) - 1 || cmd.indexOf(':', p2 + 1) >= 0) {
      btSend("ERR:BAD:" + cmd);
      return;
    }

    String widthText = cmd.substring(p2 + 1);
    widthText.trim();
    char *end = nullptr;
    const char *start = widthText.c_str();
    float shoulderCm = strtof(start, &end);
    if (end == start || *end != '\0' || !std::isfinite(shoulderCm) ||
        widthText.indexOf('x') >= 0 || widthText.indexOf('X') >= 0) {
      btSend("ERR:BAD:" + cmd);
      return;
    }

    replyMotorCommand(cmd, motorPut(hanger, shoulderCm));
  } else if (kind == "DROP") {
    if (p2 >= 0) {
      btSend("ERR:BAD:" + cmd);
      return;
    }
    replyMotorCommand(cmd, onDropCommand(hanger));
  } else {
    btSend("ERR:UNKNOWN:" + cmd);
  }
}
