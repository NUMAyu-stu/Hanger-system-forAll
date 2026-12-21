# ラズパイ5の準備

この手順は、現行コードと依存ファイルをもとにした準備手順です。Raspberry Pi 5、カメラ、マイク、スピーカー上ではまだ検証していません。Windows の `.venv` やライブラリをそのまま Pi にコピーしないでください。

現在の `body/config.py` は `fake_vision`、`fake_voice`、`print` を使います。音声バックエンド（`voice/voice.py`、Azure Speech SDK）と本体側の音声入口（`body/voice_client.py` の `ask` / `ask_text` / `say`）は実装済みです。クロークモードの声の操作（`body/cloak_voice.py`、`CLOAK_INPUT = "voice"`。Issue #38）と、本番（`--env live`）でキーボード入力・仮の部品を使わない仕組み（Issue #31。[profiles.md](profiles.md)）もコードはできています。Pi 実機での検証は未完了です。実機切替や機構接続は、担当者と安全条件を確認してから行ってください。

この手順の対象は Pi 側の画像・音声環境（同一プロセスで動かす共通 venv `~/hanger-venv`）です。ESP32 を含む全体統合・機構確認は Issue #15 の担当者と連携して進めます。

関連資料：
- 音声（Azure Speech SDK）の詳細・実測手順：[setup-voice-azure-sdk.md](setup-voice-azure-sdk.md)
- ESP32 の準備：[setup-esp32.md](setup-esp32.md)
- 命令の受け渡し：[esp32-commands.md](esp32-commands.md)

---

## 1. Pi の環境を記録する

Pi 到着後、インストール前に OS、CPU アーキテクチャ、Python、メモリ、空き容量、オーディオデバイスを記録してください。`azure-cognitiveservices-speech` は 64-bit ARM (`aarch64`) のみ対応しています。

```sh
cat /etc/os-release
uname -m
lscpu
python3 --version
free -h
df -h
command -v arecord && arecord -l
command -v aplay && aplay -l
```

使用する OS / Python と ARM64 向け wheel の互換性は Pi 上で確認してください。Windows の Python 3.13 環境と同じバージョンを使えるとは限りません。依存関係が入らない場合は、`--break-system-packages` などで回避せず、OS / Python とエラーを記録してチームで決めてください。`arecord` / `aplay` がない場合は、勝手に導入せず必要パッケージを確認します。

## 2. 必要なライブラリを入れる（共通 venv `~/hanger-venv`）

本体と画像処理・音声処理は同一プロセスで動くため、**1 つの venv（`~/hanger-venv`）に 3 つの `requirements.txt` をまとめて導入**します。

現行の依存定義：
- `body/requirements.txt`（`pyserial`）
- `vision/requirements.txt`（NumPy、OpenCV、Ultralytics。バージョン未固定のため Pi の解決結果を記録）
- `voice/requirements.txt`（`azure-cognitiveservices-speech==1.53.1`）

Pi 純正カメラ（CSI）を使う場合、Picamera2 は OS の libcamera と合わせるため apt で導入し、システムパッケージが見える venv を使います。音声 SDK 用に `ca-certificates`・`libasound2-dev`・`libssl-dev` も同時に導入します。

```sh
sudo apt update
sudo apt install -y python3-venv python3-picamera2 ca-certificates libasound2-dev libssl-dev
python3 -m venv --system-site-packages ~/hanger-venv
source ~/hanger-venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r body/requirements.txt -r vision/requirements.txt -r voice/requirements.txt
python -m pip check
```

USB カメラのみを使う場合は `python3-picamera2` を省略できます。上記コマンドは Pi 上で未実行です。

インストール後、使用する機能に必要な import を実行し、結果とバージョンを記録してください。

```sh
python -c 'import numpy, cv2, torch, torchvision, serial; from ultralytics import YOLO; print("vision/body imports OK")'
python -c 'import azure.cognitiveservices.speech as speechsdk; print("azure speech import OK")'
# CSIカメラの場合
python -c 'from picamera2 import Picamera2; print("picamera2 import OK")'
python -m pip freeze
```

