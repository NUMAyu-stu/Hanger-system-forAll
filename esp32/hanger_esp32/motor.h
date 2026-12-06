// motor.h
// ハンガーを動かす（モーター担当）
#pragma once

void motorSetup();
void motorLoop();                              // 毎回の loop で呼ばれる。長く止まらないこと
void motorGet(int hanger);                     // GET:<番号> を受けたとき（円盤を回して取り出す。クロークモード）
void motorPut(int hanger, float shoulderCm);   // PUT:<番号>:<幅> を受けたとき（伸縮ハンガーの幅を合わせる）
void motorDrop(int hanger);                    // DROP:<番号> を受けたとき（ロックを外して服を落とす。家庭モード）
