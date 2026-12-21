# store.py
# 人とハンガー番号の登録・検索・解放。JSON（config.DATA_FILE）に保存するので再起動しても残る。
# 保存先は環境（dev / test / live）ごとに、リポジトリの外のフォルダ（docs/profiles.md）。
# 例: Pi の本番なら ~/.local/state/hanger-system/live/people.json（前は body/data/people.json だった）
#
# 顔のデータ（face）は画像処理から預かったものを、中身を見ずにそのまま保存する。
# 顔の比べ方・モデルの違いの扱いは画像処理側の仕事なので、ここには numpy も しきい値 もない。
#
# データを壊さないための決まり（Issue #32）:
#   1. 読み込むときに中身を検査する（validate_data）。おかしければ起動しない（StoreError）
#      - 壊れた JSON、空のファイル、重複したハンガー番号・名前、範囲外の番号、型の違い、
#        NaN / Infinity / 範囲外の肩幅、必須なのに空（null）の肩幅
#      - 肩幅が必須なのは伸縮ハンガー（config.WIDTH_HANGERS。今は 1 番）だけ。2〜4 番の null は正常
#      - 壊れたファイルは消さず、写しを people.json.broken-日時 に残す。空のデータとして勝手に始めない
#      - people.json がないのに people.json.bak がある（消えた？）ときも起動しない
#   2. 保存は「一時ファイルに書く → fsync → os.replace」。途中で電源が切れても元のファイルは壊れない
#      保存の直前に、今の正常なファイルを people.json.bak に写す（1 世代前）
#      Pi（Linux）では、ファイルを持ち主だけが読める権限（0600）にする（顔のデータを含むため）
#   3. 保存に失敗したら、メモリの中の登録も元に戻す（ファイルと食い違わない）。StoreSaveError
#   4. 書き込みは 1 人ずつ: 保存の間だけ people.json.lock を閉める。さらに、読み込んだあとに
#      ほかのプログラムがファイルを書き換えていたら、上書きせずに断る（StoreConflictError）
#   5. 復旧は人が現物と照らし合わせて行う（python -m body.store restore。docs/data-recovery.md）

import hashlib
import json
import math
import os
import shutil
import sys
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from . import config

LOCK_WAIT_SEC = 3.0   # ほかのプログラムが保存中なら、この秒数まで待つ


class StoreError(Exception):
    """登録データを安全に使えない（読み込めない・検査に通らない）。str(e) は利用者向けの説明"""


class StoreSaveError(StoreError):
    """保存できなかった。メモリの中の登録は元に戻してある"""


class StoreConflictError(StoreSaveError):
    """読み込んだあとに、ほかのプログラムがファイルを書き換えていた。上書きしなかった"""


class Person:
    def __init__(self, name, hanger, shoulder_cm, face):
        self.name = name                # 名前
        self.hanger = hanger            # ハンガー番号
        self.shoulder_cm = shoulder_cm  # 肩幅(cm)。伸縮ハンガー以外は None でもよい
        self.face = face                # 画像処理から預かった顔（中身は見ない）


# ---- 検査 ----

def is_number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def check_row(row, hanger_count, width_hangers, where="登録"):
    """1 人分を検査する。問題があれば説明の文字列、なければ None"""
    if not isinstance(row, dict):
        return f"{where}: 形が正しくありません（{type(row).__name__}）"
    name = row.get("name")
    if not isinstance(name, str) or not name.strip():
        return f"{where}: 名前がありません"
    hanger = row.get("hanger")
    if not isinstance(hanger, int) or isinstance(hanger, bool):
        return f"{where}（{name}）: ハンガー番号が整数ではありません（{hanger!r}）"
    if not 1 <= hanger <= hanger_count:
        return f"{where}（{name}）: ハンガー番号 {hanger} は 1〜{hanger_count} の外です"
    cm = row.get("shoulder_cm")
    if cm is None:
        if hanger in width_hangers:
            return f"{where}（{name}）: ハンガー {hanger} 番は伸縮ハンガーなので、肩幅が必要です"
    elif not is_number(cm):
        return f"{where}（{name}）: 肩幅が数ではありません（{cm!r}）"
    elif not math.isfinite(cm):
        return f"{where}（{name}）: 肩幅が有限の数ではありません（{cm!r}）"
    elif not config.SHOULDER_MIN_CM <= cm <= config.SHOULDER_MAX_CM:
        return (f"{where}（{name}）: 肩幅 {cm} cm は {config.SHOULDER_MIN_CM:g}〜"
                f"{config.SHOULDER_MAX_CM:g} cm の外です")
    face = row.get("face")
    if face is not None and not isinstance(face, (dict, list)):
        # 顔の中身の検査（モデルの違いなど）は画像処理が行う。ここでは形だけ（PROTOCOL.md）
        return f"{where}（{name}）: 顔のデータの形が正しくありません（{type(face).__name__}）"
    return None


