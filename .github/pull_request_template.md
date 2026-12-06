## 何をしたか

<!-- 一文か箇条書きで -->

## 確認したこと

- [ ] `python run.py` で起動して `list` / `quit` が通る
- [ ] `python run.py --mode home` で起動して `終わり` で終われる
- [ ] ESP32 のスケッチを変えたときは、Arduino IDE の「検証」が通る
- [ ] 画像処理を変えたときは、`python tools/check_vision.py vision/vision.py` が通る
- [ ] `body/config.py` の `VISION_FILE` / `VOICE_FILE` / `MACHINE_MODE` / `MODE` を手元用に変えたままにしていない
- [ ] `body/data/` やモデルファイル（`*.onnx`、`*.pt`）が入っていない

## 全員の合意がいるものを変えたか

- [ ] 変えていない
- [ ] 変えた（PROTOCOL.md / VOICE_PROTOCOL.md / ESP32 の命令 / `HANGER_COUNT` / ほかの人のピン）→ 誰と相談したか:
