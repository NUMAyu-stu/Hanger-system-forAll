// bt_command.h
// ラズパイとの Bluetooth のやりとり（本体担当）
#pragma once

#include <Arduino.h>

const int HANGER_COUNT = 4;   // ラズパイ側 body/config.py の HANGER_COUNT と同じにする

void btSetup();
void btLoop();
void btSend(const String &text);   // ラズパイへ 1 行送る

// DROP:<番号> を受けたときに呼ぶ（hanger_esp32.ino にある。乾燥の知らせを止めてから motorDrop を呼ぶ）
void onDropCommand(int hanger);
