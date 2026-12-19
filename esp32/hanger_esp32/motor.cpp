// motor.cpp
// 3 機構の制御をまとめる（モーター担当）。
//   FS90R       : ハンガー伸縮（時間制御・幅推定と記憶）
//   DS3218MG    : クローク用円盤の 4 位置制御
//   LACC200610  : ロック解除（指令値 0 → 180 → 5 秒保持 → 0）
//
// ほかの処理（Bluetooth・重量計測）を止めないよう、delay は使わない。
// FS90R停止・ロック復帰期限はそれぞれ別タスクでも監視。結果確定はloopで行う。

#include <Arduino.h>
#include <ESP32Servo.h>
#include <Preferences.h>
#include "motor.h"
#include "bt_command.h"
#include "pins.h"
#include "width_config.h"
#include "fs90r_deadline.h"
#include "lock_deadline.h"
#include <cmath>

// ============================================================
// FS90R：ハンガー伸縮（時間制御・幅推定と記憶）
// ============================================================
static const int TEST_HANGER = 1;
// 1番への肩幅指定の暫定受付範囲。実機の可動範囲は #35 で確定する。
static const float MIN_WIDTH = 40.0;
static const float MAX_WIDTH = 55.0;
// 固定ハンガーの肩幅情報の入力範囲（現行 body/config.py に合わせる暫定案）。
// 実際の伸縮可能範囲は #35 で別途確定する。
static const float FIXED_PUT_MIN_CM = 20.0f;
static const float FIXED_PUT_MAX_CM = 80.0f;

static const int FORWARD_PWM = 1700;
static const int STOP_PWM = 1500;
static const int REVERSE_PWM = 1300;
static const unsigned long RUN_TIME = 1000;  // USB単体試験専用（自動伸縮には使わない）

static const unsigned long BLINK_TIME = 200;

// loop専用。期限でPWM停止済みでも、結果を確認するまでは動作中として扱う。
static bool isRunning = false;

// 円盤の記録 hangerRack と独立。幅は計測値ではなく指令時間からの推定値。
static Preferences widthPrefs;
static bool widthStorageReady = false;
static bool widthStorageError = false;
static bool widthKnown = false;
static bool widthAutoRunning = false;
// ARMED: 自動伸縮または幅登録の確定前。復旧待ちをRAMとNVSで区別する。
// recover=1は再起動時に必ずREQUIREDとして扱う。手動試験の幅無効化とは別。
enum class WidthRecovery { NORMAL, ARMED, REQUIRED };
static WidthRecovery widthRecovery = WidthRecovery::NORMAL;
static const char *widthRecoveryReason = "NONE";
static int widthCurrent = 0;
static int widthTravel = 0;
static int widthTarget = 0;
static int widthTargetTravel = 0;
static unsigned long widthDuration = 0;

static int ledEdges = 0;
static bool ledState = false;
static unsigned long ledTime = 0;

// ============================================================
// DS3218MG：円盤回転
// ============================================================
static const int RACK_PWM_MIN = 500;
static const int RACK_PWM_MAX = 2500;
static const int RACK_HANGER_COUNT = 4;

static const int RACK_POSITION_PWM[RACK_HANGER_COUNT] = {
  500,    // ハンガー1：0度相当
  1166,   // ハンガー2：90度相当
  1833,   // ハンガー3：180度相当
  2500    // ハンガー4：270度相当
};

static const int RACK_PWM_STEP = 5;
static const unsigned long RACK_STEP_INTERVAL = 20;
static const unsigned long RACK_SETTLE_TIME = 700;

enum class RackState {
  UNINITIALIZED,
  WAIT_LOCK,
  IDLE,
  MOVING,
  SETTLING,
  FAILED
};

static Servo rackServo;
static RackState rackState = RackState::UNINITIALIZED;
static int rackCurrentPWM = RACK_POSITION_PWM[0];
static int rackTargetPWM = RACK_POSITION_PWM[0];
static int rackCurrentHanger = 0;
static int rackTargetHanger = 0;
static unsigned long rackLastStepTime = 0;
static unsigned long rackStateStartTime = 0;

// ============================================================
// LACC200610：ロック機構
// ============================================================
static const int LOCK_ANGLE = 0;
// Code3_V2 の単体試験。1000～2000 us の設定で指令値 180 が実測約 90 度。
static const int UNLOCK_ANGLE = 180;
static const unsigned long LOCK_HOLD_TIME = 5000;
static const unsigned long LOCK_MOVE_TIME = 700;
// 暫定のソフトウェア遅延判定。実機での安全限界・測定結果ではない。
static const unsigned long LOCK_MAX_LATE_MS = 100;

enum class LockState {
  UNINITIALIZED,
  INITIALIZING,
  IDLE,
  UNLOCK_ACTIVE,
  RETURNING,
  FAILED
};

static LockState lockState = LockState::UNINITIALIZED;
static unsigned long lockStateStartTime = 0;

// HangerRack_Motor_V2_Bluetooth_INIT と同じ名前・キー・型を使う。
static Preferences rackPrefs;
static bool rackStorageReady = false;
static bool storageError = false;
// モーターの異常時も Bluetooth は動かす。
static bool startupFailed = false;
static bool systemReady = false;

// startupFailed は動作中の異常でも立つため、診断を許す初期化失敗を別に記録する。
// ラックを一度でも attach しようとした後の再初期化や、移動中の失敗は対象外。
static bool rackAttachAttempted = false;
static bool startupDiagnosticEligible = false;
enum class UsbDiagnosticState { DISARMED, ARMED, RUNNING };
static UsbDiagnosticState usbDiagnostic = UsbDiagnosticState::DISARMED;
static unsigned long usbArmTime = 0;
static bool fsStopPending = false;
// 正常初期化後の試験は明示終了まで通常命令を禁止する。許可期限や切断では解除しない。
static bool usbMaintenance = false;
static const unsigned long USB_ARM_TIMEOUT = 5000;


// ============================================================
// 命令待ち行列：GET / PUT / DROP を順番に実行する。
// 重複 DROP は onDropCommand で登録済みの OK を返す。INIT / SET はキューを通さない。
// ============================================================
enum class ActionType {
  GET,
  PUT,
  DROP
};

struct MotorAction {
  ActionType type;
  int hanger;
  float shoulderCm;
};

static const uint8_t ACTION_QUEUE_SIZE = 8;
static MotorAction actionQueue[ACTION_QUEUE_SIZE];
static uint8_t actionQueueHead = 0;
static uint8_t actionQueueTail = 0;
static uint8_t actionQueueCount = 0;

enum class ActionPhase {
  IDLE,
  START,
  WAIT_RACK,
  WAIT_RACK_FOR_DROP,
  WAIT_FS90R,
  WAIT_LOCK
};

static MotorAction activeAction = {ActionType::GET, 1, 0.0f};
static bool actionActive = false;
static ActionPhase actionPhase = ActionPhase::IDLE;

// ============================================================
// 共通・FS90R 制御
// ============================================================
// ---- 伸縮幅の記憶・計画 ----
static bool widthConfigReady() {
  return WIDTH_CALIBRATED && WIDTH_CALIBRATION_REV > 0 &&
         WIDTH_SAFE_MIN >= int(MIN_WIDTH * 100) && WIDTH_SAFE_MAX <= int(MAX_WIDTH * 100) &&
         WIDTH_SAFE_MIN < WIDTH_SAFE_MAX &&
         WIDTH_EXTEND_RATE > 0 && WIDTH_RETRACT_RATE > 0 &&
         WIDTH_MIN_MOVE_MS > 0 && WIDTH_MAX_MOVE_MS >= WIDTH_MIN_MOVE_MS &&
         WIDTH_MAX_MOVE_MS <= 0x7fffffffUL && WIDTH_MAX_LATE_MS <= 0x7fffffffUL &&
         WIDTH_TRAVEL_LIMIT > 0;
}

