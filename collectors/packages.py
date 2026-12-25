"""STUB - Fase 2: coletor de pacotes (voo + hotel).

Plano: um pacote é um target que referencia um alvo de voo e um de hotel
(metadata_json: {"flight_target_id": N, "hotel_target_id": M}); o coletor
soma os últimos totais de cada um e grava em price_history com
details_json detalhando os componentes. Mesma interface de
collect(target) -> dict dos outros coletores. Não implementado nesta fase.
"""


def collect(target) -> dict:
    raise NotImplementedError("Pacotes: planejado para a Fase 2.")
