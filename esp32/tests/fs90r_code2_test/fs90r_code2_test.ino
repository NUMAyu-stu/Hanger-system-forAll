
#include <Arduino.h>
#include <ESP32Servo.h>

// ========================================
// Code 2：FS90R 連続回転サーボ制御
// ========================================

// ピン設定
const int MOTOR_PIN = 32;

// PWMパルス幅（μs）
const int FORWARD_PWM = 1700;
const int STOP_PWM = 1500;
const int REVERSE_PWM = 1300;

// モーターの回転時間（ms）
const unsigned long RUN_TIME = 1000;

// サーボモーターの定義
Servo motor;

// 動作状態の管理
bool isRunning = false;
unsigned long startTime = 0;


// ========================================
// モーター停止
// ========================================
void stopMotor() {
  motor.writeMicroseconds(STOP_PWM);
  isRunning = false;

  Serial.println("Motor STOP");
}


// ========================================
// モーター正転
// ========================================
void forwardMotor() {
  motor.writeMicroseconds(FORWARD_PWM);

  startTime = millis();
  isRunning = true;

  Serial.println("Motor FORWARD");
}


// ========================================
// モーター逆転
// ========================================
void reverseMotor() {
  motor.writeMicroseconds(REVERSE_PWM);

  startTime = millis();
  isRunning = true;

  Serial.println("Motor REVERSE");
}


// ========================================
// 初期設定
// ========================================
void setup() {
  Serial.begin(115200);

  // サーボモーターの初期設定
  motor.setPeriodHertz(50);
  motor.attach(MOTOR_PIN, 1000, 2000);

  if (!motor.attached()) {
    Serial.println("ERROR: Servo attach failed");
    return;
  }

  // 起動時は停止
  stopMotor();

  Serial.println("========================");
  Serial.println("Code 2 : FS90R Control");
  Serial.println("========================");
  Serial.println("1 : Forward");
  Serial.println("2 : Reverse");
  Serial.println("0 : Stop");
}


// ========================================
// メインループ
// ========================================
void loop() {

  if (!motor.attached()) {
    return;
  }

  // シリアルモニターから命令を受信
  if (Serial.available() > 0) {

    char command = Serial.read();

    switch (command) {

      case '1':
        if (!isRunning) {
          forwardMotor();
        }
        break;

      case '2':
        if (!isRunning) {
          reverseMotor();
        }
        break;

      case '0':
        stopMotor();
        break;

      case '\r':
      case '\n':
        break;

      default:
        Serial.println("Invalid command");
        break;
    }
  }

  // 指定時間が経過したら自動停止
  if (isRunning &&
      millis() - startTime >= RUN_TIME) {

    stopMotor();
  }
}