// 校正内容を変更した後は以前の推定幅を引き継がない。
// 指令値や換算方法が変わる場合には校正REVも更新する。
static int widthSignature() {
  const uint32_t values[] = {
    7U, uint32_t(WIDTH_CALIBRATION_REV), uint32_t(WIDTH_SAFE_MIN), uint32_t(WIDTH_SAFE_MAX),
    uint32_t(WIDTH_EXTEND_RATE), uint32_t(WIDTH_RETRACT_RATE), uint32_t(WIDTH_MIN_MOVE_MS),
    uint32_t(WIDTH_MAX_MOVE_MS), uint32_t(WIDTH_MAX_LATE_MS), uint32_t(WIDTH_TRAVEL_LIMIT),
    uint32_t(FORWARD_PWM), uint32_t(REVERSE_PWM), uint32_t(STOP_PWM)
  };
  uint32_t hash = 2166136261U;
  for (uint32_t value : values) hash = (hash ^ value) * 16777619U;
  return int(hash & 0x7fffffffU);
}

static bool widthInSafeRange(int centiCm) {
  return centiCm >= WIDTH_SAFE_MIN && centiCm <= WIDTH_SAFE_MAX;
}

static void restoreWidthPosition() {
  widthKnown = false;
  if (widthRecovery != WidthRecovery::NORMAL || !widthStorageReady || !widthConfigReady() ||
      !widthPrefs.getBool("valid", false) || widthPrefs.getBool("moving", true) ||
      widthPrefs.getInt("cfg", -1) != widthSignature()) return;
  const int cm = widthPrefs.getInt("cm100", -1);
  const int travel = widthPrefs.getInt("travel", -1);
  if (!widthInSafeRange(cm) || travel < 0 || travel > WIDTH_TRAVEL_LIMIT) return;
  widthCurrent = cm;
  widthTravel = travel;
  widthKnown = true;
}

static bool widthStorageFault() {
  widthStorageError = true;
  widthKnown = false;
  Serial.println("[WIDTH] STORAGE ERROR: width unknown; do not move FS90R");
  return false;
}

// ---- B-3: 自動伸縮の復旧待ち ----
static bool widthRecoveryRequired() { return widthRecovery == WidthRecovery::REQUIRED; }

static void requireWidthRecovery(const char *reason) {
  widthRecovery = WidthRecovery::REQUIRED;
  widthRecoveryReason = reason;
  widthKnown = false;
  Serial.print("[WIDTH] RECOVERY_REQUIRED: ");
  Serial.println(reason);
}

static void restoreWidthRecovery() {
  widthRecovery = WidthRecovery::NORMAL;
  widthRecoveryReason = "NONE";
  if (!widthStorageReady) {
    // 復旧記録が読めない状態では、途中の動作があった可能性を除外できない。
    requireWidthRecovery("STORAGE_UNAVAILABLE");
    return;
  }
  const int mark = widthPrefs.getInt("recover", -1);
  if (mark == 0) return;
  if (mark == 1) {
    requireWidthRecovery("PREVIOUS_MOTION_OR_REGISTRATION");
    return;
  }
  if (widthPrefs.isKey("recover")) {
    requireWidthRecovery("INVALID_RECOVERY_RECORD");
    return;
  }
  // V9以前からの移行。過去に有効だった幅の記録が途中状態なら用途を判別できない。
  // 初回未登録・旧版の未校正単体試験だけの記録は従来どおり幅未確定として扱う。
  if (widthPrefs.getBool("moving", true) &&
      (widthPrefs.getBool("valid", false) || widthPrefs.isKey("cm100"))) {
    requireWidthRecovery("LEGACY_UNCERTAIN_WIDTH");
  }
}

// 駆動指令の前に必ず成立させる。最終の保存完了までこのキーを消さない。
static bool armWidthRecovery() {
  if (!widthStorageReady || widthStorageError ||
      widthPrefs.putInt("recover", 1) != sizeof(int32_t)) {
    requireWidthRecovery("CANNOT_STORE_RECOVERY_MARK");
    return widthStorageFault();
  }
  widthRecovery = WidthRecovery::ARMED;
  widthRecoveryReason = "IN_PROGRESS";
  return true;
}

static bool finishWidthRecovery() {
  if (widthRecovery != WidthRecovery::ARMED || !widthStorageReady || widthStorageError ||
      widthPrefs.putInt("recover", 0) != sizeof(int32_t)) {
    requireWidthRecovery("CANNOT_CLEAR_RECOVERY_MARK");
    return widthStorageFault();
  }
  widthRecovery = WidthRecovery::NORMAL;
  widthRecoveryReason = "NONE";
  return true;
}

static void cancelWidthRecovery(const char *reason) {
  if (widthRecovery == WidthRecovery::ARMED) {
    // すでにrecover=1を書き込み済み。停止後のフラッシュ書き込みに依存しない。
    requireWidthRecovery(reason);
  }
}

// 自動・手動・単体診断すべて、非停止PWMを出す前に記録を無効化する。
// moving=true の書き込みが失敗したときは駆動しない。
static bool markWidthUncertain() {
  widthKnown = false;
  if (!widthStorageReady || widthStorageError ||
      widthPrefs.putBool("moving", true) == 0) return widthStorageFault();
  return true;
}

static bool saveWidthPosition(int cm, int travel) {
  // 呼び出し前に必ず moving=true にしておく。B-3のrecover解除はこの処理の後。
  if (!widthStorageReady || widthStorageError || !widthConfigReady() ||
      !widthInSafeRange(cm) || travel < 0 || travel > WIDTH_TRAVEL_LIMIT ||
      widthPrefs.putInt("cm100", cm) != sizeof(int32_t) ||
      widthPrefs.putInt("travel", travel) != sizeof(int32_t) ||
      widthPrefs.putInt("cfg", widthSignature()) != sizeof(int32_t) ||
      widthPrefs.putBool("valid", true) == 0 ||
      widthPrefs.putBool("moving", false) == 0) return widthStorageFault();
  widthCurrent = cm;
  widthTravel = travel;
  widthKnown = true;
  return true;
}

struct WidthPlan {
  int target;
  int travel;
  int pwm;
  unsigned long duration;
};

