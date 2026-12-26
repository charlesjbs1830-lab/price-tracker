"""Testes locais (sem internet): python tests/test_explorer_and_providers.py
Valida:
  1. api_quota: reset mensal, esgotamento one_time (cap + HTTP 402), sem chave/acima do teto,
     erros não cobráveis não debitam.
  2. Cascata de produtos: curl_cffi bloqueado -> ZenRows -> Bright Data -> ScraperAPI -> Firecrawl -> ScrapingBee.
  3. Separação de is_cached=1 fora da mediana/mínimo ao vivo e fora dos alertas.
  4. Validação IATA na UI ("EUA" rejeitado no + Novo voo).
  5. Resolver de locais/períodos e circuit breaker do Explorador.
"""
import os
import sys
import tempfile
from datetime import date
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import db  # noqa: E402

tmp = Path(tempfile.mkdtemp())
db.DB_PATH = tmp / "prices.db"
db.BASE = tmp
db.init_db()

import locations  # noqa: E402
import providers  # noqa: E402
import collectors.products as P  # noqa: E402
import collectors.explorer as E  # noqa: E402
import app as web_app  # noqa: E402

P.DEBUG_DIR = tmp / "debug"
E.sleep = lambda s: None
locations.LOC_FILE = ROOT / "data" / "locations.json"
web_app.templates = web_app.Jinja2Templates(directory=str(ROOT / "templates"))

fails = []


def check(name, cond, detail=""):
    print(("PASS" if cond else "FAIL"), name, (f"({detail})" if detail else ""))
    if not cond:
        fails.append(name)


# ------------------------------------------------------------------ 1. api_quota
# limpar env de provedores para garantir estado isolado
for k in list(os.environ):
    if k.endswith("_API_KEY") or k in ("TRAVELPAYOUTS_TOKEN", "BRIGHTDATA_ZONE", "MAKCORPS_USERNAME", "MAKCORPS_PASSWORD"):
        os.environ.pop(k, None)
providers._dead_keys.clear()

ok, why = providers.can_spend("zenrows", 5)
check("sem chave não pode gastar", not ok and why == "sem chave", why)

# reset mensal: muda period_key quando mês muda
pk_jan = providers.period_key("serpapi", date(2027, 1, 15))
pk_fev = providers.period_key("serpapi", date(2027, 2, 1))
check("period_key mensal muda por mês", pk_jan == "2027-01" and pk_fev == "2027-02")

os.environ["SERPAPI_API_KEY"] = "test_serp"
with db.connect() as c:
    c.execute("INSERT OR REPLACE INTO api_quota (provider,period_key,credits_used,credit_cap,reset_type) "
              "VALUES ('serpapi','2026-11',200,200,'monthly')")
ok, why = providers.can_spend("serpapi", 1)
check("reset mensal libera mês novo", ok, why)

# teto local impede gastar acima do cap
providers.debit("serpapi", 200)
ok, why = providers.can_spend("serpapi", 1)
check("acima do teto mensal bloqueado", not ok and "teto local" in why, why)

# one_time: cap e HTTP 402 esgotam permanentemente
os.environ["SEARCHAPI_API_KEY"] = "test_search"
providers.debit("searchapi", 90)
ok, why = providers.can_spend("searchapi", 1)
check("one_time esgota ao atingir teto", not ok and why == "esgotada", why)

os.environ["SCRAPINGBEE_API_KEY"] = "test_bee"
providers._handle_http_error("scrapingbee", 402, "Payment Required")
ok, why = providers.can_spend("scrapingbee", 5)
check("one_time HTTP 402 marca esgotada", not ok and why == "esgotada", why)

# erro não cobrável (429 no ZenRows) NÃO debita
os.environ["ZENROWS_API_KEY"] = "test_zen"
calls = []


def fake_req(method, url, **kw):
    calls.append((method, url, kw.get("params"), kw.get("json")))
    if "zenrows.com" in url:
        return SimpleNamespace(status_code=429, text="Too Many Requests", headers={})
    return SimpleNamespace(status_code=500, text="err", headers={})


providers._request = fake_req
notes = []
list(providers.iter_product_fetches("https://exemplo.com/p", notes))
snap = {q["provider"]: q for q in providers.snapshot()}
check("zenrows 429 não debita créditos", snap["zenrows"]["used"] == 0, str(snap["zenrows"]))

# ------------------------------------------------------------------ 2. Cascata de fallback de produtos
# curl_cffi bloqueado (403) -> ZenRows falha (429) -> Bright Data sucesso -> para antes de ScraperAPI!
os.environ["BRIGHTDATA_API_KEY"] = "bd_key"
os.environ["BRIGHTDATA_ZONE"] = "unlocker"
os.environ["SCRAPERAPI_API_KEY"] = "sc_key"
called_urls = []


