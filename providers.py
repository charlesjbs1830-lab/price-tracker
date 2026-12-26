"""Camada unificada e OPCIONAL de APIs gratuitas, com trava local de cota (tabela api_quota).

Nenhuma chave é obrigatória: sem .env (ou com .env vazio) o app usa só fast-flights e curl_cffi.
Parâmetros/formatos conferidos na documentação oficial de cada provedor (ver docstrings).

Tetos locais ficam em ~80-90% da franquia gratuita e podem ser ajustados por env: QUOTA_CAP_<PROVEDOR>
(ex.: QUOTA_CAP_SCRAPERAPI=4500 durante o trial de 7 dias).
"""
import os
import time
from dataclasses import dataclass
from datetime import date

import db

try:                                    # python-dotenv é opcional em tempo de execução
    from dotenv import load_dotenv
    load_dotenv(db.BASE / ".env")
except ImportError:                     # pragma: no cover
    pass

# provider -> config. cap=None => sem cobrança por chamada (apenas contabiliza uso)
PROVIDERS = {
    "travelpayouts": {"label": "Travelpayouts (cache)", "env": ["TRAVELPAYOUTS_TOKEN"], "cap": None, "reset": "monthly"},
    "serpapi":       {"label": "SerpApi (voos+hotéis)", "env": ["SERPAPI_API_KEY"], "cap": 200, "reset": "monthly"},
    "searchapi":     {"label": "SearchAPI.io (voos)", "env": ["SEARCHAPI_API_KEY"], "cap": 90, "reset": "one_time"},
    "zenrows":       {"label": "ZenRows", "env": ["ZENROWS_API_KEY"], "cap": 4000, "reset": "monthly"},
    "zenrows_p25":   {"label": "ZenRows modo 25 cr (chamadas/dia)", "env": ["ZENROWS_API_KEY"], "cap": 6, "reset": "daily"},
    "brightdata":    {"label": "Bright Data Unlocker", "env": ["BRIGHTDATA_API_KEY", "BRIGHTDATA_ZONE"], "cap": 4000, "reset": "monthly"},
    "scraperapi":    {"label": "ScraperAPI", "env": ["SCRAPERAPI_API_KEY"], "cap": 800, "reset": "monthly"},
    "firecrawl":     {"label": "Firecrawl", "env": ["FIRECRAWL_API_KEY"], "cap": 800, "reset": "monthly"},
    "scrapingbee":   {"label": "ScrapingBee", "env": ["SCRAPINGBEE_API_KEY"], "cap": 900, "reset": "one_time"},
    "serper":        {"label": "Serper.dev (descoberta)", "env": ["SERPER_API_KEY"], "cap": 2200, "reset": "one_time"},
    "makcorps":      {"label": "Makcorps demo (hotéis)", "env": ["MAKCORPS_API_KEY"], "cap": 25, "reset": "one_time"},
}
_dead_keys: set[str] = set()            # chaves rejeitadas (401) nesta execução do processo


# ------------------------------------------------------------------ env / flags
def env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def flag(name: str, default=True) -> bool:
    v = env(name).lower()
    return default if not v else v in ("1", "true", "yes", "sim", "on")


def fallbacks_enabled() -> bool:
    return flag("ENABLE_API_FALLBACKS", True)


def configured(provider: str) -> bool:
    cfg = PROVIDERS[provider]
    ok = all(env(v) for v in cfg["env"])
    if provider == "makcorps":
        ok = bool(env("MAKCORPS_API_KEY") or (env("MAKCORPS_USERNAME") and env("MAKCORPS_PASSWORD")))
    return ok and provider not in _dead_keys


def cap_of(provider: str):
    override = env(f"QUOTA_CAP_{provider.upper()}")
    if override:
        try:
            return float(override)
        except ValueError:
            pass
    return PROVIDERS[provider]["cap"]


