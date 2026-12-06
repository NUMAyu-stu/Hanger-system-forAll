#include <Arduino.h>
#include <HX711_ADC.h>
#include <cmath>

#include "pins.h"
#include "weight.h"

namespace {
// 既知の重りを g 単位で校正して得た係数。0 は未校正。
constexpr float CALIBRATION_FACTOR = 0.0f;
constexpr unsigned long STARTUP_STABILIZATION_MS = 2000UL;
constexpr unsigned long SAMPLE_INTERVAL_MS = 60UL * 1000UL;
constexpr int SAMPLE_COUNT = 11;  // 1 分間隔で直近 10 分間を比較
constexpr float STABLE_RANGE_GRAMS = 2.0f;
constexpr unsigned long EXTRA_DRY_TIME_MS = 30UL * 60UL * 1000UL;
constexpr float MIN_LOAD_GRAMS = 30.0f;

enum class SensorState { Disabled, Starting, Ready };

HX711_ADC loadCell(WEIGHT_DOUT_PIN, WEIGHT_SCK_PIN);
SensorState sensorState = SensorState::Disabled;

float weightHistory[SAMPLE_COUNT];
int sampleCount = 0;
unsigned long lastSampleTime = 0;
unsigned long stableStartTime = 0;
bool dryingCandidate = false;
bool dryingComplete = false;

void resetDrying() {
  sampleCount = 0;
  dryingCandidate = false;
  dryingComplete = false;
}
}  // namespace

void weightSetup() {
  if (CALIBRATION_FACTOR == 0.0f) {
    Serial.println("[WEIGHT] Set the HX711 calibration factor to enable drying detection.");
    return;
  }

  loadCell.begin();
  loadCell.setCalFactor(CALIBRATION_FACTOR);
  sensorState = SensorState::Starting;
}

void weightLoop() {
  if (sensorState == SensorState::Disabled) {
    return;
  }

  if (sensorState == SensorState::Starting) {
    // loop ごとに安定化と風袋引きを進め、Bluetooth の処理を止めない。
    if (!loadCell.startMultiple(STARTUP_STABILIZATION_MS, true)) {
      return;
    }
    if (loadCell.getTareTimeoutFlag() || loadCell.getSignalTimeoutFlag()) {
      sensorState = SensorState::Disabled;
      Serial.println("[WEIGHT] HX711 startup failed. Check wiring and restart.");
      return;
    }
    sensorState = SensorState::Ready;
    Serial.println("[WEIGHT] Waiting for clothes");
    return;
  }

  const unsigned long now = millis();
  if (sampleCount > 0 && now - lastSampleTime >= 2 * SAMPLE_INTERVAL_MS) {
    // 記録が途切れた間の時間は乾燥判定に使わない。
    resetDrying();
    Serial.println("[WEIGHT] Weight samples interrupted");
  }

  if (!loadCell.update()) {
    return;
  }

  const float weight = loadCell.getData();
  if (!std::isfinite(weight) || weight < MIN_LOAD_GRAMS) {
    if (sampleCount > 0) {
      resetDrying();
      Serial.println("[WEIGHT] Waiting for clothes");
    }
    return;
  }

  // 完了後も重量を記録し、衣類の取り外しや計測中断を検出する。
  if (sampleCount > 0 && now - lastSampleTime < SAMPLE_INTERVAL_MS) {
    return;
  }
  lastSampleTime = now;

  if (sampleCount < SAMPLE_COUNT) {
    weightHistory[sampleCount++] = weight;
  } else {
    for (int i = 1; i < SAMPLE_COUNT; ++i) {
      weightHistory[i - 1] = weightHistory[i];
    }
    weightHistory[SAMPLE_COUNT - 1] = weight;
  }
  Serial.printf("[WEIGHT] %.2f g\n", weight);

  if (dryingComplete || sampleCount < SAMPLE_COUNT) {
    return;
  }

  float minWeight = weightHistory[0];
  float maxWeight = weightHistory[0];
  for (int i = 1; i < SAMPLE_COUNT; ++i) {
    minWeight = min(minWeight, weightHistory[i]);
    maxWeight = max(maxWeight, weightHistory[i]);
  }

  if (maxWeight - minWeight > STABLE_RANGE_GRAMS) {
    if (dryingCandidate) {
      dryingCandidate = false;
      Serial.println("[WEIGHT] Drying candidate canceled");
    }
    return;
  }

  if (!dryingCandidate) {
    dryingCandidate = true;
    stableStartTime = now;
    Serial.println("[WEIGHT] Drying candidate detected");
  }
  if (now - stableStartTime >= EXTRA_DRY_TIME_MS) {
    dryingComplete = true;
    Serial.println("[WEIGHT] DRYING COMPLETE");
  }
}

bool weightDryingComplete() {
  return dryingComplete;
}
