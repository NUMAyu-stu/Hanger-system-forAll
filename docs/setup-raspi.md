# ラズパイ5の準備

この手順は、現行コードと依存ファイルをもとにした準備手順です。Raspberry Pi 5、カメラ、マイク、スピーカー上ではまだ検証していません。Windows の `.venv` やライブラリをそのまま Pi にコピーしないでください。

現在の `body/config.py` は `fake_vision`、`fake_voice`、`print` を使います。また、クロークモードはキーボード入力です。実音声で画面・キーボードなしに使う機能は未実装です。実機切替や機構接続は、担当者と安全条件を確認してから行ってください。

この手順の対象はPi側の画像・音声環境です。ESP32を含む全体統合・機構確認はIssue #15の担当者と連携して進めます。

ESP32 の準備は [setup-esp32.md](setup-esp32.md)、命令の受け渡しは [esp32-commands.md](esp32-commands.md) を参照してください。

---

## 1. Pi の環境を記録する

Pi 到着後、インストール前にOS、CPUアーキテクチャ、Python、空き容量を記録してください。

```sh
cat /etc/os-release
uname -m
lscpu
python3 --version
df -h
```

使用するOS/PythonとARM64向けwheelの互換性はPi上で確認してください。WindowsのPython 3.13環境と同じバージョンを使えるとは限りません。依存関係が入らない場合は、`--break-system-packages`などで回避せず、OS/Pythonとエラーを記録してチームで決めてください。

音声のサービスとライブラリは未選定です。Pi到着後は、利用可能なら `command -v arecord` / `command -v aplay` と `arecord -l` / `aplay -l` でマイク・スピーカーを調べてください。これらのコマンドがない場合は、勝手に導入せず必要パッケージを確認します。

## 2. 必要なライブラリを入れる

現行の依存定義は `body/requirements.txt`（pyserial）と `vision/requirements.txt`（NumPy、OpenCV、Ultralytics）です。バージョンは固定されていません。

Pi純正カメラを使う場合、Picamera2はOSのlibcameraと合わせるためaptで導入し、システムパッケージが見えるvenvを使います。

```sh
sudo apt update
sudo apt install -y python3-venv python3-picamera2
python3 -m venv --system-site-packages ~/hanger-venv
source ~/hanger-venv/bin/activate
python -m pip install -r body/requirements.txt -r vision/requirements.txt
python -m pip check
```

Picamera2を使わない場合、`python3-picamera2`は不要です。カメラとOpenCVのimportを実機で確認してください。上記コマンドはPi上で未実行です。

インストール後、使用する機能に必要なimportを実行し、結果とバージョンを記録してください。

```sh
python -c 'import numpy, cv2, torch, torchvision, serial; from ultralytics import YOLO; print("vision imports OK")'
# CSIカメラの場合
python -c 'from picamera2 import Picamera2; print("picamera2 import OK")'
python -m pip freeze
```

このimport確認だけではモデルロード、カメラ撮影、実時間性能の確認にはなりません。参考資料: [Picamera2公式](https://github.com/raspberrypi/picamera2/tree/main#readme)、[PyTorch公式インストール案内](https://docs.pytorch.org/get-started/locally/)、[Ultralytics Raspberry Piガイド](https://docs.ultralytics.com/guides/raspberry-pi)。記載内容は参考であり、本プロジェクトの実機動作を証明するものではありません。

## 3. モデルを配置する

モデルはGitに含めず、既存の承認済みファイルを `vision/models/` に配置します。現行コードは次のファイルを直接参照し、欠落時はエラーを返します。`tools/setup_models.py`は存在せず、コードによるモデル自動取得も行いません。

| ファイル | 用途 | サイズ | SHA-256 |
|---|---|---:|---|
| `face_detection_yunet_2023mar.onnx` | YuNet 顔検出 | 232,589 bytes | `8F2383E4DD3CFBB4553EA8718107FC0423210DC964F9F4280604804ED2552FA4` |
| `face_recognition_sface_2021dec.onnx` | SFace 顔特徴量 | 38,696,353 bytes | `0BA9FBFA01B5270C96627C4EF784DA859931E02F04419C829E83484087C34E79` |
| `yolo11n-pose.pt` | YOLO11 Pose | 6,255,593 bytes | `869E83FCDFFDC7371FA4E34CD8E51C838CC729571D1635E5141E3075E9319DC0` |

LAN上の `scp` などで既存ファイルを転送し、Pi上で照合します。

```sh
sha256sum vision/models/face_detection_yunet_2023mar.onnx
sha256sum vision/models/face_recognition_sface_2021dec.onnx
sha256sum vision/models/yolo11n-pose.pt
```

ハッシュが一致しない場合は使用を止め、再転送元を確認してください。モデルをGitに追加しないでください。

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

`calibrate`は実カメラ画像から校正し、`vision/calibration.json`を生成します。カメラ種類・番号・解像度等の条件が変わると既存校正を使えない場合があります。校正ファイルは端末ごとの実測値なのでGitへ追加しません。`once`は肩幅測定を行うため、先に校正が必要です。

契約確認ツールは実カメラを使います。

```sh
python3 tools/check_vision.py vision/vision.py
```

カメラの前に同意を得たテスト参加者が必要です。このコマンドはオフライン合成テストやCI用ではありません。

## 6. 本体と画面なし運用の状況

本体の実行方法は次のとおりです。

```sh
python3 run.py
python3 run.py --mode home
```

現在は対話入力がキーボードで、両モードの実音声認識・音声案内は未実装です。したがって、画面・キーボードなしでの実利用はまだできません。実画像処理を使う切替も、担当者間で合意してから行ってください。mainのfake設定は維持します。

## 7. NCNNについて

Pi向けのNCNN変換は将来の性能検討候補です。現行コードは `yolo11n-pose.pt` を固定パスで確認して読み込み、NCNNフォルダの利用手順や設定項目を提供していません。Pi上でのYOLO11n Poseの変換・互換性・速度は未検証のため、この手順では変換・切替を行いません。

## 8. ESP32接続

ESP32の書き込み、Bluetoothペアリング、`/dev/rfcomm0`、PING/PONGの手順は [setup-esp32.md](setup-esp32.md) を参照してください。最初は `MACHINE_MODE="print"` のままソフトウェアフローを確認し、安全条件・緊急停止・機構担当者の確認が完了するまでBluetooth経由の駆動を行わないでください。`OK`は命令の受理であり、動作完了を意味しません。