def validate_data(data, hanger_count, width_hangers):
    """people.json の中身全体を検査する。問題の一覧（空なら正常）"""
    if not isinstance(data, dict) or not isinstance(data.get("people"), list):
        return ['全体の形が正しくありません（{"people": [...]} ではありません）']
    problems = []
    names, hangers = set(), set()
    for i, row in enumerate(data["people"], start=1):
        problem = check_row(row, hanger_count, width_hangers, where=f"{i} 件目")
        if problem:
            problems.append(problem)
            continue
        if row["name"] in names:
            problems.append(f"{i} 件目: 名前「{row['name']}」が重複しています")
        if row["hanger"] in hangers:
            problems.append(f"{i} 件目: ハンガー {row['hanger']} 番が重複しています")
        names.add(row["name"])
        hangers.add(row["hanger"])
    return problems


def parse_text(text, hanger_count, width_hangers):
    """people.json の文字列を読み、検査する。(データ, 問題の一覧)"""
    if not text.strip():
        return None, ["ファイルが空です"]
    try:
        data = json.loads(text)
    except ValueError as e:
        return None, [f"JSON として読めません（{e}）"]
    return data, validate_data(data, hanger_count, width_hangers)


def digest(path):
    """ファイルの中身の指紋。ファイルがなければ None"""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return None


def private_file(path):
    """Pi（Linux）では、持ち主だけが読み書きできる権限にする（Windows では何もしない）"""
    if os.name != "nt":
        os.chmod(path, 0o600)


@contextmanager
def file_lock(lock_path, wait_sec=None):
    """保存の間だけ閉めるロック。ほかのプログラムが閉めていれば wait_sec（既定 LOCK_WAIT_SEC）まで待ち、
    だめなら StoreSaveError"""
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.monotonic() + (LOCK_WAIT_SEC if wait_sec is None else wait_sec)
    try:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise StoreSaveError("ほかのプログラムが登録データを保存中です。少し待ってからやり直してください")
                time.sleep(0.05)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def write_atomic(path, text):
    """一時ファイルに書いて fsync し、os.replace で置き換える"""
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    private_file(tmp)
    os.replace(tmp, path)   # 書き込み途中で電源が切れても元のファイルが壊れない
    if os.name != "nt":
        # 置き換えたこと自体もディスクに書く（フォルダの fsync。Linux のみ）
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