// 実行する幅は0.01cm単位に丸める。入力が範囲外なら丸める前に拒否。
static MotorCommandResult planWidth(int from, int travel, float targetCm, WidthPlan &plan) {
  if (!widthConfigReady()) return MotorCommandResult::NOT_READY;
  if (!(targetCm >= WIDTH_SAFE_MIN / 100.0f && targetCm <= WIDTH_SAFE_MAX / 100.0f) ||
      !widthInSafeRange(from)) return MotorCommandResult::INVALID_WIDTH;
  const int target = int(std::lround(targetCm * 100.0f));
  const int delta = target - from;
  const int distance = delta < 0 ? -delta : delta;
  if (travel < 0 || travel > WIDTH_TRAVEL_LIMIT ||
      distance > WIDTH_TRAVEL_LIMIT - travel) return MotorCommandResult::CALIBRATION_REQUIRED;
  plan = {target, travel + distance, STOP_PWM, 0};
  if (!distance) return MotorCommandResult::ACCEPTED;  // 同じ推定幅なら動かさない
  const int rate = delta > 0 ? WIDTH_EXTEND_RATE : WIDTH_RETRACT_RATE;
  // ミリ秒への丸めは最近接。時間が校正済みの範囲から外れれば拒否。
  const uint64_t ms = (uint64_t(distance) * 1000U + uint64_t(rate) / 2U) / uint64_t(rate);
  if (ms < WIDTH_MIN_MOVE_MS || ms > WIDTH_MAX_MOVE_MS) return MotorCommandResult::INVALID_WIDTH;
  plan.pwm = delta > 0 ? FORWARD_PWM : REVERSE_PWM;
  plan.duration = static_cast<unsigned long>(ms);
  return MotorCommandResult::ACCEPTED;
}

// 先行PUTを含む予定幅と累積移動量を使い、受付時にも確認する。
// 予定はあくまで推定。実行時に再検査し、途中取消なら残りも破棄する。
static MotorCommandResult validateQueuedWidth(float targetCm) {
  if (widthStorageError || !widthStorageReady) return MotorCommandResult::STORAGE;
  if (!widthConfigReady()) return MotorCommandResult::NOT_READY;
  if (!(targetCm >= WIDTH_SAFE_MIN / 100.0f && targetCm <= WIDTH_SAFE_MAX / 100.0f))
    return MotorCommandResult::INVALID_WIDTH;
  if (!widthKnown && !widthAutoRunning) return MotorCommandResult::CALIBRATION_REQUIRED;
  int from = widthAutoRunning ? widthTarget : widthCurrent;
  int travel = widthAutoRunning ? widthTargetTravel : widthTravel;
  WidthPlan plan;
  for (uint8_t i = 0; i < actionQueueCount; ++i) {
    const MotorAction &item = actionQueue[(actionQueueHead + i) % ACTION_QUEUE_SIZE];
    if (item.type != ActionType::PUT) continue;
    const auto result = planWidth(from, travel, item.shoulderCm, plan);
    if (result != MotorCommandResult::ACCEPTED) return result;
    from = plan.target;
    travel = plan.travel;
  }
  return planWidth(from, travel, targetCm, plan);
}

static bool stopMotor() {
  const bool sent = Fs90rDeadline::stop();
  if (!sent && isRunning) fsStopPending = true;
  isRunning = false;
  widthAutoRunning = false;
  Serial.println(sent ? "[FS90R] STOP" : "[FS90R] Stop output unavailable");
  return sent;
}

static bool usbDiagnosticConditions();

static void startMotor(int pwm, bool automatic = false) {
  if (!Fs90rDeadline::available()) {
    Serial.println("[FS90R] ERROR: Servo not attached");
    return;
  }
  if (isRunning) {
    Serial.println("[FS90R] Busy");
    return;
  }
  // 呼出元を問わず、手動の非停止PWMには1回分の明示許可が必要。
  if (!automatic && ((!startupFailed && !usbMaintenance) ||
      usbDiagnostic != UsbDiagnosticState::ARMED || !usbDiagnosticConditions())) return;
  if (widthRecoveryRequired() || (automatic && usbMaintenance)) return;
  if (automatic && !armWidthRecovery()) return;
  if (!markWidthUncertain()) return;
  // NVS書き込み中に接続が変化した場合、動かさず記録を無効のまま残す。
  if (automatic && !btSessionActive()) return;
  if (!automatic && (!usbDiagnosticConditions() ||
      millis() - usbArmTime >= USB_ARM_TIMEOUT)) return;
  if (!Fs90rDeadline::start(pwm, automatic ? widthDuration : RUN_TIME)) {
    if (!Fs90rDeadline::stop()) fsStopPending = true;
    Serial.println("[FS90R] Start refused: deadline monitor/output unavailable");
    return;
  }
  isRunning = true;
  Serial.print("[FS90R] PWM = ");
  Serial.println(pwm);
}

// この停止管理は startupFailed のときも必ず呼ぶ。
static void endUsbDiagnostic(const char *message) {
  if (usbDiagnostic == UsbDiagnosticState::RUNNING) {
    stopMotor();
  }
  if (usbDiagnostic != UsbDiagnosticState::DISARMED) Serial.println(message);
  usbDiagnostic = UsbDiagnosticState::DISARMED;
}

static bool usbDiagnosticConditions() {
  // 起動時の限定された異常診断はV6の条件を維持する。
  // 正常時は円盤とロックが待機し、すべての出力が有効な場合だけ。
  if (widthRecoveryRequired() || !Fs90rDeadline::available() || !widthStorageReady || widthStorageError || fsStopPending ||
      actionActive || actionQueueCount || !btDiagnosticOffline()) return false;
  if (startupFailed) return startupDiagnosticEligible && !rackServo.attached();
  return systemReady && rackServo.attached() && LockDeadline::available() &&
         rackState == RackState::IDLE && lockState == LockState::IDLE;
}

static void updateUsbDiagnostic() {
  // 一時的に失われたソフトウェア出力が戻っても再駆動しない。停止指令のみを送る。
  if (fsStopPending && Fs90rDeadline::stop()) {
    fsStopPending = false;
    Serial.println("[FS90R] Stop command reissued; diagnostic remains disabled");
  }
  // 出力消失後は同じ起動中に許可を復活させない。
  if (startupDiagnosticEligible && !Fs90rDeadline::available()) {
    startupDiagnosticEligible = false;
    endUsbDiagnostic("[FS90R] Diagnostic disabled: output lost");
    return;
  }
  if (usbDiagnostic == UsbDiagnosticState::DISARMED) return;
  if (!usbDiagnosticConditions()) {
    endUsbDiagnostic("[FS90R] Diagnostic cancelled: conditions changed");
    return;
  }
  const unsigned long now = millis();
  if (usbDiagnostic == UsbDiagnosticState::ARMED && now - usbArmTime >= USB_ARM_TIMEOUT) {
    endUsbDiagnostic("[FS90R] Diagnostic permission expired");
  } else if (usbDiagnostic == UsbDiagnosticState::RUNNING &&
             Fs90rDeadline::poll(0) != Fs90rDeadline::Result::Running) {
    endUsbDiagnostic("[FS90R] Diagnostic time limit reached");
  }
}

// 重量・BT通信より前にも停止・復帰を補助。結果確定・次動作は切断確認より後。
void motorServiceDeadlines() {
  if (isRunning) Fs90rDeadline::service();
  LockDeadline::service();
  updateUsbDiagnostic();
}

static void allowStartupDiagnostic() {
  // 呼出元は初期化失敗のうち、まだ円盤を移動させていない明示的な箇所のみ。
  startupDiagnosticEligible = Fs90rDeadline::available() && !rackServo.attached();
  if (startupDiagnosticEligible) {
    Serial.println("[FS90R] Bench diagnostic available via USB only");
  }
}

static void startBlink(int count) {
  digitalWrite(LED_PIN, LOW);
  ledState = false;
  ledEdges = count * 2;
  ledTime = millis() - BLINK_TIME;
}

// attached() が既に false でも、出力開始済みの状態なら保存位置は信用しない。
static bool rackPositionAtRisk() {
  return rackServo.attached() || rackState == RackState::IDLE ||
         rackState == RackState::MOVING || rackState == RackState::SETTLING;
}