# ------------------------------------------------------------------ cota (SQLite)
def period_key(provider: str, today: date | None = None) -> str:
    today = today or date.today()
    reset = PROVIDERS[provider]["reset"]
    return {"monthly": today.strftime("%Y-%m"), "daily": today.isoformat(), "one_time": "once"}[reset]


def _row(c, provider: str):
    pk, cap, reset = period_key(provider), cap_of(provider), PROVIDERS[provider]["reset"]
    c.execute("INSERT OR IGNORE INTO api_quota (provider,period_key,credits_used,credit_cap,reset_type,updated_at) "
              "VALUES (?,?,0,?,?,datetime('now','localtime'))", (provider, pk, cap, reset))
    c.execute("UPDATE api_quota SET credit_cap=? WHERE provider=? AND period_key=?", (cap, provider, pk))
    return c.execute("SELECT * FROM api_quota WHERE provider=? AND period_key=?", (provider, pk)).fetchone()


def can_spend(provider: str, cost: float = 1) -> tuple[bool, str]:
    """Nunca chama provedor sem chave, esgotado ou acima do teto local."""
    if not configured(provider):
        return False, "sem chave"
    with db.connect() as c:
        r = _row(c, provider)
    if r["exhausted_permanently"]:
        return False, "esgotada"
    if r["credit_cap"] is not None and r["credits_used"] + cost > r["credit_cap"]:
        return False, f"teto local ({r['credits_used']:.0f}/{r['credit_cap']:.0f})"
    return True, ""


def debit(provider: str, cost: float = 1) -> None:
    """Debita créditos (chamar só quando o provedor cobra: ver regras de cada conector)."""
    with db.connect() as c:
        r = _row(c, provider)
        used = r["credits_used"] + cost
        exhausted = 1 if (r["reset_type"] == "one_time" and r["credit_cap"] is not None
                          and used >= r["credit_cap"]) else r["exhausted_permanently"]
        c.execute("UPDATE api_quota SET credits_used=?, exhausted_permanently=?, updated_at=datetime('now','localtime') "
                  "WHERE provider=? AND period_key=?", (used, exhausted, provider, r["period_key"]))


def mark_exhausted(provider: str, message: str) -> None:
    """Erro HTTP de cota/402: one_time => esgotada para sempre; monthly/daily => esgotada no período."""
    with db.connect() as c:
        r = _row(c, provider)
        if r["reset_type"] == "one_time":
            c.execute("UPDATE api_quota SET exhausted_permanently=1,last_error=?,updated_at=datetime('now','localtime') "
                      "WHERE provider=? AND period_key=?", (message[:300], provider, r["period_key"]))
        else:
            used = r["credit_cap"] if r["credit_cap"] is not None else r["credits_used"]
            c.execute("UPDATE api_quota SET credits_used=?,last_error=?,updated_at=datetime('now','localtime') "
                      "WHERE provider=? AND period_key=?", (used, message[:300], provider, r["period_key"]))


def note_error(provider: str, message: str) -> None:
    with db.connect() as c:
        r = _row(c, provider)
        c.execute("UPDATE api_quota SET last_error=?,updated_at=datetime('now','localtime') "
                  "WHERE provider=? AND period_key=?", (message[:300], provider, r["period_key"]))


def snapshot() -> list[dict]:
    """Linhas para a UI (mês atual / únicas)."""
    out = []
    with db.connect() as c:
        for p, cfg in PROVIDERS.items():
            r = _row(c, p)
            has = configured(p)
            if not has:
                status = "sem chave"
            elif r["exhausted_permanently"]:
                status = "esgotada"
            elif r["credit_cap"] is not None and r["credits_used"] >= r["credit_cap"]:
                status = "teto atingido"
            else:
                status = "ativa"
            out.append({"provider": p, "label": cfg["label"], "configured": has, "reset": cfg["reset"],
                        "used": r["credits_used"], "cap": r["credit_cap"], "status": status,
                        "last_error": r["last_error"]})
    return out


