// motor.cpp
// 3 機構の制御をまとめる（モーター担当）。
//   FS90R       : ハンガー伸縮（既存 Code 2.1 の制御を維持）
//   DS3218MG    : クローク用円盤の 4 位置制御
//   LACC200610  : ロック解除（0° -> 90° -> 5 秒保持 -> 0°）
//
// ほかの処理（Bluetooth・重量計測）を止めないよう、delay は使わない。
// 各機構の時間管理は motorLoop() で行う。

#include <Arduino.h>
#include <ESP32Servo.h>
#include "motor.h"
#include "pins.h"

// ============================================================
// FS90R：ハンガー伸縮（既存 Code 2.1 の制御を維持）
// ============================================================
static const int TEST_HANGER = 1;
static const float MIN_WIDTH = 40.0;
static const float MAX_WIDTH = 55.0;

static const int FORWARD_PWM = 1700;
static const int STOP_PWM = 1500;
static const int REVERSE_PWM = 1300;
static const unsigned long RUN_TIME = 1000;

static const unsigned long BLINK_TIME = 200;

static Servo motor;
static bool isRunning = false;
static unsigned long motorStartTime = 0;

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
static const unsigned long RACK_HOME_WAIT = 1500;
static const unsigned long RACK_SETTLE_TIME = 700;

