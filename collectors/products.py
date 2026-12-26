"""Coletor de produtos: curl_cffi (impersonate="chrome") + BeautifulSoup.

Ordem de extração do preço (por target):
  1. CSS manual (price_selector, + price_cents_selector opcional)
  2. JSON-LD Schema.org (Product/Offer/AggregateOffer: price/lowPrice + availability)
  3. Meta tags (product:price:amount, og:price:amount, itemprop=price)
Se (1) estiver configurado e falhar, cai para (2) e (3). Fonte usada fica em details_json.price_source.

metadata_json (tudo opcional, mas é preciso ao menos um método funcionar):
{
  "price_selector": ".preco-final",
  "price_cents_selector": ".centavos",       # lojas que separam reais e centavos
  "price_attr": null,                        # ler de atributo (ex.: "content")
  "shipping_selector": ".frete",
  "out_of_stock_selector": ".indisponivel",
  "out_of_stock_text": ["indisponível", "esgotado"],
  "vendor": "MinhaLoja",
  "headers": {"Accept-Language": "pt-BR"},
  "sanity_check": true,                      # padrão true; false desliga
  "sanity_drop_pct": 60
}
Cascata: curl_cffi (0 crédito) -> SOMENTE se blocked/preço ausente: fallbacks opcionais de providers.py
(ZenRows -> Bright Data -> ScraperAPI -> Firecrawl -> ScrapingBee), parando no primeiro preço válido.
Resultado: {"ok", "status": ok|error|blocked, "http_code", "message", "debug_file", "total", "needs_review", "source_engine"}
"""
import json
import re
from datetime import datetime
from urllib.parse import urlparse

from bs4 import BeautifulSoup
from curl_cffi import requests

import db
import providers

DEBUG_DIR = db.BASE / "debug"
_NUM = re.compile(r"\d[\d.,]*")
# "12x de R$ 108,33", "em até 10x R$ 99,90 sem juros", "3 x 50,00"
_INSTALL = re.compile(
    r"(?:em\s+at[eé]\s+)?\b\d{1,2}\s*[xX]\s*(?:de\s*)?(?:R\$\s*)?\d[\d.,]*(?:\s*(?:sem\s+juros|s/\s*juros))?",
    re.I)
BLOCK_MARKERS = ("captcha", "just a moment", "attention required", "robot check",
                 "verify you are human", "unusual traffic", "access denied")
OOS_SCHEMA = ("outofstock", "soldout", "discontinued", "oos")


def norm(text: str | None) -> str:
    """Normaliza \\xa0 e espaços repetidos."""
    return re.sub(r"\s+", " ", (text or "").replace("\xa0", " ").replace("\u202f", " ")).strip()


def parse_brl(text: str | None) -> float | None:
    """'R$ 1.299,90' -> 1299.90 ; '1299.90' -> 1299.90 ; 'R$ 49' -> 49.0"""
    m = _NUM.search(norm(text))
    if not m:
        return None
    s = m.group(0).rstrip(".,")
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    elif s.count(".") > 1:
        s = s.replace(".", "")
    elif "." in s and len(s.split(".")[1]) == 3:
        s = s.replace(".", "")
    try:
        return float(s)
    except ValueError:
        return None


