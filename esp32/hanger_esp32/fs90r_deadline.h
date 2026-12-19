#pragma once

// FS90R専用。すべての公開関数はArduinoのsetup/loopから呼ぶ（ISR不可）。
// 監視タスクが扱うのはこの出力と期限だけ。保存・通信・キューはloopが担当。
namespace Fs90rDeadline {
enum class Result { Running, Stopped, Late, Fault };
bool begin(int pin, int neutralUs);   // 一度だけ。初期停止指令と監視の準備
bool available();                     // 出力と監視が利用可能か
bool start(int pulseUs, unsigned long durationMs);
void service();                       // loopからも同じ期限を確認
Result poll(unsigned long allowedLateMs); // 停止指令・loop確認の両方の遅延を検査
bool stop();                          // 途中取消・停止結果の受取。再駆動しない
}
