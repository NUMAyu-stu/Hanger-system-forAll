# 環境（dev / test / live）の切り替え

試験や開発で、本番の登録データを壊したり、機械を間違って動かしたりしないための決まりです（Issue #31）。

---

## 3 つの環境

| 環境 | 使う場面 | 画像処理・音声 | 機械 | 登録データの場所（既定） |
|---|---|---|---|---|
| `dev`（既定） | 開発。自分の PC で試す | 仮でもよい | 表示だけ（`print`）でも ESP32（`bt`）でもよい | `<データの親フォルダ>/dev/people.json` |
| `test` | 試験 | 仮でもよい | **表示だけ（`print`）のみ**。機械は動かさない | 一時フォルダの `hanger-system/test/people.json` |
| `live` | 本番（Pi で実際に使う） | **本物のみ** | **ESP32（`bt`）のみ** | `<データの親フォルダ>/live/people.json` |

`<データの親フォルダ>` は、Windows では `%LOCALAPPDATA%\hanger-system`、Linux / Pi では `~/.local/state/hanger-system` です。
どの環境の登録データも、**リポジトリの外**に、環境ごとに別のフォルダで置きます。

## 選び方

```
python run.py --env live --mode home
```

または、環境変数 `HANGER_ENV` を使います（`--env` のほうが優先）。何も指定しなければ `dev` です。

起動すると、最初に今の環境と登録データの場所を表示します。

```
環境: dev / 登録データ: C:\Users\...\AppData\Local\hanger-system\dev\people.json
```

### 場所を変えたいとき

| 環境変数 | 意味 |
|---|---|
| `HANGER_STATE_DIR` | データの親フォルダを変える（環境ごとのフォルダはこの下にできる） |
| `HANGER_DATA_DIR` | 今の環境の登録データのフォルダを直接指定する |

`body/config.py` の `VISION_FILE` / `VOICE_FILE` / `MACHINE_MODE` / `MODE` / `CLOAK_INPUT` を手元で切り替えたときにコミットしない、という決まりは今までどおりです。`main` の既定は「仮の画像処理・仮の音声・表示だけ・クロークモードはキーボード」のままです。

### クロークモードの操作のしかた（`CLOAK_INPUT`）

| 値 | 動き |
|---|---|
| `"keyboard"`（既定） | キーボードのコマンド（`reg` / `get` / `face` / `del` など）。開発用 |
| `"voice"` | 声で操作する（預けたい / 返して。`body/cloak_voice.py`）。本番はこちら |

- 起動時の `--voice` で、その場だけ `"voice"` にできます（`MODE` に対する `--mode` と同じ役）
- `live` では `"voice"` でないと起動しません（下の「起動時の検査」）

---

## 起動時の検査（おかしな組み合わせでは起動しない）

ESP32 にも登録データにも触る前に検査し、問題があれば理由を表示して止まります（終了コード 2）。

| 環境 | 止まる組み合わせ |
|---|---|
| `live` | 機械が `print`（表示だけ）、仮の音声（`fake_voice.py`）、仮の画像処理（`fake_vision.py`。クロークモードのときと、家庭モードで幅をカメラで決められる設定のとき＝`HOME_WIDTH_METHOD` が `"camera"`、または `None` で `HOME_WIDTH_METHODS` にカメラがある）、クロークモードの操作が `keyboard`（`CLOAK_INPUT` が `"keyboard"` で `--voice` もないとき）、登録データがリポジトリの中や試験用の一時フォルダの中、前の保存先（`body/data/people.json`）の登録データが引き継がれていない |
| `test` | 機械が `bt`（ESP32 を動かそうとしている）、登録データが本番（live）のフォルダ |
| `dev` | 登録データが本番（live）のフォルダ |
| どれでも | `dev` / `test` / `live` 以外の名前、`CLOAK_INPUT` が `"keyboard"` / `"voice"` 以外（クロークモードのとき） |

