"""Coletor de voos: fast-flights (Google Flights, 0 crédito) com fallback opcional SerpApi -> SearchAPI.io.

metadata_json do target (voo):
{
  "depart": "2027-02-10",          # obrigatório (YYYY-MM-DD)
  "return": "2027-02-17",          # opcional; sem ele = só ida
  "adults": 1, "seat": "economy", "max_stops": null,
  "carry_on_bags": 0,              # >0: Google inclui taxa estimada de bagagem de mão no preço (só fast-flights)
  "checked_bags": 0,
  "criterion": "cheapest",         # "cheapest" | "best" (1º na ordem do Google)
  "manual_estimate_price": null    # usado SÓ se o motor não trouxer preço bruto
}
url_or_query: "VIX-GRU". Em ida e volta, o preço do Google Flights é o total da viagem redonda.
Resultado: source_engine = "fast_flights" | "serpapi" | "searchapi".
"""
import json

import db
import providers

TOP_N = 3


def _fmt_duration(minutes: int) -> str:
    return f"{minutes // 60}h{minutes % 60:02d}"


def _summarize(opt) -> dict:
    segs = opt.flights
    total_min = sum(s.duration for s in segs)
    layover = 0
    for a, b in zip(segs, segs[1:]):
        t1 = a.arrival.time[0] * 60 + a.arrival.time[1]
        t2 = b.departure.time[0] * 60 + b.departure.time[1]
        layover += (t2 - t1) % (24 * 60)
    total_min += layover
    d, a = segs[0].departure, segs[-1].arrival
    return {
        "airlines": list(opt.airlines),
        "stops": len(segs) - 1,
        "duration_min": total_min,
        "duration": _fmt_duration(total_min),
        "price": float(opt.price or 0),
        "route": " > ".join([segs[0].from_airport.code] + [s.to_airport.code for s in segs]),
        "departure": f"{d.date[0]:04d}-{d.date[1]:02d}-{d.date[2]:02d} {d.time[0]:02d}:{d.time[1]:02d}",
        "arrival": f"{a.date[0]:04d}-{a.date[1]:02d}-{a.date[2]:02d} {a.time[0]:02d}:{a.time[1]:02d}",
        "aircraft": [s.plane_type for s in segs],
    }


def search_fast_flights(origin, dest, depart, ret=None, adults=1, seat="economy", max_stops=None,
                        carry=0, checked=0):
    """fast-flights 3.x: create_query(flights=[FlightQuery...], trip, seat, passengers, currency='BRL') +
    get_flights(query). -> (summaries na ordem do Google, query_url). Levanta exceção em erro."""
    from fast_flights import FlightQuery, FlightsNotFound, Passengers, create_query, get_flights
    legs = [FlightQuery(date=depart, from_airport=origin, to_airport=dest)]
    trip = "one-way"
    if ret:
        legs.append(FlightQuery(date=ret, from_airport=dest, to_airport=origin))
        trip = "round-trip"
    query = create_query(flights=legs, trip=trip, seat=seat, passengers=Passengers(adults=int(adults)),
                         language="pt-BR", currency="BRL", max_stops=max_stops,
                         carry_on_bags=int(carry), checked_bags=int(checked))
    try:
        results = get_flights(query)
    except FlightsNotFound:
        return [], query.url()
    return [_summarize(r) for r in results if r.flights and r.price], query.url()


def live_search(origin, dest, depart, ret=None, adults=1, seat="economy", max_stops=None, carry=0, checked=0,
                use_fallbacks=True) -> dict:
    """Busca ao vivo: fast-flights primeiro; se falhar/vazio e houver chaves+cota: SerpApi -> SearchAPI.
    -> {'options': [...], 'engine': str|None, 'query_url': str, 'errors': [str]}"""
    errors, query_url = [], ""
    try:
        options, query_url = search_fast_flights(origin, dest, depart, ret, adults, seat, max_stops, carry, checked)
        if options:
            return {"options": options, "engine": "fast_flights", "query_url": query_url, "errors": errors}
        errors.append("fast_flights: sem opções")
    except Exception as e:
        errors.append(f"fast_flights: {type(e).__name__}: {e}")
    if use_fallbacks and providers.fallbacks_enabled():
        for engine, fn in (("serpapi", providers.serpapi_flights), ("searchapi", providers.searchapi_flights)):
            if not providers.configured(engine):
                continue
            options, err = fn(origin, dest, depart, ret, adults)
            if options:
                return {"options": options, "engine": engine, "query_url": query_url, "errors": errors}
            errors.append(err or f"{engine}: sem opções")
    return {"options": [], "engine": None, "query_url": query_url, "errors": errors}