class Store:
    def __init__(self, path, hanger_count, width_hangers=None):
        """登録データを読み込む。安全に使えなければ StoreError（空のデータとして始めない）"""
        self.path = Path(path)
        self.hanger_count = hanger_count
        self.width_hangers = tuple(config.WIDTH_HANGERS if width_hangers is None else width_hangers)
        self.people = {}   # {名前: Person}
        self.bak_path = self.path.with_name(self.path.name + ".bak")
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        self._disk = None  # 最後に読んだ・書いたファイルの指紋（ほかのプログラムの書き換えを見つけるため）
        if self.path.exists():
            self.load()
        elif self.bak_path.exists():
            raise StoreError(
                f"{self.path.name} がありませんが、1 つ前の保存（{self.bak_path.name}）があります。"
                "ファイルが消えた可能性があるので、空のデータでは始めません。"
                "docs/data-recovery.md の手順で、現物と照らし合わせて戻してください")

    # ---- 保存と読み込み ----

    def load(self):
        raw = self.path.read_bytes()
        try:
            text = raw.decode("utf-8")
            data, problems = parse_text(text, self.hanger_count, self.width_hangers)
        except UnicodeDecodeError as e:
            data, problems = None, [f"文字コードが UTF-8 ではありません（{e}）"]
        if problems:
            kept = self._keep_broken_copy(raw)
            raise StoreError(
                "登録データ（" + self.path.name + "）に問題があるので、起動を止めました:\n    "
                + "\n    ".join(problems[:10])
                + (f"\n    ほか {len(problems) - 10} 件" if len(problems) > 10 else "")
                + f"\n  元のファイルはそのまま残し、写しを {kept.name} に退避しました。"
                + "\n  docs/data-recovery.md の手順で、現物と照らし合わせて直してください")
        people = {}
        for row in data["people"]:
            p = Person(row["name"], row["hanger"], row.get("shoulder_cm"), row.get("face"))
            people[p.name] = p
        self.people = people
        self._disk = hashlib.sha256(raw).hexdigest()

    def _keep_broken_copy(self, raw):
        """壊れたファイルの写しを残す（元のファイルは変えない）"""
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        kept = self.path.with_name(f"{self.path.name}.broken-{stamp}")
        kept.write_bytes(raw)
        private_file(kept)
        return kept

    def to_text(self, people=None):
        people = self.people if people is None else people
        rows = [
            {"name": p.name, "hanger": p.hanger, "shoulder_cm": p.shoulder_cm, "face": p.face}
            for p in sorted(people.values(), key=lambda p: p.hanger)
        ]
        return json.dumps({"people": rows}, ensure_ascii=False, indent=1, allow_nan=False)

    def save(self, people=None):
        """people（省略すると今の登録）をファイルに保存する。失敗したら StoreSaveError（ファイルは元のまま）"""
        people = self.people if people is None else people
        try:
            text = self.to_text(people)
        except ValueError as e:   # NaN など
            raise StoreSaveError(f"保存できない値が入っています（{e}）")
        problems = validate_data(json.loads(text), self.hanger_count, self.width_hangers)
        if problems:
            raise StoreSaveError("保存しようとした登録に問題があります: " + " / ".join(problems))
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with file_lock(self.lock_path):
                if digest(self.path) != self._disk:
                    raise StoreConflictError(
                        "読み込んだあとに、ほかのプログラムが登録データを書き換えました。"
                        "上書きしないで止めました。いったん終了して、起動し直してください")
                if self.path.exists():
                    shutil.copyfile(self.path, self.bak_path)   # 1 世代前を残す
                    private_file(self.bak_path)
                write_atomic(self.path, text)
                self._disk = digest(self.path)
        except StoreSaveError:
            raise
        except OSError as e:
            raise StoreSaveError(f"登録データを保存できませんでした（{e}）")

    def _commit(self, people):
        """新しい登録を保存できたときだけ、メモリにも反映する（失敗したら元のまま）"""
        self.save(people)
        self.people = people

    # ---- ハンガー番号 ----

    def used(self):
        return {p.hanger for p in self.people.values()}

    def free_count(self):
        return self.hanger_count - len(self.people)

    def first_free(self):
        """空いている一番小さい番号。満杯なら None"""
        used = self.used()
        for n in range(1, self.hanger_count + 1):
            if n not in used:
                return n
        return None

    # ---- 登録・削除・検索 ----

    def register(self, name, shoulder_cm, face):
        """登録して保存する。満杯なら None。保存できなければ StoreSaveError（登録はしていない）"""
        n = self.first_free()
        if n is None:
            return None
        p = Person(name, n, shoulder_cm, face)
        people = dict(self.people)
        people[name] = p
        self._commit(people)
        return p

    def remove(self, name):
        """登録を消して保存する。いなければ None。保存できなければ StoreSaveError（消していない）"""
        if name not in self.people:
            return None
        people = dict(self.people)
        p = people.pop(name)
        self._commit(people)
        return p

    def find(self, name):
        return self.people.get(name)

    def faces(self):
        """画像処理に渡す {名前: 顔}"""
        return {p.name: p.face for p in self.people.values() if p.face is not None}

    def show(self):
        if not self.people:
            print("  登録: なし")
            return
        for p in sorted(self.people.values(), key=lambda p: p.hanger):
            cm = "未測定" if p.shoulder_cm is None else f"{p.shoulder_cm} cm"
            print(f"  ハンガー {p.hanger:>2}: {p.name}（肩幅 {cm}）")
        print(f"  空き: {self.free_count()} / {self.hanger_count}")