`live` で `CLOAK_INPUT = "keyboard"` のときは、黙って声に切り替えずに止めます。設定と実際の動きが食い違ったまま本番で動かないようにするためです（ほかの組み合わせと同じ考え方）。

円盤の点検モード（`--mode rack`）は、`live` でも使えます（管理者がキーボードで行う点検のため）。

---

## 本番（live）で使えなくなるもの

| もの | 本番での動き |
|---|---|
| クロークモードのキーボードのコマンド（`reg` など） | 使わない。声で操作する（`CLOAK_INPUT = "voice"` か `--voice`。`body/cloak_voice.py`。#38） |
| 音声がだめなときのキーボード入力（開発では半角英語で答える。`onemore` でもう一度声で聞く） | 使わない。「もう一度言ってください」と 3 回まで聞き直し、だめなら「やめた」扱い |
| 家庭モードの「何をしますか？」で聞き取れなかったとき | 終わらずに、また聞く（キーボードで終わらせる手段がないため） |
| クロークモードの受付（「ご用件をどうぞ」）で誰も話さないとき | 終わらずに、間隔をあけてまた聞く。受付の待ち受けでは聞き直さず、1 回の受付で音声認識は 1 回。無音が 3 回続いたら間隔を 10 秒 → 20 秒 → 30 秒（上限）と延ばし、誰かが答えたら 1 秒に戻す（`body/config.py` の `CLOAK_IDLE_*`。誰もいない間に音声認識を呼び続けないため） |
| 機械なしで試すための「乾いた」 | 出さない |

---

## この切り替えの対象外（それぞれの担当で行う）

- **画像処理の校正ファイル（`vision/calibration.json`）**: 今はリポジトリの中の決まった場所です。環境ごとに分けるかは画像処理の担当（諸野さん）で決めます
- **ESP32 の USB 試験の命令（`DRYTEST`、`MOTOR1` / `MOTOR2` / `MOTOR0` など）**: 本番用の書き込みで使えなくするかは、ESP32 の担当（junseimatsuda さん・ArisaDazai さん）で決めます
- `tools/mock_cloak_voice_bridge.py` は、今も `body/data/mock_people.json` を使います（画像処理・音声の担当の道具）

---

## 前の保存先からの引き継ぎ

前は、登録データをリポジトリの中の `body/data/people.json` に置いていました。今は環境ごとに、リポジトリの外に置きます。**自動では移しません**（本番のデータを勝手に動かさないため）。

起動したとき、前の保存先にファイルがあって今の保存先にない場合は、次のようにします。

| 環境 | 起動したときの動き |
|---|---|
| `live` | 止まる（空のデータから始めると、登録済みの人のハンガーを別の人に割り当ててしまうため） |
| `dev` / `test` | 「注意」を出して、そのまま起動する（空のデータで始まる） |

移し方（プログラムを止めてから行う）:

Pi（本番）:

```bash
mkdir -p ~/.local/state/hanger-system/live
cp -p body/data/people.json ~/.local/state/hanger-system/live/people.json
chmod 600 ~/.local/state/hanger-system/live/people.json
HANGER_ENV=live python3 -m body.store check     # 中身を検査する（書き換えない）
```

Windows（開発用。PowerShell）:

```powershell
New-Item -ItemType Directory -Force "$env:LOCALAPPDATA\hanger-system\dev"
Copy-Item body\data\people.json "$env:LOCALAPPDATA\hanger-system\dev\people.json"
python -m body.store check
```

- 検査で問題がなければ、前のファイル（`body/data/people.json`）は消してかまいません（`.gitignore` 済みなので、コミットはされません）。残しておいても、今の保存先にファイルができたあとは案内は出ません
- `HANGER_DATA_DIR` で保存先を変えているときは、そのフォルダに写します

## 試験

```
python -m unittest tools.test_profile
```

本物の登録データには触れず、一時フォルダだけを使います。dev / test で動かしたあとも、本番の登録データが 1 バイトも変わらないことを確かめます。
