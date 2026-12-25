"""SQLite helpers (data/prices.db)."""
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
    captured_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS run_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_id INTEGER,
    status TEXT NOT NULL,              -- 'ok' | 'error'
    http_code INTEGER,
    message TEXT,
    debug_file TEXT,
    ran_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_ph_target ON price_history(target_id, captured_at);
"""


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with connect() as c:
        c.executescript(SCHEMA)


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


_SERIES_SQL = "COALESCE(json_extract(details_json,'$.series_key'),'')=?"


def series_totals(target_id, series_key="", before_id=None) -> list[float]:
    """total_price (disponíveis) apenas da MESMA série (ex.: mesmas datas/tipo de voo)."""
    sql = f"SELECT total_price FROM price_history WHERE target_id=? AND available=1 AND {_SERIES_SQL}"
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
               available=True, details=None, series_key="", sanity_drop_pct=60) -> dict:
    """Grava a leitura. Retorna os details gravados (inclui needs_review/review_reason se aplicável)."""
    details = dict(details or {})
    details["series_key"] = series_key
    if available and sanity_drop_pct:
        reason = sanity_review(target_id, series_key, base_price + extra_cost, sanity_drop_pct)
        if reason:
            details["needs_review"] = True
            details["review_reason"] = reason
    with connect() as c:
        c.execute(
            "INSERT INTO price_history (target_id,vendor,base_price,extra_cost,total_price,currency,available,details_json)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (target_id, vendor, base_price, extra_cost, base_price + extra_cost, currency,
             int(available), json.dumps(details, ensure_ascii=False)),
        )
    return details


def log_run(target_id, status, message="", http_code=None, debug_file=None) -> None:
    with connect() as c:
        c.execute(
            "INSERT INTO run_logs (target_id,status,http_code,message,debug_file) VALUES (?,?,?,?,?)",
            (target_id, status, http_code, message, debug_file),
        )
