"""Interface local: uvicorn app:app --reload"""
import json
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI, Form, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

import db
import runner

_lock = threading.Lock()
_status = {"running": False}


@asynccontextmanager
async def lifespan(app):
    db.init_db()
    yield


app = FastAPI(title="Comparador de Preços", lifespan=lifespan)
templates = Jinja2Templates(directory=str(db.BASE / "templates"))


def _rows():
    out = []
    with db.connect() as c:
        for t in c.execute("SELECT * FROM targets ORDER BY active DESC, id"):
            last = c.execute("SELECT * FROM price_history WHERE target_id=? ORDER BY id DESC LIMIT 1",
                             (t["id"],)).fetchone()
            # histórico/média/mínimo apenas da MESMA série (mesmas datas/tipo de voo) da última leitura
            skey = (json.loads(last["details_json"]).get("series_key") or "") if last else ""
            h = c.execute(
                "SELECT MIN(total_price) mn, AVG(total_price) av, COUNT(*) n FROM price_history "
                "WHERE target_id=? AND available=1 AND COALESCE(json_extract(details_json,'$.series_key'),'')=?",
                (t["id"], skey)).fetchone()
            other = c.execute(
                "SELECT COUNT(*) FROM price_history WHERE target_id=? AND "
                "COALESCE(json_extract(details_json,'$.series_key'),'')<>?", (t["id"], skey)).fetchone()[0]
            log = c.execute("SELECT * FROM run_logs WHERE target_id=? ORDER BY id DESC LIMIT 1",
                            (t["id"],)).fetchone()
            meta = json.loads(t["metadata_json"] or "{}")
            details = json.loads(last["details_json"]) if last else {}
            if t["vertical"] == "product":
                link = t["url_or_query"]
            else:
                link = details.get("query_url")
            diff = None
            if last and h["av"]:
                diff = (last["total_price"] - h["av"]) / h["av"] * 100
            out.append({
                "t": t, "meta": meta, "last": last, "details": details, "min": h["mn"],
                "n": h["n"], "diff": diff, "link": link, "log": log,
                "other_series": other, "review": bool(details.get("needs_review")),
                "alert": bool(last and t["target_price"] and last["total_price"] <= t["target_price"]
                              and not details.get("needs_review")),
            })
    return out


@app.get("/")
def index(request: Request, msg: str = ""):
    return templates.TemplateResponse(request, "index.html",
                                      {"rows": _rows(), "running": _status["running"], "msg": msg})


@app.post("/targets/product")
def add_product(label: str = Form(...), url: str = Form(...), price_selector: str = Form(""),
                shipping_selector: str = Form(""), out_of_stock_selector: str = Form(""),
                target_price: str = Form("")):
    meta = {}
    if price_selector.strip():
        meta["price_selector"] = price_selector.strip()
    if shipping_selector.strip():
        meta["shipping_selector"] = shipping_selector.strip()
    if out_of_stock_selector.strip():
        meta["out_of_stock_selector"] = out_of_stock_selector.strip()
    db.add_target("product", label, url.strip(), meta, _num(target_price))
    return RedirectResponse("/", 303)


@app.post("/targets/flight")
def add_flight(label: str = Form(...), route: str = Form(...), depart: str = Form(...),
               ret: str = Form(""), adults: int = Form(1), carry_on_bags: int = Form(0),
               checked_bags: int = Form(0), target_price: str = Form("")):
    meta = {"depart": depart, "adults": adults, "carry_on_bags": carry_on_bags,
            "checked_bags": checked_bags}
    if ret:
        meta["return"] = ret
    db.add_target("flight", label, route.strip().upper(), meta, _num(target_price))
    return RedirectResponse("/", 303)


@app.post("/targets/{tid}/toggle")
def toggle(tid: int):
    with db.connect() as c:
        c.execute("UPDATE targets SET active = 1 - active WHERE id=?", (tid,))
    return RedirectResponse("/", 303)


def _job(only_id=None):
    """Executa em thread própria; o lock já foi adquirido por run_now."""
    try:
        runner.run_all(delay=True, only_id=only_id)
    except Exception as e:  # nunca deixar o lock preso
        print(f"[coleta] erro inesperado: {e}")
    finally:
        _status["running"] = False
        _lock.release()


@app.post("/run")
def run_now(tid: int | None = Form(None)):
    """Dispara a coleta em background e responde na hora. Só uma coleta por vez."""
    if not _lock.acquire(blocking=False):
        return RedirectResponse("/?msg=busy", 303)
    _status["running"] = True
    threading.Thread(target=_job, args=(tid,), daemon=True).start()
    return RedirectResponse("/?msg=started", 303)


def _num(s: str):
    s = (s or "").strip().replace(",", ".")
    return float(s) if s else None
