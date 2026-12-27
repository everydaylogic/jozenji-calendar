"""サイトごとの取得処理。

各関数は (前回のデータ, ctx) を受け取り、
  {"events": [...], "message": "...", "extra": {文書に足すフィールド}}
を返す。取得に失敗したら例外を出す（run.py が前回のデータを残す）。

events の形（Claude版のアーティファクトのデータと同じ）:
  {title, date_start, date_end（1日だけなら ""）, time, venue, url, note, ...目印}
"""
from __future__ import annotations

import io
import json
import logging
import re
import time
import unicodedata
import urllib.robotparser
from datetime import date, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

import clinic_pdf
import mitsukoshi_pdf
from dates import parse_date
from llm import extract_events, html_to_text

log = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parent.parent
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/130.0 Safari/537.36 jozenji-calendar")


# ---------------------------------------------------------------- 共通
class Ctx:
    def __init__(self, today: date, ollama: dict):
        self.today = today
        self.month_start = today.replace(day=1)
        self.ollama = ollama
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA, "Accept-Language": "ja,en;q=0.8"})
        self._last = 0.0

    def get(self, url: str, **kw) -> requests.Response:
        wait = 2.0 - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        r = self.s.get(url, timeout=kw.pop("timeout", 40), **kw)
        self._last = time.time()
        r.raise_for_status()
        if not r.encoding or r.encoding.lower() == "iso-8859-1":
            r.encoding = r.apparent_encoding
        return r

    def months(self, n: int):
        y, m = self.today.year, self.today.month
        for _ in range(n):
            yield y, m
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)


_CIRCLED = {chr(0x2460 + i): f"\uE000{i}\uE001" for i in range(20)}


def nf(s: str) -> str:
    """全角英数を半角に揃える（①②…はそのまま残す）。"""
    s = "".join(_CIRCLED.get(ch, ch) for ch in (s or ""))
    s = unicodedata.normalize("NFKC", s)
    s = re.sub("\uE000(\\d+)\uE001", lambda m: chr(0x2460 + int(m.group(1))), s)
    return s.strip()


def join_ja(s: str) -> str:
    """改行由来の空白を、日本語どうしの間では詰める。"""
    s = re.sub(r"\s+", " ", s or "").strip()
    return re.sub(r"(?<=[^\x00-\x7f])\s(?=[^\x00-\x7f])", "", s)


def key(s: str) -> str:
    return re.sub(r"[\s\W_]+", "", nf(s).lower())


def end_of(e: dict) -> str:
    return e.get("date_end") or e["date_start"]


def _head(k: str) -> str:
    """名前の先頭6文字。どの催しにも付く「SENDAI」「仙台」は外して比べる（長い会期の催しが、別の「SENDAI○○」を消さないように）。"""
    r = re.sub(r"^(?:sendai|仙台)", "", k)
    return (r if len(r) >= 4 else k)[:6]


def same_event(a: dict, b: dict) -> bool:
    """会期が重なり、名前が似ていれば同じ催し。"""
    if end_of(a) < b["date_start"] or end_of(b) < a["date_start"]:
        return False
    ka, kb = key(a["title"]), key(b["title"])
    if not ka or not kb:
        return False
    if _head(ka) in kb or _head(kb) in ka:
        return True
    return SequenceMatcher(None, ka, kb).ratio() >= 0.6


# 題名に付いてくるページの見出しや店名（例「開催概要|サロン・デュ・ショコラ 2027」「【開催概要】○○展」「○○展 | 仙台三越」）
_TITLE_LABEL = re.compile(r"^(?:開催|イベント|催事|催物|展示)?(?:概要|情報|案内|ご案内|詳細|お知らせ)$|^(?:イベント|催事|催物)$|^(?:仙台)?三越$")


def clean_title(t: str) -> str:
    t = re.sub(r"^\s*[【\[［]([^】\]］]{1,12})[】\]］]\s*",
               lambda m: "" if _TITLE_LABEL.match(m.group(1).strip()) else m.group(0), t or "")
    parts = [p.strip() for p in re.split(r"\s*[|｜]\s*", t) if p.strip()]
    kept = [p for p in parts if not _TITLE_LABEL.match(p)]
    return " ".join(kept or parts)


_MD = re.compile(r"(\d{1,2})\s*[/月]\s*(\d{1,2})(?!\d)\s*日?")
_HMR = re.compile(r"\d{1,2}:\d{2}\s*[〜~～\-－]\s*\d{1,2}:\d{2}")


def split_listed_days(e: dict) -> list[dict]:
    """会期が3日以上で、time に開催日が飛び飛びに書かれている催し
    （例「アカペラコンサート：12/12（土）、12/13（日）；ダンスイベント：12/19（土）、12/20（日）」）を、
    続いている日ごとの催しに分ける。書かれた日がすべて会期の中にあり、初日を含むときだけ分ける。"""
    try:
        ds, de = date.fromisoformat(e["date_start"]), date.fromisoformat(end_of(e))
    except (KeyError, ValueError):
        return [e]
    span = (de - ds).days + 1
    text = nf(e.get("time") or "")
    if span < 3 or e.get("day_times") or not text:
        return [e]
    found = set()
    for m in _MD.finditer(text):
        mo, d = int(m.group(1)), int(m.group(2))
        for y in {ds.year, de.year}:
            try:
                x = date(y, mo, d)
            except ValueError:
                continue
            if ds <= x <= de:
                found.add(x)
                break
        else:
            return [e]                      # 会期の外の日付があれば、読み違いを避けて分けない
    if len(found) < 2 or ds not in found or len(found) >= span:
        return [e]
    days = sorted(found)
    runs, cur = [], [days[0]]
    for x in days[1:]:
        if (x - cur[-1]).days == 1:
            cur.append(x)
        else:
            runs.append(cur)
            cur = [x]
    runs.append(cur)
    segs = [g.strip() for g in re.split(r"[;；]|\s{2,}", text) if g.strip()]
    out = []
    for run in runs:
        seg = next((g for g in segs if any(
            (int(m.group(1)), int(m.group(2))) == (run[0].month, run[0].day) for m in _MD.finditer(g))), "")
        m0 = _MD.search(seg)
        label = re.sub(r"[\s:：、,]+$", "", seg[:m0.start()]).strip() if m0 else ""
        if re.search(r"\d", label):
            label = ""
        tm = _HMR.search(seg) or (_HMR.search(text) if len(_HMR.findall(text)) == 1 else None)
        out.append({**e, "title": f"{e['title']}（{label}）" if label else e["title"],
                    "date_start": run[0].isoformat(),
                    "date_end": run[-1].isoformat() if len(run) > 1 else "",
                    "time": tm.group(0) if tm else ""})
    return out


def from_llm(ev: dict, **extra) -> dict:
    out = {"title": re.sub(r"^[●○◆◇■□・★☆\s]+", "", nf(ev["title"])), "date_start": ev["date_start"],
           "date_end": ev.get("date_end") or "", "time": ev.get("time") or "",
           "venue": ev.get("venue") or "", "url": ev.get("url") or "",
           "note": ev.get("note") or ""}
    out.update(extra)
    return out


def llm_events(ctx: Ctx, text: str, *, page_url: str, sid: str, name: str, venue: str,
               hint: str, year=None, month=None) -> list[dict]:
    src = {"id": sid, "name": name, "venue": venue, "hint": hint}
    return extract_events(text, page_url=page_url, src=src, ocfg=ctx.ollama,
                          today=ctx.today, page_year=year, page_month=month)


