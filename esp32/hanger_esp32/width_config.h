// FS90Rの時間制御設定。実機計測・安全な使用範囲の確認後に担当者が設定する。
// この配布版のままでは自動伸縮は絶対に許可しない。
#pragma once
static const bool WIDTH_CALIBRATED = false;

// 1単位 = 0.01 cm（表現の単位。計測精度を意味しない）。
// 実測に基づく安全側の使用範囲（暫定受付40～55cm内）。
static const int WIDTH_SAFE_MIN = 0;
static const int WIDTH_SAFE_MAX = 0;
// 伸長／収縮の幅変化量 [0.01 cm/s]。左右合計のハンガー幅の変化。
static const int WIDTH_EXTEND_RATE = 0;
static const int WIDTH_RETRACT_RATE = 0;
// 再現可能な最短・許可する最長の単発指令時間 [ms]。
static const unsigned long WIDTH_MIN_MOVE_MS = 0;
static const unsigned long WIDTH_MAX_MOVE_MS = 0;
// 許容する停止処理の遅延 [ms]。超過時は推定を破棄する（物理停止は保証しない）。
static const unsigned long WIDTH_MAX_LATE_MS = 0;
// 手動確認以降の累積移動量上限 [0.01 cm]。実測誤差から決める。
static const int WIDTH_TRAVEL_LIMIT = 0;
// 校正条件・機構・PWM・停止特性・換算方法を変えたら更新する。
// WIDTH_CALIBRATED=true は、肩幅cm→目標ハンガー幅cmの等値換算を実機とチームで確認済みの意味も含む。
static const int WIDTH_CALIBRATION_REV = 0;
