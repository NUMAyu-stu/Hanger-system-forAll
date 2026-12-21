# ハンガー管理システム

起動するときに、2 つのモードのどちらかを選びます。

| モード | 何をする | 入力 |
|---|---|---|
| **クロークモード**（既定） | カメラの前に立つと肩幅と顔を測ってハンガーを割り当てる。あとから名前か顔で、その人のハンガーを機械が取り出す | キーボードか声（`CLOAK_INPUT`）・カメラ |
| **家庭モード** | 幅を声で決めると（S / M / L、数、登録した人の肩幅、カメラで測る）、伸縮ハンガーの幅が合う。そこに服を掛け、乾いたらハンガーが服を落とす | 音声（だめならキーボード） |

服が乾いたかどうかは、ハンガーの重量を HX711 で計測し、その変化から判定します。

## 全体の形

```
           ラズパイ5（python3 run.py で 1 つのプログラムとして動く）
 ┌────────────────────────────────────────────────┐
 │  画像処理 vision/            本体 body/            │                  ESP32（無印）1 台
 │  ┌────────────────┐       ┌────────────────┐   │   Bluetooth     ┌──────────────────┐
 │  │ measure(        │ ◀呼ぶ─ │ 登録・検索・保存 │   │   Classic       │ 命令の受け取り   │
 │  │  want_shoulder, │       │ 機械への命令    │ ──GET:3──────────▶ │ モーター         │
 │  │  known)         │ ─dict▶ │                │ ◀─OK:GET:3─────── │ 重量計測・乾燥判定│
 │  └────────────────┘       └────────────────┘   │                  └──────────────────┘
 │   カメラ・肩幅・顔の照合                             │
 └────────────────────────────────────────────────┘
```

- 画像処理と本体は、同じラズパイの同じプログラムの中で動きます。サーバーは使いません
- 画像処理と本体の約束は、`measure` 関数 1 つと、やりとりする dict の形だけです（[PROTOCOL.md](PROTOCOL.md)）
- 音声と本体の約束は、`listen`（必須）・`listen_text`・`speak` の 3 つの関数と、やりとりする dict の形だけです（[VOICE_PROTOCOL.md](VOICE_PROTOCOL.md)。家庭モードとクロークモードで使う）
- ラズパイと ESP32 の約束は、`PING` / `GET` / `PUT` / `DROP` と、ESP32 からの `DRY` の短い命令だけです（[docs/esp32-commands.md](docs/esp32-commands.md)）

## まず動かす（カメラも ESP32 もなしで試せる）

```
git clone https://github.com/NUMAyu-stu/Hanger-system-forAll.git
cd Hanger-system-forAll
python run.py                ← クロークモード
python run.py --mode home    ← 家庭モード
python run.py --mode rack    ← 円盤の点検（status / set / init。ESP32 につないだときに使う）
```

最初は仮の画像処理（`tools/fake_vision.py`）、仮の音声認識（`tools/fake_voice.py`）、画面に表示するだけの機械（`MACHINE_MODE = "print"`）になっているので、追加のライブラリなしで Windows でも動きます。

- **クロークモード:** `reg 田中` と打つと「カメラの前にいる人の名前」を聞いてくるので、名前を入れて試します。ほかに `get` / `face` / `del` / `list` / `quit` が使えます
- **キーボードの入力は、すべて半角英数字です**（日本語入力に切り替えなくてよい）。声で言う言葉ごとに半角英語が決まっていて、画面に `hang=掛ける / quit=終わり` のように出ます（`=` の左側を入力。全角で打っても半角に直して受け付ける）。名前は `sato` のように半角で入れます。表にない言葉（登録した人の名前を選ぶときなど）は番号で答えます。音声で聞き取れずにキーボードに切り替わったときは、`onemore` と入れると、もう一度声で聞きます。対応表は `body/keyboard_keys.py`
- **クロークモードを声で（本番と同じ操作）:** `body/config.py` の `CLOAK_INPUT` を `"voice"` にするか、その場だけなら `python run.py --voice`。声の代わりにキーボードで言葉を入れます。`deposit`（預けたい）→ 名前（例 `sato`）→ `yes` →（1 番なら `move`）で登録、`return`（返して）→ `name` か `face` → `yes`（受け取った）で返却。本番（`--env live`）では声の操作でないと起動しません（`body/cloak_voice.py`、[docs/profiles.md](docs/profiles.md)）
- **家庭モード:** 声の代わりにキーボードで言葉を入れます。起動するとまず幅をゼロに戻すので `move`（動かして）。そのあと `hang`（掛ける）→ `size` → `m` → `move` で幅を合わせる命令が出て（幅の決め方は `size` / `cm` / `person` / `camera` から選ぶ）（このあと服を掛ける想定）、`dry`（乾いた）と入れると ESP32 から乾燥の知らせが来たことになり、落とす命令が出て、続けて自動で幅をゼロに戻す命令が出ます。次の服は、また `hang` から。服は 1 枚ずつです（[docs/home-cycle.md](docs/home-cycle.md)）。`quit` で終了します

