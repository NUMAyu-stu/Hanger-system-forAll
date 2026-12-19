// motor.h
// ハンガーを動かす（モーター担当）
#pragma once

#include <Arduino.h>

enum class MotorCommandResult {
  ACCEPTED,
  ALREADY_ACCEPTED,  // 同じ乾燥回で登録済み。キューには追加しない
  NOT_READY,
  QUEUE_FULL,
  UNSUPPORTED,
  INVALID_HANGER,
  INVALID_WIDTH,     // PUT の肩幅情報が対象ハンガーの入力範囲外
  FIXED_HANGER,      // 固定ハンガーの PUT を受付。駆動もキュー登録もしない
  BUSY,
  CALIBRATION_REQUIRED,
  STORAGE,
  INIT_FAILED
};

// 家庭の 1 番の乾燥 1 回分。状態の更新は hanger_esp32.ino の loop 内に限定する。
// 解除から復帰待ちまでの手順の記録。サーボの実角度や、服が落ちたかは判定しない。
enum class DryCycle {
  WAIT_DRY,            // 乾燥待ち
  RETRY_NOTICE,        // DRY がまだ送信できていない
  WAIT_DROP,           // DRY を送信済み。DROP を 1 件だけ受け付ける
  DROP_ACCEPTED,       // キュー登録済み。円盤の移動待ちも含む
  UNLOCK_STARTED,      // 解除指令済み。保持・復帰中も含む
  LOCK_SEQUENCE_DONE,  // 復帰指令後の待機終了。落下は未確認
  CANCELLED,           // 通信切断または解除前の乾燥判定消失
  FAILED               // 登録後に検出した機構側の異常
};

enum class DropReason { NONE, DISCONNECTED, DRY_LOST, RACK_ERROR, LOCK_ERROR, MOTOR_ERROR, STORAGE_ERROR };

struct DropStatus {
  DryCycle phase;
  DropReason reason;
  bool unlockIssued;  // 途中で取り消し・失敗しても、解除指令を出した事実は残す
};

DropStatus dropStatus();            // 同じ loop 内で読める最新の状態のコピー
bool prepareDropRelease();          // 解除指令の直前に再確認し、再解除禁止をNVSに保存
void onDropUnlockIssued();          // ロックサーボへの書き込み後に呼ぶ
void onLockSequenceDone();          // 正常な復帰待ちが終わったときに呼ぶ
void onDropFailed(DropReason reason);
bool confirmGarmentChange();        // 交換確認の方法は未合意。現状は PC 模擬試験だけから呼ぶ

void motorSetup();
String motorStatus();                                 // STATUS の返信。位置は指令値からの推定
MotorCommandResult motorSetPosition(int hanger);      // SET:n は登録だけで駆動しない
MotorCommandResult motorInit();                       // INIT の受付。完了は STATUS で確認
bool motorCancelAll();                                // 切断時。解除動作を中断したら true
void motorCancelDrop();                               // 乾燥判定が消えたとき、未実行の解除を取り消す
void motorLoop();                                      // 毎回の loop で呼ばれる。長く止まらないこと
bool motorIsReady();                                   // 3 機構の起動時初期化が完了したら true
bool motorIsIdle();                                    // 初期化済み・停止・キュー空・保守モード外
MotorCommandResult motorGet(int hanger);              // GET:<番号> を命令キューに登録する
MotorCommandResult motorPut(int hanger, float shoulderCm); // 1 番はキューに登録、2〜4 番は有効な情報のみ受付（駆動なし）
MotorCommandResult motorDrop(int hanger);             // onDropCommand で重複確認後に呼ぶ
void motorWidthStatus();                             // USB専用の伸縮幅状態
void motorClearWidth();                              // USB専用、保存幅を無効化（駆動なし）
void motorRegisterWidth(float cm);                    // USB専用、現物の実測幅を登録（駆動なし）
void motorServiceDeadlines();                     // FS90Rの停止補助とUSB試験の接続確認
void motorArmUsbDiagnostic();                         // USB MOTORTEST：正常待機時／限定された初期化失敗時の1回分を許可
void motorEndUsbMaintenance();                        // USB MOTOREND：正常時の保守モードを明示終了
void motorManual(int direction);                       // USB シリアルモニタから試すとき（1 = 正転 / -1 = 逆転 / 0 = 停止）
