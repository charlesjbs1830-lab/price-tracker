"""Hotéis - STUB estruturado para a Fase 2 (NÃO é executado pelo runner diário).

Funções isoladas e documentadas, prontas para uso manual/Fase 2. Nenhuma roda sem chave + cota.
Compartilham as travas de api_quota de providers.py.
"""
import providers


def collect(target) -> dict:
    raise NotImplementedError("Hotéis: planejado para a Fase 2 (use as funções fetch_* abaixo manualmente).")


def fetch_hotels_serpapi(query, check_in, check_out, adults=2, currency="BRL") -> dict:
    """SerpApi engine=google_hotels. Params: q, check_in_date, check_out_date (YYYY-MM-DD), adults, currency,
    gl, hl. Resposta: `properties[]` (name, property_token, rate_per_night, total_rate, ...).
    Usa o MESMO teto mensal (200) do SerpApi de voos. -> {'properties': [...], 'error': str|None}"""
    data, err = providers.serpapi_call({"engine": "google_hotels", "q": query, "check_in_date": check_in,
                                        "check_out_date": check_out, "adults": adults, "currency": currency,
                                        "gl": "br", "hl": "pt-br"})
    return {"properties": (data or {}).get("properties", []), "error": err or None}


def fetch_hotel_price_calendar_serpapi(property_token, start_date, end_date, adults=2, currency="BRL") -> dict:
    """SerpApi engine=google_hotels_price_calendar. Exige property_token (obtido em google_hotels),
    start_date e end_date. Resposta: `prices[]` com date e extracted_display_price etc.
    Observação: o calendário NÃO aceita `q`; primeiro rode fetch_hotels_serpapi para obter o token."""
    data, err = providers.serpapi_call({"engine": "google_hotels_price_calendar", "property_token": property_token,
                                        "start_date": start_date, "end_date": end_date, "adults": adults,
                                        "currency": currency, "gl": "br", "hl": "pt-br"})
    return {"prices": (data or {}).get("prices", []), "error": err or None}


def fetch_hotel_makcorps_demo(hotel_id, check_in, check_out) -> dict:
    """Makcorps (demo, one_time, cap local 25 de 30).
    Autenticação JWT documentada: POST https://api.makcorps.com/auth com JSON {username, password} ->
    {'access_token': ...}. Os parâmetros exatos do endpoint de preço por hotel NÃO foram confirmados na
    documentação oficial durante esta fase; por isso só o login está implementado e a consulta de preço
    levanta NotImplementedError. Confirme o endpoint na doc da sua conta antes de completar (Fase 2)."""
    ok, why = providers.can_spend("makcorps", 1)
    if not ok:
        return {"error": f"makcorps: {why}"}
    user, pwd = providers.env("MAKCORPS_USERNAME"), providers.env("MAKCORPS_PASSWORD")
    if not (user and pwd):
        return {"error": "makcorps: defina MAKCORPS_USERNAME/MAKCORPS_PASSWORD (fluxo JWT)"}
    r = providers._request("POST", "https://api.makcorps.com/auth", json={"username": user, "password": pwd})
    if r.status_code != 200:
        providers._handle_http_error("makcorps", r.status_code, r.text)
        return {"error": f"makcorps auth HTTP {r.status_code}"}
    raise NotImplementedError("Makcorps: endpoint de preço por hotel_id a confirmar na doc oficial (Fase 2).")