def collect(target) -> dict:
    meta = json.loads(target["metadata_json"] or "{}")
    q = (target["url_or_query"] or "").upper().replace(" ", "")
    if "-" in q:
        origin, dest = q.split("-", 1)
    else:
        origin, dest = meta.get("origin", ""), meta.get("destination", "")
    if not (origin and dest and meta.get("depart")):
        return {"ok": False, "message": "Target de voo precisa de 'ORIGEM-DESTINO' e metadata.depart"}

    trip = "round-trip" if meta.get("return") else "one-way"
    carry, checked = int(meta.get("carry_on_bags", 0)), int(meta.get("checked_bags", 0))
    res = live_search(origin, dest, meta["depart"], meta.get("return"), meta.get("adults", 1),
                      meta.get("seat", "economy"), meta.get("max_stops"), carry, checked)
    options, engine = res["options"], res["engine"]
    if not options:
        return {"ok": False, "message": "Nenhum voo obtido: " + " | ".join(res["errors"])}

    criterion = meta.get("criterion", "cheapest")
    if criterion == "best":
        chosen, pool = options[0], options        # ordem original do motor = "melhores"
    else:
        criterion = "cheapest"
        pool = sorted(options, key=lambda r: r["price"])
        chosen = pool[0]
    if chosen["price"]:
        price = float(chosen["price"])
        price_source = "raw_fast_flights" if engine == "fast_flights" else f"raw_{engine}"
    elif meta.get("manual_estimate_price"):
        price, price_source = float(meta["manual_estimate_price"]), "manual_estimate"
    else:
        return {"ok": False, "message": "Opção escolhida sem preço bruto e sem manual_estimate_price"}

    bags = []
    if carry:
        bags.append(f"{carry} bagagem(ns) de mão")
    if checked:
        bags.append(f"{checked} despachada(s)")
    bag_applies = engine == "fast_flights"
    series_key = "|".join(str(x) for x in (
        trip, origin, dest, meta["depart"], meta.get("return") or "-", criterion,
        meta.get("adults", 1), meta.get("seat", "economy"), carry, checked, meta.get("max_stops")))
    labels = {"raw_fast_flights": "Campo bruto do fast-flights", "manual_estimate": "Estimativa manual"}
    details = {
        **{k: v for k, v in chosen.items() if k != "price"},
        "trip": trip, "trip_label": "Ida e volta" if trip == "round-trip" else "Somente ida",
        "origin": origin, "destination": dest,
        "depart_date": meta["depart"], "return_date": meta.get("return"),
        "criterion": criterion,
        "criterion_label": "Mais barato" if criterion == "cheapest" else "Melhor (ordem do Google)",
        "price_source": price_source,
        "price_source_label": labels.get(price_source, f"Campo bruto da API {engine}"),
        "source_engine": engine,
        "round_trip_total": trip == "round-trip",
        "query_url": res["query_url"],
        "baggage_included": bool(bags) and bag_applies,
        "baggage_note": ("Preço inclui taxa estimada de: " + ", ".join(bags)) if bags and bag_applies
                        else ("Bagagem pedida, mas este motor não a inclui no preço" if bags
                              else "Bagagem não incluída na consulta (tarifa básica; confira na companhia)"),
        "alternatives": [o for o in pool if o is not chosen][:TOP_N - 1],
    }
    saved = db.save_price(target["id"], ", ".join(chosen["airlines"]) or "Google Flights",
                          price, 0.0, "BRL", True, details, series_key=series_key,
                          sanity_drop_pct=(meta.get("sanity_drop_pct", 60) if meta.get("sanity_check", True) else None),
                          source_engine=engine, is_cached=0)
    review = bool(saved.get("needs_review"))
    msg = (f"{origin}->{dest} {details['trip_label']} {meta['depart']}"
           f"{' / ' + meta['return'] if meta.get('return') else ''} [{details['criterion_label']}] "
           f"R$ {price:.2f} | {', '.join(chosen['airlines'])} | {chosen['stops']} parada(s) | {chosen['duration']} | via {engine}")
    if review:
        msg += f" | REVISAR: {saved['review_reason']}"
    return {"ok": True, "status": "ok", "message": msg, "total": price, "needs_review": review,
            "source_engine": engine}