// 異常時専用。markRackUncertain()/failRack() を呼ばず、再帰や再駆動を起こさない。
// 片方の保存だけ成功しても restoreRackPosition() は旧位置を拒否する。
static void invalidateRackAfterFault() {
  rackCurrentHanger = rackTargetHanger = 0;
  rackState = RackState::FAILED;
  if (!rackStorageReady) {
    storageError = true;
    Serial.println("[RACK] Cannot persist fault: storage unavailable; inspect before restart");
    return;
  }
  const bool movingSaved = rackPrefs.putBool("moving", true) != 0;
  const bool invalidSaved = rackPrefs.putBool("valid", false) != 0;
  if (!movingSaved || !invalidSaved) {
    storageError = true;
    Serial.println((movingSaved || invalidSaved) ?
        "[RACK] Fault record incomplete; inspect before restart" :
        "[RACK] Fault record NOT saved; old position may survive; inspect before restart");
  } else {
    Serial.println("[RACK] Position invalidated; inspect and re-register after restart");
  }
}

static void failStartup(const char *message, DropReason reason = DropReason::MOTOR_ERROR,
                        bool rackWasAtRisk = false) {
  const bool invalidateRack = rackWasAtRisk || rackPositionAtRisk();
  // 解除中の復帰を記録・ログより先に指令する。既に復帰済みなら重複しない。
  LockDeadline::abort();
  const bool wasRunning = isRunning;
  if (widthAutoRunning) stopMotor();
  cancelWidthRecovery("OUTPUT_OR_MOTOR_FAULT");
  // キューを捨てる前に、登録済みの DROP が実行不能になったことを記録する。
  onDropFailed(reason);
  if (lockState == LockState::UNLOCK_ACTIVE || lockState == LockState::RETURNING) {
    lockState = LockState::FAILED;
  }
  startupDiagnosticEligible = false;
  endUsbDiagnostic("[FS90R] Diagnostic cancelled: motor fault");
  startupFailed = true;
  systemReady = false;
  actionActive = false;
  actionPhase = ActionPhase::IDLE;
  actionQueueHead = actionQueueTail = actionQueueCount = 0;
  Serial.print("[SYSTEM] Motor fault: ");
  Serial.println(message);
  if (isRunning || (!wasRunning && Fs90rDeadline::available())) stopMotor();
  // 停止・復帰指令と後続命令の破棄を先に行い、NVSの書き込みを待たせない。
  if (invalidateRack) invalidateRackAfterFault();
}

// ============================================================
// DS3218MG 初期化・位置移動
// ============================================================
static void failRack(const char *message, bool storageFailure = false,
                     DropReason reason = DropReason::RACK_ERROR) {
  // detach と FAILED への代入の前に、旧位置を無効化すべきか取得する。
  const bool rackWasAtRisk = rackPositionAtRisk() || rackAttachAttempted;
  storageError = storageError || storageFailure;
  // 別のServoのdetachより先に解除を中断する。
  LockDeadline::abort();
  if (rackServo.attached()) rackServo.detach();
  rackCurrentHanger = 0;
  rackState = RackState::FAILED;
  failStartup(message, reason, rackWasAtRisk);
}

static bool validRackNumber(int n) {
  return n >= 1 && n <= RACK_HANGER_COUNT;
}

// 位置センサーはない。キーが 1 つでも欠けたときは現在位置を推測しない。
static void restoreRackPosition() {
  rackCurrentHanger = 0;
  if (!rackPrefs.getBool("valid", false) || rackPrefs.getBool("moving", true)) return;
  const int n = rackPrefs.getInt("hanger", 0);
  if (!validRackNumber(n)) return;
  const int pwm = rackPrefs.getInt("pwm", -1);
  if (pwm != RACK_POSITION_PWM[n - 1]) return;
  rackCurrentHanger = n;
  rackCurrentPWM = pwm;
}

// INIT / GET / DROP の円盤移動と SET のすべてで、書き込みの最後にだけ
// moving を解除する。途中で電源が切れた場合は次の起動で再登録を要求する。
static bool markRackUncertain() {
  if (rackPrefs.putBool("moving", true) == 0) {
    failRack("Cannot mark rack movement", true);
    return false;
  }
  return true;
}

static bool saveRackPosition(int n) {
  const int pwm = RACK_POSITION_PWM[n - 1];
  if (rackPrefs.putInt("pwm", pwm) != sizeof(int32_t) ||
      rackPrefs.putInt("hanger", n) != sizeof(int32_t) ||
      rackPrefs.putBool("valid", true) == 0 ||
      rackPrefs.putBool("moving", false) == 0) {
    failRack("Cannot store rack position", true);
    return false;
  }
  rackCurrentPWM = pwm;
  rackCurrentHanger = n;
  return true;
}

// 呼び出し元で番号と出発位置を確認してから使う。
// 初期化時の最初の指令は保存位置。いきなり 1 番の 500 us を送らない。
static bool startRackMove(int target, bool initializing) {
  const bool firstInitAttempt = initializing && !rackAttachAttempted;
  if (!markRackUncertain()) {
    if (firstInitAttempt) allowStartupDiagnostic();
    return false;
  }
  if (initializing) {
    rackAttachAttempted = true;
    rackServo.setPeriodHertz(50);
    rackServo.attach(RACK_SERVO_PIN, RACK_PWM_MIN, RACK_PWM_MAX);
    if (!rackServo.attached()) {
      failRack("DS3218MG attach failed");
      if (firstInitAttempt) allowStartupDiagnostic();
      return false;
    }
    rackServo.writeMicroseconds(rackCurrentPWM);
  }
  rackTargetHanger = target;
  rackTargetPWM = RACK_POSITION_PWM[target - 1];
  rackCurrentHanger = 0;
  rackLastStepTime = rackStateStartTime = millis();
  rackState = (rackCurrentPWM == rackTargetPWM) ? RackState::SETTLING : RackState::MOVING;
  Serial.print("[RACK] Moving to hanger ");
  Serial.println(target);
  return true;
}

static void updateRackServo() {
  if (startupFailed) return;
  const unsigned long now = millis();
  switch (rackState) {
    case RackState::UNINITIALIZED:
    case RackState::IDLE:
    case RackState::FAILED:
      break;

    case RackState::WAIT_LOCK:
      if (lockState == LockState::IDLE) startRackMove(1, true);
      break;

    // INIT と通常移動で同じ処理を使う。遅れた分を一度に進めない。
    case RackState::MOVING:
      if (now - rackLastStepTime < RACK_STEP_INTERVAL) break;
      rackLastStepTime = now;
      if (rackCurrentPWM < rackTargetPWM) {
        rackCurrentPWM += RACK_PWM_STEP;
        if (rackCurrentPWM > rackTargetPWM) rackCurrentPWM = rackTargetPWM;
      } else if (rackCurrentPWM > rackTargetPWM) {
        rackCurrentPWM -= RACK_PWM_STEP;
        if (rackCurrentPWM < rackTargetPWM) rackCurrentPWM = rackTargetPWM;
      }
      rackServo.writeMicroseconds(rackCurrentPWM);
      if (rackCurrentPWM == rackTargetPWM) {
        rackState = RackState::SETTLING;
        rackStateStartTime = now;
      }
      break;

    case RackState::SETTLING:
      if (now - rackStateStartTime < RACK_SETTLE_TIME) break;
      if (!saveRackPosition(rackTargetHanger)) return;
      rackState = RackState::IDLE;
      systemReady = true;
      Serial.print("[RACK] Command settled at hanger ");
      Serial.println(rackCurrentHanger);
      break;
  }
}

