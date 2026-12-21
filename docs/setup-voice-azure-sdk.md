# Azure Speech SDK 直接音声対話の導入・検証手順（Windows / Raspberry Pi 5）

この手順書は、Microsoft 公式 `azure-cognitiveservices-speech` SDK を直接利用する共通音声バックエンド（`voice/voice.py`・`voice/azure_sdk_worker.py`）のセットアップと単体検証をまとめたものです。

既存の `body/config.py` の初期値（`VOICE_FILE = tools/fake_voice.py`、`MODE = "cloak"`、`MACHINE_MODE = "print"`）は変更していません。実音声試験は機構・ESP32 を接続・駆動しない状態で行います。

---

## 1. ファイル構成

| ファイル | 役割 |
|---|---|
| `voice/requirements.txt` | 依存パッケージ（`azure-cognitiveservices-speech==1.53.1` のみ） |
| `voice/voice.py` | `VOICE_PROTOCOL.md` 互換 API（`listen` / `listen_text` / `speak` / `close`）、読み上げを除く回答期限（既定25秒）管理・強制停止、半二重制御、表現揺れ正規化・否定/曖昧/途中切れ拒否 |
| `voice/azure_sdk_worker.py` | 常駐サブプロセス（`SpeechRecognizer` / `SpeechSynthesizer` 再利用、事前接続、`PhraseListGrammar.clear()`、SDK標準無音設定、再生完了待ち＋ガード） |
| `tools/official_min_stt.py` | Microsoft 公式最小 STT サンプル（切り分け用） |
| `tools/voice_live_test.py` | 単体・対話ライブ試験ランナー（`p0-tts` / `p0-stt` / `tts-bench` / `cloak` / `home` / `safety` / `noise`） |
| `tools/run_voice_guided_test.ps1` | Windows 向け対話案内ランナー（`VOICE_DIAGNOSTICS=1`、ログ保存、鍵マスク。`-PythonPath` / `VOICE_PYTHON` / アクティブ venv 等で実行 Python を解決） |
| `tools/test_voice_azure_sdk.py` | オフライン SDK 構築・Mock・実サブプロセス強制中断の自動テスト（22件） |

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
export VOICE_TIMEOUT_SEC=25   # 読み上げ完了後、答える時間の上限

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
$env:VOICE_TIMEOUT_SEC = '25'   # 読み上げ完了後、答える時間の上限

python -B tools\voice_live_test.py --mode cloak

