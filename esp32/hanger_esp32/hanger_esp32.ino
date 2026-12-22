// hanger_esp32.ino（無印 ESP32 用：Freenove ESP32-WROVER / ESP32-WROOM など）
// ハンガー側の ESP32 1 台で、次の 3 つを動かす。担当ごとにファイルを分けている。
//
//   bt_command.cpp  ラズパイから Bluetooth Classic で命令を受け、返事をする   … 本体担当
//   motor.cpp       FS90R / DS3218MG / LACC200610 の 3 機構を制御する          … モーター担当
//   fs90r_deadline.cpp  伸縮用FS90Rの停止時刻を別タスクで監視する             … モーター担当
//   lock_deadline.cpp   ロックの復帰期限を別タスクで監視する                    … モーター担当
//   weight.cpp      ロードセル（HX711）で重さを測り、乾燥を判定する           … 重量担当
//   pins.h          使うピンの一覧。ピンを使うときは必ずここに書く             … 全員
//
// このファイルは全体の setup() と loop()、乾燥通知からロック制御までの状態を管理する。
// 各担当の loop 関数は、長く止まらない（delay で何秒も待たない）ように書くこと。
// loop内の各処理は同じ順で実行する。FS90R停止とロック復帰の期限を別タスクでも確認する。
//
// ---- 書き込み ----
//   Arduino IDE のボードマネージャで「esp32 by Espressif Systems」を入れ、
//   ボードは WROVER なら「ESP32 Wrover Module」、WROOM なら「ESP32 Dev Module」を選ぶ。
//   このフォルダを開くと、ファイルがタブで並ぶ。書き込むとフォルダ全体が 1 つのプログラムになる。
//   USB シリアルモニタ（115200bps）に、受け取った命令と返事が表示される。

#include "bt_command.h"
#include "motor.h"
#include "weight.h"
#include <Preferences.h>
#include <cstdlib>

// ---- 乾燥の知らせ ----
// 乾いたら DRY:<番号> をラズパイに送る。ラズパイから DROP:<番号> が来たときだけ解除を受け付ける。
// （クロークモードではラズパイが DROP を返さないので、落ちない）
// 乾燥判定と接続が有効な間、DROP の登録成功まで DRY_REPEAT_MS ごとに送り直す。
const int DRY_HANGER = 1;                    // ロードセルが付いている伸縮ハンガーの番号（ラズパイの HOME_HANGER と同じ）
const unsigned long DRY_REPEAT_MS = 10000;   // DRY を送り直す間隔

// 同じ回の状態は RAM に保持。解除の許可だけは別のNVS領域に記録し、再起動で消さない。
static DropStatus currentDrop = {DryCycle::WAIT_DRY, DropReason::NONE, false};
static unsigned long lastDryMs = 0;
// 0=確認済みの解除許可、1=解除を試みる前に立てる禁止記録。初回・不正値・読み込み失敗は未確認。
// 施錠や落下の観測結果ではない。別タスクからは触らず、setup/loopでのみ更新する。
enum class DropPermit { UNVERIFIED, READY, BLOCKED, STORAGE_ERROR };
static Preferences dropPrefs;
static DropPermit dropPermit = DropPermit::UNVERIFIED;
static bool dropStorageReady = false;

// 試験用：USB シリアルモニタで DRYTEST と打つと「乾いた」ことにする。
// MOTORTEST で1回分の単体試験許可、MOTOR1 / MOTOR2 / MOTOR0 で正転 / 逆転 / 停止。
// MOTOREND は安全確認後の保守モード終了（実機の安全は作業者が確認）。
static bool dryTest = false;
static String usbLine = "";
static bool usbOverflow = false;

static void dryLoop();
static void usbTestLoop();
static bool isDry();
static bool closedOrAccepted();
static void cancelDrop(DropReason reason);

static void restoreDropPermit() {
  dropStorageReady = dropPrefs.begin("hangerDrop", false);
  if (!dropStorageReady) {
    dropPermit = DropPermit::STORAGE_ERROR;
    Serial.println("[DROP] Storage unavailable; release disabled");
    return;
  }
  const int saved = dropPrefs.getInt("blocked", -1);
  dropPermit = saved == 0 ? DropPermit::READY :
               saved == 1 ? DropPermit::BLOCKED : DropPermit::UNVERIFIED;
  if (dropPermit != DropPermit::READY) {
    Serial.println("[DROP] Release disabled; verified initial/garment confirmation required");
  }
}

// 失敗・読み戻し不一致は同一起動中ラッチし、解除許可を復活させない。
static bool saveDropPermit(int value) {
  if (!dropStorageReady || dropPermit == DropPermit::STORAGE_ERROR ||
      dropPrefs.putInt("blocked", value) != sizeof(int32_t) ||
      dropPrefs.getInt("blocked", -1) != value) {
    dropPermit = DropPermit::STORAGE_ERROR;
    Serial.println("[DROP] Cannot persist release record; release disabled");
    return false;
  }
  dropPermit = value == 1 ? DropPermit::BLOCKED : DropPermit::READY;
  return true;
}

void setup() {
  Serial.begin(115200);
  restoreDropPermit();

  // サーボの初期化に失敗しても通信・重量通知を継続する。
  btSetup();
  motorSetup();
  weightSetup();
}

void loop() {
  motorServiceDeadlines(); // FS90R停止・ロック復帰を補助。次動作の開始は重量・BT処理の後
  // この周回で判明した乾燥の取り消しを、命令の受け付けと解除出力の前に処理する。
  weightLoop();
  if (currentDrop.phase == DryCycle::DROP_ACCEPTED && !isDry()) {
    cancelDrop(DropReason::DRY_LOST);
    motorCancelDrop();
  }
  btLoop();
  motorLoop();
  usbTestLoop();
  dryLoop();
}

static bool isDry() {
  // weightDryingComplete が保持されていても、センサーが応答しなければ解除を許可しない。
  return dryTest || (weightDryingComplete() && weightStatus().dry);
}

DropStatus dropStatus() {
  return currentDrop;
}

static bool closedOrAccepted() {
  return currentDrop.phase != DryCycle::WAIT_DRY &&
         currentDrop.phase != DryCycle::RETRY_NOTICE &&
         currentDrop.phase != DryCycle::WAIT_DROP;
}

static void cancelDrop(DropReason reason) {
  if (currentDrop.phase != DryCycle::WAIT_DROP &&
      currentDrop.phase != DryCycle::DROP_ACCEPTED &&
      currentDrop.phase != DryCycle::UNLOCK_STARTED) return;
  currentDrop.phase = DryCycle::CANCELLED;
  currentDrop.reason = reason;
  dryTest = false;
  Serial.println(reason == DropReason::DRY_LOST
                 ? "[DROP] CANCELLED: dry signal lost"
                 : "[DROP] CANCELLED: disconnected");
}

void onBtDisconnect() {
  motorCancelAll();
  // 未完了の回だけ失効させる。完了・失敗後の切断では結果を書き換えない。
  cancelDrop(DropReason::DISCONNECTED);
  dryTest = false;
}

static bool canStartDropRelease() {
  if (currentDrop.phase != DryCycle::DROP_ACCEPTED) return false;
  if (!isDry()) {
    cancelDrop(DropReason::DRY_LOST);
    return false;
  }
  if (!btSessionActive()) {
    cancelDrop(DropReason::DISCONNECTED);
    return false;
  }
  return true;
}

bool prepareDropRelease() {
  if (!canStartDropRelease()) return false;
  // キュー受理時ではなく実際の解除直前に保存する。成功を待つまでPWMは出さない。
  if (dropPermit != DropPermit::READY) {
    onDropFailed(DropReason::STORAGE_ERROR);
    return false;
  }
  if (!saveDropPermit(1)) {
    onDropFailed(DropReason::STORAGE_ERROR);
    return false;
  }
  // 保存中に検出された切断/乾燥消失を見逃さない。ここ以降の取消でも禁止記録を残す。
  // 新しい有効測定値が得られること自体を保証するものではない。
  weightLoop();
  return canStartDropRelease();
}

void onDropUnlockIssued() {
  if (currentDrop.phase != DryCycle::DROP_ACCEPTED) return;
  currentDrop.phase = DryCycle::UNLOCK_STARTED;
  currentDrop.unlockIssued = true;
  dryTest = false;
}

void onLockSequenceDone() {
  if (currentDrop.phase != DryCycle::UNLOCK_STARTED) return;
  currentDrop.phase = DryCycle::LOCK_SEQUENCE_DONE;
  Serial.println("[DROP] LOCK_SEQUENCE_DONE: garment fall unverified");
}

void onDropFailed(DropReason reason) {
  // 先行する GET の途中でキュー全体を破棄した場合も、登録済みの DROP に失敗を伝える。
  if (currentDrop.phase != DryCycle::DROP_ACCEPTED &&
      currentDrop.phase != DryCycle::UNLOCK_STARTED) return;
  currentDrop.phase = DryCycle::FAILED;
  currentDrop.reason = reason;
  dryTest = false;
  Serial.println("[DROP] FAILED: check mechanism and garment");
}