static bool moveRackToHanger(int hanger) {
  if (!validRackNumber(hanger) || !motorIsReady() || rackState != RackState::IDLE) {
    return false;
  }
  if (hanger == rackCurrentHanger) return true;
  return startRackMove(hanger, false);
}

// ============================================================
// LACC200610 初期化・ロック制御
// ============================================================
static void updateLockServo() {
  if (startupFailed) return;
  if (lockState == LockState::INITIALIZING) {
    if (millis() - lockStateStartTime >= LOCK_MOVE_TIME) {
      lockState = LockState::IDLE;
      Serial.println("[LOCK] Initialization wait ended; position unverified");
    }
    return;
  }
  if (lockState != LockState::UNLOCK_ACTIVE && lockState != LockState::RETURNING) return;

  // 解除後の絶対期限・実際の復帰指令時刻は専用モジュールが保持する。
  const auto result = LockDeadline::poll(LOCK_MOVE_TIME, LOCK_MAX_LATE_MS);
  if (result == LockDeadline::Result::Fault) {
    failStartup("Lock return deadline/output fault", DropReason::LOCK_ERROR);
  } else if (result == LockDeadline::Result::Returning) {
    if (lockState != LockState::RETURNING) {
      lockState = LockState::RETURNING;
      Serial.println("[LOCK] Return command issued");
    }
  } else if (result == LockDeadline::Result::Done) {
    lockState = LockState::IDLE;
    Serial.println("[LOCK] Return wait ended; position unverified");
  }
}

// ============================================================
// 命令待ち行列・機構間の排他制御
// ============================================================
static MotorCommandResult enqueueAction(ActionType type, int hanger, float shoulderCm) {
  if (!motorIsReady()) {
    Serial.println("[QUEUE] System is not ready; command rejected");
    return MotorCommandResult::NOT_READY;
  }

  if (usbMaintenance) return MotorCommandResult::BUSY;
  // 切断による復帰動作中は、待ち行列を再開しない。
  if (!actionActive && lockState != LockState::IDLE) return MotorCommandResult::BUSY;
  if (actionQueueCount >= ACTION_QUEUE_SIZE) {
    Serial.println("[QUEUE] Full; command rejected (8 pending actions maximum)");
    return MotorCommandResult::QUEUE_FULL;
  }

  actionQueue[actionQueueTail] = {type, hanger, shoulderCm};
  actionQueueTail = (actionQueueTail + 1) % ACTION_QUEUE_SIZE;
  actionQueueCount++;

  Serial.print("[QUEUE] Added. Pending: ");
  Serial.println(actionQueueCount);
  return MotorCommandResult::ACCEPTED;
}

static bool dequeueAction(MotorAction &action) {
  if (actionQueueCount == 0) {
    return false;
  }

  action = actionQueue[actionQueueHead];
  actionQueueHead = (actionQueueHead + 1) % ACTION_QUEUE_SIZE;
  actionQueueCount--;
  return true;
}

static void finishActiveAction(const char *message) {
  Serial.print("[QUEUE] ");
  Serial.println(message);
  actionActive = false;
  actionPhase = ActionPhase::IDLE;
}

static void failActiveDrop(DropReason reason, const char *message) {
  onDropFailed(reason);
  finishActiveAction(message);
}

static void startLockForDrop() {
  if (!LockDeadline::available() || lockState != LockState::IDLE) {
    failActiveDrop(DropReason::LOCK_ERROR, "DROP failed: lock is unavailable or busy");
    return;
  }

  // 受信後、円盤が戻る間にも乾燥判定や接続が失われ得る。
  if (!prepareDropRelease()) {
    finishActiveAction("DROP cancelled/failed before unlocking");
    return;
  }
  // NVS保存・重量更新中に出力を失った場合も解除しない。禁止記録はそのまま残す。
  if (!Fs90rDeadline::available() || !LockDeadline::available() || !rackServo.attached()) {
    const DropReason reason = !LockDeadline::available() ? DropReason::LOCK_ERROR :
                             !Fs90rDeadline::available() ? DropReason::MOTOR_ERROR : DropReason::RACK_ERROR;
    failRack("Servo output unavailable after DROP record", false, reason);
    return;
  }
  if (!LockDeadline::startUnlock(LOCK_MOVE_TIME + LOCK_HOLD_TIME)) {
    failStartup("Lock return monitor could not arm", DropReason::LOCK_ERROR);
    return;
  }
  onDropUnlockIssued();
  lockState = LockState::UNLOCK_ACTIVE;
  if (!LockDeadline::available()) {
    failStartup("Lock output lost at release", DropReason::LOCK_ERROR);
    return;
  }
  actionPhase = ActionPhase::WAIT_LOCK;
  Serial.print("[LOCK] Unlock command: ");
  Serial.println(UNLOCK_ANGLE);
}

