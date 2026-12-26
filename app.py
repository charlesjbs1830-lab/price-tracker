"""Interface local: uvicorn app:app --reload"""
import json
import threading
from contextlib import asynccontextmanager
from urllib.parse import quote_plus

from fastapi import FastAPI, Form, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

import db
import locations
import providers
import runner
from collectors import explorer

_lock = threading.Lock()
_status = {"running": False}


@asynccontextmanager
async def lifespan(app):
    db.init_db()
    explorer.mark_interrupted_jobs()
    yield


app = FastAPI(title="Comparador de Preços", lifespan=lifespan)
templates = Jinja2Templates(directory=str(db.BASE / "templates"))


def _rows():
    out = []
    with db.connect() as c:
        for t in c.execute("SELECT * FROM targets ORDER BY active DESC, id"):
            last = c.execute("SELECT * FROM price_history WHERE target_id=? ORDER BY id DESC LIMIT 1",
                             (t["id"],)).fetchone()
            # histórico/média/mínimo apenas da MESMA série e APENAS leituras ao vivo (is_cached=0, needs_review=0)
            skey = (json.loads(last["details_json"]).get("series_key") or "") if last else ""
            h = c.execute(
                f"SELECT MIN(total_price) mn, AVG(total_price) av, COUNT(*) n FROM price_history "
                f"WHERE target_id=? AND {db.LIVE_ONLY_SQL} AND {db.SERIES_SQL}",
                (t["id"], skey)).fetchone()
            other = c.execute(
                f"SELECT COUNT(*) FROM price_history WHERE target_id=? AND "
                f"COALESCE(json_extract(details_json,'$.series_key'),'')<>?", (t["id"], skey)).fetchone()[0]
            log = c.execute("SELECT * FROM run_logs WHERE target_id=? ORDER BY id DESC LIMIT 1",
                            (t["id"],)).fetchone()
            meta = json.loads(t["metadata_json"] or "{}")
            details = json.loads(last["details_json"]) if last else {}
            link = t["url_or_query"] if t["vertical"] == "product" else details.get("query_url")
            last_is_live = bool(last and not last["is_cached"] and not details.get("needs_review"))
            diff = None
            if last_is_live and h["av"]:
                diff = (last["total_price"] - h["av"]) / h["av"] * 100
            out.append({
                "t": t, "meta": meta, "last": last, "details": details, "min": h["mn"],
                "n": h["n"], "diff": diff, "link": link, "log": log,
                "other_series": other, "review": bool(details.get("needs_review")),
                "alert": bool(last_is_live and t["target_price"] and last["total_price"] <= t["target_price"]),
            })
    return out


def _explore_context(job_id: int | None):
    with db.connect() as c:
        if job_id:
            job = c.execute("SELECT * FROM explore_jobs WHERE id=?", (job_id,)).fetchone()
        else:
            job = c.execute("SELECT * FROM explore_jobs ORDER BY id DESC LIMIT 1").fetchone()
        results = []
        if job:
            for r in c.execute("SELECT * FROM explore_results WHERE job_id=? ORDER BY price ASC, id ASC",
                               (job["id"],)):
                d = json.loads(r["details_json"] or "{}")
                results.append({**dict(r), "details": d})
        recent_jobs = c.execute("SELECT id, origin_raw, dest_raw, period_raw, status, completed_queries, "
                                "planned_queries FROM explore_jobs ORDER BY id DESC LIMIT 5").fetchall()
    return job, results, recent_jobs


def _render(request: Request, msg: str = "", err: str = "", job_id: int | None = None, status_code: int = 200):
    job, exp_results, recent_jobs = _explore_context(job_id)
    explore_running = explorer.is_running() or bool(job and job["status"] in ("running", "queued"))
    return templates.TemplateResponse(
        request, "index.html",
        {
            "rows": _rows(),
            "running": _status["running"],
            "msg": msg,
            "err": err,
            "job": job,
            "exp_results": exp_results,
            "recent_jobs": recent_jobs,
            "explore_running": explore_running,
            "quotas": providers.snapshot(),
            "tp_configured": providers.configured("travelpayouts"),
        },
        status_code=status_code,
    )


