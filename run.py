# run.py
# ハンガー管理システムの起動用。このフォルダで
#   python3 run.py                ← body/config.py の MODE（既定はクロークモード）
#   python3 run.py --mode home    ← 家庭モード
#
# 本体（body/）はパッケージにしてあるので、画像処理側のファイル名
# （config.py など）と本体のファイル名がぶつかっても問題にならない。

from body.main import main

main()
