# weight_report.py
# ESP32 から届く重量の知らせを読み取って、画面に表示する（クローク・家庭の両方のモード）。
#
#   WEIGHT:<現在の重さ g>:<直近 10 分の重さの差 g>:<安定>:<乾燥完了>
#   例  WEIGHT:482.50:1.30:1:0   → 482.5 g、10 分の差 1.3 g、安定している、まだ乾いていない
#
# ESP32 は、つながった直後と、そのあと 1 分ごとに送ってくる（docs/esp32-commands.md）。
# 安定・乾燥完了は 1 / 0。測れない値や、判定に必要な記録がまだない値は NA。
# 表示するだけで、ハンガーは動かさない（落とすかどうかは DRY の知らせで決める）。


class WeightReport:
    """1 回分の重量の知らせ。NA の項目は None"""

    def __init__(self, grams, range_grams, steady, dry):
        self.grams = grams              # 現在の重さ（g）
        self.range_grams = range_grams  # 直近 10 分の最大と最小の差（g）
        self.steady = steady            # 重さが安定しているか
        self.dry = dry                  # 乾燥完了か


def parse_weight(line):
    """'WEIGHT:482.50:1.30:1:0' → WeightReport。形が違えば None"""
    parts = line.strip().split(":")
    if len(parts) != 5 or parts[0] != "WEIGHT":
        return None
    try:
        grams = parse_number(parts[1])
        range_grams = parse_number(parts[2])
        steady = parse_flag(parts[3])
        dry = parse_flag(parts[4])
    except ValueError:
        return None
    return WeightReport(grams, range_grams, steady, dry)


def parse_number(text):
    if text == "NA":
        return None
    return float(text)   # 数でなければ ValueError


def parse_flag(text):
    if text == "NA":
        return None
    if text == "1":
        return True
    if text == "0":
        return False
    raise ValueError(text)


def format_weight(r):
    """画面に出す 1 行"""
    if r.grams is None:
        return "重さ: 測れていません（HX711 の配線・校正を確認）"
    text = f"重さ: {r.grams:.1f} g"
    if r.range_grams is None:
        text += " ／ 10 分間の変化: 記録がまだ足りません"
    else:
        state = "安定" if r.steady else "変化中"
        text += f" ／ 10 分間の変化: {r.range_grams:.1f} g（{state}）"
    if r.dry is not None:
        text += " ／ 乾燥: " + ("完了" if r.dry else "まだ")
    return text


def make_weight_handler(show=True):
    """WEIGHT:… の行を受け取る関数を作る。最後に受け取った知らせは handler.latest に残す"""
    def handle(line):
        r = parse_weight(line)
        if r is None:
            print(f"\n  [ESP32] 読めない重量の知らせ: {line}", flush=True)
            return
        handle.latest = r
        if show:
            print(f"\n  [ESP32] {format_weight(r)}", flush=True)
    handle.latest = None
    return handle
