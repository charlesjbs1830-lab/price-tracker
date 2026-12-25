"""Cadastra os alvos de exemplo (idempotente). Uso: python seed.py

Edite a seção PRODUTO abaixo com 1 URL real + seletor CSS do preço e rode de novo.
"""
from datetime import date, timedelta

import db

db.init_db()
with db.connect() as c:
    existing = {r["label"] for r in c.execute("SELECT label FROM targets")}

# --- VOO de exemplo: VIX -> GRU, ida daqui a ~45 dias, volta +7 dias -------------------
if "Exemplo VIX-GRU" not in existing:
    d = date.today() + timedelta(days=45)
    db.add_target("flight", "Exemplo VIX-GRU", "VIX-GRU",
                  {"depart": d.isoformat(), "return": (d + timedelta(days=7)).isoformat(),
                   "adults": 1, "carry_on_bags": 0, "checked_bags": 0}, target_price=900)

# --- PRODUTO: INSIRA SUA URL REAL E O SELETOR CSS AQUI --------------------------------
PRODUCT_URL = ""                       # ex.: "https://www.loja.com.br/produto/123"
PRICE_SELECTOR = ""                    # ex.: "[itemprop=price]" ou ".preco-final"
if PRODUCT_URL and PRICE_SELECTOR and "Meu produto" not in existing:
    db.add_target("product", "Meu produto", PRODUCT_URL,
                  {"price_selector": PRICE_SELECTOR,
                   # "price_attr": "content",            # se o preço estiver num atributo
                   # "shipping_selector": ".frete",
                   # "out_of_stock_selector": ".indisponivel",
                   },
                  target_price=None)
print("Alvos:", [t["label"] for t in db.active_targets()])
