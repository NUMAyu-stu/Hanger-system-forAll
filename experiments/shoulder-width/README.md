# 肩幅推定・服種別補正 実験データ

親Issue: #50  
実験基盤Issue: #51  
判定実験Issue: #52

カメラで推定した肩幅の誤差、コート着衣時のズレ、服種別補正後の目標幅誤差を、再現可能な形で記録・集計するための場所。

## 管理方法

- 進捗・判断・実験結果の速報: GitHub Issueのコメント
- 生データ: このフォルダの `data/` に、セッションごとのCSVで保存
- 結果要約: `tools/analyze_shoulder_experiment.py` で生成し、`results/summary.md` に保存
- コード・CSV・要約の追加や更新: Pull Requestでレビューする

生データは後から書き換えない。測定失敗や除外する試行も削除せず、失敗理由・除外理由を残す。

## プライバシー

このリポジトリは公開されているため、次を入れない。

- 氏名
- 顔画像
- 顔特徴量
- 個人を直接特定できる情報

被験者はイニシャルで表記する。例: `M.Y`。同じイニシャルが重なった場合だけ、`M.Y-2` のように番号を付ける。

## ファイル構成

```text
experiments/shoulder-width/
  README.md
  template.csv
  data/
    YYYY-MM-DD_session01.csv
  results/
    summary.md
```

新しい実験セッションでは、`template.csv` をコピーして `data/YYYY-MM-DD_sessionNN.csv` という名前で保存する。

## CSV列

| 列 | 内容 |
|---|---|
| `recorded_at` | 記録日時。例: `2026-12-22T10:30:00+09:00` |
| `session_id` | セッションID。例: `2026-12-22_session01` |
| `subject_initials` | 被験者のイニシャル。例: `M.Y` |
| `subject_role` | `calibration`（校正用）または `evaluation`（評価用） |
| `garment_type` | 服種。`t_shirt` / `shirt` / `knit` / `jacket` / `coat` / `other` |
| `garment_id` | 同じ服種の中で服を区別するID。例: `coat-01` |
| `trial` | 同じ条件内での試行番号。1から始める |
| `condition` | `baseline`（通常）/ `position_offset`（立ち位置変更）/ `angle`（角度変更） |
| `actual_shoulder_cm` | 実測肩幅cm。左右の肩峰間の直線距離 |
| `estimated_shoulder_cm` | カメラによる推定肩幅cm。測定失敗時は空欄 |
| `flat_garment_shoulder_cm` | 服を平置きしたときの肩幅cm。測っていない場合は空欄 |
| `position_offset_cm` | 通常位置からの前後方向のずれcm。通常条件では `0` または空欄 |
| `angle_deg` | 体の角度deg。通常条件では `0` または空欄 |
| `calibration_subject_initials` | 校正に使った被験者のイニシャル |
| `calibration_factor` | 使用した校正係数 `factor` |
| `success` | 測定成功なら `true`、失敗なら `false` |
| `failure_reason` | 測定失敗の理由。成功時は空欄 |
| `excluded` | 集計から除外するなら `true` |
| `exclusion_reason` | 除外理由。除外しない場合は空欄 |
| `notes` | その他の条件や気づき |

## 判定実験の記録手順

1. カメラ位置、基準テープ位置、被験者の立ち位置を固定し、条件をIssueまたはCSVの備考へ記録する。
2. `M.Y` の実測肩幅で校正し、`calibration_factor` を記録する。
3. 校正に使っていない独立被験者2名が、薄手の服で各5回測定する。
4. コート着衣で3回測定し、同じコートの平置き肩幅も実測する。
5. 立ち位置を前後10cm変えた条件で各2回測定する。
6. 体の角度を約15°変えた条件で各2回測定する。
7. CSVをPull Requestで追加し、集計結果と継続／見直し判断を #52 へコメントする。

校正に使った被験者で評価すると校正と評価が循環するため、主結果は独立被験者（`subject_role=evaluation`）の通常条件（`condition=baseline`）とする。

## 集計方法

リポジトリのルートで実行する。

```bash
python tools/analyze_shoulder_experiment.py experiments/shoulder-width/data \
  --output experiments/shoulder-width/results/summary.md
```

集計スクリプトは次を出す。

- 独立被験者・通常条件の平均誤差、平均絶対誤差、標準偏差、最大絶対誤差
- ±1cm以内・±2cm以内の成功率
- 被験者別・服種別の結果
- 立ち位置・角度を変えた感度条件の結果
- コート平均と薄手平均の差
- 服種別補正値の候補

誤差は次の式で計算する。

```text
誤差cm = 推定肩幅cm - 実測肩幅cm
```

服種別補正値の候補は次の式で計算する。

```text
補正候補cm = 平均（（服の平置き肩幅cm - 2.5）- 着衣時の推定肩幅cm）
```

ただし、`平置き肩幅 - 2.5cm` は暫定の目標幅定義であり、全服種に妥当とは限らない。候補値は確定値ではない。補正値を確定する前に、決定用データとは別の検証用試行で補正後誤差を評価する。

## テスト

合成CSVによる自動テストを実行する。

```bash
python -B -m unittest discover -s tools -p "test_analyze_shoulder_experiment.py" -v
```