static void processActionQueue() {
  if (!motorIsReady() || usbMaintenance) {
    return;
  }

  // USB の手動試験で FS90R が動いている間は、自動命令を開始しない。
  if (!actionActive && isRunning) {
    return;
  }

  if (!actionActive) {
    if (!dequeueAction(activeAction)) {
      return;
    }
    actionActive = true;
    actionPhase = ActionPhase::START;
    Serial.print("[QUEUE] Start action. Remaining: ");
    Serial.println(actionQueueCount);
  }

  switch (actionPhase) {
    case ActionPhase::IDLE:
      break;

    case ActionPhase::START:
      if (activeAction.type == ActionType::GET) {
        if (activeAction.hanger < 1 || activeAction.hanger > RACK_HANGER_COUNT) {
          finishActiveAction("GET rejected: hanger number out of range");
          break;
        }

        if (moveRackToHanger(activeAction.hanger)) {
          actionPhase = ActionPhase::WAIT_RACK;
        } else {
          finishActiveAction("GET failed: rack could not start");
        }
        break;
      }

      if (activeAction.type == ActionType::PUT) {
        if (activeAction.hanger != TEST_HANGER) {
          Serial.println("[FS90R] Test machine supports hanger 1 only");
          finishActiveAction("PUT skipped: unsupported hanger");
          break;
        }

        WidthPlan plan;
        if (!widthKnown || widthStorageError ||
            planWidth(widthCurrent, widthTravel, activeAction.shoulderCm, plan) !=
                MotorCommandResult::ACCEPTED) {
          onDropFailed(DropReason::MOTOR_ERROR);
          motorCancelAll();
          Serial.println("[WIDTH] PUT cancelled on execution check; queue cleared");
          break;
        }
        if (!plan.duration) {
          finishActiveAction("PUT no movement: same estimated width");
          break;
        }

        widthTarget = plan.target;
        widthTargetTravel = plan.travel;
        widthDuration = plan.duration;
        startMotor(plan.pwm, true);
        if (isRunning) {
          widthAutoRunning = true;
          startBlink(5);
          actionPhase = ActionPhase::WAIT_FS90R;
        } else {
          onDropFailed(DropReason::MOTOR_ERROR);
          motorCancelAll();
          Serial.println("[WIDTH] PUT did not start; queue cleared");
        }
        break;
      }

      if (activeAction.type == ActionType::DROP) {
        if (activeAction.hanger != TEST_HANGER) {
          Serial.println("[LOCK] Only hanger 1 is supported");
          failActiveDrop(DropReason::MOTOR_ERROR, "DROP failed: unsupported hanger");
          break;
        }

        if (!LockDeadline::available() || lockState != LockState::IDLE) {
          failActiveDrop(DropReason::LOCK_ERROR, "DROP failed: lock is unavailable or busy");
          break;
        }

        // ロック機構は1番専用。解除前に円盤を必ず1番位置へ移動する。
        if (rackCurrentHanger != TEST_HANGER || rackState != RackState::IDLE) {
          if (moveRackToHanger(TEST_HANGER)) {
            actionPhase = ActionPhase::WAIT_RACK_FOR_DROP;
          } else {
            failActiveDrop(DropReason::RACK_ERROR, "DROP failed: rack could not start");
          }
        } else {
          startLockForDrop();
        }
        break;
      }
      break;

    case ActionPhase::WAIT_RACK:
      if (rackState == RackState::FAILED || startupFailed) {
        finishActiveAction("GET failed: rack entered failed state");
      } else if (rackState == RackState::IDLE) {
        if (rackCurrentHanger == activeAction.hanger) {
          finishActiveAction("GET completed");
        } else {
          finishActiveAction("GET failed: rack did not reach requested position");
        }
      }
      break;

    case ActionPhase::WAIT_RACK_FOR_DROP:
      if (rackState == RackState::FAILED || startupFailed) {
        failActiveDrop(DropReason::RACK_ERROR, "DROP failed: rack entered failed state");
      } else if (rackState == RackState::IDLE) {
        if (rackCurrentHanger == TEST_HANGER) {
          startLockForDrop();
        } else {
          failActiveDrop(DropReason::RACK_ERROR, "DROP failed: hanger 1 position was not reached");
        }
      }
      break;

    case ActionPhase::WAIT_FS90R:
      if (!isRunning) {
        finishActiveAction("PUT time command ended; actual width unverified");
      }
      break;

    case ActionPhase::WAIT_LOCK:
      if (lockState == LockState::FAILED) {
        failActiveDrop(DropReason::LOCK_ERROR, "DROP failed: lock entered failed state");
      } else if (lockState == LockState::IDLE) {
        onLockSequenceDone();
        finishActiveAction("DROP lock command sequence ended; garment fall unverified");
      }
      break;
  }
}

// ============================================================
// 外部公開関数
// ============================================================
void motorSetup() {
  startupFailed = false;
  systemReady = false;
  rackStorageReady = false;
  storageError = false;
  rackAttachAttempted = false;
  startupDiagnosticEligible = false;
  usbDiagnostic = UsbDiagnosticState::DISARMED;
  fsStopPending = false;
  usbMaintenance = false;
  actionQueueHead = 0;
  actionQueueTail = 0;
  actionQueueCount = 0;
  actionActive = false;
  actionPhase = ActionPhase::IDLE;

  pinMode(LED_PIN, OUTPUT);
  digitalWrite(LED_PIN, LOW);

  // 初期停止を指令し監視タスクを確保する。確保失敗時は単体試験も許可しない。
  if (!Fs90rDeadline::begin(MOTOR_PIN, STOP_PWM)) {
    failStartup("FS90R output or stop monitor initialization failed");
    return;
  }

  // ラック用NVSと別領域。幅のみ未確定ならGET/DROP/固定PUTは従来どおり。
  widthStorageReady = widthPrefs.begin("hangerWidth", false);
  widthStorageError = !widthStorageReady;
  widthAutoRunning = false;
  restoreWidthRecovery();
  restoreWidthPosition();
  motorWidthStatus();

  // ロック機構を先に 0 度へ移動する。
  const auto lockInit = LockDeadline::begin(LOCK_SERVO_PIN, LOCK_ANGLE, UNLOCK_ANGLE);
  if (lockInit != LockDeadline::BeginResult::Ready) {
    lockState = LockState::FAILED;
    failStartup("LACC200610 output or return monitor initialization failed", DropReason::LOCK_ERROR);
    // 既存の限定単体診断はattach失敗時のみ維持。監視資源の不足では許可しない。
    if (lockInit == LockDeadline::BeginResult::OutputUnavailable) allowStartupDiagnostic();
    return;
  }

  lockState = LockState::INITIALIZING;
  lockStateStartTime = millis();

  // 円盤の出力は無効のまま記録だけを確認する。
  rackState = RackState::UNINITIALIZED;
  rackStorageReady = rackPrefs.begin("hangerRack", false);
  if (!rackStorageReady) {
    failRack("Preferences unavailable", true);
    allowStartupDiagnostic();
    return;
  }
  restoreRackPosition();

  Serial.println("[SYSTEM] Startup initialization started");
  Serial.println("[LOCK] Commanded position: 0 deg");
}

void motorLoop() {
  updateUsbDiagnostic();
  if (startupFailed) {
    return;   // 通常の機構動作は異常中に再開しない
  }
  if (!Fs90rDeadline::available() || !LockDeadline::available() ||
      ((rackState == RackState::MOVING || rackState == RackState::SETTLING ||
        rackState == RackState::IDLE) && !rackServo.attached())) {
    const DropReason reason = !LockDeadline::available() ? DropReason::LOCK_ERROR :
                              !Fs90rDeadline::available() ? DropReason::MOTOR_ERROR : DropReason::RACK_ERROR;
    failRack("Servo output unavailable", false, reason);
    return;
  }
  // 受信処理の途中で切断された場合も次の機構動作を始めない。
  if (!btSessionActive() && (actionActive || actionQueueCount ||
      rackState == RackState::WAIT_LOCK || rackState == RackState::MOVING ||
      rackState == RackState::SETTLING)) {
    onBtDisconnect();
  }
  // USBの期限はupdateUsbDiagnosticで処理済み。自動伸縮の結果をloopだけが確定する。
  if (isRunning && widthAutoRunning) {
    const auto result = Fs90rDeadline::poll(WIDTH_MAX_LATE_MS);
    if (result != Fs90rDeadline::Result::Running) {
      // V8と同様に結果の受取前後で接続を確認。停止指令は監視側またはloopから出す。
      const bool connected = btSessionActive();
      const bool stopped = stopMotor();
      if (!stopped || result != Fs90rDeadline::Result::Stopped ||
          !connected || !btSessionActive() ||
          !saveWidthPosition(widthTarget, widthTargetTravel) ||
          !btSessionActive() || !finishWidthRecovery()) {
        widthKnown = false;
        cancelWidthRecovery(result == Fs90rDeadline::Result::Late ? "STOP_DEADLINE_LATE" :
                            widthStorageError ? "STORAGE_FAILURE" : "MOTION_INTERRUPTED");
        onDropFailed(DropReason::MOTOR_ERROR);
        motorCancelAll();
        Serial.println("[WIDTH] interrupted/late/storage fault; estimate unknown");
      } else {
        Serial.println("[WIDTH] estimated width saved; actual width not measured");
      }
    }
  }
  updateLockServo();  // 切断後のロック復帰も進める
  if (btSessionActive()) {
    updateRackServo();
    if (btSessionActive()) processActionQueue();
  }

  if (ledEdges > 0 && millis() - ledTime >= BLINK_TIME) {
    ledTime = millis();
    ledState = !ledState;
    digitalWrite(LED_PIN, ledState);
    ledEdges--;
  }
}

bool motorIsReady() {
  return systemReady && !startupFailed && !widthRecoveryRequired() && LockDeadline::available();
}

bool motorIsIdle() {
  return motorIsReady() && rackState == RackState::IDLE && lockState == LockState::IDLE &&
         !actionActive && actionQueueCount == 0 && !isRunning && !usbMaintenance;
}

String motorStatus() {
  if (storageError || (widthRecoveryRequired() && widthStorageError)) return "STATUS:STORAGE_ERROR";
  if (startupFailed) return "STATUS:INIT_FAILED";
  // 保守モードと同じ既存応答。物理移動の有無によらず通常運転可能な待機状態ではない。
  if (widthRecoveryRequired()) return "STATUS:MOVING";
  if (rackState == RackState::UNINITIALIZED) {
    if (!validRackNumber(rackCurrentHanger)) return "STATUS:CALIBRATION_REQUIRED";
    return String("STATUS:INIT_REQUIRED:") + String(rackCurrentHanger);
  }
  if (!systemReady) return "STATUS:INITIALIZING";
  if (!motorIsIdle()) return "STATUS:MOVING";
  return String("STATUS:READY:") + String(rackCurrentHanger);
}

MotorCommandResult motorSetPosition(int hanger) {
  if (!validRackNumber(hanger)) return MotorCommandResult::INVALID_HANGER;
  if (storageError) return MotorCommandResult::STORAGE;
  if (startupFailed) return MotorCommandResult::INIT_FAILED;
  if (widthRecoveryRequired()) return MotorCommandResult::NOT_READY;
  if (usbMaintenance) return MotorCommandResult::BUSY;
  if (rackState != RackState::UNINITIALIZED || rackServo.attached()) {
    return MotorCommandResult::BUSY;
  }
  if (!markRackUncertain() || !saveRackPosition(hanger)) return MotorCommandResult::STORAGE;
  return MotorCommandResult::ACCEPTED;
}

MotorCommandResult motorInit() {
  if (storageError) return MotorCommandResult::STORAGE;
  if (startupFailed) return MotorCommandResult::INIT_FAILED;
  if (widthRecoveryRequired()) return MotorCommandResult::NOT_READY;
  if (usbMaintenance) return MotorCommandResult::BUSY;
  // 初期化後の再接続では、今の位置を保持する。再度 1 番へ行くときは GET:1。
  if (motorIsIdle()) {
    return MotorCommandResult::ACCEPTED;
  }
  if (rackState != RackState::UNINITIALIZED || rackServo.attached()) {
    return MotorCommandResult::BUSY;
  }
  if (!validRackNumber(rackCurrentHanger)) return MotorCommandResult::CALIBRATION_REQUIRED;
  if (lockState != LockState::IDLE) {
    rackState = RackState::WAIT_LOCK;
  } else if (!startRackMove(1, true)) {
    return storageError ? MotorCommandResult::STORAGE : MotorCommandResult::INIT_FAILED;
  }
  return MotorCommandResult::ACCEPTED;
}

bool motorCancelAll() {
  endUsbDiagnostic("[FS90R] Diagnostic cancelled: connection changed");
  // SPP のコールバックから直接サーボに触らない。切断を検出した loop で処理。
  const bool unlocking = lockState == LockState::UNLOCK_ACTIVE;
  const bool interrupted = unlocking || lockState == LockState::RETURNING;
  if (unlocking) {
    if (LockDeadline::returnNow()) {
      lockState = LockState::RETURNING;
    } else {
      failStartup("Lock return on disconnect failed", DropReason::LOCK_ERROR);
    }
  }
  actionQueueHead = actionQueueTail = actionQueueCount = 0;
  actionActive = false;
  actionPhase = ActionPhase::IDLE;
  if (isRunning) stopMotor();
  cancelWidthRecovery(widthStorageError ? "STORAGE_FAILURE" : "MOTION_CANCELLED");
  ledEdges = 0;
  ledState = false;
  digitalWrite(LED_PIN, LOW);


  if (rackState == RackState::MOVING || rackState == RackState::SETTLING) {
    // moving=true を残し、途中位置を 1～4 番と見なさない。
    if (rackServo.attached()) rackServo.detach();
    rackCurrentHanger = rackTargetHanger = 0;
    rackState = RackState::UNINITIALIZED;
    systemReady = false;
  } else if (rackState == RackState::WAIT_LOCK) {
    // まだ円盤には出力していない。記録位置を維持して INIT を取り消す。
    rackState = RackState::UNINITIALIZED;
    systemReady = false;
  }
  return interrupted;
}

void motorCancelDrop() {
  if (actionActive && activeAction.type == ActionType::DROP) {
    // DROP のためにすでに円盤が動いていれば、位置を確認するまで全命令を止める。
    if (actionPhase == ActionPhase::WAIT_RACK_FOR_DROP) {
      motorCancelAll();
      return;
    }
    if (actionPhase != ActionPhase::WAIT_LOCK) finishActiveAction("DROP cancelled");
  }
  // 他の GET / PUT の順番を維持して DROP だけを除去する。折り返したキューにも対応。
  uint8_t kept = 0;
  for (uint8_t i = 0; i < actionQueueCount; ++i) {
    const MotorAction item = actionQueue[(actionQueueHead + i) % ACTION_QUEUE_SIZE];
    if (item.type == ActionType::DROP) continue;
    actionQueue[(actionQueueHead + kept) % ACTION_QUEUE_SIZE] = item;
    ++kept;
  }
  actionQueueCount = kept;
  actionQueueTail = (actionQueueHead + kept) % ACTION_QUEUE_SIZE;
}

MotorCommandResult motorGet(int hanger) {
  Serial.print("[MOTOR] GET hanger ");
  Serial.println(hanger);

  if (hanger < 1 || hanger > RACK_HANGER_COUNT) {
    return MotorCommandResult::INVALID_HANGER;
  }

  return enqueueAction(ActionType::GET, hanger, 0.0f);
}

MotorCommandResult motorPut(int hanger, float shoulderCm) {
  if (!validRackNumber(hanger)) return MotorCommandResult::INVALID_HANGER;
  if (!motorIsReady()) return MotorCommandResult::NOT_READY;
  if (usbMaintenance) return MotorCommandResult::BUSY;
  Serial.print("[MOTOR] PUT hanger ");
  Serial.print(hanger);
  Serial.print(" shoulder ");
  Serial.print(shoulderCm);
  Serial.println(" cm");

  if (hanger >= 2 && hanger <= 4) {
    if (!(shoulderCm >= FIXED_PUT_MIN_CM && shoulderCm <= FIXED_PUT_MAX_CM)) {
      return MotorCommandResult::INVALID_WIDTH;
    }
    Serial.println("[PUT] Fixed hanger: accepted without motor action");
    return MotorCommandResult::FIXED_HANGER;
  }

  if (hanger != TEST_HANGER) return MotorCommandResult::UNSUPPORTED;

  // キューに入れる前に、伸縮ハンガーの肩幅指定を検査する。
  // 実行直前の既存の範囲チェックも維持する。
  if (!(shoulderCm >= MIN_WIDTH && shoulderCm <= MAX_WIDTH)) {
    return MotorCommandResult::INVALID_WIDTH;
  }
  const auto result = validateQueuedWidth(shoulderCm);
  if (result != MotorCommandResult::ACCEPTED) return result;
  return enqueueAction(ActionType::PUT, hanger, shoulderCm);
}