enum class RackState {
  UNINITIALIZED,
  HOMING,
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
static const int UNLOCK_ANGLE = 90;
static const unsigned long LOCK_HOLD_TIME = 5000;
static const unsigned long LOCK_MOVE_TIME = 700;

enum class LockState {
  UNINITIALIZED,
  INITIALIZING,
  IDLE,
  MOVING_TO_UNLOCK,
  HOLDING,
  RETURNING,
  FAILED
};

static Servo lockServo;
static LockState lockState = LockState::UNINITIALIZED;
static unsigned long lockStateStartTime = 0;

// 起動時の初期化に失敗した場合は Bluetooth を開始しない。
static bool startupFailed = false;
static bool systemReady = false;

// ============================================================
// 命令待ち行列：GET / PUT / DROP を順番に実行する。
// Bluetooth 側には、キュー登録に成功した場合だけ OK を返す。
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
static void stopMotor() {
  if (motor.attached()) {
    motor.writeMicroseconds(STOP_PWM);
  }
  isRunning = false;
  Serial.println("[FS90R] STOP");
}

static void startMotor(int pwm) {
  if (!motor.attached()) {
    Serial.println("[FS90R] ERROR: Servo not attached");
    return;
  }
  if (isRunning) {
    Serial.println("[FS90R] Busy");
    return;
  }
  motor.writeMicroseconds(pwm);
  motorStartTime = millis();
  isRunning = true;
  Serial.print("[FS90R] PWM = ");
  Serial.println(pwm);
}

static void startBlink(int count) {
  digitalWrite(LED_PIN, LOW);
  ledState = false;
  ledEdges = count * 2;
  ledTime = millis() - BLINK_TIME;
}

static void failStartup(const char *message) {
  startupFailed = true;
  systemReady = false;
  Serial.print("[SYSTEM] Initialization failed: ");
  Serial.println(message);
  if (motor.attached()) {
    stopMotor();
  }
}

// ============================================================
// DS3218MG 初期化・位置移動
// ============================================================
static bool startRackHoming() {
  rackServo.setPeriodHertz(50);
  rackServo.attach(RACK_SERVO_PIN, RACK_PWM_MIN, RACK_PWM_MAX);

  if (!rackServo.attached()) {
    rackState = RackState::FAILED;
    failStartup("DS3218MG attach failed");
    return false;
  }

  rackCurrentPWM = RACK_POSITION_PWM[0];
  rackTargetPWM = RACK_POSITION_PWM[0];
  rackCurrentHanger = 0;
  rackTargetHanger = 1;

  rackServo.writeMicroseconds(rackCurrentPWM);
  rackState = RackState::HOMING;
  rackStateStartTime = millis();

  Serial.println("[RACK] Automatic initialization started: hanger 1");
  Serial.println("[RACK] Commanded PWM: 500 us");
  return true;
}

static void updateRackServo() {
  if (startupFailed || !rackServo.attached()) {
    return;
  }

  const unsigned long now = millis();

  switch (rackState) {
    case RackState::UNINITIALIZED:
    case RackState::IDLE:
    case RackState::FAILED:
      break;

    case RackState::HOMING:
      if (now - rackStateStartTime >= RACK_HOME_WAIT) {
        rackCurrentHanger = 1;
        rackTargetHanger = 1;
        rackState = RackState::IDLE;
        systemReady = true;
        Serial.println("[RACK] Reference assumed: hanger 1");
        Serial.println("[SYSTEM] All motor initialization complete");
      }
      break;

    case RackState::MOVING:
      if (now - rackLastStepTime < RACK_STEP_INTERVAL) {
        break;
      }

      rackLastStepTime = now;

      if (rackCurrentPWM < rackTargetPWM) {
        rackCurrentPWM += RACK_PWM_STEP;
        if (rackCurrentPWM > rackTargetPWM) {
          rackCurrentPWM = rackTargetPWM;
        }
      } else if (rackCurrentPWM > rackTargetPWM) {
        rackCurrentPWM -= RACK_PWM_STEP;
        if (rackCurrentPWM < rackTargetPWM) {
          rackCurrentPWM = rackTargetPWM;
        }
      }

      rackServo.writeMicroseconds(rackCurrentPWM);

      if (rackCurrentPWM == rackTargetPWM) {
        rackState = RackState::SETTLING;
        rackStateStartTime = now;
        Serial.println("[RACK] Target PWM reached");
      }
      break;

    case RackState::SETTLING:
      if (now - rackStateStartTime >= RACK_SETTLE_TIME) {
        rackCurrentHanger = rackTargetHanger;
        rackState = RackState::IDLE;
        Serial.print("[RACK] Move finished: hanger ");
        Serial.println(rackCurrentHanger);
      }
      break;
  }
}

static void moveRackToHanger(int hanger) {
  if (hanger < 1 || hanger > RACK_HANGER_COUNT) {
    Serial.println("[RACK] ERROR: Hanger number out of range");
    return;
  }

  if (!systemReady || startupFailed) {
    Serial.println("[RACK] Not ready");
    return;
  }

  if (rackState != RackState::IDLE) {
    Serial.println("[RACK] Busy");
    return;
  }

  if (hanger == rackCurrentHanger) {
    Serial.println("[RACK] Already at target");
    return;
  }

  rackTargetHanger = hanger;
  rackTargetPWM = RACK_POSITION_PWM[hanger - 1];
  rackCurrentHanger = 0;
  rackState = RackState::MOVING;
  rackLastStepTime = millis();

  Serial.print("[RACK] Moving to hanger ");
  Serial.println(hanger);
  Serial.print("[RACK] Target PWM: ");
  Serial.println(rackTargetPWM);
}

// ============================================================
// LACC200610 初期化・ロック制御
// ============================================================
static void updateLockServo() {
  if (startupFailed || !lockServo.attached()) {
    return;
  }

  const unsigned long now = millis();
  const unsigned long elapsed = now - lockStateStartTime;

  switch (lockState) {
    case LockState::UNINITIALIZED:
    case LockState::IDLE:
    case LockState::FAILED:
      break;

    case LockState::INITIALIZING:
      if (elapsed >= LOCK_MOVE_TIME) {
        lockState = LockState::IDLE;
        Serial.println("[LOCK] Initialization complete at 0 deg");

        // ロック位置の初期化後に円盤を初期化する（サーボを同時に動かさない）。
        startRackHoming();
      }
      break;

    case LockState::MOVING_TO_UNLOCK:
      if (elapsed >= LOCK_MOVE_TIME) {
        lockState = LockState::HOLDING;
        lockStateStartTime = now;
        Serial.println("[LOCK] Hold for 5 seconds");
      }
      break;

    case LockState::HOLDING:
      if (elapsed >= LOCK_HOLD_TIME) {
        lockServo.write(LOCK_ANGLE);
        lockState = LockState::RETURNING;
        lockStateStartTime = now;
        Serial.println("[LOCK] Returning to 0 deg");
      }
      break;

    case LockState::RETURNING:
      if (elapsed >= LOCK_MOVE_TIME) {
        lockState = LockState::IDLE;
        Serial.println("[LOCK] Cycle finished");
      }
      break;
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

static void startLockForDrop() {
  if (!lockServo.attached() || lockState != LockState::IDLE) {
    finishActiveAction("DROP could not start: lock is unavailable or busy");
    return;
  }

  lockServo.write(UNLOCK_ANGLE);
  lockState = LockState::MOVING_TO_UNLOCK;
  lockStateStartTime = millis();
  actionPhase = ActionPhase::WAIT_LOCK;
  Serial.println("[LOCK] Moving to 90 deg");
}

static void processActionQueue() {
  if (!motorIsReady()) {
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

        moveRackToHanger(activeAction.hanger);
        actionPhase = ActionPhase::WAIT_RACK;
        break;
      }

      if (activeAction.type == ActionType::PUT) {
        if (activeAction.hanger != TEST_HANGER) {
          Serial.println("[FS90R] Test machine supports hanger 1 only");
          finishActiveAction("PUT skipped: unsupported hanger");
          break;
        }

        if (activeAction.shoulderCm >= MIN_WIDTH &&
            activeAction.shoulderCm <= MAX_WIDTH) {
          Serial.println("[WIDTH] IN RANGE");
          startBlink(5);
          startMotor(FORWARD_PWM);
          if (isRunning) {
            actionPhase = ActionPhase::WAIT_FS90R;
          } else {
            finishActiveAction("PUT failed: FS90R did not start");
          }
        } else {
          Serial.println("[WIDTH] OUT OF RANGE");
          ledEdges = 0;
          digitalWrite(LED_PIN, LOW);
          stopMotor();
          finishActiveAction("PUT finished: width out of range");
        }
        break;
      }

      if (activeAction.type == ActionType::DROP) {
        if (activeAction.hanger != TEST_HANGER) {
          Serial.println("[LOCK] Only hanger 1 is supported");
          finishActiveAction("DROP skipped: unsupported hanger");
          break;
        }

        if (!lockServo.attached() || lockState != LockState::IDLE) {
          finishActiveAction("DROP failed: lock is unavailable or busy");
          break;
        }

        // ロック機構は1番専用。解除前に円盤を必ず1番位置へ移動する。
        if (rackCurrentHanger != TEST_HANGER || rackState != RackState::IDLE) {
          moveRackToHanger(TEST_HANGER);
          actionPhase = ActionPhase::WAIT_RACK_FOR_DROP;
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
        finishActiveAction("DROP failed: rack entered failed state");
      } else if (rackState == RackState::IDLE) {
        if (rackCurrentHanger == TEST_HANGER) {
          startLockForDrop();
        } else {
          finishActiveAction("DROP failed: hanger 1 position was not reached");
        }
      }
      break;

    case ActionPhase::WAIT_FS90R:
      if (!isRunning) {
        finishActiveAction("PUT completed");
      }
      break;

    case ActionPhase::WAIT_LOCK:
      if (lockState == LockState::FAILED) {
        finishActiveAction("DROP failed: lock entered failed state");
      } else if (lockState == LockState::IDLE) {
        finishActiveAction("DROP completed");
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
  actionQueueHead = 0;
  actionQueueTail = 0;
  actionQueueCount = 0;
  actionActive = false;
  actionPhase = ActionPhase::IDLE;

  pinMode(LED_PIN, OUTPUT);
  digitalWrite(LED_PIN, LOW);

  // 既存 FS90R を初期化し、必ず停止状態にする。
  motor.setPeriodHertz(50);
  motor.attach(MOTOR_PIN, 1000, 2000);
  if (!motor.attached()) {
    failStartup("FS90R attach failed");
    return;
  }
  stopMotor();

  // ロック機構を先に 0 度へ移動する。
  lockServo.setPeriodHertz(50);
  lockServo.attach(LOCK_SERVO_PIN, 1000, 2000);
  if (!lockServo.attached()) {
    lockState = LockState::FAILED;
    failStartup("LACC200610 attach failed");
    return;
  }

  lockServo.write(LOCK_ANGLE);
  lockState = LockState::INITIALIZING;
  lockStateStartTime = millis();

  // 円盤はロック初期化の完了後に attach して動かす。
  rackState = RackState::UNINITIALIZED;

  Serial.println("[SYSTEM] Startup initialization started");
  Serial.println("[LOCK] Commanded position: 0 deg");
}

void motorLoop() {
  if (isRunning && millis() - motorStartTime >= RUN_TIME) {
    stopMotor();
  }

  updateLockServo();
  updateRackServo();
  processActionQueue();

  if (ledEdges > 0 && millis() - ledTime >= BLINK_TIME) {
    ledTime = millis();
    ledState = !ledState;
    digitalWrite(LED_PIN, ledState);
    ledEdges--;
  }
}

bool motorIsReady() {
  return systemReady && !startupFailed;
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
  Serial.print("[MOTOR] PUT hanger ");
  Serial.print(hanger);
  Serial.print(" shoulder ");
  Serial.print(shoulderCm);
  Serial.println(" cm");

  if (hanger != TEST_HANGER) {
    Serial.println("[FS90R] Test machine supports hanger 1 only");
    return MotorCommandResult::UNSUPPORTED;
  }

  return enqueueAction(ActionType::PUT, hanger, shoulderCm);
}

MotorCommandResult motorDrop(int hanger) {
  Serial.print("[MOTOR] DROP hanger ");
  Serial.println(hanger);

  if (hanger != TEST_HANGER) {
    Serial.println("[LOCK] Test machine supports hanger 1 only");
    return MotorCommandResult::UNSUPPORTED;
  }

  return enqueueAction(ActionType::DROP, hanger, 0.0f);
}

void motorManual(int direction) {
  if (direction != 0 &&
      (actionActive || actionQueueCount > 0 ||
       rackState != RackState::IDLE || lockState != LockState::IDLE)) {
    Serial.println("[FS90R] Manual command rejected: another action is active");
    return;
  }

  if (direction > 0) {
    startMotor(FORWARD_PWM);
  } else if (direction < 0) {
    startMotor(REVERSE_PWM);
  } else {
    stopMotor();
  }
}
