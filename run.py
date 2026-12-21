# run.py
# ハンガー管理システムの起動用。このフォルダで
#   python3 run.py                ← body/config.py の MODE（既定はクロークモード）
#   python3 run.py --mode home    ← 家庭モード
#   python3 run.py --env live     ← 本番（環境は dev / test / live。docs/profiles.md）
#
# 本体（body/）はパッケージにしてあるので、画像処理側のファイル名
# （config.py など）と本体のファイル名がぶつかっても問題にならない。
# 設定の検査に通らないときなどは、0 以外の終了コードで終わる。

from body.main import main

raise SystemExit(main())
