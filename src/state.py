"""增量状态层：SQLite

作用：
1. seen_urls —— 已见过的 URL（防重复判定）
2. http_cache —— 每个信源的 ETag / Last-Modified（条件请求，304 不花流量）
3. alerts —— 已推送的突发（防重复打扰）
4. runs —— 运行记录（供幂等重试与告警判断）

单文件 SQLite，无外部依赖。
"""
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime

import config

DB_PATH = config.DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS seen_urls (
  url_key     TEXT PRIMARY KEY,
  url         TEXT NOT NULL,
  title       TEXT,
  source_id   TEXT,
  first_seen  INTEGER NOT NULL,
  judged      INTEGER NOT NULL DEFAULT 0,
  alerted     INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS seen_first ON seen_urls (first_seen DESC);

CREATE TABLE IF NOT EXISTS http_cache (
  source_id     TEXT PRIMARY KEY,
  etag          TEXT,
  last_modified TEXT,
  updated_at    INTEGER
);

CREATE TABLE IF NOT EXISTS alerts (
  url_key   TEXT PRIMARY KEY,
  sent_at   INTEGER NOT NULL,
  rule      TEXT,
  title     TEXT
);

-- 普通紧急度的候选原稿，供日报在信源下线后继续筛选。
CREATE TABLE IF NOT EXISTS daily_candidates (
  url_key   TEXT PRIMARY KEY,
  queued_at INTEGER NOT NULL,
  item_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS daily_candidates_queued ON daily_candidates (queued_at);

CREATE TABLE IF NOT EXISTS runs (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  kind        TEXT NOT NULL,
  started_at  INTEGER NOT NULL,
  finished_at INTEGER,
  ok          INTEGER,
  note        TEXT
);
CREATE INDEX IF NOT EXISTS runs_kind ON runs (kind, started_at DESC);

-- 日报刊发事件表（跨天去重唯一依据）
-- 与 seen_urls 分离：seen_urls 由 poll 每 10 分钟写入，不能当作「已发过」的证据
--
-- 2026-12-03 表结构变更：url_key 从主键改为与 day 组成的复合主键。
-- 原因：原来 url_key 单主键 + INSERT OR REPLACE，意味着「一条 URL 只能记一次
-- 刊发日」。日报重刊同一篇旧稿时，record_daily 会把旧行改写成当天 ——
-- 于是「这条上周就刊过」的证据被抹掉，跨天去重的锚点不断后移，
-- 出现每 N 天复活一次的循环漏稿。
-- 复合主键 + 只 INSERT 不 REPLACE 后，一条 URL 可以有多次刊发记录，
-- 每次刊发都留下独立证据，锚点不再被覆盖。
CREATE TABLE IF NOT EXISTS daily_items (
  url_key   TEXT NOT NULL,
  day       TEXT NOT NULL,
  title     TEXT,
  subject   TEXT,
  source_id TEXT,
  sent_at   INTEGER NOT NULL,
  is_baseline INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (url_key, day)
);
CREATE INDEX IF NOT EXISTS daily_day ON daily_items (day);
CREATE INDEX IF NOT EXISTS daily_url ON daily_items (url_key);

-- 信源健康度（2026-11-27）
-- 起因：DigiTimes 连续 53 轮解析失败，日报里该源条目为 0，
-- 而日志只有一行 [FAIL]，不主动翻日志根本发现不了。
-- 这里把「连续失败次数 / 故障起始时刻 / 是否已告警」落库，
-- 让日报能主动提示，也避免同一故障反复发飞书。
CREATE TABLE IF NOT EXISTS source_health (
  source_id     TEXT PRIMARY KEY,
  consecutive   INTEGER NOT NULL DEFAULT 0,   -- 连续失败次数
  total         INTEGER NOT NULL DEFAULT 0,   -- 累计失败次数
  last_error    TEXT,
  last_ok_at    INTEGER,
  last_fail_at  INTEGER,
  broken_since  INTEGER,                     -- 本次故障起始时刻
  notified      INTEGER NOT NULL DEFAULT 0,   -- 已发过「源坏了」飞书告警
  just_recovered INTEGER NOT NULL DEFAULT 0,  -- 刚恢复，等着发「已恢复」通知
  last_notice_at INTEGER NOT NULL DEFAULT 0  -- 最近一次成功的信源通知
);
"""


@contextmanager
def conn():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=15)
    c.row_factory = sqlite3.Row
    try:
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        yield c
        c.commit()
    finally:
        c.close()


def init():
    with conn() as c:
        c.executescript(SCHEMA)
        _migrate_daily_items(c)
        health_columns = {r["name"] for r in c.execute("PRAGMA table_info(source_health)")}
        if "last_notice_at" not in health_columns:
            c.execute("ALTER TABLE source_health ADD COLUMN last_notice_at INTEGER NOT NULL DEFAULT 0")
        # 突发表补审计字段：过去只存 rule/title，事后无法复盘「当时怎么判的」
        acols = {r["name"] for r in c.execute("PRAGMA table_info(alerts)")}
        for col, decl in (("subject", "TEXT"), ("headline", "TEXT"),
                          ("detail", "TEXT"), ("urgency", "TEXT"),
                          ("source_id", "TEXT"), ("topic", "TEXT")):
            if col not in acols:
                c.execute(f"ALTER TABLE alerts ADD COLUMN {col} {decl}")


def _migrate_daily_items(c):
    """把 daily_items 从「url_key 单主键」迁移到「(url_key, day) 复合主键」。

    SQLite 改主键必须重建表：建新表 → 拷贝 → 改名 → 换索引。
    迁移是幂等的：已经是复合主键就直接返回。

    迁移前先整体备份一份到 data/state.db.bak-<时间戳>，因为 data/ 不在
    git 里，没有版本回退保障。
    """
    pk = [r["name"] for r in c.execute(
        "SELECT name FROM pragma_table_info('daily_items') WHERE pk > 0 "
        "ORDER BY pk")]
    if pk == ["url_key", "day"]:
        return
    if pk == ["url_key"]:
        _backup_db(c)
        c.executescript("""
        ALTER TABLE daily_items RENAME TO daily_items_old;
        CREATE TABLE daily_items (
          url_key   TEXT NOT NULL,
          day       TEXT NOT NULL,
          title     TEXT,
          subject   TEXT,
          source_id TEXT,
          sent_at   INTEGER NOT NULL,
          is_baseline INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY (url_key, day)
        );
        INSERT OR IGNORE INTO daily_items
          (url_key,day,title,subject,source_id,sent_at,is_baseline)
          SELECT url_key,day,title,subject,source_id,sent_at,is_baseline
          FROM daily_items_old;
        DROP TABLE daily_items_old;
        CREATE INDEX IF NOT EXISTS daily_day ON daily_items (day);
        CREATE INDEX IF NOT EXISTS daily_url ON daily_items (url_key);
        """)
        return
    # 其它形状：不猜，报错让人来看
    raise RuntimeError(
        f"daily_items 主键结构异常：{pk}，迁移脚本只处理 "
        "['url_key'] 与 ['url_key','day'] 两种形态，请人工确认。")


def _backup_db(c):
    """迁移前把整个 DB 复制一份（data/ 不在 git 里，没有回退保障）。"""
    import shutil
    from datetime import datetime, timedelta, timezone
    bj = timezone(timedelta(hours=8))
    stamp = datetime.now(bj).strftime("%Y%m%dT%H%M%S")
    dst = f"{DB_PATH}.bak-{stamp}"
    try:
        c.execute("PRAGMA wal_checkpoint(FULL)")
        shutil.copy2(DB_PATH, dst)
        print(f"[state] 迁移前备份 → {dst}")
    except Exception as e:
        print(f"[state] 备份失败（继续迁移）: {type(e).__name__}: {e}")


# 只剥掉跟踪类参数，保留内容相关参数（?id= / ?p= / ?artid=）。
# 原来的做法是把整个 query 丢掉，于是同路径不同文章的 URL 会塌缩成同一个
# key：seen_urls / daily_items / alerts 三张表都拿它当主键，
# 结果同一站点的多篇报道只留一条，其余被跨天去重门全部拦掉。
_TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "spm", "from", "from_source", "source", "ref", "referrer", "share_token",
    "share_source", "tt_from", "wxshare_count", "_ga", "gclid", "fbclid",
}


def url_key(url):
    """URL 归一化主键。

    保留内容相关 query，只剥跟踪参数；参数按字典序排列，
    保证同一篇文章的不同参数顺序得到同一个 key。
    """
    import re
    from urllib.parse import urlsplit, parse_qsl, urlencode
    u = (url or "").strip()
    if not u:
        return ""
    try:
        parts = urlsplit(u)
    except ValueError:
        parts = None
    if parts and parts.query:
        kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                if k.lower() not in _TRACKING_PARAMS]
        query = urlencode(sorted(kept))
        path = parts.path or ""
        netloc = re.sub(r"^www\.", "", (parts.netloc or "").lower())
        key = f"{netloc}{path}"
        if query:
            key = f"{key}?{query}"
        return key.rstrip("/") if not query else key
    u = u.lower()
    u = re.sub(r"[?#].*$", "", u)
    u = re.sub(r"^https?://(www\.)?", "", u)
    return u.rstrip("/")


def is_seen(url):
    with conn() as c:
        return c.execute("SELECT 1 FROM seen_urls WHERE url_key=?",
                         (url_key(url),)).fetchone() is not None


def mark_seen(items, source_id=None):
    """批量登记。返回真正新增的条目。"""
    now = int(time.time())
    new_items = []
    with conn() as c:
        for it in items:
            k = url_key(it.get("url"))
            if not k:
                continue
            row = c.execute("SELECT 1 FROM seen_urls WHERE url_key=?", (k,)).fetchone()
            if row:
                continue
            c.execute("INSERT INTO seen_urls (url_key,url,title,source_id,first_seen) "
                      "VALUES (?,?,?,?,?)",
                      (k, it.get("url", ""), it.get("title", "")[:200],
                       source_id or it.get("source_id"), now))
            new_items.append(it)
    return new_items


def mark_judged(url):
    with conn() as c:
        c.execute("UPDATE seen_urls SET judged=1 WHERE url_key=?", (url_key(url),))


def filter_unseen(items):
    """返回尚未见过的条目，但不写入 seen_urls。

    与 mark_seen 的区别：判定失败时不能把条目吞掉。原流程是「先标已见、
    再判定」，一旦判定抛错或批次被截断，那些条目永远不会重来。
    """
    if not items:
        return []
    keys = [url_key(it.get("url")) for it in items]
    keys = [k for k in keys if k]
    if not keys:
        return []
    with conn() as c:
        seen = set()
        for i in range(0, len(keys), 400):
            chunk = keys[i:i + 400]
            q = "SELECT url_key FROM seen_urls WHERE url_key IN (%s)" %                 ",".join("?" * len(chunk))
            seen.update(r["url_key"] for r in c.execute(q, chunk))
    return [it for it in items if url_key(it.get("url")) not in seen]


def queue_daily_candidates(items):
    """保留普通紧急度候选，重复处理同一 URL 时保留首次抓取记录。"""
    now = int(time.time())
    rows = []
    for it in items:
        key = url_key(it.get("url"))
        if not key:
            continue
        candidate = dict(it)
        published = candidate.get("published")
        candidate["published"] = published.isoformat() if published else None
        rows.append((key, now, json.dumps(candidate, ensure_ascii=False)))
    with conn() as c:
        c.executemany(
            "INSERT OR IGNORE INTO daily_candidates (url_key,queued_at,item_json) VALUES (?,?,?)",
            rows,
        )


def daily_candidates(since):
    """返回日报时效窗口内的候选原稿。"""
    with conn() as c:
        rows = c.execute(
            "SELECT item_json FROM daily_candidates WHERE queued_at>=? ORDER BY queued_at",
            (since,),
        ).fetchall()
    items = []
    for row in rows:
        item = json.loads(row["item_json"])
        if item["published"]:
            item["published"] = datetime.fromisoformat(item["published"])
        items.append(item)
    return items


def recent_alerts(hours=24):
    """最近 N 小时已推送的突发，供日报接续。"""
    return _read_alerts(int(time.time()) - hours * 3600)


def alert_history():
    """返回全部历史突发，供轮询跨来源去重。"""
    return _read_alerts()


def daily_breaking_alerts(previous_day, cutoff):
    """上期取稿截止至本期取稿截止之间成功推送的高紧急度新闻。"""
    if previous_day:
        with conn() as c:
            row = c.execute(
                "SELECT r.started_at FROM runs r JOIN daily_items d ON d.day=? "
                "AND d.is_baseline=0 AND d.sent_at BETWEEN r.started_at AND r.finished_at "
                "WHERE r.kind='daily' AND r.ok=1 AND r.note LIKE ? "
                "ORDER BY r.started_at DESC LIMIT 1",
                (previous_day, previous_day + " kept=%"),
            ).fetchone()
        if row:
            since = row["started_at"]
        else:
            from datetime import timedelta, timezone
            bj = timezone(timedelta(hours=8))
            since = int(datetime.fromisoformat(previous_day).replace(tzinfo=bj).timestamp())
    else:
        since = cutoff - config.ALERT_CARRYOVER_HOURS * 3600
    return _read_alerts(since, cutoff)


def _read_alerts(since=None, before=None):
    sql = ("SELECT url_key,title,headline,rule,urgency,subject,source_id,"
           "topic,sent_at")
    if before is not None:
        sql += ",detail,(SELECT url FROM seen_urls WHERE url_key=alerts.url_key) AS url"
    sql += " FROM alerts"
    args = ()
    if since is not None:
        sql += " WHERE sent_at >= ?"
        args = (since,)
    if before is not None:
        sql += " AND sent_at < ? AND urgency='high'"
        args += (before,)
    with conn() as c:
        rows = c.execute(sql + " ORDER BY sent_at DESC", args).fetchall()
    out = []
    for r in rows:
        try:
            subj = set(json.loads(r["subject"] or "[]"))
        except Exception:
            subj = set()
        alert = dict(r)
        alert["title"] = alert["title"] or ""
        alert["headline"] = alert["headline"] or alert["title"]
        alert["subject"] = subj
        out.append(alert)
    return out


def already_alerted(url):
    with conn() as c:
        return c.execute("SELECT 1 FROM alerts WHERE url_key=?",
                         (url_key(url),)).fetchone() is not None


def record_alert(url, rule, title, headline=None, detail=None,
                 urgency=None, subject=None, source_id=None, topic=None):
    import json
    subj = json.dumps(sorted(subject), ensure_ascii=False) if subject else None
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO alerts "
                  "(url_key,sent_at,rule,title,headline,detail,urgency,subject,"
                  "source_id,topic) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (url_key(url), int(time.time()), rule, (title or "")[:200],
                   (headline or "")[:200], (detail or "")[:400],
                   urgency, subj, source_id, (topic or "")[:60] or None))
        c.execute("UPDATE seen_urls SET alerted=1 WHERE url_key=?", (url_key(url),))


def get_http(source_id):
    with conn() as c:
        r = c.execute("SELECT etag,last_modified FROM http_cache WHERE source_id=?",
                      (source_id,)).fetchone()
        return (r["etag"], r["last_modified"]) if r else (None, None)


def set_http(source_id, etag, last_modified):
    with conn() as c:
        c.execute("INSERT INTO http_cache (source_id,etag,last_modified,updated_at) "
                  "VALUES (?,?,?,?) ON CONFLICT(source_id) DO UPDATE SET "
                  "etag=excluded.etag, last_modified=excluded.last_modified, "
                  "updated_at=excluded.updated_at",
                  (source_id, etag, last_modified, int(time.time())))


def start_run(kind):
    with conn() as c:
        cur = c.execute("INSERT INTO runs (kind,started_at) VALUES (?,?)",
                        (kind, int(time.time())))
        return cur.lastrowid


def finish_run(run_id, ok, note=""):
    with conn() as c:
        c.execute("UPDATE runs SET finished_at=?,ok=?,note=? WHERE id=?",
                  (int(time.time()), 1 if ok else 0, (note or "")[:500], run_id))


def recent_failures(kind, since_ts):
    with conn() as c:
        r = c.execute("SELECT COUNT(*) n FROM runs WHERE kind=? AND started_at>=? "
                      "AND ok=0", (kind, since_ts)).fetchone()
        return r["n"] if r else 0


# ── 信源健康度（2026-11-27）────────────────────────────────────────────
def record_source_ok(source_id):
    """记录一次成功，保留尚未送达的恢复通知。"""
    with conn() as c:
        c.execute(
            "INSERT INTO source_health (source_id, last_ok_at) VALUES (?,?) "
            "ON CONFLICT(source_id) DO UPDATE SET consecutive=0, "
            "last_ok_at=excluded.last_ok_at, broken_since=NULL, "
            "just_recovered=MAX(source_health.just_recovered, source_health.notified), "
            "notified=0",
            (source_id, int(time.time())),
        )


def record_source_fail(source_id, error=""):
    """一次抓取失败：累加计数。返回 (连续失败次数, 是否首次跨过阈值)。"""
    now = int(time.time())
    with conn() as c:
        row = c.execute("SELECT consecutive, broken_since FROM source_health "
                        "WHERE source_id=?", (source_id,)).fetchone()
        n = (row["consecutive"] if row else 0) + 1
        since = row["broken_since"] if row and row["broken_since"] else now
        err = (error or "")[:300]
        c.execute(
            "INSERT INTO source_health (source_id, consecutive, total, last_error, "
            "last_fail_at, broken_since) VALUES (?,1,1,?,?,?) "
            "ON CONFLICT(source_id) DO UPDATE SET consecutive=?, total=total+1, "
            "last_error=?, last_fail_at=?, broken_since=?",
            (source_id, err, now, since,
             n, err, now, since))
        return n, (n == 1)


def source_health():
    """所有源的健康度快照 [{source_id, consecutive, total, last_error,
    last_ok_at, last_fail_at, broken_since, notified}]"""
    with conn() as c:
        rows = c.execute("SELECT * FROM source_health").fetchall()
    return [dict(r) for r in rows]


def degraded_sources(threshold=1):
    """当前处于故障状态的源（连续失败 ≥ threshold）。"""
    return [h for h in source_health() if h["consecutive"] >= threshold]


def record_source_notice(source_id, recovered):
    """在飞书确认送达后记录告警或恢复及冷却起点。"""
    now = int(time.time())
    with conn() as c:
        if recovered:
            c.execute(
                "UPDATE source_health SET just_recovered=0, last_notice_at=? WHERE source_id=?",
                (now, source_id),
            )
        else:
            # 日报可能在飞书发送期间成功抓取同一个源。
            c.execute(
                "UPDATE source_health SET notified=(consecutive>0), "
                "just_recovered=(consecutive=0), last_notice_at=? WHERE source_id=?",
                (now, source_id),
            )


def stats():
    with conn() as c:
        out = {}
        for t in ("seen_urls", "alerts", "runs"):
            out[t] = c.execute(f"SELECT COUNT(*) n FROM {t}").fetchone()["n"]
        out["seen_24h"] = c.execute(
            "SELECT COUNT(*) n FROM seen_urls WHERE first_seen>=?",
            (int(time.time()) - 86400,)).fetchone()["n"]
        return out



# ── 日报历史（跨天去重）─────────────────────────────────────────────────
def last_published_day(before_day, lookback_days=30):
    """上一次真正发报的日期（严格早于 before_day）。没有则返回 None。

    用途：周末不发报后，周一要覆盖「上次发报日之后」的全部新闻，
    而不是固定回溯 N 天 —— 固定窗口在长周末/假期会直接漏稿。
    """
    with conn() as c:
        r = c.execute(
            "SELECT day FROM daily_items "
            "WHERE day < ? AND is_baseline=0 AND day >= date(?, ?) "
            "ORDER BY day DESC LIMIT 1",
            (before_day, before_day, f"-{lookback_days} days")).fetchone()
    return r["day"] if r else None


def last_send_issue_day(before_day, lookback_days=30):
    """上一次落在「发报日」上的刊期（严格早于 before_day）。

    周末不发报后，周末的 daily_items 不算有效刊期 —— 周一要越过它们
    找到上周五，作为「距上次发报」的基准。
    """
    for d in _issue_days(before_day, lookback_days):
        if config.is_send_day(d):
            return d
    return None


def _issue_days(before_day, lookback_days):
    with conn() as c:
        rows = c.execute(
            "SELECT DISTINCT day FROM daily_items "
            "WHERE day < ? AND is_baseline=0 AND day >= date(?, ?) "
            "ORDER BY day DESC",
            (before_day, before_day, f"-{lookback_days} days")).fetchall()
    return [r["day"] for r in rows]


def release_gap_days(prev_day, today, dry=False):
    """把 (prev_day, today) 之间的非发报日刊期「释放」回待发池。

    启用「周末不发报」后，历史库里还会留着当年周末发出的薄报记录。
    这些条目必须从 daily_items 里删掉，否则 2.1 跨天去重会把它们当成
    「已刊出」直接拦掉，周一的补发根本补不回来。

    dry=True 只统计不删（演练不能改状态）。
    返回被释放的刊期列表 [{day, titles}]，供调用方清理 vault 里的旧索引。
    """
    released = []
    if not prev_day:
        return released
    with conn() as c:
        rows = c.execute(
            "SELECT day, url_key, title FROM daily_items "
            "WHERE day > ? AND day < ? AND is_baseline=0 ORDER BY day",
            (prev_day, today)).fetchall()
        gap_days = sorted({r["day"] for r in rows if not config.is_send_day(r["day"])})
        for d in gap_days:
            titles = [r["title"] for r in rows if r["day"] == d]
            if not dry:
                c.execute("DELETE FROM daily_items WHERE day=? AND is_baseline=0", (d,))
            released.append({"day": d, "titles": titles})
    return released


def gap_issue_days(prev_day, today):
    """(prev_day, today) 之间的非发报日（用于从 vault 捞回周末稿）。

    不依赖 daily_items 里是否还留着记录 —— vault 才是归档真相。
    """
    from datetime import date, timedelta
    try:
        a = date.fromisoformat(str(prev_day)[:10])
        b = date.fromisoformat(str(today)[:10])
    except Exception:
        return []
    out = []
    d = a + timedelta(days=1)
    while d < b:
        if not config.is_send_day(d.isoformat()):
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def daily_history(before_day, days=None):
    """before_day 之前已刊出条目 [{day,title,subject:set}]。

    days=None（默认）→ **全量历史，不设时间窗**。
    2026-12-03 起跨期去重不再用时间窗：查重要的是「永不遗忘」，
    时效要的是「尽快遗忘」，两个语义必须分开。时效由 freshness_ok 管，
    查重由本表全量负责。

    days=N 仍可用（按天回溯），供只想要近期窗口的调用方使用。
    """
    import json
    with conn() as c:
        if days is None:
            sql = ("SELECT url_key,day,title,subject FROM daily_items "
                   "WHERE (day < ?) OR is_baseline=1 ORDER BY day DESC")
            args = (before_day,)
        else:
            sql = ("SELECT url_key,day,title,subject FROM daily_items "
                   "WHERE (day < ? AND day >= date(?, ?)) OR is_baseline=1 "
                   "ORDER BY day DESC")
            args = (before_day, before_day, f"-{days} days")
        rows = c.execute(sql, args).fetchall()
    out = []
    for r in rows:
        try:
            subj = set(json.loads(r["subject"] or "[]"))
        except Exception:
            subj = set()
        out.append({"url_key": r["url_key"], "day": r["day"],
                    "title": r["title"] or "", "subject": subj})
    return out


def published_urls(before_day):
    """before_day 之前**永久**刊出过的全部 URL（无时间窗）。

    URL 硬门用这个：同一个 URL 只要发过一次，之后就不再发。
    """
    with conn() as c:
        rows = c.execute(
            "SELECT DISTINCT url_key FROM daily_items "
            "WHERE (day < ?) OR is_baseline=1", (before_day,)).fetchall()
    return {r["url_key"] for r in rows if r["url_key"]}


def daily_has(url):
    with conn() as c:
        return c.execute("SELECT 1 FROM daily_items WHERE url_key=?",
                         (url_key(url),)).fetchone() is not None


def record_daily(items, day, baseline=False):
    """登记当日刊出条目（先清同日旧记录，保证幂等）。

    baseline=True 用于新建信源的首次基线：这些条目从未刊出过，但属于
    历史存量，必须在「装库那一刻」就标记为已见，否则首期会把官网全部
    历史新品一次性灌进日报。

    2026-12-03：主键改为 (url_key, day) 后，同一 URL 可以记多次刊发。
    「清同日」只删 day=当天 的行，所以重跑某一天只会重写那一天的证据，
    不会抹掉这条 URL 在其它日期的刊发记录 —— 这正是修掉「每 N 天复活
    一次」漏稿循环的关键。
    """
    import json
    now = int(time.time())
    with conn() as c:
        if baseline:
            c.execute("DELETE FROM daily_items WHERE is_baseline=1")
        else:
            c.execute("DELETE FROM daily_items WHERE day=? AND is_baseline=0", (day,))
        for it in items:
            k = url_key(it.get("url"))
            if not k:
                continue
            c.execute(
                "INSERT OR IGNORE INTO daily_items "
                "(url_key,day,title,subject,source_id,sent_at,is_baseline) "
                "VALUES (?,?,?,?,?,?,?)",
                (k, day, (it.get("title_zh") or it.get("title") or "")[:200],
                 json.dumps(sorted(it.get("_subject") or []), ensure_ascii=False),
                 it.get("source_id"), now, 1 if baseline else 0))

if __name__ == "__main__":
    init()
    print(stats())