def fake_req_cascade(method, url, **kw):
    called_urls.append(url)
    if "zenrows.com" in url:
        return SimpleNamespace(status_code=429, text="rate limit", headers={})
    if "brightdata.com" in url:
        return SimpleNamespace(status_code=200, text='<html><span class="p">R$ 350,00</span></html>', headers={})
    if "scraperapi.com" in url:
        raise AssertionError("ScraperAPI não deveria ser chamado após Bright Data devolver preço válido")
    return SimpleNamespace(status_code=404, text="", headers={})


providers._request = fake_req_cascade
P.requests = SimpleNamespace(get=lambda *a, **kw: SimpleNamespace(status_code=403, text="Forbidden"))

tid = db.add_target("product", "cascata", "https://loja.exemplo/item", {"price_selector": ".p"})
res = P.collect(db.get_target(tid))
check(
    "cascata curl_cffi(403)->ZenRows(429)->BrightData(200) para no primeiro válido",
    res["ok"] and res["source_engine"] == "brightdata" and abs(res["total"] - 350.0) < 0.01
    and not any("scraperapi" in u for u in called_urls),
    res["message"],
)

# ------------------------------------------------------------------ 3. is_cached=1 fora da mediana e dos alertas
fid = db.add_target("flight", "cache_test", "VIX-GRU", {"depart": "2027-02-10"}, target_price=500.0)
db.save_price(fid, "Gol", 400.0, source_engine="travelpayouts_cache", is_cached=1, series_key="s1")
db.save_price(fid, "LATAM", 900.0, source_engine="fast_flights", is_cached=0, series_key="s1")
totals = db.series_totals(fid, "s1")
rows_ui = {r["t"]["id"]: r for r in web_app._rows()}
check(
    "is_cached=1 excluído da mediana/mínimo e sem alerta",
    totals == [900.0] and rows_ui[fid]["min"] == 900.0 and not rows_ui[fid]["alert"],
    f"totals={totals}, min={rows_ui[fid]['min']}, alert={rows_ui[fid]['alert']}",
)

# Se a ÚLTIMA leitura for is_cached=1 abaixo do target_price, também não dispara alerta
fid2 = db.add_target("flight", "cache_last", "VIX-GRU", {"depart": "2027-02-10"}, target_price=500.0)
db.save_price(fid2, "Gol", 300.0, source_engine="travelpayouts_cache", is_cached=1, series_key="s1")
rows_ui2 = {r["t"]["id"]: r for r in web_app._rows()}
check("última leitura em cache não dispara alerta", not rows_ui2[fid2]["alert"])

# ------------------------------------------------------------------ 4. Validação IATA na UI
req_dummy = SimpleNamespace(url="/targets/flight", scope={"type": "http"})
r_bad = web_app.add_flight(req_dummy, label="EUA", route="EUA", depart="2027-02-10")
body_bad = r_bad.body.decode("utf-8")
check(
    "rota 'EUA' rejeitada no + Novo voo",
    r_bad.status_code == 400 and "Explorador" in body_bad,
    f"status={r_bad.status_code}",
)
r_bad2 = web_app.add_flight(req_dummy, label="x", route="VIX-ZZZ", depart="2027-02-10")
check("IATA inexistente 'ZZZ' rejeitado", r_bad2.status_code == 400)

# ------------------------------------------------------------------ 5. Locations + Explorador (circuit breaker)
o = locations.resolve_place("Vitória ES")
d = locations.resolve_place("Itália")
per = locations.parse_period("2027", today=date(2026, 12, 25))
check(
    "locations resolve Vitória ES -> VIX, Itália -> FCO/MXP, 2027 recorta janela",
    o["tier1"] == ["VIX"] and d["tier1"] == ["FCO", "MXP"] and len(per["months"]) > 0 and len(per["skipped"]) > 0,
    f"meses={len(per['months'])}, ignorados={len(per['skipped'])}",
)

# Circuit breaker após 2 erros seguidos
import collectors.flights as F  # noqa: E402

F.live_search = lambda *a, **kw: {"options": [], "engine": None, "query_url": "", "errors": ["falha mock"]}
jid = E.create("Vitória ES", "Itália", "2027", mode="rapido", max_queries=6, today=date(2026, 12, 25))
E.run_job(jid)
job = db.get_job(jid)
check(
    "circuit breaker para após 2 erros seguidos (partial_stopped)",
    job["status"] == "partial_stopped" and job["completed_queries"] == 2,
    f"status={job['status']}, done={job['completed_queries']}",
)

print("\nFALHAS:" if fails else "\nTODOS OK", fails or "")
sys.exit(1 if fails else 0)
