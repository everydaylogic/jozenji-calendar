"""定禅寺通りイベントカレンダー（jozenji-calendar）の更新。GitHub Actions から週1回（または手動で）動かす。

  python updater/run.py                  # 全サイト
  python updater/run.py --only mitsukoshi,morisanho   # 一部だけ（LLMを使わないサイトの確認など）

1. data/sources/<サイト>.json（前回のデータ）を読む
2. 各サイトを取得し、必要なところだけ Ollama のモデルで抜き出す
3. 取れたサイトは書き換え、取れなかったサイトは前回の内容を残す
4. tools/build_events_json.py で公開用の docs/events.json を作る
5. 結果の報告（サイトごとの件数・かかった時間・Claude版との違い）を data/last_run.md に書く
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import llm  # noqa: E402
import sites  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT / "data" / "sources"
JST = dt.timezone(dt.timedelta(hours=9))
PROD_JSON = "https://everydaylogic.github.io/jozenji-display/events.json"
# Claude版と見比べるか。Claude版をやめたら .github/workflows/update.yml の COMPARE_WITH_PROD を "off" にする。
# off のときは、先週の自分の events.json と見比べる（件数が急に減っていないかの見張り）。
COMPARE_WITH_PROD = os.environ.get("COMPARE_WITH_PROD", "on").lower() not in ("off", "0", "false", "no")

log = logging.getLogger("run")


def ollama_cfg() -> dict:
    return {
        "host": os.environ.get("OLLAMA_HOST_URL", "http://127.0.0.1:11434"),
        "model": os.environ.get("OLLAMA_MODEL", "qwen3:8b"),
        "num_ctx": int(os.environ.get("OLLAMA_NUM_CTX", "8192")),
        "chunk_chars": int(os.environ.get("CHUNK_CHARS", "4000")),
        "timeout": 1800,
        "think": False,
    }


def finalize(events: list[dict], prev: list[dict], ctx) -> list[dict]:
    ms = ctx.month_start.isoformat()
    # 飛び飛びの開催日が time に書かれた催しは、続いている日ごとに分ける（会期の帯が開催のない日にかからないように）
    events = [x for e in events for x in sites.split_listed_days(e)]
    seen, out = set(), []
    prev_keys = {(e.get("title"), e.get("date_start")) for e in prev}
    for e in events:
        if not e.get("title") or not e.get("date_start") or sites.end_of(e) < ms:
            continue
        k = (sites.key(e["title"]), e["date_start"])
        if k in seen:
            continue
        seen.add(k)
        e["is_new"] = bool(prev) and (e["title"], e["date_start"]) not in prev_keys \
            and not any(sites.same_event(e, p) for p in prev if p.get("title") and p.get("date_start"))
        out.append(e)
    out.sort(key=lambda e: (e["date_start"], e["title"]))
    return out


PROBLEMS: list[str] = []


def compare(ctx, base: dict, base_name: str, mine_name: str) -> list[str]:
    """base（Claude版 または 先週の自分）と今回の events.json を、今月・来月分でサイトごとに見比べる。"""
    mine = json.loads((ROOT / "docs" / "events.json").read_text(encoding="utf-8"))
    y, m = ctx.today.year, ctx.today.month
    nxt = f"{y + (m == 12)}-{(m % 12) + 1:02d}"
    lim = f"{nxt}-31"
    def pick(d):
        return [e for e in d.get("events", []) if e["start"] <= lim and e["end"] >= ctx.month_start.isoformat()]
    a, b = pick(base), pick(mine)
    lines = [f"今月と来月（〜{nxt}）の分を、{base_name}と比べた結果：", "",
             f"| サイト | {base_name} | {mine_name} | {base_name}にだけある | {mine_name}にだけある |",
             "|---|---|---|---|---|"]
    for sid in sorted({e["s"] for e in a + b}):
        pa = [e for e in a if e["s"] == sid]
        pb = [e for e in b if e["s"] == sid]
        def match(x, ys):
            return any(sites.same_event(
                {"title": x["title"], "date_start": x["start"], "date_end": x["end"]},
                {"title": y_["title"], "date_start": y_["start"], "date_end": y_["end"]}) for y_ in ys)
        only_a = [f'{e["start"][5:]} {e["title"][:24]}' for e in pa if not match(e, pb)]
        only_b = [f'{e["start"][5:]} {e["title"][:24]}' for e in pb if not match(e, pa)]
        if len(pa) >= 3 and len(pb) < len(pa) / 2:
            PROBLEMS.append(f"{sid}：今月・来月の件数が{base_name}の半分未満です（{base_name} {len(pa)} 件／{mine_name} {len(pb)} 件）。"
                            "サイトの作りが変わって、読み取れなくなっている可能性があります")
        lines.append(f"| {sid} | {len(pa)} | {len(pb)} | {'<br>'.join(only_a) or '－'} | {'<br>'.join(only_b) or '－'} |")
    diffs = detail_diffs(a, b, base_name, mine_name)
    lines += ["", f"同じ予定で中身が違うもの（開始の時刻・会期・大きな祭りの扱い・交通規制・日ごとの時間）："]
    lines += [f"- {d}" for d in diffs[:30]] or ["- なし"]
    if len(diffs) > 30:
        lines.append(f"- ほか {len(diffs) - 30} 件")
    return lines


def start_hm(t: str) -> str:
    """time の文から「始まる時刻」を1つ取り出す（画面と同じ考え方：開演・START を優先、「開場 / 開演」の形なら後ろ）。"""
    t = re.sub(r"\d{1,2}:\d{2}\s*まで", "", sites.nf(t or ""))   # 「最終日は18:00まで」は始まりの時刻ではない
    m = re.search(r"(?:開演|START|start|スタート)\s*:?\s*(\d{1,2}):(\d{2})", t)
    if not m:
        m = re.search(r"(\d{1,2}):(\d{2})\s*/\s*(\d{1,2}):(\d{2})", t)
        if m:
            return f"{int(m.group(3))}:{m.group(4)}"
        m = re.search(r"(\d{1,2}):(\d{2})", t)
    return f"{int(m.group(1))}:{m.group(2)}" if m else ""


def detail_diffs(a: list[dict], b: list[dict], an: str, bn: str) -> list[str]:
    """両方にある同じ予定どうしで、中身が違うところを1行ずつ返す（知らせはせず、報告に載せるだけ）。"""
    from difflib import SequenceMatcher
    out = []
    for x in a:
        cand = [y for y in b if y["s"] == x["s"] and sites.same_event(
            {"title": x["title"], "date_start": x["start"], "date_end": x["end"]},
            {"title": y["title"], "date_start": y["start"], "date_end": y["end"]})]
        if not cand:
            continue
        # いちばん似ている相手（同じ開始日、題名の近さ）と比べる。相手から見ても自分がいちばん近いときだけ（取り違え防止）
        def score(p, q):
            return (p["start"] == q["start"], SequenceMatcher(None, sites.key(p["title"]), sites.key(q["title"])).ratio())
        y = max(cand, key=lambda y: score(x, y))
        if max((z for z in a if z["s"] == y["s"]), key=lambda z: score(z, y)) is not x:
            continue
        name = f'{x["s"]} {x["start"][5:]} {x["title"][:20]}'
        # 公開用データは期間の初め（月の1日）で開始日を切りそろえているので、作った日が違うと開始日がずれる。終わりの日だけ比べる
        if x["end"] != y["end"]:
            out.append(f'{name}：会期 {an} {x["start"][5:]}〜{x["end"][5:]}／{bn} {y["start"][5:]}〜{y["end"][5:]}')
        ta, tb = start_hm(x.get("time")), start_hm(y.get("time"))
        if ta != tb and not (x.get("dt") or y.get("dt")):
            out.append(f'{name}：開始 {an} {ta or "なし"}／{bn} {tb or "なし"}')
        if bool(x.get("major")) != bool(y.get("major")):
            out.append(f'{name}：大きな祭りの扱い {an} {"あり" if x.get("major") else "なし"}／{bn} {"あり" if y.get("major") else "なし"}')
        ka, kb = x.get("kisei") or {}, y.get("kisei") or {}
        for k, label in (("time", "交通規制の時間"), ("jozenji", "定禅寺通の規制")):
            if (ka.get(k) or "") != (kb.get(k) or ""):
                out.append(f'{name}：{label} {an} {ka.get(k) or "なし"}／{bn} {kb.get(k) or "なし"}')
        da, db = x.get("dt") or {}, y.get("dt") or {}
        if da or db:
            days = sorted(set(da) | set(db))
            hms = lambda s: re.findall(r"\d{1,2}:\d{2}", s or "")   # 書き方（①や「開演」）の違いは見ず、時刻だけ比べる
            bad = [d for d in days if hms(da.get(d)) != hms(db.get(d))]
            if bad:
                d0 = bad[0]
                out.append(f'{name}：日ごとの時間が{len(bad)}日分違う（例 {d0[5:]} {an} {da.get(d0) or "なし"}／{bn} {db.get(d0) or "なし"}）')
    return out


def check_prod_fresh(prod: dict, now: dt.datetime) -> str | None:
    """Claude版が直近の日曜の定期更新（5:30頃）のあとに更新されているか。止まっていれば理由を返す。"""
    raw = prod.get("generated_at") or prod.get("generated") or ""
    try:
        gen = dt.datetime.fromisoformat(raw)
        if gen.tzinfo is None:
            gen = gen.replace(tzinfo=JST)
    except ValueError:
        return f"Claude版のデータの作成日時が読めませんでした（{raw!r}）"
    sunday = (now - dt.timedelta(days=(now.weekday() + 1) % 7)).replace(hour=5, minute=0, second=0, microsecond=0)
    if sunday > now:
        sunday -= dt.timedelta(days=7)
    if now - sunday < dt.timedelta(hours=1):      # Claude版の更新がまだ終わっていないかもしれない時間帯
        sunday -= dt.timedelta(days=7)
    if gen < sunday:
        return (f"Claude版の更新が止まっているようです。Claude版のデータは {gen:%m/%d %H:%M} に作られたままで、"
                f"{sunday:%m/%d}（日）朝の定期更新が反映されていません。Claude の使用量の上限や、定期実行の設定を確認してください"
                "（公開版のページは今週分に更新されています）")
    return None


# 画面が直接読んでいる気象庁のデータ（docs/index.html と同じ場所）。URL が変わっても画面は「警報なし」と同じ見た目になるので、
# 週1回ここで確かめて知らせる。古いURLのファイルは消えずに昔の内容のまま残ることがあるので、発表の日時も見る
JMA_ALERT = "https://www.jma.go.jp/bosai/warning/data/r8/040000.json"
JMA_WX = "https://www.jma.go.jp/bosai/forecast/data/forecast/040000.json"
JMA_AREA = "0410001"      # 仙台市東部
JMA_ALERT_OLD_DAYS = 30   # 宮城県のどの警報・注意報も、これだけ新しい発表が無ければおかしい
JMA_WX_OLD_DAYS = 2       # 予報は1日3回発表される


def jma_problem(name: str, data, now: dt.datetime, old_days: int, area: str = "") -> str:
    """気象庁のデータの形と新しさを見て、おかしければ理由を返す。"""
    if not isinstance(data, list) or not data:
        return f"{name}の形が変わっています"
    times = [dt.datetime.fromisoformat(r["reportDatetime"]) for r in data if isinstance(r, dict) and r.get("reportDatetime")]
    if not times:
        return f"{name}に発表の日時がありません"
    if area and not any(i.get("areaCode") == area for r in data for i in (r.get("warning") or {}).get("class20Items") or []):
        return f"{name}に仙台市東部（{area}）がありません"
    if (now - max(times)).days >= old_days:
        return f"{name}の最新の発表が {max(times):%Y/%m/%d} のままです"
    return ""


def check_jma() -> None:
    now = dt.datetime.now(JST)
    for name, url, days, area in (("警報・注意報", JMA_ALERT, JMA_ALERT_OLD_DAYS, JMA_AREA), ("天気予報", JMA_WX, JMA_WX_OLD_DAYS, "")):
        why = ""
        for i in range(3):
            try:
                r = requests.get(url, timeout=30)
                r.raise_for_status()
                why = jma_problem(name, r.json(), now, days, area)
                break
            except Exception as e:  # noqa: BLE001
                why = f"{name}を読み込めませんでした（{type(e).__name__}）"
                if i < 2:
                    time.sleep(10)
        log.info("jma %s: %s", name, why or "ok")
        if why:
            PROBLEMS.append(f"気象庁：{why}。画面に{name}が出ていない可能性があります。URL や形式が変わっていないか確認してください（{url}）")


def compare_with_prod(ctx, prev_mine: dict | None) -> list[str]:
    if COMPARE_WITH_PROD:
        try:
            prod = requests.get(PROD_JSON, timeout=30).json()
        except Exception as e:  # noqa: BLE001
            PROBLEMS.append(f"Claude版のデータ（{PROD_JSON}）を読み込めませんでした（{type(e).__name__}）。Claude版のページが止まっていないか確認してください")
            return [f"Claude版の events.json を取得できませんでした（{e}）"]
        stale = check_prod_fresh(prod, dt.datetime.now(JST))
        lines = []
        if stale:
            PROBLEMS.append(stale)
            lines = [f"**注意：{stale}**", ""]
        return lines + compare(ctx, prod, "Claude版", "公開版")
    if not prev_mine:
        return ["先週のデータが無いため、比較はしていません。"]
    return compare(ctx, prev_mine, "先週", "今週")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="カンマ区切りのサイトID")
    ap.add_argument("--today", help="基準日（テスト用）")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    today = dt.date.fromisoformat(a.today) if a.today else dt.datetime.now(JST).date()
    ctx = sites.Ctx(today, ollama_cfg())
    only = set(a.only.split(",")) if a.only else None
    report = [f"# 更新結果 {dt.datetime.now(JST):%Y-%m-%d %H:%M}（モデル: {ctx.ollama['model']}）", "",
              "| サイト | 結果 | 件数 | 新着 | 時間 | メモ |", "|---|---|---|---|---|---|"]
    t_all = time.time()
    ev_path = ROOT / "docs" / "events.json"
    prev_mine = json.loads(ev_path.read_text(encoding="utf-8")) if ev_path.exists() else None
    cache_path = ROOT / "data" / "llm_cache.json"
    if cache_path.exists():
        llm.CACHE.update(json.loads(cache_path.read_text(encoding="utf-8")))
    for sid, (fn, uses_llm) in sites.SITES.items():
        if only and sid not in only:
            continue
        path = SRC_DIR / f"{sid}.json"
        doc = json.loads(path.read_text(encoding="utf-8"))
        now = dt.datetime.now(JST).isoformat(timespec="seconds")
        t0 = time.time()
        try:
            res = fn(doc, ctx)
            doc["events"] = finalize(res["events"], doc.get("events", []), ctx)
            doc.update(res.get("extra", {}))
            doc.update(ok=True, fetched_at=now, last_ok_at=now, message=res.get("message", ""))
            PROBLEMS.extend(f"{sid}：{p}" for p in res.get("problems", []))   # 取得はできたが知らせたいこと
            status = "成功"
        except Exception as e:  # noqa: BLE001
            log.exception("%s failed", sid)
            doc.update(ok=False, fetched_at=now, message=str(e)[:200])
            status = "失敗"
            PROBLEMS.append(f"{sid}：取得に失敗しました（{str(e)[:150]}）。前回のデータをそのまま表示しています")
        sec = time.time() - t0
        n = len(doc.get("events", []))
        new = sum(1 for e in doc.get("events", []) if e.get("is_new"))
        report.append(f"| {sid} | {status} | {n} | {new} | {sec/60:.1f}分 | {doc.get('message') or ''} |")
        path.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
        log.info("%s: %s %d件 %.1f分", sid, status, n, sec / 60)

    if llm.USED:
        keep = {k: v for k, v in llm.CACHE.items() if k in llm.USED}
        cache_path.write_text(json.dumps(keep, ensure_ascii=False), encoding="utf-8")
    subprocess.run([sys.executable, str(ROOT / "tools" / "build_events_json.py"), str(SRC_DIR),
                    str(ROOT / "docs" / "events.json"), "--clinic", str(ROOT / "data" / "clinic_calendar.json")],
                   check=True)
    report += ["", f"合計 {(time.time() - t_all)/60:.1f}分", ""] + compare_with_prod(ctx, prev_mine)
    check_jma()
    text = "\n".join(report) + "\n"
    prob_path = ROOT / "problems.md"
    if PROBLEMS:
        prob_path.write_text("\n".join(f"- {p}" for p in PROBLEMS) + "\n", encoding="utf-8")
    elif prob_path.exists():
        prob_path.unlink()
    (ROOT / "data" / "last_run.md").write_text(text, encoding="utf-8")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(text)
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
