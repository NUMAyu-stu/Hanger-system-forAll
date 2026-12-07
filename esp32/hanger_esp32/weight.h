// weight.h
// ロードセルで重さを測り、乾燥を判定する（重量担当）
#pragma once

struct WeightStatus {
  float currentGrams;  // 計測できないときは NaN
  float rangeGrams;    // 直近 10 分の最大値と最小値の差。履歴が足りないときは NaN
  bool steady;
  bool dry;
};

void weightSetup();
void weightLoop();               // 毎回の loop で呼ばれる。長く止まらないこと
WeightStatus weightStatus();
bool weightDryingComplete();     // 乾燥完了から衣類の取り外し・計測中断まで true
