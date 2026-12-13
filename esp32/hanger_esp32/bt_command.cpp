// bt_command.cpp
// ラズパイから Bluetooth Classic（SPP）で命令を受け取り、返事をする（本体担当）。
//
//   ラズパイ5 ──Bluetooth Classic（SPP）──▶ ESP32
//
// ---- 受け取る命令（1 行 1 命令、改行で終わる）----
//   PING         → PONG を返す（つながっているかの確認）
//   GET:3        → 3 番のハンガーを取り出す        → motorGet(3)
//   PUT:1:42.5   → 1 番の幅を 42.5cm に合わせる    → motorPut(1, 42.5)
//   DROP:1       → 1 番の服を落とす                → onDropCommand(1)（hanger_esp32.ino）→ motorDrop(1)
//
// ---- 返す返事（1 行）----
//   PONG
//   OK:<受け取った命令そのまま>     例 OK:GET:3
//   ERR:<理由>:<命令>               例 ERR:RANGE:GET:25
//
// ---- 自分から送る知らせ（1 行）----
//   DRY:1        → 1 番の服が乾いた（hanger_esp32.ino から btSend で送る）
//   ESP32 は自分の判断では落とさない。ラズパイが DROP:1 を返したときだけ落とす。
//
// 命令を増やす・変えるときは、ラズパイ側の body/machine.py も直す必要がある（チーム全員で決める）。

#include "BluetoothSerial.h"
#include "bt_command.h"
#include "motor.h"
#include "weight.h"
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
static String line = "";
static bool overflow = false;
static volatile bool dropLine = false;   // 切断されたら true。受信途中の行を捨てる（次の命令とつながらないように）

static void handleCommand(const String &cmd);
static void sendWeightReport();

static void onBtEvent(esp_spp_cb_event_t event, esp_spp_cb_param_t *param) {
  if (event == ESP_SPP_SRV_OPEN_EVT) {
    Serial.println("[BT] ラズパイがつながりました");
    dropLine = true;
  } else if (event == ESP_SPP_CLOSE_EVT) {
    Serial.println("[BT] ラズパイとの接続が切れました");
    dropLine = true;
  }
}

void btSetup() {
  SerialBT.register_callback(onBtEvent);
  SerialBT.begin(BT_NAME);
  Serial.print("[BT] 待ち受け開始: ");
  Serial.println(BT_NAME);
}

void btLoop() {
  if (dropLine) {
    dropLine = false;
    line = "";
    overflow = false;
  }
  while (SerialBT.available()) {
    char ch = SerialBT.read();
    if (ch == '\n') {
      if (overflow) {
        btSend("ERR:TOO_LONG");
      } else {
        line.trim();
        if (line.length() > 0) handleCommand(line);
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
  static bool sentOnConnection = false;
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

void btSend(const String &text) {
  SerialBT.println(text);   // \r\n で終わる。ラズパイ側は \r を無視する
  Serial.print("-> ");
  Serial.println(text);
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
      return "RANGE";
    case MotorCommandResult::ACCEPTED:
    default:
      return "UNKNOWN";
  }
}

static void replyMotorCommand(const String &cmd, MotorCommandResult result) {
  if (result == MotorCommandResult::ACCEPTED) {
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

  int hanger = numText.toInt();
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
    if (end == start || *end != '\0' || !std::isfinite(shoulderCm)) {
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
