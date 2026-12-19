#pragma once

// LACC200610専用。公開関数はsetup/loopからのみ（ISR不可）。
// 監視側は0への復帰指令だけを出す。解除開始・結果確定・キューはloop専用。
namespace LockDeadline {
enum class Result { Waiting, Returning, Done, Fault };
enum class BeginResult { Ready, OutputUnavailable, MonitorUnavailable };
BeginResult begin(int pin, int lockedAngle, int unlockedAngle);
bool available();
bool startUnlock(unsigned long returnAfterMs);
void service();
bool returnNow(); // 切断時。期限で復帰済みなら再出力しない
Result poll(unsigned long settleMs, unsigned long allowedLateMs);
void abort(); // 異常を保持。必要なら復帰指令のみ再送する
}
