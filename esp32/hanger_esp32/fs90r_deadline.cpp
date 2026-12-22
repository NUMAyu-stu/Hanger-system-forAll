// FS90Rの停止期限をloopと別のFreeRTOSタスクで監視する。
// 物理停止・実幅は測れない。独立した電源遮断や機構側の保護は別途必要。
#include "fs90r_deadline.h"
#include <Arduino.h>
#include <ESP32Servo.h>
#include <esp_timer.h>
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>
#include <freertos/semphr.h>

namespace Fs90rDeadline {
namespace {
enum class Phase { Idle, Driving, Stopped, StopPending, Fault };
Servo drive;
SemaphoreHandle_t gate = nullptr;
TaskHandle_t worker = nullptr;
int neutral = 0;
Phase phase = Phase::Idle;
int64_t dueUs = 0;
int64_t stoppedUs = 0;

// 初期化後のServoと監視状態はすべてこのmutex内に限定する。
// ロック中の通信・ログ・NVS操作、割り込み内からのServo操作は禁止。
class Guard {
 public:
  Guard() : locked(gate && xSemaphoreTake(gate, portMAX_DELAY) == pdTRUE) {}
  ~Guard() { if (locked) xSemaphoreGive(gate); }
  Guard(const Guard&) = delete;
  Guard& operator=(const Guard&) = delete;
  const bool locked;
};

bool neutralLocked() {
  if (!drive.attached()) return false;
  drive.writeMicroseconds(neutral);
  return drive.attached();
}

// 停止と結果の記録は同じ排他区間。通知は起床専用で、前回の期限を持たない。
void checkLocked() {
  // 出力消失が一時的でも異常は保持。loopが止まっていても復帰時は停止だけを再送。
  if (phase == Phase::StopPending) {
    if (neutralLocked()) phase = Phase::Fault;
    return;
  }
  if (phase != Phase::Driving) return;
  if (!drive.attached()) {
    phase = Phase::StopPending;
    return;
  }
  if (esp_timer_get_time() < dueUs) return;
  if (!neutralLocked()) {
    phase = Phase::StopPending;
    return;
  }
  stoppedUs = esp_timer_get_time();  // PWM書き込み後の時刻。物理的な停止時刻ではない
  phase = Phase::Stopped;
}

void monitor(void*) {
  TickType_t waitTicks = portMAX_DELAY;
  for (;;) {
    // 待機中は通知で起床。駆動中は1 tickごとに絶対期限を確認する。
    ulTaskNotifyTake(pdTRUE, waitTicks);
    Guard lock;
    waitTicks = 1;
    if (!lock.locked) continue;
    checkLocked();
    if (phase != Phase::Driving && phase != Phase::StopPending) waitTicks = portMAX_DELAY;
  }
}
}  // namespace

bool begin(int pin, int neutralUs) {
  if (gate || worker) return false;
  neutral = neutralUs;
  drive.setPeriodHertz(50);
  drive.attach(pin, 1000, 2000);
  // 監視資源の確保に失敗しても、最初に停止を指令済みにする。
  if (!neutralLocked()) return false;
  gate = xSemaphoreCreateMutex();
  if (!gate) return false;
  // ESP-IDFのスタック指定はバイト単位。タスクは起動時に一つだけ作成。
  if (xTaskCreate(monitor, "fs90r-stop", 4096, nullptr, 3, &worker) != pdPASS ||
      !worker) {
    worker = nullptr;
    phase = Phase::Fault;
    return false;
  }
  return true;
}

bool available() {
  Guard lock;
  return lock.locked && worker && phase != Phase::Fault &&
         phase != Phase::StopPending && drive.attached();
}

bool start(int pulseUs, unsigned long durationMs) {
  Guard lock;
  if (!lock.locked || !worker || phase != Phase::Idle || !drive.attached() ||
      pulseUs == neutral || !durationMs || durationMs > 0x7fffffffUL) return false;
  // 監視を起こせなければ非停止PWMを出さない。タスクも同じmutexを取ってから確認。
  if (xTaskNotifyGive(worker) != pdPASS) {
    phase = Phase::Fault;
    return false;
  }
  dueUs = esp_timer_get_time() + int64_t(durationMs) * 1000;
  phase = Phase::Driving;
  drive.writeMicroseconds(pulseUs);
  checkLocked();
  return phase == Phase::Driving || phase == Phase::Stopped;
}

void service() {
  Guard lock;
  if (lock.locked) checkLocked();
}

Result poll(unsigned long allowedLateMs) {
  Guard lock;
  if (!lock.locked) return Result::Fault;
  checkLocked();
  if (phase == Phase::Driving) return Result::Running;
  if (phase != Phase::Stopped || !drive.attached()) return Result::Fault;
  const int64_t limitUs = dueUs + int64_t(allowedLateMs) * 1000;
  // 監視が間に合ってもloopの復帰が遅い時は、V8と同じく位置を確定させない。
  return stoppedUs > limitUs || esp_timer_get_time() > limitUs
       ? Result::Late : Result::Stopped;
}

bool stop() {
  Guard lock;
  if (!lock.locked) return false;
  // 既に期限で停止済みなら結果だけ消費。再接続や古い起床通知で再駆動しない。
  const bool alreadyStopped = phase == Phase::Stopped || phase == Phase::Fault;
  const bool ok = alreadyStopped ? drive.attached() : neutralLocked();
  if (!ok) phase = Phase::StopPending;
  else if (phase == Phase::StopPending) phase = Phase::Fault;
  else if (phase != Phase::Fault) phase = Phase::Idle;
  return ok; // StopPendingから復旧しても、同じ起動中は再駆動を許可しない。
}
}  // namespace Fs90rDeadline