---

## ファイル構造

```
Hanger-system-forAll/
├─ README.md              ← この案内
├─ CONTRIBUTING.md        ← チームでの進め方（ブランチ・PR・担当・守ること）
├─ PROTOCOL.md            ← 画像処理と本体の約束（measure 関数）
├─ VOICE_PROTOCOL.md      ← 音声と本体の約束（listen / listen_text / speak。両モードで使う）
├─ FLOW.md                ← 処理の流れ（図）
├─ run.py                 ← 起動用（python3 run.py / python3 run.py --mode home）
│
├─ body/                  ← 本体（ラズパイ）
│   ├─ main.py            起動とモード選び、クロークモードのコマンド（reg / get / face / del / list / quit。開発用）
│   ├─ cloak_voice.py     クロークモードを声で操作する（預けたい / 返して。本番はこちら）
│   ├─ home_width.py      家庭モードの幅の決め方（S/M/L・数・登録した人・カメラ）
│   ├─ home_cycle.py      家庭モードの服 1 枚ごとの循環（登録 → 幅 → 落とす → ゼロ → 最初から）と、再接続の扱い
│   ├─ profile.py         環境（dev / test / live）と起動時の検査
│   ├─ rack.py            円盤の準備確認・初期化、ESP32 の返事の案内
│   ├─ home.py            家庭モードの流れ（サイズを聞く → 確認 → 幅を合わせる → 乾いたら落とす）
│   ├─ config.py          設定（モード・ハンガー数・保存先・画像処理／音声のファイル・サイズと幅・機械のつなぎ方）
│   ├─ store.py           登録・検索・保存（顔のデータは中身を見ずに預かるだけ。読み込み時の検査・1 つ前の保存・復旧）
│   ├─ vision_client.py   画像処理のファイルを読み込み、measure を呼ぶ窓口
│   ├─ voice_client.py    音声の窓口。ask（選択肢）/ ask_text（自由な言葉）/ say（案内）。だめならキーボード入力と画面表示
│   ├─ keyboard_keys.py   キーボードで答える半角英語の対応表（掛ける → hang など）と、半角の入力
│   ├─ machine.py         ESP32 へ命令を送り、ESP32 からの知らせ（DRY）を受け取る
│   ├─ requirements.txt   必要なライブラリ（pyserial）
│   └─ data/              登録データ（自動でできる。個人情報なので Git には入れない）
│
├─ vision/                ← 画像処理（ラズパイ）。中身は自由に作り替えてよい
│   ├─ vision.py          本物の見本（YOLO で肩、YuNet + SFace で顔）
│   ├─ models/            モデルファイルを置く（各自で用意。Git には入れない）
│   └─ requirements.txt   必要なライブラリ（numpy / opencv-python / ultralytics）
│
├─ esp32/                 ← ハンガー側の ESP32 1 台
│   ├─ hanger_esp32/      本番用。このフォルダ全体を 1 つのプログラムとして書き込む
│   │   ├─ hanger_esp32.ino   全体の setup / loop。各担当の関数を呼ぶだけ
│   │   ├─ pins.h             使うピンの一覧（GPIO4・5 は重量計測用）
│   │   ├─ bt_command.cpp/.h  ラズパイからの命令を受けて返事をする
│   │   ├─ motor.cpp/.h       ハンガーを動かす・服を落とす（FS90R をハンガー 1 番で試す）
│   │   └─ weight.cpp/.h      HX711 で重さを測って乾燥を判定する
│   └─ tests/             部品を 1 つずつ試すための別のスケッチ
│       ├─ drying_motor_test/   乾燥完了と仮定して、モーターを 1 回だけ動かす
│       └─ Weightscale/         HX711 の重量計測だけを単体で試す
│
├─ tools/                 ← 開発用の道具（Python 標準ライブラリだけで動く）
│   ├─ fake_vision.py     仮の画像処理（カメラなしで本体を試す）
│   ├─ fake_voice.py      仮の音声認識（マイクなしで家庭モードを試す。キーボードで入力）
│   ├─ check_vision.py    画像処理が PROTOCOL.md どおりか確かめる
│   └─ bt_test.py         ラズパイ ⇔ ESP32 の通信だけを手で試す
│
└─ docs/                  ← 詳しい手順と決まりごと
    ├─ setup-raspi.md     ラズパイ5の準備（ライブラリ・モデル・カメラの校正）
    ├─ setup-esp32.md     ESP32 の準備（書き込み・ペアリング・通信の確認）
    ├─ esp32-commands.md  ラズパイ ⇔ ESP32 の命令の決まり
    └─ history.md         前の版からの変更
```