Remove-Item Env:AZURE_SPEECH_KEY -ErrorAction SilentlyContinue
```

---

## 5. 既知の制限・未検証事項

- **Raspberry Pi 実機検証（2026-12-21、一部実施）**：`aarch64` / Debian 13 上で共通 `~/hanger-venv` から `azure-cognitiveservices-speech==1.53.1` の起動、USBカメラのフレーム取得、モデル3本の検証、TTS再生とマイク認識を確認しました。画像認識との同時負荷と `AZURE_SPEECH_PHRASE_WEIGHT` 比較は未確認です。
- **Pi実測を受けた回答期限の変更（2026-12-21）**：問いかけTTSに約6〜8秒かかり、「はい」が信頼度0.229で棄却された後の再案内TTS約3秒を挟むと、読み上げ込み15秒では2回目STTに1.86秒しか残らず時間切れになりました。このため、問いかけと再案内の読み上げは期限に数えず、読み上げ完了後から答える時間として既定25秒（`VOICE_TIMEOUT_SEC`）を数える形に変更しました（`VOICE_PROTOCOL.md` の約束もあわせて改訂）。
- **Windows 改善版実測（2026-12-21）と最小改修の反映**：Windows で 15 秒制約（無音時 `14.65〜14.67秒 <= 15.00秒`）を確認しました。追加切り分けにより、① TTS 直後の `InitialSilenceTimeout` 主因はビープ先行だけでなく **再生後待機 `0.2秒` での残響抑制（`0.8秒` で改善）および初回 `recognize_once_async()` 立ち上がり前の合図表示**、② 再案内 TTS 短縮（`"もう一度どうぞ。"`）＋`_MIN_RETRY_REMAINING_SEC=5.0秒` により短文プロンプトでの 2 回目リカバリ（`13.18秒`）が成立、③ 長文確認 TTS（`7.19〜7.78秒`）は 15 秒予算を圧迫するため実測後に上限見直しを相談、④ 周囲会話比較で `PhraseWeight=2.0` は反復誤認識が不安定（`1.0` 推奨）、⑤ 全件 `snr=0.0dB` のため `VOICE_MIN_SNR` フィルタは非適用が安全、⑥ 周囲話者音声が高信頼度（`0.737〜0.782`）で認識される残存リスクを確認しました。これを受け、`session_started` 同期・`_DEFAULT_POST_PLAYBACK_GUARD_SECONDS=0.5秒`・再案内短縮・`_MIN_RETRY_REMAINING_SEC=5.0秒`・`VOICE_READY_BEEP` 既定 OFF 化・PR #44/#43 選択肢エイリアス追加を反映し、オフラインテスト 20 件 PASS を確認しています（`VOICE_TIMEOUT_SEC` 既定値 `15秒` は未変更）。
- **Windows 既定値での再検証（2026-12-21 / `post_playback_guard=0.50秒`）**：自由発話（`choices=None`）向けに `VOICE_TEXT_MIN_CONFIDENCE`（既定 `0.40`、選択肢ありは既存の `VOICE_MIN_CONFIDENCE` を維持）を分離し、`speech_start_detected` 診断イベント（`stt_speech_detected`）の追加およびライブ試験ランナーの案内文短縮を反映して、オフラインテスト **21件 PASS** を確認しました。Windows 既定環境変数での実測では `home` **PASS**（`30.18秒`、3段階すべて初回成立: `6.52秒` / `6.09秒` / `9.87秒`、`stt_speech_detected` `1.77〜2.67秒`）、`safety` **PASS**（`43.15秒`、6コールを単一ワーカー継続 `call=2〜6 reused=True`・強制中断ゼロ、曖昧拒否 `11.71秒`、否定拒否 `12.27秒`、無音 `10.47秒 <= 15.00秒`、タイムアウト後復帰 `8.29秒`）を確認しました。一方で、本人発話と周囲音声が同時重畳した条件の `noise` は安全側で不成立終了（`14.66秒`、誤作動ゼロ）となり、同時発話時の耐性は残存課題として扱います（`VOICE_TIMEOUT_SEC` 既定値 `15秒` は未変更）。
- **新規 Windows クリーン venv 再現検証（2026-12-21 / `main` `090d9dc`）**：新規クローン＋新規 Python 3.13.15 venv へ `body/requirements.txt`・`voice/requirements.txt`・`opencv-python` を導入し、`pip check`（問題なし）、公式 URL からのモデル 3 本取得・`verify_models.py` 照合（正常 3/3 OK・欠落時 `MISSING` exit 1・復帰後 3/3 OK）、`test_voice_azure_sdk.py` 22/22 OK、`test_vision_offline.py` 34/34 OK、`test_mock_integration.py` 4/4 OK、`run.py` / `run.py --mode home`（`print` モード）正常終了を再現確認しました（`ultralytics`/PyTorch の Windows 導入および Raspberry Pi 5 実機は未実測）。
- **本体統合の現在地・合意事項**：`VOICE_PROTOCOL.md` への `listen_text` / `speak` 追加および `body/voice_client.py` の `ask` / `ask_text` / `say` は PR #39 で `main` に反映済みです。`body/config.py` の `VOICE_FILE` 切替、回答期限（読み上げを除く既定25秒）の最終方針、および `#34` 残存リスクを受けた本体側受付条件・安全確認は Pi 実測後に本体担当と合意して確定します。