# ---- 点検と復旧（python -m body.store ...）----

def cmd_check(path):
    """ファイルを検査して結果を表示する（何も書き換えない）"""
    path = Path(path)
    if not path.exists():
        print(f"{path} はありません")
        return 1
    try:
        text = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as e:
        print(f"NG: 文字コードが UTF-8 ではありません（{e}）")
        return 1
    data, problems = parse_text(text, config.HANGER_COUNT, config.WIDTH_HANGERS)
    if problems:
        print("NG:")
        for p in problems:
            print("  ", p)
        return 1
    print(f"OK: {len(data['people'])} 人")
    for row in sorted(data["people"], key=lambda r: r["hanger"]):
        print(f"   ハンガー {row['hanger']:>2}: {row['name']}")
    return 0


def cmd_restore(path, ask=input):
    """1 つ前の保存（.bak）から、現物と照らし合わせて 1 人ずつ戻す

    戻すのは「その人の服が、そのハンガーに実際に掛かっている」と確かめた人だけ。
    消した人（服を返した人）が、古い保存から勝手に戻らないようにするため。
    今のファイルは消さず、people.json.replaced-日時 に写してから書き換える。
    """
    path = Path(path)
    bak = path.with_name(path.name + ".bak")
    if not bak.exists():
        print(f"{bak.name} がありません。戻せる保存がありません")
        return 1
    data, problems = parse_text(bak.read_bytes().decode("utf-8", "replace"),
                                config.HANGER_COUNT, config.WIDTH_HANGERS)
    if problems:
        print(f"{bak.name} にも問題があります。自動では戻せません:")
        for p in problems:
            print("  ", p)
        return 1
    print(f"{bak.name} には {len(data['people'])} 人の登録があります。")
    print("ハンガーを 1 本ずつ目で確かめ、その人の服が実際に掛かっているときだけ yes と答えてください。")
    print("（返した服・分からないものは yes 以外。その人は戻しません）")
    keep = []
    for row in sorted(data["people"], key=lambda r: r["hanger"]):
        answer = ask(f"  ハンガー {row['hanger']} 番に {row['name']} さんの服がありますか？ ").strip().lower()
        if answer == "yes":
            keep.append(row)
    print(f"戻す登録: {len(keep)} 人（{', '.join(r['name'] for r in keep) or 'なし'}）")
    if ask("この内容で登録データを書き直しますか？ yes / no: ").strip().lower() != "yes":
        print("やめました（何も書き換えていません）")
        return 1
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        saved = path.with_name(f"{path.name}.replaced-{stamp}")
        shutil.copyfile(path, saved)
        private_file(saved)
        print(f"今のファイルは {saved.name} に写しました")
    text = json.dumps({"people": keep}, ensure_ascii=False, indent=1, allow_nan=False)
    with file_lock(path.with_name(path.name + ".lock")):
        write_atomic(path, text)
    print(f"{path.name} を書き直しました。起動して list で確かめてください")
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    usage = ("使い方:\n"
             "  python -m body.store check [ファイル]   登録データを検査する（書き換えない）\n"
             "  python -m body.store restore            1 つ前の保存から、現物と照らし合わせて戻す")
    if not argv or argv[0] not in ("check", "restore"):
        print(usage)
        return 2
    target = argv[1] if len(argv) > 1 else config.DATA_FILE
    if argv[0] == "check":
        return cmd_check(target)
    return cmd_restore(target)


if __name__ == "__main__":
    sys.exit(main())