# ------------------------------------------------------------------ HTTP (isolado p/ mocks)
def _request(method: str, url: str, **kw):
    from curl_cffi import requests
    kw.setdefault("timeout", 60)
    return requests.request(method, url, **kw)


def _handle_http_error(provider: str, status: int, text: str) -> None:
    """Erros de cota/credencial: 402 => esgotada; 401 => chave inválida (desliga no processo)."""
    msg = f"HTTP {status}: {(text or '')[:150]}"
    if status == 402:
        mark_exhausted(provider, msg)
    elif status in (401, 403) and provider not in ("firecrawl",):
        _dead_keys.add(provider)
        note_error(provider, msg + " (chave rejeitada)")
    else:
        note_error(provider, msg)


# ================================================================== VOOS
def _parse_google_flights(data: dict) -> list[dict]:
    """Formato comum SerpApi/SearchAPI (engine=google_flights): best_flights/other_flights[]:
    {flights:[{airline, departure_airport:{id,time}, arrival_airport:{id,time}, duration, ...}],
     total_duration, price, layovers}."""
    out = []
    for itin in (data.get("best_flights") or []) + (data.get("other_flights") or []):
        legs, price = itin.get("flights") or [], itin.get("price")
        if not legs or not price:
            continue
        total = itin.get("total_duration") or sum((leg.get("duration") or 0) for leg in legs)
        airlines = []
        for leg in legs:
            if leg.get("airline") and leg["airline"] not in airlines:
                airlines.append(leg["airline"])
        out.append({
            "airlines": airlines, "stops": max(len(legs) - 1, 0), "duration_min": int(total or 0),
            "duration": f"{int(total or 0) // 60}h{int(total or 0) % 60:02d}", "price": float(price),
            "route": " > ".join([(legs[0].get("departure_airport") or {}).get("id", "?")] +
                                [(leg.get("arrival_airport") or {}).get("id", "?") for leg in legs]),
            "departure": (legs[0].get("departure_airport") or {}).get("time", ""),
            "arrival": (legs[-1].get("arrival_airport") or {}).get("time", ""),
            "aircraft": [leg.get("airplane", "") for leg in legs],
        })
    return out


def _search_flights_api(provider, url, params):
    ok, why = can_spend(provider, 1)
    if not ok:
        return None, f"{provider}: {why}"
    try:
        r = _request("GET", url, params=params)
    except Exception as e:
        return None, f"{provider}: rede {type(e).__name__}"
    if r.status_code != 200:
        _handle_http_error(provider, r.status_code, r.text)
        return None, f"{provider}: HTTP {r.status_code}"
    try:
        data = r.json()
    except ValueError:
        return None, f"{provider}: resposta não-JSON"
    if data.get("error"):                       # busca com erro: não é cobrada
        note_error(provider, str(data["error"]))
        return None, f"{provider}: {data['error']}"
    debit(provider, 1)                           # busca bem-sucedida = 1 crédito
    return _parse_google_flights(data), ""


def serpapi_flights(origin, dest, depart, ret=None, adults=1, currency="BRL"):
    """SerpApi engine=google_flights. type: 1=ida e volta, 2=só ida. (cap local 200/mês, compartilhado c/ hotéis)"""
    params = {"engine": "google_flights", "api_key": env("SERPAPI_API_KEY"), "departure_id": origin,
              "arrival_id": dest, "outbound_date": depart, "currency": currency, "adults": adults,
              "type": 1 if ret else 2}
    if ret:
        params["return_date"] = ret
    return _search_flights_api("serpapi", "https://serpapi.com/search", params)


def searchapi_flights(origin, dest, depart, ret=None, adults=1, currency="BRL"):
    """SearchAPI.io engine=google_flights (reserva única, cap local 90)."""
    params = {"engine": "google_flights", "api_key": env("SEARCHAPI_API_KEY"), "departure_id": origin,
              "arrival_id": dest, "outbound_date": depart, "flight_type": "round_trip" if ret else "one_way",
              "show_cheapest_flights": "true", "currency": currency, "adults": adults}
    if ret:
        params["return_date"] = ret
    return _search_flights_api("searchapi", "https://www.searchapi.io/api/v1/search", params)


_last_tp_call = [0.0]


def travelpayouts_prices(origin, dest, depart_month, return_month=None, direct=False, limit=5):
    """Aviasales Data API v3 (preços em CACHE, últimas ~48h). GET /aviasales/v3/prices_for_dates
    Auth: header X-Access-Token. Params: origin, destination, departure_at (YYYY-MM|YYYY-MM-DD),
    return_at (omitir se só ida), one_way, sorting=price, direct, limit, currency, market.
    Sem cobrança por chamada; pausa de 1s entre chamadas. -> (lista normalizada, erro)"""
    if not configured("travelpayouts"):
        return None, "travelpayouts: sem chave"
    wait = 1.0 - (time.time() - _last_tp_call[0])
    if wait > 0:
        time.sleep(wait)
    _last_tp_call[0] = time.time()
    params = {"origin": origin, "destination": dest, "departure_at": depart_month, "sorting": "price",
              "direct": "true" if direct else "false", "limit": limit, "currency": "brl",
              "market": env("TRAVELPAYOUTS_MARKET") or "br", "one_way": "false" if return_month else "true"}
    if return_month:
        params["return_at"] = return_month
    try:
        r = _request("GET", "https://api.travelpayouts.com/aviasales/v3/prices_for_dates",
                     params=params, headers={"X-Access-Token": env("TRAVELPAYOUTS_TOKEN")})
    except Exception as e:
        return None, f"travelpayouts: rede {type(e).__name__}"
    if r.status_code != 200:
        _handle_http_error("travelpayouts", r.status_code, r.text)
        return None, f"travelpayouts: HTTP {r.status_code}"
    try:
        body = r.json()
    except ValueError:
        return None, "travelpayouts: resposta não-JSON"
    if body.get("success") is False:
        note_error("travelpayouts", str(body.get("error")))
        return None, f"travelpayouts: {body.get('error')}"
    debit("travelpayouts", 1)                      # só contabiliza chamadas (sem custo)
    items = body.get("data") or []
    out = []
    for it in items if isinstance(items, list) else []:
        if not it.get("price"):
            continue
        out.append({
            "price": float(it["price"]), "airline": it.get("airline", ""),
            "origin": it.get("origin_airport") or it.get("origin") or origin,
            "destination": it.get("destination_airport") or it.get("destination") or dest,
            "depart": (it.get("departure_at") or "")[:10], "return": (it.get("return_at") or "")[:10] or None,
            "stops": it.get("transfers"), "duration_min": it.get("duration"), "link": it.get("link"),
        })
    return out, ""


# ================================================================== PRODUTOS (fallbacks anti-bot / JS)
@dataclass
class Fetched:
    engine: str          # ex.: zenrows_js, zenrows_js_proxy, brightdata, scraperapi_render, firecrawl...
    provider: str
    status: int          # status do provedor (200/404/410...)
    html: str
    cost: float


def _zenrows(url, js, premium, engine, cost, notes):
    prov = "zenrows"
    params = {"apikey": env("ZENROWS_API_KEY"), "url": url, "js_render": "true" if js else "false"}
    if premium:
        params["premium_proxy"] = "true"
    try:
        r = _request("GET", "https://api.zenrows.com/v1/", params=params, timeout=90)
    except Exception as e:
        notes.append(f"{engine}: rede {type(e).__name__}")
        return None
    if r.status_code in (200, 404, 410):        # 404/410 contam como sucesso (cobrados)
        debit(prov, cost)
        if premium:
            debit("zenrows_p25", 1)
        return Fetched(engine, prov, r.status_code, r.text, cost)
    _handle_http_error(prov, r.status_code, r.text)
    notes.append(f"{engine}: HTTP {r.status_code} (não debitado)")
    return None


def _brightdata(url, notes):
    prov, engine = "brightdata", "brightdata"
    endpoint = env("BRIGHTDATA_ENDPOINT") or "https://ub.api.brightdata.com/request"
    try:
        r = _request("POST", endpoint, json={"zone": env("BRIGHTDATA_ZONE"), "url": url, "format": "raw",
                                             "country": "br"},
                     headers={"Authorization": f"Bearer {env('BRIGHTDATA_API_KEY')}",
                              "Content-Type": "application/json"}, timeout=90)
    except Exception as e:
        notes.append(f"{engine}: rede {type(e).__name__}")
        return None
    if r.status_code == 200:
        debit(prov, 1)
        return Fetched(engine, prov, 200, r.text, 1)
    _handle_http_error(prov, r.status_code, r.text)
    notes.append(f"{engine}: HTTP {r.status_code} (não debitado)")
    return None


def _scraperapi(url, premium, engine, est_cost, notes):
    prov = "scraperapi"
    params = {"api_key": env("SCRAPERAPI_API_KEY"), "url": url, "render": "true"}
    if premium:
        params["premium"] = "true"               # nunca ultra_premium (somente planos pagos)
    try:
        r = _request("GET", "https://api.scraperapi.com/", params=params, timeout=90)
    except Exception as e:
        notes.append(f"{engine}: rede {type(e).__name__}")
        return None
    if r.status_code in (200, 404):
        try:
            cost = float(r.headers.get("sa-credit-cost", est_cost))   # custo real informado no header
        except (TypeError, ValueError):
            cost = est_cost
        debit(prov, cost)
        return Fetched(engine, prov, r.status_code, r.text, cost)
    _handle_http_error(prov, r.status_code, r.text)
    notes.append(f"{engine}: HTTP {r.status_code} (não debitado)")
    return None


def _firecrawl(url, notes):
    prov, engine = "firecrawl", "firecrawl"
    try:
        r = _request("POST", "https://api.firecrawl.dev/v2/scrape",
                     json={"url": url, "formats": ["rawHtml"]},
                     headers={"Authorization": f"Bearer {env('FIRECRAWL_API_KEY')}",
                              "Content-Type": "application/json"}, timeout=90)
    except Exception as e:
        notes.append(f"{engine}: rede {type(e).__name__}")
        return None
    if r.status_code in (404, 500):             # cobrados segundo a política definida
        debit(prov, 1)
    if r.status_code == 200:
        try:
            html = ((r.json() or {}).get("data") or {}).get("rawHtml") or ""
        except ValueError:
            html = ""
        debit(prov, 1)
        return Fetched(engine, prov, 200, html, 1) if html else None
    if r.status_code in (401, 403, 429):         # nunca debitar
        note_error(prov, f"HTTP {r.status_code}")
    else:
        _handle_http_error(prov, r.status_code, r.text) if r.status_code == 402 else note_error(
            prov, f"HTTP {r.status_code}")
    notes.append(f"{engine}: HTTP {r.status_code}")
    return None


def _scrapingbee(url, notes):
    prov, engine = "scrapingbee", "scrapingbee_js"
    try:
        r = _request("GET", "https://app.scrapingbee.com/api/v1/",
                     params={"api_key": env("SCRAPINGBEE_API_KEY"), "url": url, "render_js": "true"}, timeout=90)
    except Exception as e:
        notes.append(f"{engine}: rede {type(e).__name__}")
        return None
    if r.status_code in (200, 404, 410):
        try:
            cost = float(r.headers.get("Spb-cost", 5))
        except (TypeError, ValueError):
            cost = 5
        debit(prov, cost)
        return Fetched(engine, prov, r.status_code, r.text, cost)
    _handle_http_error(prov, r.status_code, r.text)
    notes.append(f"{engine}: HTTP {r.status_code} (não debitado)")
    return None


