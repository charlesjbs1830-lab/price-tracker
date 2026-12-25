"""Coletor de voos via fast-flights (Google Flights), em BRL.

metadata_json do target (voo):
{
  "depart": "2027-02-10",          # obrigatório (YYYY-MM-DD)
  "return": "2027-02-17",          # opcional; sem ele = só ida
  "adults": 1,
  "seat": "economy",
  "max_stops": null,
  "carry_on_bags": 0,              # >0: Google inclui taxa estimada de bagagem de mão no preço
  "checked_bags": 0,               # >0: idem para bagagem despachada`n  "criterion": "cheapest",         # "cheapest" (menor preço) | "best" (1º na ordem do Google)`n  "manual_estimate_price": null    # usado SÓ se o fast-flights não trouxer preço bruto
}
url_or_query: "VIX-GRU" (origem-destino, códigos IATA). Se vazio, usa metadata origin/destination.

Obs.: em ida e volta, o preço do Google Flights é o total da viagem redonda,
listado junto às opções de voo de ida.
"""
import dataclasses

import db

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
        "price": float(opt.price),
        "route": " > ".join([segs[0].from_airport.code] + [s.to_airport.code for s in segs]),
        "departure": f"{d.date[0]:04d}-{d.date[1]:02d}-{d.date[2]:02d} {d.time[0]:02d}:{d.time[1]:02d}",
        "arrival": f"{a.date[0]:04d}-{a.date[1]:02d}-{a.date[2]:02d} {a.time[0]:02d}:{a.time[1]:02d}",
        "aircraft": [s.plane_type for s in segs],
    }


def collect(target) -> dict:
    import json
    from fast_flights import FlightQuery, FlightsNotFound, Passengers, create_query, get_flights

    meta = json.loads(target["metadata_json"] or "{}")
    q = (target["url_or_query"] or "").upper().replace(" ", "")
    if "-" in q:
        origin, dest = q.split("-", 1)
    else:
        origin, dest = meta.get("origin", ""), meta.get("destination", "")
    if not (origin and dest and meta.get("depart")):
        return {"ok": False, "message": "Target de voo precisa de 'ORIGEM-DESTINO' e metadata.depart"}

    legs = [FlightQuery(date=meta["depart"], from_airport=origin, to_airport=dest)]
    trip = "one-way"
    if meta.get("return"):
        legs.append(FlightQuery(date=meta["return"], from_airport=dest, to_airport=origin))
        trip = "round-trip"
    carry, checked = int(meta.get("carry_on_bags", 0)), int(meta.get("checked_bags", 0))

    try:
        query = create_query(
            flights=legs, trip=trip, seat=meta.get("seat", "economy"),
            passengers=Passengers(adults=int(meta.get("adults", 1))),
            language="pt-BR", currency="BRL", max_stops=meta.get("max_stops"),
            carry_on_bags=carry, checked_bags=checked,
        )
        results = get_flights(query)
    except FlightsNotFound as e:
        return {"ok": False, "message": f"Nenhum voo encontrado: {e}"}
    except Exception as e:
        return {"ok": False, "message": f"Erro fast-flights: {type(e).__name__}: {e}"}

    options = [r for r in results if r.flights]
    if not options:
        return {"ok": False, "message": "Google Flights não retornou opções"}
    criterion = meta.get("criterion", "cheapest")
    priced = [r for r in options if r.price]
    if criterion == "best":
        chosen = options[0]            # ordem original do Google = "melhores"
        pool = options
    else:
        criterion = "cheapest"
        pool = sorted(priced, key=lambda r: r.price)
        chosen = pool[0] if pool else options[0]
    best = _summarize(chosen)
    if chosen.price:
        price, price_source = float(chosen.price), "raw_fast_flights"
    elif meta.get("manual_estimate_price"):
        price, price_source = float(meta["manual_estimate_price"]), "manual_estimate"
    else:
        return {"ok": False, "message": "Opção escolhida sem preço bruto e sem manual_estimate_price"}
    best["price"] = price

    bags = []
    if carry:
        bags.append(f"{carry} bagagem(ns) de mão")
    if checked:
        bags.append(f"{checked} despachada(s)")
    series_key = "|".join(str(x) for x in (
        trip, origin, dest, meta["depart"], meta.get("return") or "-", criterion,
        meta.get("adults", 1), meta.get("seat", "economy"), carry, checked, meta.get("max_stops")))
    details = {
        **{k: v for k, v in best.items() if k != "price"},
        "trip": trip, "trip_label": "Ida e volta" if trip == "round-trip" else "Somente ida",
        "origin": origin, "destination": dest,
        "depart_date": meta["depart"], "return_date": meta.get("return"),
        "criterion": criterion,
        "criterion_label": "Mais barato" if criterion == "cheapest" else "Melhor (ordem do Google)",
        "price_source": price_source,
        "price_source_label": "Campo bruto do fast-flights" if price_source == "raw_fast_flights"
                              else "Estimativa manual",
        "round_trip_total": trip == "round-trip",
        "query_url": query.url(),
        "baggage_included": bool(bags),
        "baggage_note": ("Preço inclui taxa estimada de: " + ", ".join(bags)) if bags
                        else "Bagagem não incluída na consulta (tarifa básica; confira na companhia)",
        "alternatives": [_summarize(o) for o in pool if o is not chosen][:TOP_N - 1],
    }
    saved = db.save_price(target["id"], ", ".join(best["airlines"]) or "Google Flights",
                          price, 0.0, "BRL", True, details, series_key=series_key,
                          sanity_drop_pct=(meta.get("sanity_drop_pct", 60) if meta.get("sanity_check", True) else None))
    review = bool(saved.get("needs_review"))
    msg = (f"{origin}->{dest} {details['trip_label']} {meta['depart']}"
           f"{' / ' + meta['return'] if meta.get('return') else ''} [{details['criterion_label']}] "
           f"R$ {price:.2f} | {', '.join(best['airlines'])} | {best['stops']} parada(s) | {best['duration']}")
    if review:
        msg += f" | REVISAR: {saved['review_reason']}"
    return {"ok": True, "status": "ok", "message": msg, "total": price, "needs_review": review}
