"""SQLite helpers (data/prices.db). Toda conexão usa timeout=15s."""
import json
import sqlite3
from pathlib import Path

BASE = Path(__file__).parent
DB_PATH = BASE / "data" / "prices.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS targets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vertical TEXT NOT NULL,            -- 'flight' | 'product' (| 'hotel' | 'package' na Fase 2)
    label TEXT NOT NULL,
    url_or_query TEXT NOT NULL,        -- produto: URL | voo: 'VIX-GRU' (origem-destino)
    metadata_json TEXT NOT NULL DEFAULT '{}',
    target_price REAL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS price_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_id INTEGER NOT NULL REFERENCES targets(id),
    vendor TEXT,
    base_price REAL,
    extra_cost REAL DEFAULT 0,
    total_price REAL,
    currency TEXT DEFAULT 'BRL',
    available INTEGER DEFAULT 1,
    details_json TEXT DEFAULT '{}',
    captured_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    source_engine TEXT,
    is_cached INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS run_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_id INTEGER,
    status TEXT NOT NULL,              -- 'ok' | 'error' | 'blocked'
    http_code INTEGER,
    message TEXT,
    debug_file TEXT,
    ran_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    source_engine TEXT
);
CREATE TABLE IF NOT EXISTS explore_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    origin_raw TEXT, dest_raw TEXT, period_raw TEXT,
    trip_type TEXT,                    -- 'round-trip' | 'one-way'
    duration_days INTEGER,
    mode TEXT,                         -- 'rapido' | 'amplo' | 'refino'
    max_queries INTEGER,
    completed_queries INTEGER DEFAULT 0,
    status TEXT,                       -- queued|running|done|cancelled|partial_stopped|error|interrupted
    skipped_note TEXT,
    error_summary TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    finished_at TEXT,
    planned_queries INTEGER DEFAULT 0,
    options_json TEXT DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS explore_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES explore_jobs(id),
    origin_iata TEXT, dest_iata TEXT,
    depart_date TEXT, return_date TEXT,
    airline TEXT, stops INTEGER, duration_text TEXT,
    price REAL, currency TEXT DEFAULT 'BRL',
    source_engine TEXT,
    is_cached INTEGER DEFAULT 0,
    details_json TEXT DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS api_quota (
    provider TEXT NOT NULL,
    period_key TEXT NOT NULL,          -- 'YYYY-MM' (monthly) | 'YYYY-MM-DD' (daily) | 'once' (one_time)
    credits_used REAL NOT NULL DEFAULT 0,
    credit_cap REAL,
    reset_type TEXT NOT NULL,          -- 'monthly' | 'one_time' | 'daily'
    exhausted_permanently INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    updated_at TEXT,
    PRIMARY KEY (provider, period_key)
);
CREATE INDEX IF NOT EXISTS idx_ph_target ON price_history(target_id, captured_at);
CREATE INDEX IF NOT EXISTS idx_er_job ON explore_results(job_id, price);
"""

# colunas adicionadas depois da v1 (migração segura em bancos já existentes)
_MIGRATIONS = {
    "price_history": [("source_engine", "TEXT"), ("is_cached", "INTEGER DEFAULT 0")],
    "run_logs": [("source_engine", "TEXT")],
    "explore_jobs": [("planned_queries", "INTEGER DEFAULT 0"), ("options_json", "TEXT DEFAULT '{}'")],
}


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with connect() as c:
        c.executescript(SCHEMA)
        for table, cols in _MIGRATIONS.items():
            have = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
            for name, decl in cols:
                if name not in have:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


# ------------------------------------------------------------------ targets
def add_target(vertical, label, url_or_query, metadata=None, target_price=None) -> int:
    with connect() as c:
        cur = c.execute(
            "INSERT INTO targets (vertical,label,url_or_query,metadata_json,target_price) VALUES (?,?,?,?,?)",
            (vertical, label, url_or_query, json.dumps(metadata or {}, ensure_ascii=False), target_price),
        )
        return cur.lastrowid


def active_targets():
    with connect() as c:
        return c.execute("SELECT * FROM targets WHERE active=1 ORDER BY id").fetchall()


def get_target(target_id):
    with connect() as c:
        return c.execute("SELECT * FROM targets WHERE id=?", (target_id,)).fetchone()


# ------------------------------------------------------------------ histórico
# Leituras de cache (is_cached=1) ou marcadas para revisão (needs_review) NUNCA entram em
# mediana/mínimo/média ao vivo nem disparam alerta. Fragmento SQL reutilizado pela UI.
LIVE_ONLY_SQL = ("available=1 AND COALESCE(is_cached,0)=0 "
                 "AND COALESCE(json_extract(details_json,'$.needs_review'),0)=0")
SERIES_SQL = "COALESCE(json_extract(details_json,'$.series_key'),'')=?"


def series_totals(target_id, series_key="", before_id=None) -> list[float]:
    """total_price (ao vivo, sem revisão) apenas da MESMA série (datas/tipo de voo)."""
    sql = f"SELECT total_price FROM price_history WHERE target_id=? AND {LIVE_ONLY_SQL} AND {SERIES_SQL}"
    args = [target_id, series_key]
    if before_id:
        sql += " AND id<?"
        args.append(before_id)
    with connect() as c:
        return [r[0] for r in c.execute(sql, args)]


def sanity_review(target_id, series_key, total, drop_pct=60, min_reads=3):
    """Se total cair > drop_pct% abaixo da mediana anterior (>= min_reads leituras), devolve motivo."""
    import statistics
    prev = series_totals(target_id, series_key)
    if drop_pct is None or len(prev) < min_reads:
        return None
    med = statistics.median(prev)
    if med > 0 and total < med * (1 - drop_pct / 100):
        return (f"Preço R$ {total:.2f} está {100 * (1 - total / med):.0f}% abaixo da mediana "
                f"histórica (R$ {med:.2f}, {len(prev)} leituras) - confirmar manualmente")
    return None


def save_price(target_id, vendor, base_price, extra_cost=0.0, currency="BRL",
               available=True, details=None, series_key="", sanity_drop_pct=60,
               source_engine="", is_cached=0) -> dict:
    """Grava a leitura. Retorna os details gravados (inclui needs_review/review_reason se aplicável)."""
    details = dict(details or {})
    details["series_key"] = series_key
    details["source_engine"] = source_engine
    if available and sanity_drop_pct and not is_cached:
        reason = sanity_review(target_id, series_key, base_price + extra_cost, sanity_drop_pct)
        if reason:
            details["needs_review"] = True
            details["review_reason"] = reason
    with connect() as c:
        c.execute(
            "INSERT INTO price_history (target_id,vendor,base_price,extra_cost,total_price,currency,"
            "available,details_json,source_engine,is_cached) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (target_id, vendor, base_price, extra_cost, base_price + extra_cost, currency,
             int(available), json.dumps(details, ensure_ascii=False), source_engine, int(is_cached)),
        )
    return details


def log_run(target_id, status, message="", http_code=None, debug_file=None, source_engine=None) -> None:
    with connect() as c:
        c.execute(
            "INSERT INTO run_logs (target_id,status,http_code,message,debug_file,source_engine) VALUES (?,?,?,?,?,?)",
            (target_id, status, http_code, message, debug_file, source_engine),
        )


# ------------------------------------------------------------------ explorador
def create_job(origin_raw, dest_raw, period_raw, trip_type, duration_days, mode, max_queries,
               skipped_note="", planned=0, options=None) -> int:
    with connect() as c:
        cur = c.execute(
            "INSERT INTO explore_jobs (origin_raw,dest_raw,period_raw,trip_type,duration_days,mode,max_queries,"
            "status,skipped_note,planned_queries,options_json) VALUES (?,?,?,?,?,?,?,'queued',?,?,?)",
            (origin_raw, dest_raw, period_raw, trip_type, duration_days, mode, max_queries,
             skipped_note, planned, json.dumps(options or {}, ensure_ascii=False)))
        return cur.lastrowid


def update_job(job_id, **fields) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    with connect() as c:
        c.execute(f"UPDATE explore_jobs SET {cols} WHERE id=?", (*fields.values(), job_id))


def get_job(job_id):
    with connect() as c:
        return c.execute("SELECT * FROM explore_jobs WHERE id=?", (job_id,)).fetchone()


def add_explore_result(job_id, origin, dest, depart, ret, airline, stops, duration_text, price,
                       source_engine, is_cached=0, details=None, currency="BRL") -> int:
    with connect() as c:
        cur = c.execute(
            "INSERT INTO explore_results (job_id,origin_iata,dest_iata,depart_date,return_date,airline,stops,"
            "duration_text,price,currency,source_engine,is_cached,details_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (job_id, origin, dest, depart, ret, airline, stops, duration_text, price, currency,
             source_engine, int(is_cached), json.dumps(details or {}, ensure_ascii=False)))
        return cur.lastrowid