def iter_product_fetches(url: str, notes: list):
    """Gera, em ordem de cascata, tentativas de baixar o HTML via provedores gratuitos.
    O chamador analisa cada uma e PARA no primeiro preço válido. Só provedores com chave e dentro da cota."""
    if not fallbacks_enabled():
        notes.append("fallbacks desativados (ENABLE_API_FALLBACKS=false)")
        return
    cheapest = flag("PREFER_CHEAPEST_CREDITS", True)

    def gate(p, cost):
        ok, why = can_spend(p, cost)
        if not ok and why != "sem chave":
            notes.append(f"{p}: {why}")
        return ok

    # 1) ZenRows: JS sem proxy premium (5 cr) -> JS + premium (25 cr, máx. 6 chamadas/dia)
    if configured("zenrows"):
        steps = [(True, False, "zenrows_js", 5), (True, True, "zenrows_js_proxy", 25)]
        for js, premium, engine, cost in (steps if cheapest else steps[1:]):
            if premium and not gate("zenrows_p25", 1):
                continue
            if gate("zenrows", cost):
                if f := _zenrows(url, js, premium, engine, cost, notes):
                    yield f
    # 2) Bright Data Web Unlocker (1 crédito por sucesso)
    if configured("brightdata") and gate("brightdata", 1):
        if f := _brightdata(url, notes):
            yield f
    # 3) ScraperAPI: render (10) -> premium+render (25)
    if configured("scraperapi"):
        steps = [(False, "scraperapi_render", 10), (True, "scraperapi_premium_render", 25)]
        for premium, engine, cost in (steps if cheapest else steps[1:]):
            if gate("scraperapi", cost):
                if f := _scraperapi(url, premium, engine, cost, notes):
                    yield f
    # 4) Firecrawl (rawHtml, 1 crédito)
    if configured("firecrawl") and gate("firecrawl", 1):
        if f := _firecrawl(url, notes):
            yield f
    # 5) ScrapingBee (render_js = 5 créditos)
    if configured("scrapingbee") and gate("scrapingbee", 5):
        if f := _scrapingbee(url, notes):
            yield f


# ================================================================== AUXILIAR (descoberta; não define preço final)
def search_product_urls(query: str, num: int = 10) -> list[dict]:
    """Serper.dev: POST https://google.serper.dev/search (header X-API-KEY; JSON q, gl, hl).
    Retorna [{'title','link','snippet'}] de `organic`. one_time, cap local 2200."""
    ok, why = can_spend("serper", 1)
    if not ok:
        raise RuntimeError(f"Serper indisponível: {why}")
    r = _request("POST", "https://google.serper.dev/search",
                 json={"q": query, "gl": "br", "hl": "pt-br", "num": num},
                 headers={"X-API-KEY": env("SERPER_API_KEY"), "Content-Type": "application/json"})
    if r.status_code != 200:
        _handle_http_error("serper", r.status_code, r.text)
        raise RuntimeError(f"Serper HTTP {r.status_code}")
    debit("serper", 1)
    return [{"title": o.get("title"), "link": o.get("link"), "snippet": o.get("snippet")}
            for o in (r.json().get("organic") or [])]


# ================================================================== HOTÉIS (Fase 2 - helpers isolados)
def serpapi_call(params: dict) -> tuple[dict | None, str]:
    """Chamada genérica ao SerpApi (compartilha o teto mensal de 200 com voos)."""
    ok, why = can_spend("serpapi", 1)
    if not ok:
        return None, f"serpapi: {why}"
    try:
        r = _request("GET", "https://serpapi.com/search", params={**params, "api_key": env("SERPAPI_API_KEY")})
    except Exception as e:
        return None, f"serpapi: rede {type(e).__name__}"
    if r.status_code != 200:
        _handle_http_error("serpapi", r.status_code, r.text)
        return None, f"serpapi: HTTP {r.status_code}"
    data = r.json()
    if data.get("error"):
        note_error("serpapi", str(data["error"]))
        return None, f"serpapi: {data['error']}"
    debit("serpapi", 1)
    return data, ""
