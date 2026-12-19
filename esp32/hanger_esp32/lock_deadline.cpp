// ロックの絶対復帰期限を監視する。実際の施錠・到達は検知できない。
#include "lock_deadline.h"
#include <Arduino.h>
#include <ESP32Servo.h>
#include <esp_timer.h>
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>
#include <freertos/semphr.h>

namespace LockDeadline {
namespace {
enum class Phase { Idle, Unlocked, Returned, ReturnPending, Fault };
Servo servo;
SemaphoreHandle_t gate = nullptr;
TaskHandle_t worker = nullptr;
Phase phase = Phase::Idle;
int lockedValue = 0;
int unlockedValue = 180;
int64_t dueUs = 0;
int64_t returnedUs = 0;

class Guard {
 public:
  Guard() : locked(gate && xSemaphoreTake(gate, portMAX_DELAY) == pdTRUE) {}
  ~Guard() { if (locked) xSemaphoreGive(gate); }
  Guard(const Guard&) = delete;
  Guard& operator=(const Guard&) = delete;
  const bool locked;
};

bool writeLocked() {
  if (!servo.attached()) return false;
  servo.write(lockedValue);
  return servo.attached();
}

void returnLocked() {
  if (!writeLocked()) {
    phase = Phase::ReturnPending;
    return;
  }
  returnedUs = esp_timer_get_time(); // 指令時刻。機構の到達時刻ではない
  phase = Phase::Returned;
}

void checkLocked() {
  if (phase == Phase::ReturnPending) {
    // 一時的な出力消失でも異常は保持し、復帰時は0のみ再送する。
    if (writeLocked()) phase = Phase::Fault;
    return;
  }
  if (phase == Phase::Unlocked || phase == Phase::Returned) {
    if (!servo.attached()) {
      phase = Phase::ReturnPending;
      return;
    }
    if (phase == Phase::Unlocked && esp_timer_get_time() >= dueUs) returnLocked();
  }
}

void monitor(void*) {
  TickType_t waitTicks = portMAX_DELAY;
  for (;;) {
    ulTaskNotifyTake(pdTRUE, waitTicks);
    Guard lock;
    waitTicks = 1;
    if (!lock.locked) continue;
    checkLocked();
    if (phase != Phase::Unlocked && phase != Phase::Returned &&
        phase != Phase::ReturnPending) waitTicks = portMAX_DELAY;
  }
}
}  // namespace

BeginResult begin(int pin, int lockedAngle, int unlockedAngle) {
  if (gate || worker) return BeginResult::MonitorUnavailable;
  lockedValue = lockedAngle;
  unlockedValue = unlockedAngle;
  servo.setPeriodHertz(50);
  servo.attach(pin, 1000, 2000);
  // タスクやmutexの確保に失敗しても最初に0を指令する。
  if (!writeLocked()) return BeginResult::OutputUnavailable;
  gate = xSemaphoreCreateMutex();
  if (!gate) return BeginResult::MonitorUnavailable;
  if (xTaskCreate(monitor, "lock-return", 4096, nullptr, 3, &worker) != pdPASS ||
      !worker) {
    worker = nullptr;
    phase = Phase::Fault;
    return BeginResult::MonitorUnavailable;
  }
  return BeginResult::Ready;
}

bool available() {
  Guard lock;
  return lock.locked && worker && phase != Phase::Fault &&
         phase != Phase::ReturnPending && servo.attached();
}

bool startUnlock(unsigned long returnAfterMs) {
  Guard lock;
  if (!lock.locked || !worker || phase != Phase::Idle || !servo.attached() ||
      !returnAfterMs || returnAfterMs > 0x7fffffffUL) return false;
  if (xTaskNotifyGive(worker) != pdPASS) {
    phase = Phase::Fault;
    return false;
  }
  // 解除出力の直前を基準とする。仮の移動終了を検知した時刻には依存させない。
  dueUs = esp_timer_get_time() + int64_t(returnAfterMs) * 1000;
  phase = Phase::Unlocked;
  servo.write(unlockedValue);
  checkLocked();
  return true; // 解除指令を試みた事実をloopに伝える。直後の異常は別途検査する。
}

void service() {
  Guard lock;
  if (lock.locked) checkLocked();
}

bool returnNow() {
  Guard lock;
  if (!lock.locked) return false;
  checkLocked();
  if (phase == Phase::Unlocked) returnLocked();
  return phase == Phase::Returned && servo.attached();
}

Result poll(unsigned long settleMs, unsigned long allowedLateMs) {
  Guard lock;
  if (!lock.locked) return Result::Fault;
  checkLocked();
  if (phase == Phase::Unlocked) return Result::Waiting;
  if (phase != Phase::Returned || !servo.attached()) return Result::Fault;
  const int64_t lateUs = int64_t(allowedLateMs) * 1000;
  const int64_t settleEnd = returnedUs + int64_t(settleMs) * 1000;
  const int64_t now = esp_timer_get_time();
  // 復帰指令そのもの、または復帰待機終了のloop確認が遅すぎる場合は
  // 正常終了と扱わない。異常後のキュー破棄と状態記録はloopが担当する。
  if (returnedUs > dueUs + lateUs || now > settleEnd + lateUs) {
    phase = Phase::Fault;
    return Result::Fault;
  }
  if (now < settleEnd) return Result::Returning;
  phase = Phase::Idle;
  return Result::Done;
}

void abort() {
  Guard lock;
  if (!lock.locked) return;
  if (phase == Phase::Unlocked) returnLocked();
  if (phase == Phase::Returned && !servo.attached()) phase = Phase::ReturnPending;
  if (phase == Phase::ReturnPending) {
    // 監視は解除開始時から動作中。loop側でも復帰を補助する。
    checkLocked();
  } else {
    phase = Phase::Fault;
  }
}
}  // namespace LockDeadline
