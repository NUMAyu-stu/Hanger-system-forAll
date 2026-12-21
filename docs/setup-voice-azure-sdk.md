# Azure Speech SDK 直接音声対話の導入・検証手順（Windows / Raspberry Pi 5）

この手順書は、Microsoft 公式 `azure-cognitiveservices-speech` SDK を直接利用する共通音声バックエンド（`voice/voice.py`・`voice/azure_sdk_worker.py`）のセットアップと単体検証をまとめたものです。

既存の `body/config.py` の初期値（`VOICE_FILE = tools/fake_voice.py`、`MODE = "cloak"`、`MACHINE_MODE = "print"`）は変更していません。実音声試験は機構・ESP32 を接続・駆動しない状態で行います。

---

## 1. ファイル構成

| ファイル | 役割 |
|---|---|
| `voice/requirements.txt` | 依存パッケージ（`azure-cognitiveservices-speech==1.53.1` のみ） |
| `voice/voice.py` | `VOICE_PROTOCOL.md` 互換 API（`listen` / `listen_text` / `speak` / `close`）、15秒期限管理・強制停止、半二重制御、表現揺れ正規化・否定/曖昧/途中切れ拒否 |
| `voice/azure_sdk_worker.py` | 常駐サブプロセス（`SpeechRecognizer` / `SpeechSynthesizer` 再利用、事前接続、`PhraseListGrammar.clear()`、SDK標準無音設定、再生完了待ち＋ガード） |
| `tools/official_min_stt.py` | Microsoft 公式最小 STT サンプル（切り分け用） |
| `tools/voice_live_test.py` | 単体・対話ライブ試験ランナー（`p0-tts` / `p0-stt` / `tts-bench` / `cloak` / `home` / `safety` / `noise`） |
| `tools/run_voice_guided_test.ps1` | Windows 向け対話案内ランナー（`VOICE_DIAGNOSTICS=1`、ログ保存、鍵マスク。`-PythonPath` / `VOICE_PYTHON` / アクティブ venv 等で実行 Python を解決） |
| `tools/test_voice_azure_sdk.py` | オフライン SDK 構築・Mock・実サブプロセス強制中断の自動テスト（16件） |

---

## 2. 依存関係のインストール

### Raspberry Pi 5（64-bit OS / `aarch64` 前提）
`azure-cognitiveservices-speech` は 64-bit ARM (`aarch64`) のみ対応しています（32-bit `armhf` 非対応）。先に OS とオーディオデバイスを確認してください。

画像認識と音声認識は同一プロセスで動かすため、**通常は [setup-raspi.md](setup-raspi.md) の共通 venv `~/hanger-venv` へ `body` / `vision` / `voice` の `requirements.txt` をまとめて導入**します。

```bash
# 共通環境の確認（~/hanger-venv 構築手順は docs/setup-raspi.md §2）
uname -m && cat /etc/os-release
arecord -l && aplay -l
source ~/hanger-venv/bin/activate
python -m pip install -r voice/requirements.txt
python -m pip check
python -c 'import azure.cognitiveservices.speech; print("azure speech import OK")'
```

※ 音声単体の切り分けで別 venv を使う場合のみ、一時的に `~/voice-sdk-venv` 等を作成しても構いません（OS パッケージ `ca-certificates libasound2-dev libssl-dev` が必要）。
※ USB マイクとスピーカーが別デバイスになる環境では、OS の既定デバイス（PipeWire / PulseAudio 設定、または `~/.asoundrc` の `pcm.!default`）を設定して `use_default_microphone=True` / `use_default_speaker=True` から使える状態にしてください。

### Windows
Python 3.10 以上の仮想環境で導入します。

```powershell
python -m pip install -r voice\requirements.txt
```

---

## 3. オフライン自動テスト（API キー不要・ネットワーク送信なし）

リポジトリルートで実行します。

```bash
python3 -B -m unittest discover -s tools -p "test_voice_azure_sdk.py" -v
```

既存本体の起動確認もあわせて確認できます。

```bash
python3 run.py
python3 run.py --mode home
```

---

## 4. 実音声単体試験（秘密鍵はセッション限定・非表示設定）

API キーはソースコード・設定ファイル・ログ・GitHub・チャットへ保存しないでください。

### Linux / Raspberry Pi 5 (bash)
```bash
read -s -p "Azure Speech Key: " AZURE_SPEECH_KEY && echo
export AZURE_SPEECH_KEY
export AZURE_SPEECH_REGION=japaneast
export AZURE_SPEECH_PHRASE_WEIGHT=1.0   # 1.0 と 2.0 の比較を推奨
export VOICE_DIAGNOSTICS=1
export VOICE_TIMEOUT_SEC=15

python3 -B tools/official_min_stt.py
python3 -B tools/voice_live_test.py --mode p0-tts
python3 -B tools/voice_live_test.py --mode p0-stt
python3 -B tools/voice_live_test.py --mode tts-bench
python3 -B tools/voice_live_test.py --mode cloak
python3 -B tools/voice_live_test.py --mode home
python3 -B tools/voice_live_test.py --mode safety

unset AZURE_SPEECH_KEY
```

### Windows (PowerShell)
```powershell
$secure = Read-Host 'Azure Speech Key' -AsSecureString
$env:AZURE_SPEECH_KEY = [System.Net.NetworkCredential]::new('', $secure).Password
$env:AZURE_SPEECH_REGION = 'japaneast'
$env:AZURE_SPEECH_PHRASE_WEIGHT = '2.0'
$env:VOICE_DIAGNOSTICS = '1'
$env:VOICE_TIMEOUT_SEC = '15'

python -B tools\voice_live_test.py --mode cloak

Remove-Item Env:AZURE_SPEECH_KEY -ErrorAction SilentlyContinue
```

---

## 5. 既知の制限・未検証事項

- **Raspberry Pi 5 実機検証は未実施**：`aarch64` 上での `azure-cognitiveservices-speech==1.53.1` 起動、共通 `~/hanger-venv` での画像認識との共存、ALSA/PipeWire 既定デバイス動作、15 秒総期限、画像認識（YOLO/YuNet/SFace）併用負荷、および `AZURE_SPEECH_PHRASE_WEIGHT` 1.0 / 2.0 比較は Pi 実機で確認が必要です。
- **15 秒時間制限の改善版実測が未完了**：`7236e67` でタイムアウト時の即時強制終了（`close(force=True)`）・短縮再案内・残り時間判定を実装し、オフラインテスト 16 件は PASS 済みです。ただし改善版での Windows / Pi 実音声における初回コールドスタート・長文 TTS 後の発話猶予・タイムアウト直後の復帰秒数・周囲会話 4 条件比較（`noise`）は未実測です。実測結果に基づき、15 秒上限維持か見直しかを本体担当と合意して判断します。
- **本体統合の現在地・合意事項**：`VOICE_PROTOCOL.md` への `listen_text` / `speak` 追加および `body/voice_client.py` の `ask` / `ask_text` / `say` は PR #39 で `main` に反映済みです。`body/config.py` の `VOICE_FILE` 切替、クローク本体の本番音声ループ・キーボードフォールバック抑止（Issue #38）、および 15 秒上限の妥当性評価は本体担当との合意後に進めます。
