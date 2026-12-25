# Comparador de Preços Pessoal (Fase 1: voos + produtos)

Local, gratuito. SQLite + FastAPI + curl_cffi + BeautifulSoup4 + fast-flights. Python 3.10+.

## Instalar (Windows PowerShell)
```powershell
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
.\.venv\Scripts\python seed.py        # cria data/prices.db + voo de exemplo VIX-GRU
```
(Linux/macOS: `source .venv/bin/activate` e use `python`/`pip`.)

## Rodar
```powershell
.\.venv\Scripts\python runner.py             # coleta todos os alvos ativos (5–15s entre produtos)
.\.venv\Scripts\python runner.py --id 1      # só um alvo
.\.venv\Scripts\python -m uvicorn app:app    # UI em http://127.0.0.1:8000
```

## Validar com 1 produto real
Opção A — pela UI: "+ Novo produto" → URL + seletor CSS do preço (ex.: `[itemprop=price]`).
Opção B — em [seed.py](seed.py), preencha `PRODUCT_URL` e `PRICE_SELECTOR` e rode `python seed.py`.

Seletor: no navegador, botão direito no preço → Inspecionar → copie um seletor CSS estável.
Se o preço estiver num atributo, use `"price_attr": "content"` no `metadata_json`.
Opcionais no `metadata_json`: `shipping_selector`, `out_of_stock_selector`, `out_of_stock_text`, `vendor`, `headers`.

Se der 403/429 ou o seletor falhar, o HTML bruto vai para `debug/<id>_<timestamp>.html`
(abra e ajuste o seletor) e o erro aparece em `run_logs` e na UI. A fila continua.
Observação: páginas que montam o preço via JavaScript podem não ter o preço no HTML bruto.

## Voos
Cadastre pela UI ou `db.add_target("flight", ...)`: rota `VIX-GRU`, `metadata` com `depart`, `return` (opcional),
`carry_on_bags`, `checked_bags` (se >0, o Google inclui a taxa estimada no preço; senão o detalhe avisa
que bagagem não está incluída). Em ida e volta, o preço é o total da viagem redonda.

## Notificações (opcional)
Só enviam se as variáveis existirem; sem elas nada muda.
```powershell
$env:DISCORD_WEBHOOK_URL = "https://discord.com/api/webhooks/..."
$env:TELEGRAM_BOT_TOKEN = "..."; $env:TELEGRAM_CHAT_ID = "..."
```
Alerta enviado quando `total_price <= target_price` (veja [notify.py](notify.py)).

## Estrutura
`db.py` (schema) · `runner.py` · `app.py` + `templates/index.html` · `collectors/{flights,products}.py`
· `collectors/{hotels,packages}.py` (stubs da Fase 2) · `notify.py`

## Endurecimento (v1.1)
- **Produtos**: ordem CSS manual ? JSON-LD ? meta OpenGraph/product (fonte em `details_json.price_source`).
  `price_cents_selector` para reais/centavos separados; parcelas ("12x de ...") s�o ignoradas; `\xa0` normalizado.
- **Bloqueios**: HTTP 403/429, t�tulo "just a moment/captcha/attention required/robot check", ou HTML com esses termos
  *sem pre�o extra�do* ? `run_logs.status='blocked'` e o dom�nio � pulado no resto da execu��o.
- **Trava de sanidade**: queda >60% vs. mediana (>=3 leituras da mesma s�rie) ? `needs_review` (badge "REVISAR", sem alerta).
  Desligue com `"sanity_check": false` ou ajuste `"sanity_drop_pct"` no metadata.
- **Voos**: `details_json` traz datas, tipo, crit�rio (`"criterion": "cheapest"|"best"`) e origem do pre�o
  (`raw_fast_flights` ou `manual_estimate` via `manual_estimate_price`). Mudou data/tipo/crit�rio/bagagem = nova s�rie;
  m�dia/m�nimo/sanidade s� comparam dentro da mesma s�rie.
- **UI**: "Coletar" roda em thread pr�pria (resposta imediata) e bloqueia coletas simult�neas.
- Testes locais: `python tests/test_hardening.py`
