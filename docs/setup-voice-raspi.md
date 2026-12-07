# Raspberry Pi 音声環境の準備

この手順は `voice/voice.py` の Whisper + Open JTalk バックエンドを、Raspberry Pi 上で単体評価するためのものです。
本体への接続仕様はまだ合意されていません。`body/config.py` の `VOICE_FILE` や `VOICE_PROTOCOL.md` は変更せず、機構を動かさない状態で確認してください。

この文書は Issue #18 の音声手順です。カメラ・画像処理を扱う [setup-raspi.md](setup-raspi.md) とは分けています。実行環境のOS・Python・マイク・スピーカーは未確認です。

## 1. Piの環境確認

```bash
cat /etc/os-release
uname -m
python3 --version
nproc
free -h
df -h
arecord -l
aplay -l
```

`voice/voice.py` はPython 3.10以降の構文を使用しています。OSとPythonの組み合わせを確認してから進めてください。

## 2. 必要な実行ファイルとモデル

音声Pythonコードに追加pipパッケージはありません。録音・再生にはALSA utilities、音声合成にはOpen JTalkと日本語辞書・音声データ、認識にはwhisper.cppが必要です。

以下はDebian Bookworm arm64を想定した候補コマンドです。PiのOSで利用可能なパッケージを確認し、**本人の承認後にのみ**実行してください。

```bash
sudo apt update
sudo apt install -y git cmake build-essential alsa-utils \
  open-jtalk open-jtalk-mecab-naist-jdic hts-voice-nitech-jp-atr503-m001
```

whisper.cppのビルドと多言語 `tiny` モデル取得も承認後に実行します。

```bash
mkdir -p ~/src
git clone --depth 1 https://github.com/ggml-org/whisper.cpp.git ~/src/whisper.cpp
cd ~/src/whisper.cpp
cmake -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build --parallel 4
sh ./models/download-ggml-model.sh tiny
```

`tiny.en` ではなく `tiny` を使います。whisper.cppのCLIは16-bit WAVを受け取ります。本実装は16 kHz、mono、signed 16-bit PCMで録音します。

参考:

- [whisper.cpp README](https://github.com/ggml-org/whisper.cpp/blob/master/README.md)
- [Debian Bookworm: open-jtalk](https://packages.debian.org/bookworm/arm64/open-jtalk)
- [Debian Bookworm: Open JTalk dictionary files](https://packages.debian.org/bookworm/arm64/open-jtalk-mecab-naist-jdic/filelist)
- [Debian Bookworm: Nitech voice files](https://packages.debian.org/bookworm/arm64/hts-voice-nitech-jp-atr503-m001/filelist)

インストール後、実際の配置を確認します。

```bash
command -v open_jtalk
command -v arecord
command -v aplay
dpkg -L open-jtalk-mecab-naist-jdic
dpkg -L hts-voice-nitech-jp-atr503-m001
```

## 3. 実行環境の設定

パスは前節の確認結果に合わせて設定してください。ALSAデバイスが `default` でない場合は `VOICE_ALSA_CAPTURE_DEVICE` と `VOICE_ALSA_PLAYBACK_DEVICE` も設定します。

```bash
export WHISPER_CLI="$HOME/src/whisper.cpp/build/bin/whisper-cli"
export WHISPER_MODEL="$HOME/src/whisper.cpp/models/ggml-tiny.bin"
export OPEN_JTALK_BIN=open_jtalk
export OPEN_JTALK_DIC=/var/lib/mecab/dic/open-jtalk/naist-jdic
export OPEN_JTALK_VOICE=/usr/share/hts-voice/nitech-jp-atr503-m001/nitech_jp_atr503_m001.htsvoice
export VOICE_TIMEOUT_SEC=15
export VOICE_MAX_CAPTURE_SECONDS=8
export VOICE_TTS_TIMEOUT_SEC=10
export VOICE_ALSA_CAPTURE_DEVICE=default
export VOICE_ALSA_PLAYBACK_DEVICE=default
```

`VOICE_TIMEOUT_SEC` はprompt再生、録音開始待ち、発話検出、Whisper推論、再試行を含む1回の総期限です。`VOICE_MAX_CAPTURE_SECONDS` は録音の上限であり、初期値は8秒です。上限時に発話が続いていれば、途中までの音声を認識結果として採用せず失敗します。実際の処理時間・VADしきい値はPi上で確認してください。

## 4. マイクとスピーカーの単体確認

デバイスを確認し、実機で録音・再生します。以下は例で、実行前に周囲へ録音を告知してください。

```bash
arecord -D default -f S16_LE -c 1 -r 16000 -d 4 /tmp/voice-check.wav
aplay -D default /tmp/voice-check.wav
```

## 5. WhisperとOpen JTalkの単体確認

Whisper CLIがモデルを読み込み、テスト音声を処理できることを確認します。

```bash
"$WHISPER_CLI" -m "$WHISPER_MODEL" -f /tmp/voice-check.wav -l ja -nt -np
```

Open JTalkは定型文をWAV化して再生します。

```bash
printf '%s\n' 'こんにちは。音声を確認しています。' >/tmp/voice-prompt.txt
open_jtalk -x "$OPEN_JTALK_DIC" -m "$OPEN_JTALK_VOICE" \
  -ow /tmp/voice-prompt.wav /tmp/voice-prompt.txt
aplay -D default /tmp/voice-prompt.wav
```

## 6. Python APIの単体試験

このworktreeのルートから、機構・外部APIを使わない合成テストを実行します。

```bash
python3 -B -m unittest discover -s tools -p 'test_voice_backend.py' -v
```

このテストはMockによる確認です。実マイク、実スピーカー、Pi上の推論速度を検証するものではありません。

## 7. 本体担当へのAPI例

`listen()` は候補語のNFKC正規化後の完全一致のみを成功として返します。意味の近さで自動的に別の操作へ変換しません。使用する候補語と本体側の操作マッピングは担当者間で合意してください。

```python
from voice.voice import listen, listen_text, speak

result = listen(
    "預け入れ、返却、またはキャンセルをどうぞ。",
    ["預けたい", "返して", "キャンセル"],
)
if result["ok"] and result["choice"] == "預けたい":
    # ここで預入フローへ進む。本関数自体は機構を動かさない。
    ...
```

自由発話の名前は、聞き取っただけで確定しないでください。復唱と独立した確認を挟みます。

```python
name_result = listen_text("お名前をどうぞ。")
if name_result["ok"]:
    name = name_result["text"]
    speak(f"{name}さんですね。よろしいですか？")
    confirmation = listen("はい、いいえ、またはキャンセルをどうぞ。",
                          ["はい", "いいえ", "キャンセル"])
    if confirmation["ok"] and confirmation["choice"] == "はい":
        # 呼び出し側でのみ確認済みの名前を採用する。
        ...
```

- `listen(prompt, choices)` 成功時: `{"ok": True, "choice": choices内の語, "text": 認識文}`。失敗時: `{"ok": False, "message": ...}`。
- `listen_text(prompt)` 成功時: `{"ok": True, "text": 認識文}`。失敗時は同じ失敗形式です。
- `speak(text)` 成功時の戻り値は `None`。合成・再生エラーは例外になります。
- 否定、曖昧、選択肢外、認識失敗は操作として採用しません。名前は必ず復唱確認します。
- 既存の `body/voice_client.py` は `listen()` のみを読み込み、失敗時にキーボードへfallbackします。本番運用へ接続する前に、`listen_text`・`speak`・安全な中断動作を含む契約を本体担当と合意してください。

## 8. 実機で記録する結果

「預けたい」「返して」「はい」「いいえ」「諸野です」「キャンセル」を実際に発話し、正解率・誤認識・再試行・呼び出し全体の応答時間を記録します。CPU使用率と最大メモリも測り、15秒超過がないか確認してください。試験回数、マイク距離、周囲の騒音条件も併記します。

Open JTalkで固定案内と名前入り案内を確認した後、自然さが不足する場合に限り、ローカルVOICEVOX Engineと同じ文を比較します。自然さは人による評価、速度は合成から再生可能WAVが得られるまで、負荷はPi上のCPU・最大メモリで比較します。実測前に優劣は決めません。VOICEVOX Engineの導入・音声モデル取得も別途承認が必要です。
