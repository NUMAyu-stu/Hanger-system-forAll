// bt_command.h
// ラズパイとの Bluetooth のやりとり（本体担当）
#pragma once

#include <Arduino.h>
#include "motor.h"

const int HANGER_COUNT = 4;   // ラズパイ側 body/config.py の HANGER_COUNT と同じにする

void btSetup();
void btLoop();
bool btSend(const String &text);   // Bluetooth に改行を含む 1 行を書き込めたら true

// DROP:<番号> を受けたときに呼ぶ。乾燥 1 回につき初回だけキューに登録する（hanger_esp32.ino）
MotorCommandResult onDropCommand(int hanger);

bool btSessionActive();            // 切断通知や旧データの破棄待ちがあれば false
bool btDiagnosticOffline();        // USB 診断用。BT 起動済み、未接続・接続処理なしのときだけ true
void onBtDisconnect();             // メインループからのみ呼ぶ