---

## 担当ごとに見るところ

### 本体担当

| 主に触るファイル | `body/` の全部、`esp32/hanger_esp32/bt_command.cpp/.h` |
|---|---|
| まず読む | [PROTOCOL.md](PROTOCOL.md)、[VOICE_PROTOCOL.md](VOICE_PROTOCOL.md)、[FLOW.md](FLOW.md)、[docs/esp32-commands.md](docs/esp32-commands.md) |
| 試し方 | `python run.py` と `python run.py --mode home`（仮の画像処理・仮の音声で動く） |

- 画像処理・音声認識の中身には触りません。使うのは `measure` 関数と `listen` 関数だけです
- 顔のデータ（`face`）は中身を見ずに保存するだけです

### 画像処理・音声認識担当

| 主に触るファイル | `vision/` の全部、`voice/` の全部（音声認識。これから作る） |
|---|---|
| まず読む | [PROTOCOL.md](PROTOCOL.md)、[VOICE_PROTOCOL.md](VOICE_PROTOCOL.md)、[docs/setup-raspi.md](docs/setup-raspi.md) |
| 試し方 | `python3 tools/check_vision.py vision/vision.py`、音声は `body/config.py` の `VOICE_FILE` を手元だけで `voice/voice.py` にして `python run.py --mode home` |

- 本体のファイルは import しません。約束さえ守れば、中身は自由に作り替えてかまいません

### モーター担当

| 主に触るファイル | `esp32/hanger_esp32/motor.cpp/.h`、`pins.h`（自分のピンを書き足す） |
|---|---|
| まず読む | [docs/setup-esp32.md](docs/setup-esp32.md)、[docs/esp32-commands.md](docs/esp32-commands.md) |
| 試し方 | `esp32/tests/drying_motor_test/` で単体で動かし、動いたら `motor.cpp` に移す |

- `motorGet(番号)`（円盤）、`motorPut(番号, 幅)`（伸縮ハンガーの幅）、`motorDrop(番号)`（ロックを外して落とす）の中身を、LED から本物に置き換えます
- GPIO4・GPIO5 は重量計測で使うので、使いません

### 重量計測担当

| 主に触るファイル | `esp32/hanger_esp32/weight.cpp/.h`、`pins.h`（GPIO4・5） |
|---|---|
| まず読む | [docs/setup-esp32.md](docs/setup-esp32.md) |
| 試し方 | HX711 を校正し、シリアルモニタで重量と乾燥判定を確認する |

- 乾燥完了後は、衣類を外すか計測が途切れるまで `weightDryingComplete()` が `true` を返します
- `true` になると、`hanger_esp32.ino` がラズパイに `DRY:1` を知らせます（自分で落とす処理は書かない。落とすのはラズパイから `DROP:1` が来たとき）
- HX711 をつながずに試すときは、USB シリアルモニタで `DRYTEST` と打つと「乾いた」ことにできます

---

## 知りたいこと別に見るところ

