// motor.h
// ハンガーを動かす（モーター担当）
#pragma once

enum class MotorCommandResult {
  ACCEPTED,
  NOT_READY,
  QUEUE_FULL,
  UNSUPPORTED,
  INVALID_HANGER
};

void motorSetup();
void motorLoop();                                      // 毎回の loop で呼ばれる。長く止まらないこと
bool motorIsReady();                                   // 3 機構の起動時初期化が完了したら true
MotorCommandResult motorGet(int hanger);              // GET:<番号> を命令キューに登録する
MotorCommandResult motorPut(int hanger, float shoulderCm); // PUT:<番号>:<幅> を命令キューに登録する
MotorCommandResult motorDrop(int hanger);             // DROP:<番号> を命令キューに登録する
void motorManual(int direction);                       // USB シリアルモニタから試すとき（1 = 正転 / -1 = 逆転 / 0 = 停止）
