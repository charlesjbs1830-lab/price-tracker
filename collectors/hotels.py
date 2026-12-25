"""STUB - Fase 2: coletor de hotéis.

Plano: collect(target) -> dict com a mesma interface dos demais coletores
(ver collectors/products.py): {"ok": bool, "message": str, "http_code": int|None,
"debug_file": str|None}. Gravar em price_history via db.save_price(), com
base_price = diária * noites, extra_cost = taxas, e details_json com
cancelamento grátis / café da manhã. metadata_json esperado:
{"checkin": "YYYY-MM-DD", "checkout": "YYYY-MM-DD", "adults": 2}.
Não implementado nesta fase.
"""


def collect(target) -> dict:
    raise NotImplementedError("Hotéis: planejado para a Fase 2.")
