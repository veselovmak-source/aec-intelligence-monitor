from __future__ import annotations
import json, os, re, sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
import requests, yaml

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "monitor.db"
REPORT = ROOT / "reports" / "discovery.md"
API = "https://api.github.com"
TRACKING = ("utm_", "fbclid", "gclid", "ref", "source")


def load_yaml(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def init_table(con: sqlite3.Connection) -> None:
    con.execute("""CREATE TABLE IF NOT EXISTS discoveries(
        url_key TEXT PRIMARY KEY, kind TEXT, title TEXT, url TEXT, source TEXT,
        topics TEXT, description TEXT, license TEXT, stars INTEGER, pushed_at TEXT,
        verified INTEGER, verify_note TEXT, verified_at TEXT,
        first_seen TEXT, last_seen TEXT, status TEXT)""")
    con.commit()


def normalize_url(url: str) -> str:
    p = urlsplit(url.strip())
    host = p.netloc.lower().removeprefix("www.")
    path = re.sub(r"\.git$", "", p.path.rstrip("/"))
    if host == "github.com":
        path = path.lower()
    query = urlencode([(k, v) for k, v in parse_qsl(p.query) if not k.lower().startswith(TRACKING)])
    return urlunsplit(("https", host, path, query, ""))


def match_topics(text: str, topics: list[dict]) -> list[str]:
    low = (text or "").lower()
    return [t["id"] for t in topics if t.get("enabled", True)
            and any(str(k).lower() in low for k in t.get("keywords", []))]


def upsert(con, rec: dict, now: str) -> bool:
    key = normalize_url(rec["url"])
    if con.execute("SELECT 1 FROM discoveries WHERE url_key=?", (key,)).fetchone():
        con.execute("UPDATE discoveries SET last_seen=? WHERE url_key=?", (now, key))
        return False
    con.execute("INSERT INTO discoveries VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
        key, rec["kind"], rec["title"], rec["url"], rec["source"],
        json.dumps(rec.get("topics", []), ensure_ascii=False), rec.get("description", ""),
        rec.get("license"), rec.get("stars", 0), rec.get("pushed_at"),
        int(rec.get("verified", False)), rec.get("verify_note", ""), now if rec.get("verified") else None,
        now, now, "new"))
    return True


def gh(path: str):
    h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
         "User-Agent": "aec-intelligence-monitor/0.4"}
    if os.getenv("GITHUB_TOKEN"):
        h["Authorization"] = "Bearer " + os.environ["GITHUB_TOKEN"]
    r = requests.get(API + path, headers=h, timeout=30)
    r.raise_for_status()
    return r.json()


def verify_repo(full_name: str) -> tuple[bool, str]:
    try:
        m = gh(f"/repos/{full_name}")
    except requests.RequestException as e:
        return False, f"не открывается: {str(e)[:80]}"
    if m.get("archived"):
        return False, "архивирован"
    if m.get("fork"):
        return False, "fork"
    return True, "репозиторий существует; лицензия: " + ((m.get("license") or {}).get("spdx_id") or "не указана")


def verify_url(url: str) -> tuple[bool, str]:
    try:
        r = requests.get(url, timeout=20, stream=True,
                         headers={"User-Agent": "aec-intelligence-monitor/0.4"})
        r.close()
        return (r.status_code < 400), f"HTTP {r.status_code}"
    except requests.RequestException as e:
        return False, f"не открывается: {str(e)[:80]}"


def run(con, cfg: dict, topics: list[dict], tracked: set[str], now: str):
    errors, new_items, queries_ok = [], [], 0
    since = (datetime.now(timezone.utc) - timedelta(days=cfg.get("lookback_days", 30))).strftime("%Y-%m-%d")
    min_stars = cfg.get("min_stars", 1)
    for q in cfg.get("github_queries", [])[: cfg.get("max_queries", 20)]:
        full_q = f'{q} pushed:>{since} stars:>={min_stars} fork:false archived:false'
        try:
            data = gh(f"/search/repositories?q={quote(full_q)}&sort=updated&order=desc&per_page={cfg.get('per_query', 10)}")
            queries_ok += 1
        except requests.RequestException as e:
            errors.append((q, str(e)[:150])); continue
        for it in data.get("items", []):
            name = it["full_name"]
            if name.lower() in tracked:
                continue
            text = " ".join([name, it.get("description") or "", " ".join(it.get("topics", []))])
            matched = match_topics(text, topics)
            if not matched:
                continue
            ok, note = verify_repo(name)
            if not ok:
                continue
            rec = {"kind": "github", "title": name, "url": it["html_url"], "source": "GitHub search: " + q,
                   "topics": matched, "description": (it.get("description") or "")[:300],
                   "license": (it.get("license") or {}).get("spdx_id"), "stars": it.get("stargazers_count", 0),
                   "pushed_at": it.get("pushed_at"), "verified": True, "verify_note": note}
            if upsert(con, rec, now):
                new_items.append(rec)
    since_web = (datetime.now(timezone.utc) - timedelta(days=cfg.get("web_lookback_days", 3))).isoformat()
    try:
        rows = con.execute("SELECT source_id,title,url,summary FROM web_items WHERE first_seen>=?", (since_web,)).fetchall()
    except sqlite3.OperationalError:
        rows = []
    for sid, title, url, summary in rows:
        matched = match_topics(f"{title} {summary}", topics)
        if not matched or not url:
            continue
        ok, note = verify_url(url)
        rec = {"kind": "web", "title": title, "url": url, "source": "RSS: " + sid, "topics": matched,
               "description": (summary or "")[:300], "verified": ok, "verify_note": note}
        if upsert(con, rec, now):
            new_items.append(rec)
    con.commit()
    return new_items, errors, queries_ok


def write_report(items: list[dict], errors, queries_ok: int, total: int, now: str) -> None:
    L = ["# Новые находки AEC Intelligence Monitor", "", f"Проверено (UTC): {now}",
         f"Успешных поисковых запросов GitHub: {queries_ok}", f"Новых находок: {len(items)}; всего в реестре: {total}", ""]
    if not items:
        L += ["Новых находок нет.", ""]
    for r in items:
        L += [f"### {r['title']}", f"Тип: {r['kind']}; темы: {', '.join(r['topics'])}",
              f"Проверка источника: {'пройдена' if r['verified'] else 'НЕ пройдена'} ({r['verify_note']})",
              f"[Открыть источник]({r['url']})", r["description"], ""]
    L += ["## Ошибки поиска", ""] + ([f"- {q}: {e}" for q, e in errors] if errors else ["Ошибок не зарегистрировано."])
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("\n".join(L), encoding="utf-8")


def main() -> None:
    cfg = load_yaml(ROOT / "config" / "discovery.yaml")
    topics = load_yaml(ROOT / "config" / "topics.yaml").get("topics", [])
    src = load_yaml(ROOT / "config" / "sources.yaml")
    tracked = {x["repo"].lower() for x in src.get("github", {}).get("repositories", [])}
    DB.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB)
    init_table(con)
    now = datetime.now(timezone.utc).isoformat()
    items, errors, ok = run(con, cfg, topics, tracked, now)
    total = con.execute("SELECT COUNT(*) FROM discoveries").fetchone()[0]
    write_report(items, errors, ok, total, now)
    print(f"Discovery: new={len(items)}; total={total}; queries_ok={ok}; errors={len(errors)}")
    if cfg.get("github_queries") and ok == 0:
        raise SystemExit("Ни один поисковый запрос GitHub не выполнен")


if __name__ == "__main__":
    main()
