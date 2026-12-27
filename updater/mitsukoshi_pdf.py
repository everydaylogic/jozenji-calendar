"""仙台三越「催物ご案内」PDF（月間の帯の表）から、本館7階ホールの催事と会期を読む。

画像として読むのではなく、PDFの中にある「文字の位置」と「区切り線の位置」を使う。
  - 表の上段に日付（1, 2, 3, …）が並ぶ → 各日の列の中心のx座標がわかる
  - 左の見出し列に縦書きで「ホ／ー／ル」 → ホールの行の上下がわかる
  - 行の中は縦線・横線で区切られていて、区切られた1区画が1つの催事
  - 区画の中の文字をつなげたものが催事名、区画の左右の端が会期の初日・最終日
（灰色の入れ替え日は、文字のない区画になるので自然に除かれる）

  python mitsukoshi_pdf.py sendai_event.pdf       # 単体で確認できる
"""
from __future__ import annotations

import io
import re
import sys
import unicodedata
from datetime import date


def _nf(s: str) -> str:
    return unicodedata.normalize("NFKC", s or "")


def parse_all(pdf: bytes | str, today: date | None = None) -> list[dict]:
    """全ページを読む。月末が近づくと、今月のページの後ろに翌月のページが足されることがある。
    表として読めないページは飛ばし、月の古い順に [{"month", "events"}, …] を返す。"""
    import pdfplumber

    today = today or date.today()
    src = io.BytesIO(pdf) if isinstance(pdf, bytes) else pdf
    out, errors = [], []
    with pdfplumber.open(src) as doc:
        for i, page in enumerate(doc.pages):
            try:
                # 太字のために同じ文字を少しずらして重ね書きしていることがあるので、重なった文字は1つにする
                words = page.dedupe_chars(tolerance=2).extract_words(keep_blank_chars=False)
                out.append(_parse_page(words, page.lines, today))
            except ValueError as e:
                errors.append(f"{i + 1}ページ目: {e}")
    if not out:
        raise ValueError(" / ".join(errors) or "ページがありません")
    out.sort(key=lambda r: r["month"])
    return out


def parse(pdf: bytes | str, today: date | None = None) -> dict:
    """1ページ目（今月）だけを読む（前からの呼び方）。"""
    return parse_all(pdf, today)[0]