def pdf_text(data: bytes) -> str:
    import pdfplumber
    with pdfplumber.open(io.BytesIO(data)) as doc:
        return "\n".join((p.extract_text() or "") for p in doc.pages)


# ---------------------------------------------------------------- Rensa
RENSA_HINT = ("仙台のライブハウスの月間スケジュール。日付は「01 Sun」のように日と曜日だけが書かれている。"
              "「Ｐｒｉｖａｔｅ」とだけ書かれた日はイベントではないので出力しない。"
              "出演者名とツアー名の両方があれば title は「出演者 / ツアー名」にする。"
              "time は OPEN/START の時刻（例 18:00 / 18:30）、note は「INFO 主催者名」。")


def parse_rensa(html: str, base: str) -> list[dict]:
    """月別スケジュールのHTMLを読む。各日のブロックに schedule20261203 のような完全な日付がある。"""
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for prim in soup.select("div.monthly_schedule_primaly"):
        a = prim.select_one(".schedule_date a[name^=schedule]")
        m = re.match(r"schedule(\d{4})(\d{2})(\d{2})$", (a.get("name") if a else "") or "")
        if not m:
            continue
        ds = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
        artist = nf(prim.select_one(".schedule_artist").get_text(" ", strip=True)) if prim.select_one(".schedule_artist") else ""
        sec = prim.find_next_sibling("div")
        sec = sec if sec is not None and "monthly_schedule_secondary" in (sec.get("class") or []) else None
        title2, open_start, info, link = "", "", "", ""
        if sec is not None:
            h2 = sec.select_one("h2")
            title2 = nf(h2.get_text(" ", strip=True)) if h2 else ""
            for li in sec.select("li"):
                t = nf(li.get_text(" ", strip=True))
                if t.upper().startswith("OPEN"):
                    open_start = re.sub(r"^OPEN\s*/\s*START\s*", "", t, flags=re.I)
                elif t.upper().startswith("INFO"):
                    info = re.sub(r"^INFO\s*", "", t, flags=re.I)
        la = prim.select_one('a[href*="schedule_more"]') or (sec.select_one('a[href*="schedule_more"]') if sec is not None else None)
        if la:
            link = urljoin(base, la["href"])
        if not artist or re.fullmatch(r"(?i)private|ｐｒｉｖａｔｅ", artist) or (artist.lower() == "private"):
            continue
        if title2 and key(artist) not in key(title2):
            title = f"{artist} / {title2}"
        else:
            title = title2 or artist
        out.append({"title": title, "date_start": ds, "date_end": "",
                    "time": open_start.replace("  ", " "), "venue": "Rensa",
                    "url": link or base, "note": f"INFO {info}" if info else ""})
    return out


def rensa(prev: dict, ctx: Ctx) -> dict:
    rp = urllib.robotparser.RobotFileParser()
    try:
        r = ctx.s.get("http://www.rensa.jp/robots.txt", timeout=20)
        rp.parse(r.text.splitlines() if r.status_code == 200 else [])
    except requests.RequestException as e:
        raise RuntimeError(f"Rensa のサイトに接続できませんでした（{type(e).__name__}）")
    if not rp.can_fetch(UA, "http://www.rensa.jp/schedule/"):
        raise RuntimeError("サイトの robots.txt で自動取得が禁止されています")
    events = []
    for y, m in ctx.months(3):
        url = f"http://www.rensa.jp/schedule/?index={y}%2F{m:02d}"
        got = parse_rensa(ctx.get(url).text, url)
        log.info("rensa %d-%02d: %d件", y, m, len(got))
        events += got
    if not events:
        raise RuntimeError("スケジュールを1件も読み取れませんでした（ページの作りが変わった可能性）")
    return {"events": events}


# ---------------------------------------------------------------- 東京エレクトロンホール宮城
HALL = "東京エレクトロンホール宮城"
_UNUSED_HALL_EVENT_HINT = ("県民会館の主催・共催公演一覧。日付は和暦（令和8年=2026年、令和9年=2027年）。"
                   "time は開場・開演の時刻。note は料金や「売り切れ」「発売中」などを40字以内で。"
                   "url は https://miyagi-hall.jp/events/番号/ の詳細リンク。")
_UNUSED_HALL_SCHED_HINT = ("ホールの月間の催事予定表（PDFから取り出した文字）。表の1行が1件で、日付・曜日・催事名・開演時間・"
                   "主催または問い合わせ先が並ぶ。title は催事名（先頭の★は外す）。"
                   "time は開演時刻を「開演17:00」の形で（回が複数なら「①14:30 ②19:00 開演」、関係者のみの催しは"
                   "「13:00（関係者のみ）」）。note は主催または問い合わせ先の名前を短く（URL・メールアドレスは入れない）。"
                   "url は空文字。日付の書かれていない行は出力しない。")


def _cell(c) -> str:
    return join_ja(nf((c or "").replace("\n", " ")))


def parse_hall_schedule(pdf: bytes, year: int, month: int, url: str) -> list[dict]:
    """催事予定表PDFの1ページ目の表を読む（日・曜日・催物名・開演時間・入場方法・問い合わせ先）。"""
    import pdfplumber
    out = []
    with pdfplumber.open(io.BytesIO(pdf)) as doc:
        tables = doc.pages[0].extract_tables()
    for t in tables:
        if not t or "催" not in "".join(t[0][2:3] or [""]):
            continue
        for row in t[1:]:
            row = list(row) + [""] * (7 - len(row))
            day, name, tm, entry, org = _cell(row[0]), _cell(row[2]), _cell(row[3]), _cell(row[4]), _cell(row[5])
            if not day.isdigit() or not name:
                continue
            if re.fullmatch(r"(点\s*検|休\s*館|保\s*守|準\s*備)\s*日", name.replace(" ", "")) or \
                    re.fullmatch(r"点検日|休館日", name.replace(" ", "")):
                continue
            title = name.lstrip("★☆ ").strip()
            tm = tm.replace("：", ":")
            only = entry.startswith("関係者")
            time_s = (f"{tm}（関係者のみ）" if only else f"開演{tm}" if tm and "①" not in tm else
                      f"{tm} 開演" if tm else "")
            out.append({"title": title, "date_start": date(year, month, int(day)).isoformat(),
                        "date_end": "", "time": time_s, "venue": HALL, "url": url,
                        "note": org, "from_schedule": True})
    # 続いた日に同じ催しがあれば1件にまとめる
    merged = []
    for e in out:
        p = merged[-1] if merged else None
        if p and key(p["title"]) == key(e["title"]) and \
                date.fromisoformat(end_of(p)) + timedelta(days=1) == date.fromisoformat(e["date_start"]):
            p.setdefault("day_times", {p["date_start"]: p["time"]})[e["date_start"]] = e["time"]
            p["date_end"] = e["date_start"]
        else:
            merged.append(e)
    for p in merged:   # 時刻の書かれていない日が1つでもあれば、日ごとの時間は出さない
        if "day_times" in p and not all(p["day_times"].values()):
            del p["day_times"]
    return merged


