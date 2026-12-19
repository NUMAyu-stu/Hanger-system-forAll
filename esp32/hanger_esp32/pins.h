// pins.h
// ESP32 で使うピンの一覧。ピンを使うときは、自分のファイルに直接番号を書かずに、ここに足すこと。
// 同じ番号が 2 回出てきたら、誰かとぶつかっている。
#pragma once

// ---- モーター担当（motor.cpp）----
const int LED_PIN = 2;          // ボード上の LED（Freenove の ESP32 ボードは GPIO2）
const int MOTOR_PIN = 32;       // FS90R（連続回転サーボ）：ハンガー伸縮
const int RACK_SERVO_PIN = 25;  // DS3218MG：クローク用円盤回転
const int LOCK_SERVO_PIN = 33;  // LACC200610：ロック機構

// ---- 重量担当（weight.cpp）----
const int WEIGHT_SCK_PIN = 4;   // HX711 の SCK
const int WEIGHT_DOUT_PIN = 5;  // HX711 の DOUT（DT）