@app.get("/")
def index(request: Request, msg: str = "", err: str = "", job_id: int | None = None):
    return _render(request, msg=msg, err=err, job_id=job_id)


# ------------------------------------------------------------------ Explorador de Voos
@app.post("/explore")
def start_explore(
    request: Request,
    origin: str = Form(...),
    dest: str = Form(...),
    period: str = Form(""),
    duration: str = Form(""),
    trip_type: str = Form("round-trip"),
    mode: str = Form("rapido"),
    adults: int = Form(1),
    carry_on_bags: int = Form(0),
    checked_bags: int = Form(0),
    use_cache: str = Form(""),
):
    if explorer.is_running():
        return _render(request, err="Já existe uma busca do Explorador em andamento. Aguarde ou cancele.",
                       status_code=409)
    try:
        dur = int(duration) if duration.strip() else None
        jid = explorer.create(
            origin, dest, period, trip_type=trip_type, duration=dur, mode=mode,
            adults=adults, carry=carry_on_bags, checked=checked_bags, use_cache=bool(use_cache),
        )
    except ValueError as e:
        return _render(request, err=str(e), status_code=400)
    if not explorer.start(jid):
        db.update_job(jid, status="cancelled")
        return _render(request, err="Já existe uma busca do Explorador em andamento.", status_code=409)
    return RedirectResponse(f"/?job_id={jid}&msg=explore_started", 303)


@app.post("/explore/{job_id}/cancel")
def cancel_explore(job_id: int):
    explorer.cancel(job_id)
    return RedirectResponse(f"/?job_id={job_id}&msg=explore_cancelling", 303)


@app.post("/explore/results/{res_id}/refine")
def refine_explore(request: Request, res_id: int):
    if explorer.is_running():
        return _render(request, err="Já existe uma busca do Explorador em andamento.", status_code=409)
    try:
        jid = explorer.create_refine(res_id)
    except ValueError as e:
        return _render(request, err=str(e), status_code=400)
    if not explorer.start(jid):
        db.update_job(jid, status="cancelled")
        return _render(request, err="Já existe uma busca do Explorador em andamento.", status_code=409)
    return RedirectResponse(f"/?job_id={jid}&msg=explore_started", 303)


@app.post("/explore/results/{res_id}/promote")
def promote_explore(request: Request, res_id: int, target_price: str = Form("")):
    try:
        explorer.promote_to_target(res_id, _num(target_price))
    except ValueError as e:
        return _render(request, err=str(e), status_code=400)
    return RedirectResponse("/?msg=promoted", 303)


# ------------------------------------------------------------------ Monitor (targets)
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
def add_flight(request: Request, label: str = Form(...), route: str = Form(...), depart: str = Form(...),
               ret: str = Form(""), adults: int = Form(1), carry_on_bags: int = Form(0),
               checked_bags: int = Form(0), target_price: str = Form("")):
    clean = route.strip().upper().replace(" ", "")
    parts = clean.split("-") if "-" in clean else []
    if len(parts) != 2 or not (locations.is_iata(parts[0]) and locations.is_iata(parts[1])):
        return _render(
            request,
            err=(f"Rota inválida '{route}'. Use códigos IATA de 3 letras (ex.: VIX-GRU, GRU-FCO). "
                 f"Para países ou regiões (ex.: EUA, Itália), use o Explorador de Voos no topo."),
            status_code=400,
        )
    meta = {"depart": depart, "adults": adults, "carry_on_bags": carry_on_bags,
            "checked_bags": checked_bags}
    if ret:
        meta["return"] = ret
    db.add_target("flight", label, clean, meta, _num(target_price))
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