def hall_day_times(time_s: str, ds: str, de: str) -> dict:
    """数日続く公演の「①開場12:45 開演13:30 ②… 1月30日(土)③…」「18:00 / 6日(土)12:30・17:30 / 7日(日)12:00」を
    日ごとの時間 {"2027-01-29": "①開場12:45 開演13:30 ②…", …} に分ける。日付と曜日が1つでも合わなければ {}（推測で出さない）。"""
    if not de or de == ds:
        return {}
    start, end = date.fromisoformat(ds), date.fromisoformat(de)
    s = re.sub(r"\[[^\]]*\]", "", time_s)          # [全4回公演]
    marks = list(re.finditer(r"(?:(\d{1,2})\s*月\s*)?(\d{1,2})\s*日\s*\(([月火水木金土日])[^)]*\)", s))
    if not marks:                                   # 日ごとに書かれていない（展示会など）
        return {}
    segs = [(start, s[:marks[0].start()])]
    cur = start
    for i, m in enumerate(marks):
        d = next((x for n in range((end - start).days + 1) for x in [start + timedelta(days=n)]
                  if x > cur and x.day == int(m.group(2)) and (not m.group(1) or x.month == int(m.group(1)))), None)
        if not d or _WD[d.weekday()] != m.group(3):
            return {}
        cur = d
        segs.append((d, s[m.end():marks[i + 1].start() if i + 1 < len(marks) else len(s)]))
    out = {}
    for d, seg in segs:
        seg = re.sub(r"[①-⑳]", " ", seg)
        # 1回ずつに分ける：「開場…開演…」の組、または「12:30・17:30」のような時刻の並び
        shows = re.findall(r"開場\s*\d{1,2}:\d{2}\s*開演\s*\d{1,2}:\d{2}|開演\s*\d{1,2}:\d{2}|\d{1,2}:\d{2}", seg)
        shows = [re.sub(r"\s*開演\s*", " 開演", re.sub(r"開場\s*", "開場", x)).strip() for x in shows]
        shows = [x if "開演" in x else f"開演{x}" for x in shows]
        if not shows:
            return {}
        out[d.isoformat()] = shows[0] if len(shows) == 1 else " ".join(chr(0x2460 + i) + x for i, x in enumerate(shows))
    return out


