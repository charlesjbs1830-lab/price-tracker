"""Dicionário local de lugares/aeroportos e interpretação de período (Explorador de Voos)."""
import calendar
import json
import re
import unicodedata
from datetime import date, timedelta

import db

LOC_FILE = db.BASE / "data" / "locations.json"
MIN_DAYS_AHEAD = 3
MAX_DAYS_AHEAD = 320            # ~330 dias é a janela típica de venda; 320 dá margem
_cache: dict = {}

_MONTHS = {"janeiro": 1, "jan": 1, "fevereiro": 2, "fev": 2, "marco": 3, "mar": 3, "abril": 4, "abr": 4,
           "maio": 5, "mai": 5, "junho": 6, "jun": 6, "julho": 7, "jul": 7, "agosto": 8, "ago": 8,
           "setembro": 9, "set": 9, "outubro": 10, "out": 10, "novembro": 11, "nov": 11,
           "dezembro": 12, "dez": 12}


def norm(text: str) -> str:
    """minúsculas, sem acento, sem pontuação extra."""
    s = unicodedata.normalize("NFKD", text or "")
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).lower()
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s/\-ºª°]", " ", s)).strip()


def _data() -> dict:
    if not _cache:
        raw = json.loads(LOC_FILE.read_text(encoding="utf-8"))
        index = {}
        for key, place in raw["places"].items():
            place = {**place, "key": key}
            index[key] = place
            for al in place.get("aliases", []):
                index.setdefault(norm(al), place)
        _cache["index"] = index
        _cache["airports"] = set(raw["airports"])
        for p in raw["places"].values():
            _cache["airports"].update(p["tier1"] + p["tier2"])
    return _cache


def is_iata(code: str) -> bool:
    """Código IATA de 3 letras presente na lista local (ex.: 'FCO' sim, 'EUA' não)."""
    c = (code or "").strip().upper()
    return bool(re.fullmatch(r"[A-Z]{3}", c)) and c in _data()["airports"]


def _country_of(code: str) -> str | None:
    for p in _data()["index"].values():
        if code in p["tier1"] + p["tier2"]:
            return p["country"]
    return "BR" if code in {"VIX", "GRU", "CGH", "VCP", "GIG", "SDU", "CNF", "BSB", "SSA", "REC", "POA", "CWB",
                           "FOR", "NAT", "MCZ", "AJU", "JPA", "SLZ", "BEL", "MAO", "GYN", "FLN", "IGU", "CGB",
                           "CGR", "VDC", "THE", "MCP", "BPS", "LDB", "NVT", "JOI", "UDI", "RAO", "CPQ", "SJK",
                           "SJP", "IMP"} else None


def resolve_place(text: str) -> dict:
    """-> {'label','tier1','tier2','country'} ou levanta ValueError com mensagem amigável."""
    n = norm(text)
    if not n:
        raise ValueError("Informe um local.")
    place = _data()["index"].get(n)
    if place:
        return {"label": place["key"].title(), "tier1": list(place["tier1"]),
                "tier2": list(place["tier2"]), "country": place["country"]}
    if re.fullmatch(r"[a-z]{3}", n):
        code = n.upper()
        if is_iata(code):
            return {"label": code, "tier1": [code], "tier2": [], "country": _country_of(code)}
        raise ValueError(f"'{text}' não é um código IATA conhecido nem um local do dicionário.")
    raise ValueError(f"Local '{text}' não encontrado no dicionário (data/locations.json). "
                     f"Use um país/cidade conhecido ou o código IATA (ex.: FCO).")


def is_domestic(origin: dict, dest: dict) -> bool:
    return origin.get("country") == "BR" and dest.get("country") == "BR"


# ---------------------------------------------------------------- período
def _month_list(y, m, n):
    out = []
    for i in range(n):
        out.append((y + (m - 1 + i) // 12, (m - 1 + i) % 12 + 1))
    return out


def parse_period(text: str, today: date | None = None) -> dict:
    """-> {'months': [{'year','month','lo','hi'}], 'skipped': [str], 'window': (lo, hi), 'label': str}
    lo/hi = intervalo de datas de ida válido dentro do mês (já recortado pela janela de venda)."""
    today = today or date.today()
    w_lo, w_hi = today + timedelta(days=MIN_DAYS_AHEAD), today + timedelta(days=MAX_DAYS_AHEAD)
    n = norm(text)
    wanted: list[tuple[int, int]]

    m_sem = re.search(r"\b([12])\s*[ºo°ª]?\s*(?:semestre|sem)\b", n) or re.search(r"\b(primeiro|segundo)\s+semestre", n)
    m_year = re.search(r"\b(20\d{2})\b", n)
    if not n:
        wanted = _month_list(today.year, today.month, 10)
        label = "próximos 10 meses"
    elif m_sem:
        sem = {"primeiro": 1, "segundo": 2}.get(m_sem.group(1)) or int(m_sem.group(1))
        year = int(m_year.group(1)) if m_year else today.year
        wanted = _month_list(year, 1 if sem == 1 else 7, 6)
        label = f"{sem}º semestre {year}"
    else:
        mm = None
        if (g := re.search(r"\b(0?[1-9]|1[0-2])\s*[/\-]\s*(20\d{2})\b", n)):
            mm = (int(g.group(2)), int(g.group(1)))
        elif (g := re.search(r"\b(20\d{2})\s*[/\-]\s*(0?[1-9]|1[0-2])\b", n)):
            mm = (int(g.group(1)), int(g.group(2)))
        else:
            for name, num in _MONTHS.items():
                if re.search(rf"\b{name}\b", n) and m_year:
                    mm = (int(m_year.group(1)), num)
                    break
        if mm:
            wanted, label = [mm], f"{mm[0]}-{mm[1]:02d}"
        elif m_year and re.fullmatch(r"20\d{2}", n):
            wanted, label = _month_list(int(n), 1, 12), f"ano {n}"
        else:
            raise ValueError(f"Período '{text}' não reconhecido. Exemplos: 2027, julho 2027, 07/2027, "
                             f"1º semestre 2027, ou deixe vazio (próximos 10 meses).")
    months, skipped = [], []
    for y, mo in wanted:
        first, last = date(y, mo, 1), date(y, mo, calendar.monthrange(y, mo)[1])
        lo, hi = max(first, w_lo), min(last, w_hi)
        if lo > hi:
            why = "já passou/muito próximo" if last < w_lo else "além da janela de venda (~330 dias)"
            skipped.append(f"{y}-{mo:02d} ({why})")
        else:
            months.append({"year": y, "month": mo, "lo": lo, "hi": hi})
    return {"months": months, "skipped": skipped, "window": (w_lo, w_hi), "label": label}
