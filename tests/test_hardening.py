"""Testes locais (sem internet): python tests/test_hardening.py
Sobe um servidor HTTP local com páginas-fixture e roda o coletor real contra elas.
Usa um banco temporário (não toca data/prices.db).
"""
import http.server
import json
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import db  # noqa: E402

tmp = Path(tempfile.mkdtemp())
db.DB_PATH = tmp / "prices.db"
db.BASE = tmp
import collectors.products as P  # noqa: E402
P.DEBUG_DIR = tmp / "debug"
import runner  # noqa: E402

PAGES = {
 "/css.html": (200, '<html><title>x</title><span class="p">R$&nbsp;1.299,90</span></html>'),
 "/install.html": (200, '<html><title>x</title><span class="p">12x de R$ 108,33 sem juros</span>'
                        '<span class="p">R$ 1.299,00</span></html>'),
 "/cents.html": (200, '<html><title>x</title><span class="r">R$ 2.499</span><sup class="c">90</sup></html>'),
 "/ld.html": (200, '<html><title>x</title><script type="application/ld+json">'
                   '{"@context":"https://schema.org","@graph":[{"@type":"Product","name":"A","offers":'
                   '{"@type":"Offer","price":"899.90","priceCurrency":"BRL","availability":"https://schema.org/InStock"}}]}'
                   '</script></html>'),
 "/ld_oos.html": (200, '<html><title>x</title><script type="application/ld+json">'
                       '{"@type":"Product","offers":[{"@type":"Offer","price":50,"availability":"https://schema.org/OutOfStock"}]}'
                       '</script></html>'),
 "/meta.html": (200, '<html><head><title>x</title><meta property="product:price:amount" content="45.50"></head></html>'),
 "/fallback.html": (200, '<html><head><title>x</title><meta property="og:price:amount" content="77.00"></head>'
                         '<body>sem seletor valido</body></html>'),
 "/cf.html": (200, '<html><head><title>Just a moment...</title></head><body>checking</body></html>'),
 "/robot.html": (200, '<html><head><title>Loja</title></head><body><div>Please solve this CAPTCHA</div></body></html>'),
 "/legit_with_captcha.html": (200, '<html><head><title>L</title></head><script>recaptcha captcha</script>'
                                   '<span class="p">R$ 10,00</span></html>'),
 "/js.html": (200, '<html><head><title>Loja</title></head><body><div id="app"></div></body></html>'),
 "/403.html": (403, '<html><title>Forbidden</title></html>'),
}


class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        code, body = PAGES.get(self.path, (404, "nf"))
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *a):
        pass


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_port}"
db.init_db()
fails = []


def case(name, path, meta, want_status, want_source=None, want_total=None):
    tid = db.add_target("product", name, B + path, meta)
    res = P.collect(db.get_target(tid))
    ok = res["status"] == want_status
    if want_source:
        ok &= res.get("price_source") == want_source
    if want_total is not None:
        ok &= abs(res.get("total", -1) - want_total) < 0.005
    print(("PASS" if ok else "FAIL"), name, "->", res["status"], res.get("price_source"), res.get("total"), "|", res["message"])
    if not ok:
        fails.append(name)
    return tid


case("css+nbsp", "/css.html", {"price_selector": ".p"}, "ok", "css", 1299.90)
case("ignora parcelamento", "/install.html", {"price_selector": ".p"}, "ok", "css", 1299.00)
case("centavos separados", "/cents.html", {"price_selector": ".r", "price_cents_selector": ".c"}, "ok", "css", 2499.90)
case("json-ld sem css", "/ld.html", {}, "ok", "jsonld", 899.90)
case("json-ld esgotado", "/ld_oos.html", {}, "ok")
case("meta og/product", "/meta.html", {}, "ok", "meta", 45.50)
case("css falha -> fallback meta", "/fallback.html", {"price_selector": ".nao-existe"}, "ok", "meta", 77.0)
case("bloqueio titulo (200)", "/cf.html", {"price_selector": ".p"}, "blocked")
case("bloqueio corpo sem preco", "/robot.html", {"price_selector": ".p"}, "blocked")
case("captcha em script mas com preco", "/legit_with_captcha.html", {"price_selector": ".p"}, "ok", "css", 10.0)
case("ausente no HTML bruto (JS)", "/js.html", {"price_selector": ".p"}, "error")
case("HTTP 403", "/403.html", {"price_selector": ".p"}, "blocked")

# trava de sanidade
tid = db.add_target("product", "sanidade", B + "/css.html", {"price_selector": ".p"}, 2000)
for v in (1300, 1280, 1310):
    db.save_price(tid, "x", v)
res = P.collect(db.get_target(tid))               # 1299,90: normal
ok1 = not res["needs_review"]
for t_ in (1,):
    pass
PAGES["/css.html"] = (200, '<html><title>x</title><span class="p">R$ 300,00</span></html>')
res2 = P.collect(db.get_target(tid))
ok2 = res2["needs_review"] and "REVISAR" in res2["message"]
alerts = []
runner.send_notification = lambda m: alerts.append(m)
runner._check_alert(db.get_target(tid), res2)
ok3 = not alerts
print("PASS" if ok1 and ok2 and ok3 else "FAIL", "sanidade (normal sem flag / queda >60% marcada / alerta suprimido)")
if not (ok1 and ok2 and ok3):
    fails.append("sanidade")

# runner: domínio bloqueado interrompe novas requisições
for t in db.active_targets():
    with db.connect() as c:
        c.execute("UPDATE targets SET active=0 WHERE id=?", (t["id"],))
a = db.add_target("product", "bloq1", B + "/cf.html", {"price_selector": ".p"})
b = db.add_target("product", "bloq2", B + "/css.html", {"price_selector": ".p"})
counts = runner.run_all(delay=False)
with db.connect() as c:
    logs = [r["status"] for r in c.execute("SELECT status FROM run_logs WHERE target_id IN (?,?) ORDER BY id", (a, b))]
okr = counts["blocked"] == 2 and logs == ["blocked", "blocked"]
print("PASS" if okr else "FAIL", "runner pula domínio bloqueado:", counts, logs)
if not okr:
    fails.append("runner")

# séries de voo: mudar datas = série distinta
fid = db.add_target("flight", "f", "AAA-BBB", {})
for v in (500, 510, 505):
    db.save_price(fid, "x", v, series_key="ow|AAA|BBB|2027-01-01")
okf = db.sanity_review(fid, "rt|AAA|BBB|2027-02-01", 100) is None and \
      db.sanity_review(fid, "ow|AAA|BBB|2027-01-01", 100) is not None
print("PASS" if okf else "FAIL", "série distinta não compara com histórico antigo")
if not okf:
    fails.append("series")

print("\nFALHAS:" if fails else "\nTODOS OK", fails or "")
sys.exit(1 if fails else 0)