MotorCommandResult motorDrop(int hanger) {
  if (!motorIsReady()) return MotorCommandResult::NOT_READY;
  if (usbMaintenance) return MotorCommandResult::BUSY;
  Serial.print("[MOTOR] DROP hanger ");
  Serial.println(hanger);

  if (hanger != TEST_HANGER) {
    Serial.println("[LOCK] Test machine supports hanger 1 only");
    return MotorCommandResult::UNSUPPORTED;
  }

  return enqueueAction(ActionType::DROP, hanger, 0.0f);
}

// USB専用。Bluetooth STATUSは既存の形式を使う。復旧待ちではREADYを返さない。
void motorWidthStatus() {
  if (widthRecoveryRequired()) {
    Serial.print("[WIDTH] RECOVERY_REQUIRED: ");
    Serial.println(widthRecoveryReason);
    if (startupFailed || widthStorageError || !widthStorageReady || !Fs90rDeadline::available()) {
      Serial.println("[WIDTH] Check fault; restart after repair. No automatic recovery.");
    } else if (!widthConfigReady()) {
      Serial.println("[WIDTH] Calibration configuration required before WIDTHSET");
    } else {
      Serial.println("[WIDTH] Check mechanism and garment, then register actual width offline with WIDTHSET");
    }
  }
  if (widthStorageError || !widthStorageReady) {
    Serial.println("[WIDTH] STORAGE_ERROR");
  } else if (!widthConfigReady()) {
    Serial.println("[WIDTH] CONFIG_REQUIRED: automatic width control disabled");
  } else if (widthAutoRunning) {
    Serial.println("[WIDTH] MOVING: estimate not committed");
  } else if (!widthKnown) {
    Serial.println("[WIDTH] CALIBRATION_REQUIRED");
  } else {
    Serial.print("[WIDTH] ESTIMATED_CM=");
    Serial.println(String(widthCurrent / 100.0f, 2));
    Serial.print("[WIDTH] USED_TRAVEL_CM=");
    Serial.println(String(widthTravel / 100.0f, 2));
  }
}

static bool widthRegistrationConditions() {
  const bool rackQuiet = (rackState == RackState::UNINITIALIZED && !rackServo.attached()) ||
                         (rackState == RackState::IDLE && rackServo.attached());
  return !startupFailed && !fsStopPending && widthStorageReady && !widthStorageError &&
         Fs90rDeadline::available() && LockDeadline::available() &&
         lockState == LockState::IDLE && rackQuiet && !isRunning &&
         !actionActive && actionQueueCount == 0 && usbDiagnostic == UsbDiagnosticState::DISARMED &&
         btDiagnosticOffline();
}

void motorClearWidth() {
  // 幅を物理的に変更・点検する前に古い推定幅を破棄する。駆動はしない。
  if (!widthRegistrationConditions()) {
    Serial.println("[WIDTH] WIDTHCLEAR rejected: stop all actions and disconnect Bluetooth");
    return;
  }
  if (markWidthUncertain()) Serial.println("[WIDTH] reference cleared; no motion; recovery state unchanged");
}

void motorRegisterWidth(float cm) {
  // 操作者が現物を確認して申告する。Bluetooth接続前の作業用。
  if (!widthRegistrationConditions()) {
    Serial.println("[WIDTH] WIDTHSET rejected: stop all actions and disconnect Bluetooth");
    return;
  }
  if (!widthConfigReady() ||
      !(cm >= WIDTH_SAFE_MIN / 100.0f && cm <= WIDTH_SAFE_MAX / 100.0f)) {
    Serial.println("[WIDTH] WIDTHSET rejected: configuration/range");
    return;
  }
  // 測定・確認後の明示入力。保存途中の電源断にもrecover=1を残す。
  // 復旧待ちの解除は幅データと停止条件の確認が終わった最後の書き込みだけ。
  if (!armWidthRecovery()) return;
  if (!widthRegistrationConditions() || !markWidthUncertain() ||
      !widthRegistrationConditions() || !saveWidthPosition(int(std::lround(cm * 100.0f)), 0) ||
      !widthRegistrationConditions() || !finishWidthRecovery()) {
    cancelWidthRecovery(widthStorageError ? "REGISTRATION_STORAGE_FAILURE" : "REGISTRATION_INTERRUPTED");
    return;
  }
  Serial.println("[WIDTH] manual reference registered; no motion");
  motorWidthStatus();
}

void motorArmUsbDiagnostic() {
  updateUsbDiagnostic();
  if (!usbDiagnosticConditions() || !widthStorageReady || widthStorageError || isRunning ||
      usbDiagnostic != UsbDiagnosticState::DISARMED) {
    Serial.println("[FS90R] Diagnostic arm rejected");
    return;
  }
  // 診断は機構から切り離した単体試験用。物理的な分離は作業者が確認する。
  if (!startupFailed && !usbMaintenance) {
    usbMaintenance = true;
    Serial.println("[FS90R] Maintenance active; Bluetooth motor commands blocked until MOTOREND");
  }
  usbArmTime = millis();
  usbDiagnostic = UsbDiagnosticState::ARMED;
  Serial.println("[FS90R] Bench test armed for 5 s; MOTOR1 or MOTOR2 once");
}

// 停止と通常運転の再許可を別操作にする。接続が戻っても自動再開しない。
void motorEndUsbMaintenance() {
  updateUsbDiagnostic();
  if (!usbMaintenance || startupFailed || !usbDiagnosticConditions() ||
      isRunning || usbDiagnostic != UsbDiagnosticState::DISARMED) {
    Serial.println("[FS90R] MOTOREND rejected: stop, disconnect and check mechanism first");
    return;
  }
  // 物理的な停止・機構の組み戻し・退避は作業者が確認してから入力する。
  usbMaintenance = false;
  Serial.println("[FS90R] Bench test ended; normal commands allowed after reconnect");
}

void motorManual(int direction) {
  updateUsbDiagnostic();
  if (direction == 0) {
    if (widthAutoRunning) {
      stopMotor();  // キュー破棄やログより先に取消停止
      onDropFailed(DropReason::MOTOR_ERROR);
      motorCancelAll(); // dirtyフラグを保持し、後続動作も取り消す
      Serial.println("[WIDTH] USB stop: estimate unknown");
    } else if (usbDiagnostic == UsbDiagnosticState::RUNNING) {
      endUsbDiagnostic("[FS90R] Diagnostic stopped by USB");
    } else {
      endUsbDiagnostic("[FS90R] Diagnostic permission cancelled by USB");
      if (Fs90rDeadline::available()) stopMotor();
      else Serial.println("[FS90R] Output unavailable; stop not confirmed");
    }
    // MOTOR0は停止専用。保守モードを解除しない。
    return;
  }
  if ((direction != 1 && direction != -1) || !usbDiagnosticConditions() ||
      usbDiagnostic != UsbDiagnosticState::ARMED || isRunning) {
    Serial.println("[FS90R] Diagnostic rejected: arm with MOTORTEST while offline");
    return;
  }

  // 1回分を消費。再入力しても時間を延長しない。
  startMotor(direction > 0 ? FORWARD_PWM : REVERSE_PWM);
  usbDiagnostic = isRunning ? UsbDiagnosticState::RUNNING : UsbDiagnosticState::DISARMED;
  // PWM出力直後に通信が変化した場合にも次の処理を待たず停止する。
  updateUsbDiagnostic();
}