def _parse_page(words: list, lines: list, today: date) -> dict:

    # --- 日付の見出し（同じ高さに数字が20個以上並んでいる行） ---
    rows: dict[int, list] = {}
    for w in words:
        t = _nf(w["text"])
        if t.isdigit() and 1 <= int(t) <= 31:
            rows.setdefault(round(w["top"] / 15), []).append(w)
    header = max(rows.values(), key=len) if rows else []
    if len(header) < 20:
        raise ValueError("日付の見出し行が見つかりません")
    # 少し高さのずれた「1」も拾う（見出し行の上下20以内で、左端の列にある数字）
    htop = sorted(w["top"] for w in header)[len(header) // 2]
    hx_min = min(w["x0"] for w in header) - 60
    cols = {int(_nf(w["text"])): (w["x0"] + w["x1"]) / 2
            for w in words if _nf(w["text"]).isdigit() and abs(w["top"] - htop) < 20
            and 1 <= int(_nf(w["text"])) <= 31 and w["x0"] >= hx_min}
    days = sorted(cols)
    if days[0] != 1:
        raise ValueError(f"日付の見出しが1日から始まっていません（{days[:3]}）")
    colw = (cols[days[-1]] - cols[days[0]]) / (len(days) - 1)
    grid_left = cols[days[0]] - colw * 0.75
    grid_right = cols[days[-1]] + colw * 0.75

    # --- 対象の月（見出しの左にある「11月」など） ---
    month = None
    for i, w in enumerate(words):
        if _nf(w["text"]) == "月" and w["x0"] < grid_left:
            prev = [v for v in words if v["x1"] <= w["x0"] + 2 and abs(v["top"] - w["top"]) < 8
                    and _nf(v["text"]).isdigit()]
            if prev:
                month = int(_nf(max(prev, key=lambda v: v["x1"])["text"]))
                break
    if not month:
        raise ValueError("対象の月が見つかりません")
    year = today.year + (1 if month < today.month - 6 else 0) - (1 if month > today.month + 6 else 0)

    # --- ホールの行（左の見出し列に縦書きの「ホ」「ー」「ル」） ---
    label = [w for w in words if w["x1"] <= grid_left and _nf(w["text"]) in ("ホ", "ー", "ル", "-")]
    ho = [w for w in label if _nf(w["text"]) == "ホ"]
    if not ho:
        raise ValueError("「ホール」の見出しが見つかりません")
    ho = ho[0]
    lab = [w for w in label if abs(w["x0"] - ho["x0"]) < 6 and 0 <= w["top"] - ho["top"] < 120]
    lab_top, lab_bottom = min(w["top"] for w in lab), max(w["bottom"] for w in lab)
    long_h = [l for l in lines if l["x1"] - l["x0"] > (grid_right - grid_left) * 0.8 and abs(l["top"] - l["bottom"]) < 1]
    row_top = max((l["top"] for l in long_h if l["top"] <= lab_top), default=None)
    row_bottom = min((l["top"] for l in long_h if l["top"] >= lab_bottom), default=None)
    if row_top is None or row_bottom is None:
        raise ValueError("ホールの行の上下の線が見つかりません")

    vlines = [l for l in lines if abs(l["x0"] - l["x1"]) < 1 and l["bottom"] - l["top"] > 5]
    hlines = [l for l in lines if abs(l["top"] - l["bottom"]) < 1 and l["x1"] - l["x0"] > 5]

    def region(w):
        cx, cy = (w["x0"] + w["x1"]) / 2, (w["top"] + w["bottom"]) / 2
        # 左右の区切りは文字の中心から探す（文字が隣の灰色のマスに少しはみ出して印刷されていても、その催しのマスで判断する）
        left = max([grid_left] + [l["x0"] for l in vlines
                                  if l["x0"] <= cx and l["top"] - 1 <= cy <= l["bottom"] + 1])
        right = min([grid_right] + [l["x0"] for l in vlines
                                    if l["x0"] >= cx and l["top"] - 1 <= cy <= l["bottom"] + 1])
        top = max([row_top] + [l["top"] for l in hlines
                               if l["top"] <= w["top"] + 1 and l["x0"] - 1 <= cx <= l["x1"] + 1])
        bottom = min([row_bottom] + [l["top"] for l in hlines
                                     if l["top"] >= w["bottom"] - 1 and l["x0"] - 1 <= cx <= l["x1"] + 1])
        return (round(left), round(top), round(right), round(bottom))

    cells: dict[tuple, list] = {}
    for w in words:
        if w["x0"] >= grid_left - 1 and row_top < (w["top"] + w["bottom"]) / 2 < row_bottom:
            cells.setdefault(region(w), []).append(w)

    # 区切りの縦線がマスの途中からしか引かれていないと、1つのマスの文字が、左右の端の違う2つに分かれてしまう。
    # 上・下と片側の端が同じで重なっているものは同じマスなので、文字が全部おさまる狭い方にまとめる
    merged = True
    while merged:
        merged = False
        for a in sorted(cells, key=lambda k: k[2] - k[0], reverse=True):      # a＝広い方、b＝狭い方
            b = next((k for k in cells if k != a and (k[1], k[3]) == (a[1], a[3]) and a[0] <= k[0] < k[2] <= a[2]
                      and (k[0] == a[0] or k[2] == a[2])
                      and all(k[0] <= (w["x0"] + w["x1"]) / 2 <= k[2] for w in cells[a])), None)
            if b:
                cells[b] += cells.pop(a)
                merged = True
                break

    events = []
    for (left, top, right, bottom), ws in cells.items():
        inside = [d for d in days if left < cols[d] < right]
        if not inside:
            continue
        # 細いマスの縦書き（1文字ずつ縦に並ぶ）は、右の列から、上から下へ読む
        chars_only = all(len(_nf(w["text"]).strip()) == 1 for w in ws)
        tall = max(w["bottom"] for w in ws) - min(w["top"] for w in ws) > 2.5 * max(w["bottom"] - w["top"] for w in ws)
        if chars_only and len(ws) >= 3 and tall:
            ws.sort(key=lambda w: (-round(w["x0"] / 6), w["top"]))
            title = "".join(_nf(w["text"]).strip() for w in ws)
            ds, de = date(year, month, inside[0]), date(year, month, inside[-1])
            events.append({"title": title, "date_start": ds.isoformat(), "date_end": de.isoformat() if de != ds else "",
                           "to_month_end": inside[-1] == days[-1], "_order": (left, top)})
            continue
        ws.sort(key=lambda w: (round(w["top"] / 6), w["x0"]))
        parts, last_top = [], None
        for w in ws:
            t = _nf(w["text"]).strip()
            if not t:
                continue
            if (last_top is not None and abs(w["top"] - last_top) > 6 and parts
                    and (parts[-1][-1].isascii() or t[0].isascii() or t[0] in "〈<（(")):
                parts.append(" ")
            parts.append(t)
            last_top = w["top"]
        title = re.sub(r"\s+", " ", "".join(parts)).strip()
        title = re.sub(r"^20\d\d\s*", "", title)
        if not title:
            continue
        ds, de = date(year, month, inside[0]), date(year, month, inside[-1])
        events.append({"title": title, "date_start": ds.isoformat(),
                       "date_end": de.isoformat() if de != ds else "",
                       "to_month_end": inside[-1] == days[-1],
                       "_order": (left, top)})
    events.sort(key=lambda e: (e["date_start"], e["_order"]))
    for e in events:
        e.pop("_order")
    return {"month": f"{year}-{month:02d}", "events": events}


if __name__ == "__main__":
    import json
    print(json.dumps(parse_all(sys.argv[1]), ensure_ascii=False, indent=1))
