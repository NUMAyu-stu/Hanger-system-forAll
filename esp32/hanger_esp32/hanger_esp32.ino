// hanger_esp32.ino（無印 ESP32 用：Freenove ESP32-WROVER / ESP32-WROOM など）
// ハンガー側の ESP32 1 台で、次の 3 つを動かす。担当ごとにファイルを分けている。
//
//   bt_command.cpp  ラズパイから Bluetooth Classic で命令を受け、返事をする   … 本体担当
//   motor.cpp       FS90R / DS3218MG / LACC200610 の 3 機構を制御する          … モーター担当
//   weight.cpp      ロードセル（HX711）で重さを測り、乾燥を判定する           … 重量担当
//   pins.h          使うピンの一覧。ピンを使うときは必ずここに書く             … 全員
//
// このファイルは全体の setup() と loop()、乾燥の知らせ（DRY）だけを持ち、各担当の関数を呼ぶ。
// 各担当の loop 関数は、長く止まらない（delay で何秒も待たない）ように書くこと。

#include "bt_command.h"
#include "motor.h"
#include "weight.h"

// ---- 乾燥の知らせ ----
const int DRY_HANGER = 1;
const unsigned long DRY_REPEAT_MS = 10000;

static bool dropDone = false;
static bool drySent = false;
static unsigned long lastDryMs = 0;

// 試験用：USB シリアルモニタで DRYTEST と打つと「乾いた」ことにする。
// MOTOR1 / MOTOR2 / MOTOR0 で FS90R を正転 / 逆転 / 停止する。
static bool dryTest = false;
static String usbLine = "";

static bool 	bluetoothInitialized = false;

static void dryLoop();
static void usbTestLoop();

void setup() {
  Serial.begin(115200);

  // モーター機構を先に初期化する。Bluetooth は全機構の初期化完了後に開始する。
  motorSetup();
  weightSetup();

  Serial.println("[SYSTEM] Waiting for motor initialization...");
}

void loop() {
  motorLoop();
  weightLoop();
  usbTestLoop();

  // Raspberry Pi 側 machine.py は接続失敗時に再試行する。
  // そのため、モーター初期化完了後に Bluetooth を開始しても再接続できる。
  if (!	bluetoothInitialized && motorIsReady()) {
    btSetup();
    bluetoothInitialized = true;
    Serial.println("[SYSTEM] All motors ready");
    Serial.println("[SYSTEM] Bluetooth started");
  }

  // Bluetooth 開始後だけ通信と DRY 通知を処理する。
  if (	bluetoothInitialized) {
    btLoop();
    dryLoop();
  }
}

// DROP:<番号> を受けたとき（bt_command.cpp から呼ばれる）
MotorCommandResult onDropCommand(int hanger) {
  const MotorCommandResult result = motorDrop(hanger);

  // DROP が命令キューに登録できた場合だけ、DRY の再通知を止める。
  if (result == MotorCommandResult::ACCEPTED && hanger == DRY_HANGER) {
    dropDone = true;
    dryTest = false;
  }

  return result;
}

static void dryLoop() {
  bool dry = weightDryingComplete() || dryTest;
  if (!dry) {
    dropDone = false;
    drySent = false;
    return;
  }
  if (dropDone) return;
  if (!drySent || millis() - lastDryMs >= DRY_REPEAT_MS) {
    btSend("DRY:" + String(DRY_HANGER));
    drySent = true;
    lastDryMs = millis();
  }
}

static void usbTestLoop() {
  while (Serial.available()) {
    char ch = Serial.read();
    if (ch == '\n' || ch == '\r') {
      usbLine.trim();
      if (usbLine == "DRYTEST") {
        dryTest = true;
        Serial.println("[試験] 乾いたことにしました");
      } else if (usbLine == "MOTOR1") {
        motorManual(1);
      } else if (usbLine == "MOTOR2") {
        motorManual(-1);
      } else if (usbLine == "MOTOR0") {
        motorManual(0);
      }
      usbLine = "";
    } else if (usbLine.length() < 16) {
      usbLine += ch;
    }
  }
}