この import 確認だけではモデルロード、カメラ撮影、音声入出力、実時間性能の確認にはなりません。参考資料：[Picamera2公式](https://github.com/raspberrypi/picamera2/tree/main#readme)、[PyTorch公式インストール案内](https://docs.pytorch.org/get-started/locally/)、[Ultralytics Raspberry Piガイド](https://docs.ultralytics.com/guides/raspberry-pi)。

## 3. モデルを配置・検証する

モデルは Git に含めず、既存の承認済みファイルを `vision/models/` に配置します。現行コードは次のファイルを直接参照し、欠落時はエラーを返します。`tools/setup_models.py` は存在せず、コードによるモデル自動取得も行いません。

| ファイル | 用途 | サイズ | SHA-256 | ライセンス |
|---|---|---:|---|---|
| `face_detection_yunet_2023mar.onnx` | YuNet 顔検出 | 232,589 bytes | `8F2383E4DD3CFBB4553EA8718107FC0423210DC964F9F4280604804ED2552FA4` | MIT |
| `face_recognition_sface_2021dec.onnx` | SFace 顔特徴量 | 38,696,353 bytes | `0BA9FBFA01B5270C96627C4EF784DA859931E02F04419C829E83484087C34E79` | Apache-2.0 |
| `yolo11n-pose.pt` | YOLO11 Pose | 6,255,593 bytes | `869E83FCDFFDC7371FA4E34CD8E51C838CC729571D1635E5141E3075E9319DC0` | AGPL-3.0 |

ネット接続がある場合は、公式 URL から一括取得した直後に `tools/verify_models.py` で存在・LFS ポインタ/HTML 混入・サイズ・SHA-256 を検証できます（オフライン環境では LAN 上の `scp` や USB で既存ファイルを転送して配置します）。

```sh
mkdir -p vision/models && \
curl -fL "https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx" -o vision/models/face_detection_yunet_2023mar.onnx && \
curl -fL "https://github.com/opencv/opencv_zoo/raw/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx" -o vision/models/face_recognition_sface_2021dec.onnx && \
curl -fL "https://github.com/ultralytics/assets/releases/download/v8.3.0/yolo11n-pose.pt" -o vision/models/yolo11n-pose.pt && \
python3 -B tools/verify_models.py
```

既にファイルが配置済みの場合の検証コマンド：

```sh
python3 tools/verify_models.py
```

個別確認が必要な場合は `sha256sum` でも確認できます。

```sh
sha256sum vision/models/face_detection_yunet_2023mar.onnx
sha256sum vision/models/face_recognition_sface_2021dec.onnx
sha256sum vision/models/yolo11n-pose.pt
```

ハッシュが一致しない場合は使用を止め、再転送元を確認してください。モデルを Git に追加しないでください。

## 4. カメラを選び、プレビューする

カメラ設定はソース編集ではなく環境変数で行います。

```sh
# Pi純正カメラ
export VISION_CAMERA=picamera2

# USBカメラの場合
# export VISION_CAMERA=usb
# export VISION_CAMERA_INDEX=0

# 必要な場合だけ解像度を設定
export VISION_WIDTH=1280
export VISION_HEIGHT=720

python3 vision/vision.py preview
```

`preview`はOpenCVのウィンドウを表示します。画面のない環境では使えません。CSIカメラとUSBカメラの実機動作、カメラ番号、解像度はPi上で確認してください。

## 5. 校正し、単体測定する

肩幅校正には、カメラの前に立つ人の**実測肩幅**をcmで指定します。推測値や例示値を校正値として使わないでください。

```sh
python3 vision/vision.py calibrate <実測した肩幅cm>
python3 vision/vision.py once
```

`calibrate`は実カメラ画像から校正し、`vision/calibration.json`を生成します。カメラ種類・番号・解像度等の条件が変わると既存校正を使えない場合があります。校正ファイルは端末ごとの実測値なのでGitへ追加しません。`once`は肩幅測定を行うため、先に校正が必要です。環境別にリポジトリ外へ分離したい場合は `VISION_CALIBRATION_FILE`（校正JSONパス）および `VISION_MODELS_DIR`（モデルディレクトリ）で外部パスを指定できます（未指定時は従来の `vision/calibration.json`・`vision/models/` を参照）。

契約確認ツールは実カメラを使います。

```sh
python3 tools/check_vision.py vision/vision.py
```

カメラの前に同意を得たテスト参加者が必要です。このコマンドはオフライン合成テストやCI用ではありません。

## 6. 顔認証・音声・本体の疎通と画面なし運用の状況

隔離 DB を用いた顔認証ライフサイクル確認（本番の登録データ `~/.local/state/hanger-system/live/people.json` を変更しない。登録データの場所は [profiles.md](profiles.md)）：

```sh
python3 tools/face_live_test.py
```

音声（Azure Speech SDK）の疎通・単体・安全性・耐騒音試験は [setup-voice-azure-sdk.md](setup-voice-azure-sdk.md) を参照してください（`AZURE_SPEECH_KEY` はセッション限定で設定し、Git・ログ・チャットへ保存しません）。

```sh
# 詳細な手順・環境変数設定は docs/setup-voice-azure-sdk.md §4 を参照
python3 -B tools/voice_live_test.py --mode p0-tts
python3 -B tools/voice_live_test.py --mode p0-stt
python3 -B tools/voice_live_test.py --mode cloak
python3 -B tools/voice_live_test.py --mode home
python3 -B tools/voice_live_test.py --mode safety
python3 -B tools/voice_live_test.py --mode noise
```

本体の実行方法は次のとおりです。

```sh
python3 run.py                  # 開発（dev）。クロークモードをキーボードのコマンドで
python3 run.py --voice          # クロークモードを声で（その場だけ。body/config.py の CLOAK_INPUT でも切り替えられる）
python3 run.py --mode home      # 家庭モード
```

### 本番（live）で動かすとき

環境を `live` にします（`--env live` か、環境変数 `HANGER_ENV=live`）。くわしくは [profiles.md](profiles.md) です。

```sh
HANGER_ENV=live python3 run.py              # クロークモード（CLOAK_INPUT = "voice" にしておく）
HANGER_ENV=live python3 run.py --voice      # CLOAK_INPUT が keyboard のままなら、--voice を付ける
HANGER_ENV=live python3 run.py --mode home  # 家庭モード
```

- `live` は、次の条件がそろわないと理由を表示して起動しません（終了コード 2）。機械にも登録データにも触りません
  - `MACHINE_MODE = "bt"`（ESP32 につなぐ）
  - `VOICE_FILE` が本物（`voice/voice.py`）
  - `VISION_FILE` が本物（クロークモードと、家庭モードで幅をカメラで決められる設定のとき）
  - クロークモードは声の操作（`CLOAK_INPUT = "voice"` か `--voice`）
- `live` では、音声がだめなときのキーボード入力と、機械なしで試すための「乾いた」は使えません
- 登録データは `~/.local/state/hanger-system/live/people.json` です（リポジトリの外）。前の保存先 `body/data/people.json` に登録がある場合は、[profiles.md](profiles.md) の「前の保存先からの引き継ぎ」で写してから起動します（写していないと `live` は止まります）
- `body/config.py` の切り替え（`MACHINE_MODE` / `VOICE_FILE` / `VISION_FILE` / `CLOAK_INPUT`）は Pi の上だけで行い、コミットしません

既定の `body/config.py` は `fake_vision` / `fake_voice` / `print` / クロークモードはキーボードです（誰の PC でも動くようにするため）。画面・キーボードなしでの実利用は、Pi 実機ではまだ確かめていません。実画像処理・実音声への切替は担当者間で合意してから行ってください。

### 導入時チェックリスト（Pi 5 初回疎通）

- [ ] `cat /etc/os-release` / `uname -m` / `python3 --version` / `free -h` / `df -h` / `arecord -l` / `aplay -l` を記録
- [ ] `~/hanger-venv` へ `body` / `vision` / `voice` の `requirements.txt` を導入し、`pip check`・import・`pip freeze` を記録
- [ ] `python3 tools/verify_models.py` が全 3 モデル `OK`（exit 0）
- [ ] カメラ撮影・`calibrate`・`once`・`tools/face_live_test.py` の結果を記録（同意済み被験者・隔離 DB）
- [ ] `tools/voice_live_test.py` の各モード結果・所要時間（`VOICE_DIAGNOSTICS=1`）を記録（機構接続なし）
- [ ] 登録データの場所を確かめる（`python3 run.py` の最初の行）。前の `body/data/people.json` があれば引き継ぐ（[profiles.md](profiles.md)）
- [ ] `HANGER_ENV=live python3 run.py` で、足りない設定が理由つきで表示されて止まることを確かめる（機構接続なし）

## 7. NCNNについて

Pi向けのNCNN変換は将来の性能検討候補です。現行コードは `yolo11n-pose.pt` を固定パスで確認して読み込み、NCNNフォルダの利用手順や設定項目を提供していません。Pi上でのYOLO11n Poseの変換・互換性・速度は未検証のため、この手順では変換・切替を行いません。

## 8. ESP32接続

ESP32の書き込み、Bluetoothペアリング、`/dev/rfcomm0`、PING/PONGの手順は [setup-esp32.md](setup-esp32.md) を参照してください。最初は `MACHINE_MODE="print"` のままソフトウェアフローを確認し、安全条件・緊急停止・機構担当者の確認が完了するまでBluetooth経由の駆動を行わないでください。`OK`は命令の受理であり、動作完了を意味しません。