def parse_machine(value) -> float | None:
    """Valor de JSON-LD/meta: normalmente '1299.90' (ponto decimal); cai em parse_brl se vier BR."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = norm(str(value))
    if re.fullmatch(r"\d+(\.\d+)?", s):
        return float(s)
    return parse_brl(s)


def strip_installments(text: str) -> str:
    return norm(_INSTALL.sub(" ", norm(text)))


def _save_debug(target_id: int, html: str) -> str:
    DEBUG_DIR.mkdir(exist_ok=True)
    path = DEBUG_DIR / f"{target_id}_{datetime.now():%Y%m%d_%H%M%S}.html"
    path.write_text(html or "", encoding="utf-8")
    return str(path.relative_to(db.BASE))


def _read(el, attr):
    return el.get(attr) if attr else el.get_text(" ", strip=True)


# ---------- extratores ----------
def extract_css(soup, meta):
    sel = meta.get("price_selector")
    if not sel:
        return None
    attr = meta.get("price_attr")
    for el in soup.select(sel):                      # varre todos: ignora parcelas e pega o 1º valor válido
        raw = norm(_read(el, attr))
        if not raw:
            continue
        cleaned = strip_installments(raw)
        if cleaned != raw and not _NUM.search(cleaned):
            continue                                  # elemento era só parcelamento
        csel = meta.get("price_cents_selector")
        if csel:
            cel = soup.select_one(csel)
            digits = re.sub(r"\D", "", _read(cel, None) if cel else "")
            whole = re.sub(r"\D", "", cleaned.split(",")[0])
            if whole and digits:
                return int(whole) + int(digits[:2].ljust(2, "0")) / 100
            continue
        price = parse_brl(cleaned)
        if price is not None:
            return price
    return None


def _walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


def extract_jsonld(soup):
    """-> (price|None, available|None)"""
    for tag in soup.find_all("script", type=re.compile("ld\\+json", re.I)):
        try:
            data = json.loads(tag.string or tag.get_text() or "")
        except (ValueError, TypeError):
            continue
        for node in _walk(data):
            types = node.get("@type")
            types = [types] if isinstance(types, str) else (types or [])
            if "Product" not in types and "ProductGroup" not in types:
                continue
            for offer in _walk(node.get("offers")):
                price = parse_machine(offer.get("price"))
                if price is None:
                    price = parse_machine(offer.get("lowPrice"))
                if price is None:
                    continue
                avail = str(offer.get("availability", "")).lower()
                available = None if not avail else not any(k in avail for k in OOS_SCHEMA)
                return price, available
    return None, None


def extract_meta(soup):
    for key in ("product:price:amount", "og:price:amount", "product:sale_price:amount"):
        tag = soup.find("meta", attrs={"property": key}) or soup.find("meta", attrs={"name": key})
        if tag and (p := parse_machine(tag.get("content"))) is not None:
            return p
    tag = soup.find(attrs={"itemprop": "price"})
    if tag and (p := parse_machine(tag.get("content") or tag.get_text())) is not None:
        return p
    return None


def looks_blocked(html: str, soup, deep: bool) -> str | None:
    title = norm(soup.title.get_text()).lower() if soup.title else ""
    for m in BLOCK_MARKERS:
        if m in title:
            return f"título contém '{m}'"
    if deep:
        low = html.lower()
        for m in BLOCK_MARKERS:
            if m in low:
                return f"HTML contém '{m}' e nenhum preço extraído"
    return None


def analyze(target, meta, code, html, engine, save_debug=True) -> dict:
    """Pipeline sobre um HTML já baixado: bloqueio -> estoque -> CSS -> JSON-LD -> meta -> sanidade."""
    tid, url = target["id"], target["url_or_query"]

    def dbg():
        return _save_debug(tid, html) if save_debug else None

    soup = BeautifulSoup(html, "html.parser")
    if reason := looks_blocked(html, soup, deep=False):      # bloqueio disfarçado de 200 (título)
        return {"ok": False, "status": "blocked", "http_code": code, "source_engine": engine,
                "message": f"Bloqueio disfarçado (HTTP {code}): {reason}", "debug_file": dbg()}

    # estoque (regras manuais)
    if (oos := meta.get("out_of_stock_selector")) and soup.select_one(oos):
        return {"ok": True, "status": "ok", "http_code": code, "message": "Sem estoque (ignorado)",
                "skipped": True, "source_engine": engine}
    page_text = norm(soup.get_text(" ")).lower()
    for t in meta.get("out_of_stock_text") or []:
        if t.lower() in page_text:
            return {"ok": True, "status": "ok", "http_code": code, "skipped": True, "source_engine": engine,
                    "message": f"Sem estoque ('{t}') (ignorado)"}

    # extração com fallback: css -> jsonld -> meta
    tried, price, source = [], None, None
    ld_price, ld_avail = extract_jsonld(soup)
    if meta.get("price_selector"):
        tried.append("css")
        price = extract_css(soup, meta)
        source = "css" if price is not None else None
    if price is None:
        tried.append("jsonld")
        if ld_price is not None:
            price, source = ld_price, "jsonld"
    if price is None:
        tried.append("meta")
        price = extract_meta(soup)
        source = "meta" if price is not None else None

    if price is None:
        if reason := looks_blocked(html, soup, deep=True):
            return {"ok": False, "status": "blocked", "http_code": code, "source_engine": engine,
                    "message": f"Bloqueio disfarçado (HTTP {code}): {reason}", "debug_file": dbg()}
        return {"ok": False, "status": "error", "http_code": code, "source_engine": engine, "js_suspect": True,
                "message": f"Preço ausente no HTML bruto (tentado: {', '.join(tried)}) - pode ser renderizado por JS",
                "debug_file": dbg()}

    if ld_avail is False:
        return {"ok": True, "status": "ok", "http_code": code, "skipped": True, "source_engine": engine,
                "message": "Sem estoque segundo JSON-LD (ignorado)"}

    extra = 0.0
    if (ssel := meta.get("shipping_selector")) and (sel_el := soup.select_one(ssel)):
        extra = parse_brl(strip_installments(sel_el.get_text(" "))) or 0.0   # "Grátis" -> 0

    vendor = meta.get("vendor") or urlparse(url).netloc
    saved = db.save_price(
        tid, vendor, price, extra, "BRL", True,
        {"url": url, "price_source": source, "sources_tried": tried},
        series_key="", sanity_drop_pct=(meta.get("sanity_drop_pct", 60) if meta.get("sanity_check", True) else None),
        source_engine=engine, is_cached=0)
    review = bool(saved.get("needs_review"))
    msg = f"R$ {price:.2f} (+ frete R$ {extra:.2f}) via {source} [{engine}]"
    if review:
        msg += f" | REVISAR: {saved['review_reason']}"
    return {"ok": True, "status": "ok", "http_code": code, "message": msg, "source_engine": engine,
            "total": price + extra, "price_source": source, "needs_review": review}


def collect(target) -> dict:
    tid, url = target["id"], target["url_or_query"]
    meta = json.loads(target["metadata_json"] or "{}")

    res = None
    try:
        resp = requests.get(url, impersonate="chrome", timeout=30,
                            headers=meta.get("headers") or None, allow_redirects=True)
        code, html = resp.status_code, resp.text
        if code in (403, 429):
            res = {"ok": False, "status": "blocked", "http_code": code, "message": f"HTTP {code} (bloqueio)",
                   "debug_file": _save_debug(tid, html), "source_engine": "curl_cffi"}
        elif code >= 400:
            res = {"ok": False, "status": "error", "http_code": code, "message": f"HTTP {code}",
                   "debug_file": _save_debug(tid, html), "source_engine": "curl_cffi"}
        else:
            res = analyze(target, meta, code, html, "curl_cffi")
    except Exception as e:
        res = {"ok": False, "status": "error", "message": f"Falha de rede: {type(e).__name__}: {e}",
               "source_engine": "curl_cffi"}

    # fallbacks pagos-grátis: SOMENTE se bloqueado ou preço ausente por provável JS (nunca em 404/erro comum)
    needs_fallback = (not res["ok"]) and (res["status"] == "blocked" or res.get("js_suspect"))
    if not needs_fallback:
        return res
    notes: list[str] = []
    for f in providers.iter_product_fetches(url, notes):
        if f.status in (404, 410):
            res["message"] += f" | {f.engine}: página inexistente (HTTP {f.status})"
            break
        attempt = analyze(target, meta, f.status, f.html, f.engine, save_debug=False)
        if attempt["ok"]:
            attempt["message"] += f" | fallback após '{res['message'][:60]}'"
            return attempt
        notes.append(f"{f.engine}: {attempt['message'][:70]}")
    if notes:
        res["message"] += " | fallbacks: " + "; ".join(notes)
    return res