def parse_hall_events(html: str, base: str) -> list[dict]:
    """主催・共催公演一覧（イベント情報ページ）を読む。"""
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for info in soup.select(".event-list__info"):
        a = info.select_one(".event-list__info__title a")
        d = info.select_one(".event-list__info__date")
        if not a or not d:
            continue
        dtxt = nf(d.get_text(" ", strip=True))
        ds = parse_date(dtxt)
        if not ds:
            continue
        de = ""
        m = re.match(r"(.*?\d+\s*日[^開]*?)(開場|開演|①|$)", dtxt)
        head = m.group(1) if m else dtxt
        days = [int(x) for x in re.findall(r"(\d{1,2})\s*日", head)]
        later = re.findall(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日", dtxt[len(head):])
        if later:
            y, mo, _ = map(int, ds.split("-"))
            lm, ld = map(int, later[-1])
            try:
                de = date(y + (lm < mo), lm, ld).isoformat()
            except ValueError:
                de = ""
        elif len(days) > 1:
            y, mo, _ = map(int, ds.split("-"))
            mm = re.findall(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日", head)
            last_mo = int(mm[-1][0]) if len(mm) > 1 else mo
            try:
                de = date(y + (last_mo < mo), last_mo, days[-1]).isoformat()
            except ValueError:
                de = ""
        time_s = re.sub(r"\s+", " ", dtxt[len(head):]).strip()
        if not time_s:
            # 展示会などは「開場」「開演」が付かず、日付のすぐ後に「10:00～17:00(最終日は15:00まで)」と続く。
            # 会期の読み方は変えず、時刻が空のときだけ、最初の「HH:MM」から後ろを時刻として使う
            tm = re.search(r"\d{1,2}:\d{2}", head)
            if tm:
                time_s = re.sub(r"\s+", " ", head[tm.start():]).strip().replace("~", "〜")
        status = info.select_one(".event-list__info__status")
        ticket = info.select_one(".event-list__info__ticket")
        note = " ".join(x for x in [nf(status.get_text(" ", strip=True)) if status else "",
                                    nf(ticket.get_text(" ", strip=True))[:30] if ticket else ""] if x)
        out.append({"title": nf(a.get_text(" ", strip=True)), "date_start": ds,
                    "date_end": de if de and de != ds else "", "time": time_s, "venue": HALL,
                    "url": urljoin(base, a["href"]), "note": note[:60]})
        dts = hall_day_times(time_s, ds, de)
        if dts:
            out[-1]["day_times"] = dts
    return out


def miyagi_hall(prev: dict, ctx: Ctx) -> dict:
    notes, ok_a, ok_b = [], False, False
    ev_b = []
    try:
        url = "https://miyagi-hall.jp/event/"
        ev_b = parse_hall_events(ctx.get(url).text, url)
        if not ev_b:
            raise RuntimeError("公演を1件も読み取れませんでした")
        ok_b = True
    except Exception as e:  # noqa: BLE001
        notes.append(f"主催公演の一覧を読めませんでした（{e}）")
        log.warning("miyagi-hall (b): %s", e)

    ev_a, sched_month = [], prev.get("schedule_month", "")
    try:
        top = ctx.get("https://miyagi-hall.jp/").text
        first = re.search(r'href="(https://miyagi-hall\.jp/schedules/\d+/|/schedules/\d+/)"', top)
        if not first:
            raise RuntimeError("トップに催事予定表のリンクがありません")
        url0 = urljoin("https://miyagi-hall.jp/", first.group(1))
        html0 = ctx.get(url0).text
        ids = sorted({int(i) for i in re.findall(r"/schedules/(\d+)/", html0 + top)}, reverse=True)[:4]
        months_done = []
        for sid_ in ids:
            purl = f"https://miyagi-hall.jp/schedules/{sid_}/"
            html = html0 if purl == url0 else ctx.get(purl).text
            tm = re.search(r"<title>\s*(\d{4})年(\d{1,2})月", html)
            if not tm:
                continue
            y, m = int(tm.group(1)), int(tm.group(2))
            if date(y, m, 1) < ctx.month_start:
                continue
            pdf = re.search(r'href="([^"]+/schedules/[^"]+\.pdf)"', html)
            if not pdf:
                continue
            got = parse_hall_schedule(ctx.get(urljoin(purl, pdf.group(1))).content, y, m, purl)
            log.info("miyagi-hall 予定表 %d-%02d: %d件", y, m, len(got))
            ev_a += got
            months_done.append(f"{y}-{m:02d}")
        if not months_done:
            raise RuntimeError("今月以降の予定表が見つかりません")
        sched_month = max(months_done)
        ok_a = True
    except Exception as e:  # noqa: BLE001
        notes.append(f"催事予定表を読めませんでした（{e}）")
        log.warning("miyagi-hall (a): %s", e)
        ev_a = [e for e in prev.get("events", []) if e.get("from_schedule")]

    if not ok_a and not ok_b:
        raise RuntimeError(" / ".join(notes))
    if not ok_b:
        ev_b = [e for e in prev.get("events", []) if not e.get("from_schedule")]
    events = ev_b + [a for a in ev_a if not any(same_event(a, b) for b in ev_b)]
    return {"events": events, "message": " / ".join(notes), "extra": {"schedule_month": sched_month}}


# ---------------------------------------------------------------- 仙台三越
MK_JSON = "https://www.mitsukoshi.mistore.jp/sendai/rss/site/events.json?ded=1"
MK_PAGE = "https://www.mitsukoshi.mistore.jp/sendai/event_calendar.html"
MK_PDF = ("https://www.mitsukoshi.mistore.jp/content/dam/isetan_mitsukoshi/site/sendai/"
          "event_calendar/event_calendar/sendai_event.pdf")
MK_VENUE = "仙台三越 本館7階 ホール"


def _mk_filter(items: list[dict]) -> list[dict]:
    picked = []
    for e in items:
        if e.get("datePattern") == "from":
            continue
        cats = {nf(t.get("title")) for t in e.get("categoryTag") or []}
        where = " ".join([nf(e.get("location"))] + [nf(t.get("title")) for t in e.get("floorTag") or []])
        if "催物場" in cats or any(p in where for p in ("ホール", "催物場", "催事場")):
            picked.append(e)
    paths = [e.get("path", "") for e in picked]
    return [e for e in picked if not any(p and e.get("path", "").startswith(p + "/") for p in paths)]


def mitsukoshi(prev: dict, ctx: Ctx) -> dict:
    notes = []
    ev_a, ok_a = [], False
    try:
        data = ctx.get(MK_JSON, headers={"Referer": MK_PAGE, "Accept": "application/json"}).json()
        for e in _mk_filter(data):
            ds, de = parse_date(e.get("dateFrom")), parse_date(e.get("dateTo"))
            if not ds:
                continue
            t = (e.get("dateTo") or "")[11:16]
            ev_a.append({"title": clean_title(nf(e.get("navTitle"))), "date_start": ds,
                         "date_end": de if de and de != ds else "",
                         "time": (f"最終日は{t}まで" if de != ds else f"{t}まで") if t else "",
                         "venue": nf(e.get("location")) or MK_VENUE,
                         "url": "https://www.mitsukoshi.mistore.jp" + e.get("path", "") + ".html",
                         "note": ""})
        ok_a = True
    except Exception as e:  # noqa: BLE001
        notes.append(f"イベント一覧を読めませんでした（{type(e).__name__}）")
        log.warning("mitsukoshi (a): %s", e)

    manual_prev = [e for e in prev.get("events", []) if e.get("manual")]
    manual_month = prev.get("manual_month", "")
    ev_b, ok_b = None, False
    try:
        # 月末が近づくと、今月のページの後ろに翌月のページが足される。月の古い順に、前の月から続く形で読む
        pages = mitsukoshi_pdf.parse_all(ctx.get(MK_PDF, headers={"Referer": MK_PAGE}).content, ctx.today)
        cur_prev = manual_prev
        for res in pages:
            mon = res["month"]
            ev_b = []
            for p in res["events"]:
                note = f"催物ご案内（{int(mon[5:])}月）より"
                if p["to_month_end"]:
                    note += "。翌月以降の会期は翌月の案内で確認"
                ev_b.append({"title": p["title"], "date_start": p["date_start"], "date_end": p["date_end"],
                             "time": "", "venue": MK_VENUE, "url": MK_PAGE, "note": note,
                             "manual": True, "pdf_month": mon})
            # 前月から続く催事は1件にまとめる
            first_day = f"{mon}-01"
            for e in ev_b:
                if e["date_start"] == first_day:
                    for p in cur_prev:
                        if p.get("pdf_month", "") < mon and same_event(
                                {**p, "date_end": first_day}, {**e, "date_end": first_day}):
                            if not e["date_end"]:          # 1日だけ（その月の1日まで）続く場合も、会期として残す
                                e["date_end"] = e["date_start"]
                            e["date_start"] = p["date_start"]
            keep = [p for p in cur_prev if p.get("pdf_month", "") != mon
                    and not any(same_event(p, e) for e in ev_b)]
            ev_b = keep + ev_b
            cur_prev = ev_b
            manual_month = mon
            log.info("mitsukoshi PDF %s: %d件", mon, len(res["events"]))
        ok_b = True
    except Exception as e:  # noqa: BLE001
        notes.append(f"催物ご案内PDFを読めませんでした（{e}）")
        log.warning("mitsukoshi (b): %s", e)
        ev_b = manual_prev

    if not ok_a and not ok_b:
        raise RuntimeError(" / ".join(notes))
    if not ok_a:
        ev_a = [e for e in prev.get("events", []) if not e.get("manual")]
    events = ev_a + [b for b in ev_b if not any(same_event(b, a) for a in ev_a)]
    return {"events": events, "message": " / ".join(notes), "extra": {"manual_month": manual_month}}


# ---------------------------------------------------------------- 勾当台公園
PARK_URL = "https://www.city.sendai.jp/aoba-koen-somu/aobaku/koen/shokai.html"
HIKAPE_HINT = ("SENDAI光のページェント（定禅寺通のイルミネーション）の公式サイト。出力するのは次の2種類だけ："
               "(1) 光のページェント本体（title「SENDAI光のページェント」、会期、time に点灯時間、venue に点灯区間）、"
               "(2) 関連イベントのうち会場が勾当台公園（ビックテント・仮設広場など）のもの、または点灯式で、日時がはっきりしているもの。"
               "募金・クラウドファンディング・配布・SNS・写真コンクール・クリスマスマーケット（錦町公園）は出力しない。")
KOTODAIPARK_HINT = ("勾当台公園のイベントを紹介する記事の一覧。記事のタイトルに開催日と会場が書かれている。"
                    "会場が勾当台公園または定禅寺通のイベントだけを出力する（ほかの公園・商店街・店の中のものは出さない）。"
                    "毎週・毎月の定例の市（旬の香り市・朝市・夕市など）は出力しない。url は記事のリンク。")


# 定禅寺通りの大きな祭り。公式サイトの「開催日 2027年5月15日（土）・5月16日（日）」のような書き方を、AIを使わずに読む。
# 読み間違いを防ぐため、(1) 例年の月であること、(2) 曜日が書いてあれば暦と合うこと、(3) 今日以降であること、
# (4) 会期が4日以内であること、(5) 近くに「開催・日程・日時」の言葉があること、をすべて満たす日付だけを使う。
FESTIVALS = [
    {"title": "定禅寺ストリートジャズフェスティバル", "months": (9,), "venue": "定禅寺通・勾当台公園ほか",
     "urls": ("https://www.j-streetjazz.com/", "https://www.j-streetjazz.com/about/")},
    {"title": "仙台・青葉まつり", "months": (5,), "venue": "定禅寺通・西公園ほか",
     "urls": ("https://www.aoba-matsuri.com/outline/", "https://www.aoba-matsuri.com/")},
    {"title": "仙台みちのくYOSAKOIまつり", "months": (10,), "venue": "勾当台公園・仙台市中心部ほか",
     "urls": ("https://michinoku-yosakoi.net/overview/", "https://michinoku-yosakoi.net/")},
]
FEST_WARN_DAYS = 75     # 例年の月の何日前になっても日付が読めなければ知らせるか
_WD = "月火水木金土日"
_FEST_RE = re.compile(
    r"(?:(20\d\d)\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*(?:\(\s*([月火水木金土日])[^)]{0,3}\))?"
    r"(?:\s*[・、〜~\-–—]\s*(?:(\d{1,2})\s*月\s*)?(\d{1,2})\s*日\s*(?:\(\s*([月火水木金土日])[^)]{0,3}\))?)?")


def parse_fest_dates(text: str, months: tuple, today: date) -> list[tuple[str, str]]:
    """ページの文から、祭りの会期の候補 (開始, 終了) を返す（条件に合うものだけ）。"""
    t = nf(re.sub(r"\s+", " ", text))
    out = []
    for m in _FEST_RE.finditer(t):
        y0, mo, d1, w1, mo2, d2, w2 = m.groups()
        mo, d1 = int(mo), int(d1)
        if mo not in months:
            continue
        ctx_txt = t[max(0, m.start() - 60): m.end() + 30]
        if not re.search(r"開催|日程|日時|会期", ctx_txt):
            continue
        years = [int(y0)] if y0 else [today.year, today.year + 1]
        for y in years:
            try:
                start = date(y, mo, d1)
                end = start
                if d2:
                    end = date(y, int(mo2 or mo), int(d2))
            except ValueError:
                continue
            if end < start or (end - start).days > 3:
                continue
            if w1 and _WD[start.weekday()] != w1:
                continue
            if w2 and _WD[end.weekday()] != w2:
                continue
            if not y0 and not w1:          # 年も曜日も無い日付は、年を決められないので使わない
                continue
            if end < today:
                continue
            out.append((start.isoformat(), end.isoformat() if end != start else ""))
            break
    return out


def festivals(ctx: Ctx) -> tuple[list[dict], list[str], list[str]]:
    """(見つかった祭り, メモ, 知らせること) を返す。"""
    found, notes, problems = [], [], []
    for f in FESTIVALS:
        cands, errs = [], 0
        for u in f["urls"]:
            try:
                cands += parse_fest_dates(BeautifulSoup(ctx.get(u, timeout=30).text, "html.parser").get_text(" "),
                                          f["months"], ctx.today)
            except Exception as e:  # noqa: BLE001
                errs += 1
                log.warning("festival %s %s: %s", f["title"], u, e)
        if cands:
            # 会期（2日以上）として書かれたものを優先し、次に多く書かれているもの、同じなら早いもの
            best = sorted(set(cands), key=lambda c: (c[1] == "", -cands.count(c), c[0]))[0]
            found.append({"title": f["title"], "date_start": best[0], "date_end": best[1], "time": "",
                          "venue": f["venue"], "url": f["urls"][0], "note": "公式サイトの開催日", "big": True,
                          "major": True})
            continue
        if errs == len(f["urls"]):
            notes.append(f"{f['title']}の公式サイトを読めませんでした")
        # 例年の月が近いのに日付が読めないときは知らせる（発表がまだか、サイトの書き方が変わった）
        y = ctx.today.year if ctx.today.month <= f["months"][0] else ctx.today.year + 1
        first = date(y, f["months"][0], 1)
        if 0 <= (first - ctx.today).days <= FEST_WARN_DAYS:
            problems.append(f"{f['title']}の開催日を公式サイト（{f['urls'][0]}）から読み取れませんでした。"
                            f"例年は{f['months'][0]}月です。発表がまだか、サイトの書き方が変わった可能性があります")
    return found, notes, problems


# ---------------------------------------------------------------- 交通規制のある大会と七夕（AIなし）
# 仙台市のページに、開催日・市内の交通規制の時間・交通規制図（PDF）が文で載る。
# 交通規制図の表に「定禅寺通」の行があれば（ハーフマラソン）、その規制車線と時間も添える。
# 女子駅伝の規制図は地図だけで、どの道路のどちら側かは文から読めないので、全体の時間と規制図へのリンクだけにする。
CITY = "https://www.city.sendai.jp"
ROAD_EVENTS = [
    {"key": "half", "title": "仙台国際ハーフマラソン", "months": (5,), "venue": "仙台市内（弘進ゴムアスリートパーク仙台 発着）",
     "pages": lambda y: [f"{CITY}/sports-jigyo/event/{y - 1}.html", f"{CITY}/sports-jigyo/event/{y}.html"],
     "official": "https://www.sendaihalf.com/"},
    {"key": "univ", "title": "全日本大学女子駅伝", "months": (10,), "venue": "仙台市内（弘進ゴムアスリートパーク仙台 発着）",
     "pages": lambda y: [f"{CITY}/sports-jigyo/calendar/morinomiyako{y}.html"],
     "official": None},
    {"key": "queens", "title": "クイーンズ駅伝in宮城", "months": (11,), "venue": "松島〜仙台市内（弘進ゴムアスリートパーク仙台 着）",
     "pages": lambda y: [f"{CITY}/sports-jigyo/calendar/queens{y}.html"],
     "official": None},
]
ROAD_WARN_FROM_DAY = 1   # 例年の月のこの日になっても開催日が読めなければ知らせる
_JDATE = re.compile(r"(?:令和\s*(\d{1,2})|(20\d\d))\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*[（(]\s*([月火水木金土日])")
_KISEI = re.compile(r"(\d{1,2})時(?:(\d{1,2})分)?から(\d{1,2})時(?:(\d{1,2})分)?(頃)?まで(?:交通規制|の?交通規制)")


def _jdate(m) -> date | None:
    reiwa, y4, mo, d, w = m.groups()
    try:
        x = date(int(y4) if y4 else 2018 + int(reiwa), int(mo), int(d))
    except ValueError:
        return None
    return x if _WD[x.weekday()] == w else None


def _pdf_jozenji(pdf: bytes) -> str:
    """交通規制図の表から「定禅寺通」の行を探し、「両側全車線 9:45〜11:55」のように返す。なければ空。"""
    import io
    import pdfplumber
    with pdfplumber.open(io.BytesIO(pdf)) as doc:
        for page in doc.pages:
            for table in page.extract_tables() or []:
                for row in table:
                    cells = [nf(c or "").replace("\n", " ") for c in row]
                    # 地図の文字がまとめて入った大きなセルは除き、表の行（道路名のセルが短い）だけを見る
                    if not any("定禅寺通" in c and len(c) < 80 for c in cells):
                        continue
                    joined = " ".join(cells)
                    tm = re.search(r"(\d{1,2})\s*:\s*(\d{2})\s*(?:→|~|〜|-)\s*(\d{1,2})\s*:\s*(\d{2})", joined)
                    lane = next((c.strip() for c in cells if "車線" in c and len(c) <= 20), "")
                    if tm and lane:   # 規制車線の列がある表だけ（地図の文字を拾わないように）
                        return f"{lane} {int(tm.group(1))}:{tm.group(2)}〜{int(tm.group(3))}:{tm.group(4)}"
    return ""


def parse_road_page(html: str, base: str, title: str, today: date, months: tuple = ()) -> list[dict]:
    """市のページから、この大会の開催（日付・規制時間・規制図）を読む。今日以降のものだけ。"""
    soup = BeautifulSoup(html, "html.parser")
    t = nf(re.sub(r"\s+", " ", soup.get_text(" ")))
    key = re.escape(nf(title)[:6])
    out = []
    for m in _JDATE.finditer(t):
        near = t[max(0, m.start() - 160): m.end() + 120]
        if not re.search(key, near):
            continue
        d = _jdate(m)
        if not d or d < today or (months and d.month not in months):
            continue
        kz = _KISEI.search(t[m.end(): m.end() + 600])
        kisei = {}
        if kz:
            h1, m1, h2, m2, about = kz.groups()
            kisei = {"time": f"{int(h1)}:{int(m1 or 0):02d}〜{int(h2)}:{int(m2 or 0):02d}{'頃' if about else ''}",
                     "area": "市内"}
            a = next((a for a in soup.find_all("a", href=True)
                      if "交通規制" in a.get_text() and a["href"].lower().endswith(".pdf")
                      and (nf(title)[:4] in nf(a.get_text()) or len([x for x in soup.find_all("a", href=True)
                                                                     if "交通規制" in x.get_text()]) == 1)), None)
            if a:
                kisei["url"] = urljoin(base, a["href"])
        out.append({"date": d, "kisei": kisei})
    # 同じ日が何度も出てきたら、規制の情報があるほうを使う
    best = {}
    for o in out:
        if o["date"] not in best or (o["kisei"] and not best[o["date"]]["kisei"]):
            best[o["date"]] = o
    return sorted(best.values(), key=lambda o: o["date"])


def tanabata(today: date) -> dict:
    """仙台七夕まつり（毎年 8/6〜8/8）。終わったら翌年の分。"""
    y = today.year if today <= date(today.year, 8, 8) else today.year + 1
    return {"title": "仙台七夕まつり", "date_start": f"{y}-08-06", "date_end": f"{y}-08-08", "time": "",
            "venue": "一番町・中央通りほか（仙台市中心部）", "url": "https://www.sendaitanabata.com/",
            "note": "毎年8月6日〜8日", "big": True, "major": True}


def road_events(ctx: Ctx) -> tuple[list[dict], list[str], list[str]]:
    found, notes, problems = [tanabata(ctx.today)], [], []
    for r in ROAD_EVENTS:
        cands, pages = [], []
        for y in (ctx.today.year, ctx.today.year + 1):
            for u in r["pages"](y):
                if u in pages:
                    continue
                pages.append(u)
                try:
                    resp = ctx.get(u, timeout=30)
                except requests.HTTPError as e:   # まだページがない年は 404
                    if e.response is None or e.response.status_code != 404:
                        log.warning("road %s %s: %s", r["key"], u, e)
                    continue
                except Exception as e:  # noqa: BLE001
                    log.warning("road %s %s: %s", r["key"], u, e)
                    continue
                for c in parse_road_page(resp.text, u, r["title"], ctx.today, r["months"]):
                    c["page"] = u
                    cands.append(c)
        if cands:
            # いちばん近い開催。同じ日なら規制の情報があるもの
            c = sorted(cands, key=lambda c: (c["date"], not c["kisei"]))[0]
            kisei = dict(c["kisei"])
            if kisei.get("url"):
                try:
                    j = _pdf_jozenji(ctx.get(kisei["url"], timeout=60).content)
                    if j:
                        kisei["jozenji"] = j
                except Exception as e:  # noqa: BLE001
                    log.warning("road %s pdf: %s", r["key"], e)
            ev = {"title": r["title"], "date_start": c["date"].isoformat(), "date_end": "", "time": "",
                  "venue": r["venue"], "url": c["page"], "note": "仙台市の大会案内", "big": True, "major": True}
            if kisei:
                ev["kisei"] = kisei
            found.append(ev)
            continue
        y = ctx.today.year if ctx.today.month <= r["months"][0] else ctx.today.year + 1
        if ctx.today >= date(y, r["months"][0], ROAD_WARN_FROM_DAY) and ctx.today.month == r["months"][0]:
            problems.append(f"{r['title']}の開催日を仙台市のページ（{r['pages'](y)[-1]}）から読み取れませんでした。"
                            f"例年は{r['months'][0]}月です。ページがまだないか、書き方が変わった可能性があります")
    return found, notes, problems


# 光のページェント本体。公式サイトの概要ページの「開催期間」「点灯時間」「点灯区間」を、AIを使わずに読む。
# 点灯時間は曜日や日で違う（例「日~木 /18:00~21:00 金・土 /18:00~22:00 ※12月24日(木)/18:00~22:00」）ので、日ごとの時間も持たせる。
HIKAPE_URL = "https://sendaihikape.jp/overview/"
_DASH = "[~〜～\\-－–—]"


def _wd_set(label: str) -> set[int]:
    """「日~木」「金・土」「月曜日~木曜日」を曜日の番号（月=0）の集合にする。読めなければ空。"""
    s = re.sub(r"曜日?", "", label).replace("平日", "月~金")
    out: set[int] = set()
    for part in re.split(r"[・、,]", s):
        m = re.fullmatch(rf"\s*([月火水木金土日])\s*(?:{_DASH}\s*([月火水木金土日]))?\s*", part)
        if not m:
            return set()
        a = _WD.index(m.group(1))
        b = _WD.index(m.group(2)) if m.group(2) else a
        while True:
            out.add(a)
            if a == b:
                break
            a = (a + 1) % 7
    return out


def _hours_by_day(hours: str, start: date, end: date) -> tuple[list[str], dict]:
    """「日~木 18:00~21:00 金・土 18:00~22:00 ※12月24日 18:00~22:00」を、まとめの文と日ごとの時間に分ける。"""
    rules, special, summary, prev_end = [], {}, [], 0
    for r in re.finditer(rf"(\d{{1,2}}:\d{{2}})\s*{_DASH}\s*(\d{{1,2}}:\d{{2}})", hours):
        rng = f"{r.group(1)}〜{r.group(2)}"
        label = re.sub(r"^[\s※/／:：]+|[\s※/／:：]+$", "", hours[prev_end:r.start()])
        prev_end = r.end()
        dm = re.findall(r"(?:(\d{1,2})月)?(\d{1,2})日", label)
        if dm:
            for mo, d in dm:
                for y in sorted({start.year, end.year}):
                    try:
                        x = date(y, int(mo or start.month), int(d))
                    except ValueError:
                        continue
                    if start <= x <= end:
                        special[x] = rng
                        summary.append(f"{x.month}/{x.day} {rng}")
                        break
        elif not label:
            rules.append(({0, 1, 2, 3, 4, 5, 6}, rng))
            summary.append(rng)
        elif _wd_set(label):
            rules.append((_wd_set(label), rng))
            lab = re.sub(_DASH, "〜", re.sub(r"曜日?", "", label)).replace(" ", "")
            summary.append(f"{lab} {rng}")
    day_times = {}
    x = start
    while x <= end:
        tm = special.get(x) or next((rng for wds, rng in rules if x.weekday() in wds), "")
        if tm:
            day_times[x.isoformat()] = tm
        x += timedelta(days=1)
    return summary, day_times


def parse_hikape(text: str, today: date) -> dict | None:
    t = nf(re.sub(r"\s+", " ", text))
    m = re.search(rf"開催期間\s*(\d{{1,2}})月(\d{{1,2}})日\s*\(([月火水木金土日])\)\s*{_DASH}\s*"
                  rf"(?:(\d{{1,2}})月)?(\d{{1,2}})日\s*\(([月火水木金土日])\)", t)
    if not m:
        return None
    mo1, d1, w1, mo2, d2, w2 = m.groups()
    start = end = None
    for y in (today.year, today.year + 1):
        try:
            s0 = date(y, int(mo1), int(d1))
            e0 = date(y + (int(mo2 or mo1) < int(mo1)), int(mo2 or mo1), int(d2))
        except ValueError:
            continue
        if _WD[s0.weekday()] == w1 and _WD[e0.weekday()] == w2 and 0 < (e0 - s0).days <= 45:
            start, end = s0, e0
            break
    if not start or end < today:
        return None
    hm = re.search(r"点灯時間(.*?)(?:点灯区間|$)", t[m.end():m.end() + 500])
    hours = hm.group(1) if hm else ""
    summary, day_times = _hours_by_day(hours, start, end)
    vm = re.search(r"点灯区間\s*([^()]{1,20})\(([^)]{1,80})\)", t[m.end():m.end() + 800])
    if vm:
        inner = re.sub(r"\s*(?:東側|西側|北側|南側)\s*[:：]\s*", "", vm.group(2))
        inner = re.sub(rf"\s*{_DASH}\s*", "〜", inner).strip()
        venue = f"{vm.group(1).strip()}（{inner}）"
    else:
        venue = "定禅寺通"
    return {"title": "SENDAI光のページェント", "date_start": start.isoformat(), "date_end": end.isoformat(),
            "time": "／".join(summary), "venue": venue, "url": HIKAPE_URL,
            "note": "公式サイトの開催期間・点灯時間", "big": True, "major": True, "day_times": day_times}


def _hm(t: str) -> str:
    m = re.match(r"(\d{1,2})時(?:(\d{1,2})分)?", t)
    return f"{int(m.group(1))}:{int(m.group(2) or 0):02d}" if m else ""


def _near_date(text: str, today: date) -> str:
    """年の書かれていない「12月4日(金曜日)」を、曜日が合う年のうち今日にいちばん近い日にする。
    公園の表は今日の前後しか載らない。年明けに去年の12月の表が残っていても、来年の12月と取り違えないようにする。"""
    m = re.search(r"(\d{1,2})月(\d{1,2})日\s*(?:\(\s*([月火水木金土日]))?", text)
    if not m:
        return ""
    cands = []
    for y in (today.year - 1, today.year, today.year + 1):
        try:
            cands.append(date(y, int(m.group(1)), int(m.group(2))))
        except ValueError:
            continue
    fit = [d for d in cands if m.group(3) and _WD[d.weekday()] == m.group(3)] or cands
    return min(fit, key=lambda d: abs((d - today).days)).isoformat() if fit else ""


PARK_PLACE = re.compile(r"勾当台|定禅寺通")   # 市の公園の表から拾う会場
_DAY = r"(\d{1,2})日\s*(?:\([^)]*\))?"
_PARK_SPAN = re.compile(rf"(\d{{1,2}})月{_DAY}\s*(?:{_DASH}|から)\s*(?:(\d{{1,2}})月)?{_DAY}")
BRIGHT_URL = "https://www.sendai-brightnights-story.jp/"


def _park_official(e: dict) -> dict:
    """定禅寺通りの大きな催しは、題名・会場・リンクを決まった書き方にそろえ、大きな祭りとして扱う。"""
    if "brightnights" in key(e["title"]):
        e.update({"title": "SENDAI Bright-Nights STORY", "venue": "定禅寺通", "url": BRIGHT_URL,
                  "note": "市の公園イベント案内の点灯時間", "big": True, "major": True})
    return e


def parse_park(html: str, today: date) -> list[dict]:
    """市の「青葉区管内公園イベント案内」の表（開催日時・会場／イベント名／開催内容）から、勾当台公園と定禅寺通の行を読む。
    表はあるのに当てはまる行が無い月は空のリストを返す。表が無い・形が変わったときは RuntimeError。"""
    soup = BeautifulSoup(html, "html.parser")
    out, tables, unread, header_ok = [], 0, [], False
    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        if not rows or "イベント" not in rows[0].get_text():
            continue
        tables += 1
        first = rows[0].find(["th", "td"])
        header_ok = header_ok or bool(first and "会場" in first.get_text())
        for tr in rows[1:]:
            c = [td.get_text(" ", strip=True) for td in tr.find_all(["th", "td"])]
            if len(c) < 2:
                continue
            when = nf(c[0])
            place = PARK_PLACE.search(when)
            if not place:
                continue
            title = join_ja(nf(c[1]))
            has_year = re.search(r"(?:令和\s*\d{1,2}|20\d\d)\s*年", when)
            ds = parse_date(when, ref=today) if has_year else _near_date(when, today)
            if not ds:
                unread.append(title)
                continue
            span = _PARK_SPAN.search(when)
            if span:
                end_md = (span.group(3) or span.group(1), span.group(4))
            else:
                dm = re.findall(r"(\d{1,2})月(\d{1,2})日", when)
                end_md = dm[-1] if len(dm) > 1 else None
            de = ""
            if end_md:   # 終わりの日は、始まりの日と同じ年（始まりより前の月日なら次の年）
                y0, (mo, d) = int(ds[:4]), map(int, end_md)
                de = next((x for x in (parse_date(f"{y}-{mo}-{d}") or "" for y in (y0, y0 + 1)) if x >= ds), "")
            tm = re.search(r"(\d{1,2}時(?:\d{1,2}分)?)\s*[〜~～\-－]\s*(\d{1,2}時(?:\d{1,2}分)?)", when)
            time_s, day_times = f"{_hm(tm.group(1))}〜{_hm(tm.group(2))}" if tm else "", {}
            if span and de > ds:   # 曜日や日で時間が違うときは、日ごとの時間にする（全部の日が分かるときだけ）
                hours = re.sub(r"\d{1,2}時(?:\d{1,2}分)?", lambda m: _hm(m.group(0)), when[span.end():place.start()])
                d0, d1 = date.fromisoformat(ds), date.fromisoformat(de)
                summary, dts = _hours_by_day(hours, d0, d1)
                if len(set(dts.values())) > 1 and len(dts) == (d1 - d0).days + 1:
                    time_s, day_times = "／".join(summary), dts
            content = nf(c[2]) if len(c) > 2 else ""
            org = re.search(r"主催\s*[:：]\s*(.+)", content)
            org = re.split(r"\s*(?:電話|TEL|tel|☎)", org.group(1))[0].strip() if org else ""
            e = {"title": title, "date_start": ds, "date_end": de if de and de != ds else "", "time": time_s,
                 "venue": when[place.start():].replace(" ", ""), "url": PARK_URL, "note": org}
            if day_times:
                e["day_times"] = day_times
            out.append(_park_official(e))
    if not tables:
        raise RuntimeError("公園イベント案内の表が見つかりません")
    if not out and unread:
        raise RuntimeError(f"公園イベント案内の日付を読み取れません（{unread[0]}）")
    if not out and not header_ok:
        raise RuntimeError("公園イベント案内の表の形が変わりました（会場の列が見つかりません）")
    return out


def kotodai(prev: dict, ctx: Ctx) -> dict:
    notes = []
    prev_ev = prev.get("events", [])
    table = parse_park(ctx.get(PARK_URL).text, ctx.today)   # (a) 失敗したら全体を失敗扱い
    if not table:
        log.info("kotodai (a): 市の公園の表に、勾当台公園・定禅寺通の行はありません")
    big_new, problems = [e for e in table if e.get("big")], []
    table = [e for e in table if not e.get("big")]
    tmin = min((e["date_start"] for e in table), default="9999-12-31")   # ふだんの催しが無い月は、前回のものを残す
    regular = table + [e for e in prev_ev if not e.get("big") and e["date_start"] < tmin]

    hikape = None
    if ctx.today.month in (10, 11, 12):           # (b0) 光のページェント本体（公式サイト・AIなし）
        try:
            hikape = parse_hikape(BeautifulSoup(ctx.get(HIKAPE_URL).text, "html.parser").get_text(" "), ctx.today)
        except Exception as e:  # noqa: BLE001
            log.warning("kotodai (b0): %s", e)
        if hikape:
            big_new.append(hikape)
            # 市の公園の表にも本体が載るが、点灯時間・場所が公式と違う（勾当台公園のスターライトキャッスルの分）ので使わない
            regular = [r for r in regular if "ページェント" not in r["title"]]
        elif ctx.today.month == 11 or (ctx.today.month == 12 and ctx.today.day <= 20):
            problems.append(f"光のページェントの開催期間・点灯時間を公式サイト（{HIKAPE_URL}）から読み取れませんでした。"
                            "市の公園の案内の時間で表示しています（公式と違うことがあります）")
    try:                                           # (d) 定禅寺通りの大きな祭り（公式サイト・AIなし）を先に入れる
        fest, fnotes, fprob = festivals(ctx)
        big_new += fest
        notes += fnotes
        problems += fprob
    except Exception as e:  # noqa: BLE001
        notes.append(f"祭りの公式サイトを読めませんでした（{type(e).__name__}）")
        log.warning("kotodai (d): %s", e)
    try:                                           # (e) 交通規制のある大会（ハーフ・女子駅伝）と七夕
        road, rnotes, rprob = road_events(ctx)
        big_new += road
        notes += rnotes
        problems += rprob
    except Exception as e:  # noqa: BLE001
        notes.append(f"大会・七夕の情報を読めませんでした（{type(e).__name__}）")
        log.warning("kotodai (e): %s", e)
    if ctx.today.month in (10, 11, 12):           # (b) 光のページェント
        try:
            text = ""
            for u in ("https://sendaihikape.jp/overview/", "https://sendaihikape.jp/event/"):
                text += html_to_text(ctx.get(u).text, u) + "\n\n"
            for ev in llm_events(ctx, text, page_url="https://sendaihikape.jp/overview/", sid="kotodai",
                                 name="SENDAI光のページェント", venue="", hint=HIKAPE_HINT):
                t = ev["title"]
                if re.search(r"募金|クラウド|写真|SNS|配布|カウントダウン|マーケット", t):
                    continue
                if hikape and "ページェント" in t and "点灯式" not in t:   # 本体は公式の読み取り（b0）を使う
                    continue
                if "ページェント" not in t and "点灯式" not in t and "勾当台" not in (ev.get("venue") or ""):
                    continue
                span = (date.fromisoformat(ev.get("date_end") or ev["date_start"])
                        - date.fromisoformat(ev["date_start"])).days
                if "ページェント" not in t and span >= 10:      # 期間中ずっとある催しは本体の説明に任せる
                    continue
                big_new.append(from_llm(ev, big=True, note=ev.get("note") or "SENDAI光のページェント関連"))
        except Exception as e:  # noqa: BLE001
            notes.append(f"光のページェントの公式サイトを読めませんでした（{type(e).__name__}）")
            log.warning("kotodai (b): %s", e)
    try:                                           # (c) まとめサイト
        horizon = (ctx.today + timedelta(days=92)).isoformat()
        for u in ("https://www.kotodaipark.com/category/sendai-event/",
                  "https://www.kotodaipark.com/category/sendai-event/page/2/"):
            try:
                text = html_to_text(ctx.get(u, timeout=20).text, u)
            except requests.HTTPError:
                continue
            for ev in llm_events(ctx, text, page_url=u, sid="kotodai", name="勾当台公園イベント情報",
                                 venue="", hint=KOTODAIPARK_HINT):
                where = (ev.get("venue") or "") + ev["title"]
                if not re.search(r"勾当台|定禅寺", where) or re.search(r"旬の香り市|朝市|夕市", ev["title"]):
                    continue
                if ev["date_start"] > horizon:
                    continue
                big_new.append(from_llm(ev, big=True, note="まとめサイトの情報（公式で確認）"))
    except Exception as e:  # noqa: BLE001
        notes.append(f"まとめサイトを読めませんでした（{type(e).__name__}）")
        log.warning("kotodai (c): %s", e)

    big = []
    for e in big_new:
        if any(same_event(e, r) for r in regular) or any(same_event(e, b) for b in big):
            continue
        big.append(e)
    big += [p for p in prev_ev if p.get("big") and not any(same_event(p, b) for b in big)
            and not any(same_event(p, r) for r in regular)]
    return {"events": regular + big, "message": " / ".join(notes), "problems": problems}


# ---------------------------------------------------------------- 一番町健診クリニック
CLINIC_WARN_DAYS = 21   # 年間スケジュールの終わりの何日前から、新年度のPDFが出ていなければ知らせるか


def _clinic_pdf_rank(u: str) -> tuple:
    """PDFのURL（例 calendar_r8_2026.pdf）から新しさの順を作る。西暦、なければ令和の数字で比べる。"""
    years = [int(y) for y in re.findall(r"(20\d\d)", u)]
    reiwa = [int(r) for r in re.findall(r"[_/-]r(\d{1,2})[_.-]", u.lower())]
    return (max(years, default=0), max(reiwa, default=0))


def morisanho(prev: dict, ctx: Ctx) -> dict:
    cal_path = ROOT / "data" / "clinic_calendar.json"
    cal = json.loads(cal_path.read_text(encoding="utf-8")) if cal_path.exists() else {}
    html = ctx.get("https://morisanho.or.jp/").text
    links = [urljoin("https://morisanho.or.jp/", h)
             for h in re.findall(r'href="([^"]*calendar[^"]*\.pdf)"', html, flags=re.I)]
    # 年度の替わり目には新旧のPDFが並ぶことがあるので、いちばん新しいものを使う
    links = sorted(dict.fromkeys(links), key=_clinic_pdf_rank, reverse=True)
    msg, problems = "", []
    if not links:
        msg = "サイト上で年間スケジュールPDFが見つかりませんでした"
        problems.append(msg + "。サイトの作りが変わった可能性があります（今は前に読んだ予定で表示しています）")
    elif links[0] != cal.get("pdf_url") or not cal.get("floors"):
        try:
            new = clinic_pdf.parse(ctx.get(links[0]).content)
            old_end = (cal.get("period") or ["", ""])[1]
            if old_end and new.get("period") and new["period"][1] < old_end:
                raise ValueError(f"前の年度（〜{old_end}）より古い期間（〜{new['period'][1]}）でした")
            cal = {"name": "一番町健診クリニック", "pdf_url": links[0],
                   "page_url": "https://morisanho.or.jp/#schedule", **new}
            cal_path.write_text(json.dumps(cal, ensure_ascii=False), encoding="utf-8")
            msg = f"{new['fiscal_year']}年度の年間スケジュールに更新しました"
        except Exception as e:  # noqa: BLE001
            msg = f"新しい年間スケジュールを読み取れませんでした（{e}）"
            problems.append(f"{msg}。PDF：{links[0]}。表の作りが変わった可能性があります")
    period = cal.get("period") or []
    if period:
        left = (date.fromisoformat(period[1]) - ctx.today).days
        if left < 0:
            problems.append(f"健診の年間スケジュールが {period[1]} で終わっていて、新しい年度の予定がありません。"
                            "画面に健診が出ていません。新しいPDFが出たら自動で読み込みます")
        elif left <= CLINIC_WARN_DAYS:
            problems.append(f"健診の年間スケジュールが {period[1]} で終わります（あと{left}日）。"
                            "新しい年度のPDFがまだサイトにありません。出たら自動で読み込みます")
    return {"events": [], "message": msg, "problems": problems}


SITES = {
    "rensa": (rensa, False),
    "miyagi-hall": (miyagi_hall, False),
    "mitsukoshi": (mitsukoshi, False),
    "kotodai": (kotodai, True),
    "morisanho": (morisanho, False),
}
