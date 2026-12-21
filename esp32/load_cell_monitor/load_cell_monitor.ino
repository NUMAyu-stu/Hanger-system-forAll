#include <Arduino.h>
#include <HX711_ADC.h>
#include <stdlib.h>

constexpr int DOUT_PIN = 5;
constexpr int SCK_PIN = 4;
constexpr unsigned long REPORT_INTERVAL_MS = 500;
constexpr unsigned long SIGNAL_TIMEOUT_MS = 2000;

HX711_ADC loadCell(DOUT_PIN, SCK_PIN);
bool hasDataset = false;
bool taring = false;
bool tared = false;
bool reportTare = false;
float countsPerGram = 0;
unsigned long lastSampleMs = 0;
unsigned long lastReportMs = 0;

void handleCommand() {
  if (!Serial.available()) return;

  String command = Serial.readStringUntil('\n');
  command.trim();
  if (command.isEmpty()) return;

  if (millis() - lastSampleMs >= SIGNAL_TIMEOUT_MS || !hasDataset) {
    Serial.println("Wait for HX711 samples before taring or calibrating.");
    return;
  }

  if (command.equalsIgnoreCase("t")) {
    loadCell.tareNoDelay();
    taring = true;
    tared = false;
    reportTare = true;
    Serial.println("Taring. Keep the scale empty.");
    return;
  }

  const char* input = command.c_str();
  char* end = nullptr;
  const float referenceGrams = strtof(input, &end);
  if (end == input || *end != '\0' || !isfinite(referenceGrams) || referenceGrams <= 0) {
    Serial.println("Send t to tare, or the reference weight in grams to calibrate.");
    return;
  }

  const float counts = loadCell.getData();
  const float factor = counts / referenceGrams;
  if (!tared || fabsf(counts) < 20 || !isfinite(factor) || factor == 0) {
    Serial.println("Tare the empty scale, then place a known weight before calibrating.");
    return;
  }

  countsPerGram = factor;
  Serial.printf("Calibration factor: %.6f counts/g\n", countsPerGram);
}

void setup() {
  Serial.begin(115200);
  Serial.setTimeout(100);
  loadCell.begin();
  loadCell.setCalFactor(1.0f);
}

void loop() {
  if (loadCell.update()) {
    lastSampleMs = millis();
    if (loadCell.getDataSetStatus()) hasDataset = true;
  }
  if (!tared && !taring && hasDataset) {
    loadCell.tareNoDelay();
    taring = true;
  }
  if (taring && loadCell.getTareStatus()) {
    taring = false;
    tared = true;
    if (reportTare) {
      Serial.println("Tare complete. Place a known weight and send its mass in grams.");
      reportTare = false;
    }
  }
  handleCommand();

  const unsigned long now = millis();
  if (now - lastReportMs < REPORT_INTERVAL_MS) return;
  lastReportMs = now;

  if (now - lastSampleMs >= SIGNAL_TIMEOUT_MS) {
    Serial.println("hx711_ready:0");
  } else if (tared) {
    const float counts = loadCell.getData();
    if (countsPerGram != 0 && tared) {
      Serial.printf("weight_g:%.2f\n", counts / countsPerGram);
    } else {
      Serial.printf("relative_counts:%.0f\n", counts);
    }
  }
}
