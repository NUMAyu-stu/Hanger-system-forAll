// hanger_esp32.ino（無印 ESP32 用：Freenove ESP32-WROVER / ESP32-WROOM など）
// ハンガー側の ESP32 1 台で、次の 3 つを動かす。担当ごとにファイルを分けている。
//
//   bt_command.cpp  ラズパイから Bluetooth Classic で命令を受け、返事をする   … 本体担当
//   motor.cpp       ハンガーを動かす（今は LED で代用）                       … モーター担当
//   weight.cpp      ロードセル（HX711）で重さを測り、乾燥を判定する           … 重量担当
//   pins.h          使うピンの一覧。ピンを使うときは必ずここに書く             … 全員
//
// このファイルは全体の setup() と loop()、乾燥の知らせ（DRY）だけを持ち、各担当の関数を呼ぶ。
// 各担当の loop 関数は、長く止まらない（delay で何秒も待たない）ように書くこと。
// 1 つが止まると、その間ほかの担当の処理も止まってしまうため。
//
// ---- 書き込み ----
//   Arduino IDE のボードマネージャで「esp32 by Espressif Systems」を入れ、
//   ボードは WROVER なら「ESP32 Wrover Module」、WROOM なら「ESP32 Dev Module」を選ぶ。
//   このフォルダを開くと、ファイルがタブで並ぶ。書き込むとフォルダ全体が 1 つのプログラムになる。
//   USB シリアルモニタ（115200bps）に、受け取った命令と返事が表示される。

#include "bt_command.h"
#include "motor.h"
#include "weight.h"

// ---- 乾燥の知らせ ----
// 乾いたら DRY:<番号> をラズパイに送る。ESP32 は自分の判断では落とさず、ラズパイから DROP:<番号> が来たら落とす。
// （クロークモードではラズパイが DROP を返さないので、落ちない）
// ラズパイが受け取り損ねても困らないよう、DROP が来るまで DRY_REPEAT_MS ごとに送り直す。
const int DRY_HANGER = 1;                    // ロードセルが付いている伸縮ハンガーの番号（ラズパイの HOME_HANGER と同じ）
const unsigned long DRY_REPEAT_MS = 10000;   // DRY を送り直す間隔

static bool dropDone = false;   // DROP を受けたら true。乾いていない状態に戻るまで、もう知らせない
static bool drySent = false;
static unsigned long lastDryMs = 0;

// 試験用：USB シリアルモニタで DRYTEST と打つと「乾いた」ことにする（重量計測ができるまでの代わり）
static bool dryTest = false;
static String usbLine = "";

static void dryLoop();
static void usbTestLoop();

void setup() {
  Serial.begin(115200);
  motorSetup();
  weightSetup();
  btSetup();
}

void loop() {
  btLoop();       // ラズパイからの命令を受け取り、GET / PUT / DROP なら motor を呼ぶ
  motorLoop();
  weightLoop();
  usbTestLoop();
  dryLoop();      // 乾いたらラズパイに知らせる
}

// DROP:<番号> を受けたとき（bt_command.cpp から呼ばれる）
void onDropCommand(int hanger) {
  if (hanger == DRY_HANGER) {
    dropDone = true;
    dryTest = false;
  }
  motorDrop(hanger);
}

static void dryLoop() {
  bool dry = weightDryingComplete() || dryTest;
  if (!dry) {
    dropDone = false;
    drySent = false;
    return;
  }
  if (dropDone) return;
  if (!drySent || millis() - lastDryMs >= DRY_REPEAT_MS) {
    btSend("DRY:" + String(DRY_HANGER));
    drySent = true;
    lastDryMs = millis();
  }
}

static void usbTestLoop() {
  while (Serial.available()) {
    char ch = Serial.read();
    if (ch == '\n' || ch == '\r') {
      usbLine.trim();
      if (usbLine == "DRYTEST") {
        dryTest = true;
        Serial.println("[試験] 乾いたことにしました");
      }
      usbLine = "";
    } else if (usbLine.length() < 16) {
      usbLine += ch;
    }
  }
}