// 衣類交換の確認元は #36 で相談する。実機ではまだ呼ばない。
// 計測中断、乾燥フラグの消失、再接続だけで次の解除を許可しない。
bool confirmGarmentChange() {
  // 現在はPC模擬イベントのみ。実機では現物を検証する確認元を合意するまで接続しない。
  const bool recovered = currentDrop.phase == DryCycle::WAIT_DRY &&
      (dropPermit == DropPermit::UNVERIFIED || dropPermit == DropPermit::BLOCKED);
  if (!recovered && currentDrop.phase != DryCycle::LOCK_SEQUENCE_DONE &&
      currentDrop.phase != DryCycle::CANCELLED) return false;
  if (dropPermit == DropPermit::STORAGE_ERROR) return false;
  if (!btSessionActive() || !motorIsIdle() || weightDryingComplete() || dryTest) return false;
  // 解除前に取り消して禁止記録を書いていない場合は、従来のRAMのみの再開でよい。
  if (dropPermit != DropPermit::READY && !saveDropPermit(0)) return false;
  currentDrop = {DryCycle::WAIT_DRY, DropReason::NONE, false};
  return true;
}

// 同じ loop で数行受信しても、必ず motorDrop() を呼ぶ前に重複を判定する。
MotorCommandResult onDropCommand(int hanger) {
  if (!motorIsReady()) return MotorCommandResult::NOT_READY;
  if (hanger != DRY_HANGER) return MotorCommandResult::UNSUPPORTED;
  if (currentDrop.phase == DryCycle::DROP_ACCEPTED ||
      currentDrop.phase == DryCycle::UNLOCK_STARTED ||
      currentDrop.phase == DryCycle::LOCK_SEQUENCE_DONE) {
    Serial.println("[DROP] Already accepted. No new action");
    return MotorCommandResult::ALREADY_ACCEPTED;
  }
  if (dropPermit != DropPermit::READY || currentDrop.phase != DryCycle::WAIT_DROP || !isDry() || !btSessionActive()) {
    return MotorCommandResult::NOT_READY;
  }

  // 満杯などで拒否された場合は WAIT_DROP のまま。DRY の再通知も継続する。
  const MotorCommandResult result = motorDrop(hanger);
  if (result == MotorCommandResult::ACCEPTED) {
    currentDrop.phase = DryCycle::DROP_ACCEPTED;
    // 実際の乾燥判定がある場合は試験フラグで判定の消失を隠さない。
    if (weightDryingComplete()) dryTest = false;
  }
  return result;
}

static void dryLoop() {
  // 計測中断や dryTest の終了でも乾燥判定は消える。受付済みの記録は維持する。
  if (dropPermit != DropPermit::READY || closedOrAccepted()) return;
  if (!isDry()) {
    currentDrop.phase = DryCycle::WAIT_DRY;
    return;
  }

  const unsigned long now = millis();
  if (currentDrop.phase != DryCycle::WAIT_DRY && now - lastDryMs < DRY_REPEAT_MS) return;
  lastDryMs = now;
  if (btSend("DRY:" + String(DRY_HANGER))) {
    currentDrop.phase = DryCycle::WAIT_DROP;
  } else if (currentDrop.phase == DryCycle::WAIT_DRY) {
    currentDrop.phase = DryCycle::RETRY_NOTICE;
  }
}

// USB WIDTHSET の数値は正の10進整数・小数のみ。曖昧な文字列は拒否する。
static bool parseWidthReference(const String &value, float &cm) {
  bool point = false, digit = false;
  for (unsigned int i = 0; i < value.length(); ++i) {
    const char c = value[i];
    if (c >= '0' && c <= '9') digit = true;
    else if (c == '.' && !point && digit && i + 1 < value.length()) point = true;
    else return false;
  }
  if (!digit) return false;
  cm = strtof(value.c_str(), nullptr);
  return true; // 範囲・非有限値は motorRegisterWidth で拒否
}

static void usbTestLoop() {
  // USB の連続入力で停止管理が滞らないよう、1周の受信量を制限する。
  for (int i = 0; i < 32 && Serial.available(); ++i) {
    char ch = Serial.read();
    if (ch == '\n' || ch == '\r') {
      if (usbOverflow) {
        Serial.println("[USB] Command too long; discarded");
        usbLine = "";
        usbOverflow = false;
        continue;
      }
      usbLine.trim();
      if (usbLine == "DRYTEST") {
        if (dropPermit != DropPermit::READY || closedOrAccepted() || weightDryingComplete()) {
          Serial.println("[試験] 受付済み・取り消し・乾燥判定中のため試験を見送ります");
        } else {
          dryTest = true;
          Serial.println("[試験] 乾いたことにしました");
        }
      } else if (usbLine == "WIDTHSTATUS") {
        motorWidthStatus();
      } else if (usbLine == "WIDTHCLEAR") {
        motorClearWidth();
      } else if (usbLine.startsWith("WIDTHSET:")) {
        float cm = 0;
        if (parseWidthReference(usbLine.substring(9), cm)) motorRegisterWidth(cm);
        else Serial.println("[WIDTH] BAD reference");
      } else if (usbLine == "MOTORTEST") {
        motorArmUsbDiagnostic();
      } else if (usbLine == "MOTOREND") {
        motorEndUsbMaintenance();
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
    } else {
      usbOverflow = true;
    }
  }
}