| 知りたいこと | 見るところ |
|---|---|
| チームでの作業の進め方（ブランチ・PR） | [CONTRIBUTING.md](CONTRIBUTING.md) |
| ほかの人と同時に作業するときの決まり・コンフリクトの直し方 | [CONTRIBUTING.md](CONTRIBUTING.md) の「並行して作業するとき」 |
| PR を出す前に確かめること | [CONTRIBUTING.md](CONTRIBUTING.md) の「PR を出す前の確認」 |
| 誰がどのファイルの担当か | [CONTRIBUTING.md](CONTRIBUTING.md) の「担当」 |
| `reg` や `face`、家庭モードで、何がどの順で動くか | [FLOW.md](FLOW.md) |
| 画像処理が何を受け取り、何を返せばいいか | [PROTOCOL.md](PROTOCOL.md) |
| 音声認識が何を受け取り、何を返せばいいか | [VOICE_PROTOCOL.md](VOICE_PROTOCOL.md) |
| ラズパイと ESP32 の命令・知らせ（乾いたら落とす流れも） | [docs/esp32-commands.md](docs/esp32-commands.md) |
| 円盤の初期化・切断・ESP32 のエラーを、ラズパイがどう扱うか | [docs/pi-esp32-handling.md](docs/pi-esp32-handling.md) |
| クローク ⇔ 家庭モードを切り替えたい | 起動時に `python run.py --mode home`、または `body/config.py` の `MODE` |
| クロークモードを声 ⇔ キーボードで操作したい | `body/config.py` の `CLOAK_INPUT`（`"voice"` / `"keyboard"`）。その場だけ声にするなら `python run.py --voice` |
| 服のサイズ（S / M / L）と幅（cm）の対応を変えたい | `body/config.py` の `HOME_SIZE_CM` |
| 家庭モードの幅の決め方を 1 つに決めたい・受け付ける幅の範囲を変えたい | `body/config.py` の `HOME_WIDTH_METHOD` / `HOME_WIDTH_RANGE_CM`（`body/home_width.py`） |
| 家庭モードの循環（服 1 枚ずつ・ゼロ戻し）と、再接続したときの動き | [docs/home-cycle.md](docs/home-cycle.md)（`body/config.py` の `HOME_RECONNECT`） |
| 仮の音声 ⇔ 本物を切り替えたい | `body/config.py` の `VOICE_FILE`（手元だけで変え、コミットしない） |
| ESP32 のどのピンが空いているか | `esp32/hanger_esp32/pins.h` |
| ハンガーの数を変えたい | `body/config.py` と `esp32/hanger_esp32/bt_command.h` の `HANGER_COUNT`（両方同じ値に。全員で相談） |
| 仮の画像処理 ⇔ 本物を切り替えたい | `body/config.py` の `VISION_FILE`（手元だけで変え、コミットしない） |
| 機械なし ⇔ ESP32 につなぐを切り替えたい | `body/config.py` の `MACHINE_MODE`（手元だけで変え、コミットしない） |
| 肩幅が正しく出ない | [docs/setup-raspi.md](docs/setup-raspi.md) の「画像処理を確かめる」（校正） |
| 測定が遅い・時間切れになる | [docs/setup-raspi.md](docs/setup-raspi.md) の「YOLO を速くする」 |
| ESP32 につながらない | [docs/setup-esp32.md](docs/setup-esp32.md) の「本体から使う」の表 |
| ESP32 に書き込む方法 | [docs/setup-esp32.md](docs/setup-esp32.md) の「スケッチを書き込む」 |
| 登録データがどこにあるか | 環境（dev / test / live）ごとに、リポジトリの外のフォルダ。起動時に表示する。[docs/profiles.md](docs/profiles.md)（個人情報。Git には入れない） |
| 開発・試験・本番を切り替えたい | `python run.py --env live` など。[docs/profiles.md](docs/profiles.md) |
| 登録データが壊れて起動しない・復旧したい | [docs/data-recovery.md](docs/data-recovery.md)（`python -m body.store check` / `restore`） |

---

## 今の状態

| 部分 | 状態 |
|---|---|
| 本体・クロークモード（`body/`） | 6 つのコマンドが動く。仮の画像処理と「表示だけの機械」で動作確認済み |
| 本体・家庭モード（`body/home.py`） | 流れはできている。仮の音声と「表示だけの機械」で動作確認済み。サイズと幅の対応は仮の値 |
| 画像処理（`vision/`） | 顔認証・肩幅推定を統合済み。ラズパイ実機での確認と、肩幅の校正はまだ |
| 音声認識（`voice/`） | まだ（担当者が作成予定）。今は仮の音声（キーボード入力） |
| ESP32 の命令の受け取り | `PING` / `GET` / `PUT` / `DROP` を受け、`DRY` を知らせる。実機での確認はまだ |
| モーター・落とす仕組み | FS90R をハンガー 1 番で試せる（幅が 40〜55 cm なら 1 秒回す）。幅の合わせ方と落とす仕組みはまだ |
| 重量計測・乾燥判定 | 実装済み（HX711）。校正と実機での確認が必要。`DRYTEST` で代わりに試せる |
