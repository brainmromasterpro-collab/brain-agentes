"""Correcciones de la auditoría del stream de compras (26-nov-2026). Todo con el CRM y Supabase simulados."""
import json

import agente_chat as ac
ac.eventos.configurar(None)   # las pruebas NUNCA escriben/leen el registro de eventos real
import compra_proveedor as cp
import pagos
import sales_order as so

# ── Infra simulada ───────────────────────────────────────────────────────────────────────────────
REG = {}            # (modelo, id) → registro del «CRM»
POSTS, PATCHES, DELETES = [], [], []
INSERTS = []


def _get(path, params=None):
    partes = path.split("/")
    if len(partes) == 3:
        return {"record": dict(REG.get((partes[1], partes[2]), {}))}
    return {"records": [dict(v, id=k[1]) for k, v in REG.items() if k[0] == partes[1]]}


def _post(modelo, data):
    rid = f"{modelo}-{len(POSTS) + 1}"
    POSTS.append((modelo, data))
    REG[(modelo, rid)] = dict(data)
    return {"id": rid}


def _patch(modelo, rid, data):
    PATCHES.append((modelo, rid, data))
    REG.setdefault((modelo, rid), {}).update(data)
    return {}


def _delete(modelo, rid):
    DELETES.append((modelo, rid))
    return {"result": True}


so._crm_get, so._crm_post, so._crm_patch, so._crm_delete = _get, _post, _patch, _delete
cp.CRM_BASE = pagos.CRM_BASE = "https://x"
cp._monedas_crm = lambda: {"USD": {"id": "CUR-USD", "codigo": "USD", "nombre": "US Dollar"},
                           "MXN": {"id": "CUR-MXN", "codigo": "MXN", "nombre": "Mexican Peso"},
                           "EUR": {"id": "CUR-EUR", "codigo": "EUR", "nombre": "Euro"}}


class _T:
    def insert(self, row):
        INSERTS.append(row)
        return self

    def select(self, *a, **k):
        return self

    def ilike(self, *a, **k):
        return self

    def eq(self, *a, **k):
        return self

    def execute(self):
        class R:
            data = []
        return R()


class _SB:
    def table(self, n):
        return _T()


ac.supabase = _SB()
ac._log_stream = lambda *a, **k: None

# ── 1) Estado operativo: «pagado» por monto acumulado real ───────────────────────────────────────
REG[("SalesOrder", "SO1")] = {"id": "SO1", "name": "Venta", "so_number": "1", "billing_account_id": "A"}
REG[("PurchaseOrder", "PO1")] = {"id": "PO1", "name": "PO", "shipping_stage": "Ordered"}
REG[("Bill", "B1")] = {"id": "B1", "amount": "1335.00"}
so.cuenta_por_id = lambda cid: {"nombre": "Cliente"}
e = cp.estado_operativo_so("SO1", ["PO1"], ["B1"], pagado_por_bill={"B1": 1335.0})
assert e["pagado"] == {"total": 1, "hecho": 1, "parcial": 0}, e["pagado"]
e = cp.estado_operativo_so("SO1", ["PO1"], ["B1"], pagado_por_bill={"B1": 500.0})
assert e["pagado"] == {"total": 1, "hecho": 0, "parcial": 1}, "un pago parcial NO es pagado"
e = cp.estado_operativo_so("SO1", ["PO1"], ["B1"], pagado_por_bill={})
assert e["pagado"] == {"total": 1, "hecho": 0, "parcial": 0}

# el chat lee los POs del historial y los pagos vigentes del mapa global (que ya resta los deshechos)
FILAS = [{"content": "[PO_CREADO]" + json.dumps({"resultados": [{"ok": True, "so_id": "SO1", "po_id": "PO1", "bill_id": "B1"}]})}]


class _T2(_T):
    def execute(self):
        class R:
            data = FILAS
        return R()


class _SB2:
    def table(self, n):
        return _T2()


ac.supabase = _SB2()
ac._pagado_previo_map = lambda: {"B1": 1335.0}
VISTO = {}
_orig = cp.estado_operativo_so
cp.estado_operativo_so = lambda sid, po_ids=None, bill_ids=None, bill_ids_pagadas=None, pagado_por_bill=None: VISTO.update(p=pagado_por_bill) or {"ok": 1}
ac.supabase = _SB2()
ac._procesar_estado_operativo("S")
assert VISTO["p"] == {"B1": 1335.0}, VISTO
cp.estado_operativo_so = _orig
ac.supabase = _SB()

# ── 2) Línea del PO: número de parte de la VENTA cuando el match no fue exacto ───────────────────
SOS = [{"id": "SO1", "nombre": "Value Collection", "lines": [{"part_number": "BT-51618-500-AS", "part_compact": "BT51618500AS",
        "unit_price": 54.17, "quantity": 58, "descripcion": 'Tornillo opresor 5/16-18 x 1/2" Acero con punta de laton'}]}]
cp.sales_orders_abiertas = lambda *a, **k: SOS
cp._so_detalle = lambda sid: {"so_number": "303", "so_stage": "In Manufacturing", "cliente": "C", "currency_id": "CUR-MXN", "tax_code_id": "TAX16"}
cp._mapa_ya_comprado = lambda: {}
cp._terminos_proveedor = lambda n: "100% Advance"
cp.proveedor_en_crm = lambda n: n
cp._cuenta_proveedor = lambda n: {}
cp._llm_json = lambda p, max_tokens=400: {"coincidencias": [{"i": 0}]}
KMAC = {"ok": True, "nombre": 'Kmac Alloy Steel Set Screws, Brass Tip, 5/16-18 x 1/2" Thread Length, 20 Pcs', "marca": "", "part_number": "111730686870",
        "precio_costo": 18.63, "moneda": "USD", "descripcion": "", "cantidad": 4, "proveedor": "eBay"}
g = cp.buscar_sales_orders_candidatas([KMAC])["grupos"][0]
assert g["lineas"][0]["mfr_part_no"] == "BT-51618-500-AS", g["lineas"][0]      # el del catálogo, no el nº de anuncio
# con match exacto de parte se conserva el del proveedor (es el mismo)
SOS[0]["lines"][0]["part_number"], SOS[0]["lines"][0]["part_compact"] = "AAA-1", "AAA1"
g = cp.buscar_sales_orders_candidatas([{**KMAC, "part_number": "AAA-1"}])["grupos"][0]
assert g["lineas"][0]["mfr_part_no"] == "AAA-1"
SOS[0]["lines"][0]["part_number"], SOS[0]["lines"][0]["part_compact"] = "BT-51618-500-AS", "BT51618500AS"

# ── 3) Moneda: nada de usar la de la venta en silencio ───────────────────────────────────────────
g = cp.buscar_sales_orders_candidatas([{**KMAC, "moneda": ""}])["grupos"][0]
assert g["currency_id"] == "" and g["sin_moneda"] is True, g
g = cp.buscar_sales_orders_candidatas([{**KMAC, "moneda": "US$"}])["grupos"][0]
assert g["currency_id"] == "CUR-USD" and g["sin_moneda"] is False, g
assert g["proveedor_extranjero"] is True and g["iva_texto"].startswith("Sin IVA"), g

# ── 4) Criterio de IVA: extranjero sin IVA; nacional con el perfil del cliente ───────────────────
cp._cuenta_proveedor = lambda n: {"billing_address_country": "Mexico"}
assert cp.proveedor_extranjero("X", "USD")[0] is False, "país México manda aunque cobre en USD"
cp._cuenta_proveedor = lambda n: {"billing_address_country": "United States"}
assert cp.proveedor_extranjero("X", "MXN")[0] is True
cp._cuenta_proveedor = lambda n: {}
assert cp.proveedor_extranjero("eBay", "USD")[0] is True and cp.proveedor_extranjero("eBay", "EUR")[0] is True
assert cp.proveedor_extranjero("Proveedor MX", "MXN")[0] is False

# proveedor NACIONAL que cotiza en USD → lleva IVA (aunque el país no esté capturado, si hay indicios de que es mexicano)
for cuenta, esperado_seguro in (({"name": "Grainger Mexico", "website": "https://www.grainger.com.mx"}, True),
                                ({"name": "Aceros SA DE CV"}, True),
                                ({"name": "Valvulas Tellez", "billing_address_state": "Nuevo León"}, True),
                                ({"name": "Proveedor", "phone_office": "+52 81 1234 5678"}, True),
                                ({"name": "Tienda", "website": "http://tienda.mx/"}, True)):
    cp._cuenta_proveedor = lambda n, c=cuenta: dict(c)
    ext, motivo, seguro = cp.proveedor_extranjero(cuenta["name"], "USD")
    assert ext is False and seguro is esperado_seguro and "nacional" in motivo, (cuenta, ext, motivo, seguro)
# sin país ni indicios (eBay, Amazon USA…): se decide por la moneda pero queda marcado como NO seguro para que el previo lo confirme
cp._cuenta_proveedor = lambda n: {"name": "eBay"}
assert cp.proveedor_extranjero("eBay", "USD") == (True, "sin país en 1CRM; paga en USD", False)
assert cp.proveedor_extranjero("Ferretera ARA", "MXN")[0] is False
cp._cuenta_proveedor = lambda n: {}

# ── 5) crear_po_y_ap: validaciones, IVA, resultado ───────────────────────────────────────────────
LIN_ARGS = []
cp._buscar_o_crear_proveedor = lambda n: "SUP-1"
cp._crear_lineas_po = lambda po_id, cur, lineas, tax="": LIN_ARGS.append(tax) or len(lineas)
LN = [{"name": "Servo", "mfr_part_no": "CSMD-20BT3ATT3", "quantity": 1, "unit_price": 1335}]


def borrador(**extra):
    return {"so_id": "SO1", "proveedor_nombre": "ELEKTRAPOTHEKA", "currency_id": "CUR-EUR", "tax_code_id": "TAX16", "lineas": [dict(l) for l in LN], **extra}


r = cp.crear_po_y_ap(borrador(currency_id=""))
assert "moneda" in r["error"] and not POSTS, r
r = cp.crear_po_y_ap(borrador(lineas=[{**LN[0], "unit_price": 0}]))
assert "mayores a cero" in r["error"], r
r = cp.crear_po_y_ap(borrador(lineas=[{**LN[0], "quantity": 0}]))
assert "mayores a cero" in r["error"], r
assert not POSTS, "las validaciones corren ANTES de escribir"
r = cp.crear_po_y_ap(borrador())
assert r["ok"] and r["moneda"] == "EUR" and r["total"] == 1335 and "CSMD" in r["po_nombre"] and r["partes"] == ["CSMD-20BT3ATT3"], r
assert r["iva"].startswith("sin IVA") and LIN_ARGS[-1] == "", "proveedor extranjero (EUR, sin país) → líneas SIN impuesto"
cp._cuenta_proveedor = lambda n: {"billing_address_country": "Mexico"}
r = cp.crear_po_y_ap(borrador(currency_id="CUR-MXN"))
assert LIN_ARGS[-1] == "TAX16" and "perfil fiscal" in r["iva"], "proveedor nacional → perfil fiscal del cliente"
# el usuario manda: proveedor sin país que cotiza en USD pero ES nacional → «con IVA»; y a la inversa
cp._cuenta_proveedor = lambda n: {}
r = cp.crear_po_y_ap(borrador(currency_id="CUR-USD", iva="con"))
assert LIN_ARGS[-1] == "TAX16" and "tuya" in r["iva"], (LIN_ARGS[-1], r["iva"])
r = cp.crear_po_y_ap(borrador(currency_id="CUR-MXN", iva="sin"))
assert LIN_ARGS[-1] == "" and r["iva"].startswith("sin IVA"), (LIN_ARGS[-1], r["iva"])
r = cp.crear_po_y_ap(borrador(currency_id="CUR-USD", iva="auto"))
assert LIN_ARGS[-1] == "", "automático + USD + sin datos → como antes (sin IVA), pero el previo lo marca como dudoso"
# nacional por indicios que cotiza en USD → lleva IVA en automático
cp._cuenta_proveedor = lambda n: {"name": "Grainger Mexico", "website": "https://grainger.com.mx"}
r = cp.crear_po_y_ap(borrador(currency_id="CUR-USD"))
assert LIN_ARGS[-1] == "TAX16" and "con IVA" in r["iva"], (LIN_ARGS[-1], r["iva"])
cp._cuenta_proveedor = lambda n: {"billing_address_country": "Mexico"}
# un PO que se quedó sin líneas no se deja a medias
cp._crear_lineas_po = lambda *a, **k: 0
DELETES.clear()
r = cp.crear_po_y_ap(borrador())
assert "error" in r and any(m == "PurchaseOrder" for m, _ in DELETES), (r, DELETES)
cp._crear_lineas_po = lambda po_id, cur, lineas, tax="": len(lineas)

# ── 6) Candado contra duplicados ─────────────────────────────────────────────────────────────────
VIG = [{"po_id": "PO9", "so_id": "SO1", "proveedor": "ELEKTRAPOTHEKA OF THESSALONIKI", "partes": ["CSMD-20BT3ATT3"], "po_url": "u"}]
ac._pos_vigentes = lambda: list(VIG)
d = {"so_id": "SO1", "proveedor_nombre": "elektrapotheka of thessaloniki", "lineas": [{"mfr_part_no": "CSMD 20BT3ATT3"}]}
assert ac._po_duplicado(d)["po_id"] == "PO9", "misma venta + proveedor + parte (sin importar formato)"
assert ac._po_duplicado({**d, "proveedor_nombre": "Otro SA"}) is None, "otro proveedor para la misma venta es legítimo"
assert ac._po_duplicado({**d, "lineas": [{"mfr_part_no": "OTRA-1"}]}) is None, "otro producto de la misma venta es legítimo"
assert ac._po_duplicado({**d, "so_id": "SO2"}) is None
assert ac._po_duplicado({**d, "so_id": ""}) is None, "gasto general no se bloquea"
VIG[0]["partes"] = None
assert ac._po_duplicado({**d, "lineas": [{"mfr_part_no": "OTRA-1"}]}) is not None, "PO viejo sin partes: basta venta + proveedor"
# _crear_po_confirmado no crea el duplicado
LLAMADAS = []
cp.crear_po_y_ap = lambda dr: LLAMADAS.append(dr) or {"ok": True, "po_id": "NEW"}
INSERTS.clear()
ac._crear_po_confirmado("S1", [d])
msg = json.loads(INSERTS[-1]["content"][len("[PO_CREADO]"):])
assert not LLAMADAS and msg["resultados"][0]["duplicado"] is True and "no lo dupliqué" in msg["resultados"][0]["error"].lower().replace("no lo dupliqué", "no lo dupliqué"), msg
VIG.clear()

# ── 7) Deshacer seguro ───────────────────────────────────────────────────────────────────────────
ac._pagado_previo_map = lambda: {"BILL1": 100.0}
ac._recibido_previo_po = lambda sid, po: {}
INSERTS.clear(); DELETES.clear()
ac._deshacer_po("S1", "PO1", "BILL1")
assert not DELETES and "pagos registrados" in INSERTS[-1]["content"], (DELETES, INSERTS)
ac._pagado_previo_map = lambda: {}
ac._recibido_previo_po = lambda sid, po: {"X": 2}
INSERTS.clear()
ac._deshacer_po("S1", "PO1", "BILL1")
assert not DELETES and "recibida" in INSERTS[-1]["content"]
ac._recibido_previo_po = lambda sid, po: {}
REG[("PurchaseOrder", "PO1")] = {"id": "PO1", "line_items": [{"id": "L1", "line_group_id": "G1"}]}
INSERTS.clear()
ac._deshacer_po("S1", "PO1", "BILL1")
p = json.loads(INSERTS[-1]["content"][len("[ACCION_DESHECHA]"):])
assert p["ok"] and p["po_id"] == "PO1" and p["bill_id"] == "BILL1", p      # el historial sabe cuál PO se deshizo
# si el CRM no borra, ya no dice «ok»
so._crm_delete = lambda m, i: {"status": 500, "message": "boom"} if m == "Bill" else {"result": True}
r = cp.deshacer_po_y_ap("PO1", "BILL1")
assert r["ok"] is False and "Bill" in r["errores"][0], r
so._crm_delete = _delete

# ── 8) Recepción: sin sobre-recepción, con reversa de stock ──────────────────────────────────────
STOCK = {"ABC-1": 10.0}
cp._ajustar_stock = lambda pn, delta: ({"ok": True, "part_number": pn, "delta": delta, "stock_nuevo": STOCK.__setitem__(pn, STOCK[pn] + delta) or STOCK[pn]}
                                       if pn in STOCK else {"ok": False, "part_number": pn, "motivo": "producto no encontrado en el catálogo"})
REG[("PurchaseOrder", "PO2")] = {"id": "PO2", "shipping_stage": "Ordered", "line_items": [{"mfr_part_no": "ABC-1", "name": "Sensor", "quantity": "5"}]}
r = cp.confirmar_recepcion_parcial("PO2", {"ABC1": 6}, {})
assert "error" in r and "pasaría lo pedido" in r["error"] and STOCK["ABC-1"] == 10.0, (r, STOCK)
r = cp.confirmar_recepcion_parcial("PO2", {"ABC1": 3}, {"ABC1": 3})
assert "error" in r and STOCK["ABC-1"] == 10.0, "ya recibidas 3 + 3 = 6 > 5"
r = cp.confirmar_recepcion_parcial("PO2", {"ZZZ9": 1}, {})
assert "no están en el PO" in r["error"]
r = cp.confirmar_recepcion_parcial("PO2", {"ABC1": 2}, {})
assert r["ok"] and r["completo"] is False and STOCK["ABC-1"] == 12.0, (r, STOCK)
# entrega que completa, pero el PATCH a Received falla → se revierte el stock
so._crm_patch = lambda m, i, d: {"error": "x"}
r = cp.confirmar_recepcion_parcial("PO2", {"ABC1": 3}, {"ABC1": 2})
assert "error" in r and "revertí el stock" in r["error"] and STOCK["ABC-1"] == 12.0, (r, STOCK)
so._crm_patch = _patch
r = cp.confirmar_recepcion_parcial("PO2", {"ABC1": 3}, {"ABC1": 2})
assert r["ok"] and r["completo"] and r["shipping_stage"] == "Received" and STOCK["ABC-1"] == 15.0, (r, STOCK)

# el chat avisa los errores y lo que no se pudo sumar al catálogo
REG[("PurchaseOrder", "PO3")] = {"id": "PO3", "name": "PO sin catálogo", "shipping_stage": "Ordered", "line_items": [{"mfr_part_no": "NOEXISTE-1", "name": "X", "quantity": "1"}]}
ac._recibido_previo_po = lambda sid, po: {}
INSERTS.clear()
ac._confirmar_recepcion_checklist("S1", "PO3", {"NOEXISTE-1": 1}, "Ordered")
textos = " ".join(i["content"] for i in INSERTS if not i["content"].startswith("["))
assert "NO sumé al inventario" in textos and "NOEXISTE-1" in textos, INSERTS
INSERTS.clear()
ac._confirmar_recepcion_checklist("S1", "PO3", {"NOEXISTE-1": 5}, "Ordered")
assert any("No registré la recepción" in i["content"] for i in INSERTS), INSERTS

# ── 9) Tracking: no se duplica y los errores se dicen ────────────────────────────────────────────
REG[("PurchaseOrder", "PO4")] = {"id": "PO4", "description": "Nota\nTracking: 9400108106"}
PATCHES.clear()
r = cp.registrar_tracking("PO4", "9400108106")
assert r["ok"] and not PATCHES, "la guía ya estaba anotada: no se vuelve a escribir"
r = cp.registrar_tracking("PO4", "1Z999")
assert r["ok"] and "Tracking: 1Z999" in PATCHES[-1][2]["description"] and "9400108106" in PATCHES[-1][2]["description"]
INSERTS.clear()
cp.registrar_tracking = lambda po, t: {"error": "PO no encontrado"}
assert ac._anotar_tracking("S1", "PO4", "1Z999") is False and "No pude anotar la guía" in INSERTS[-1]["content"]

# ── 10) «Ya comprado»: mira 80 POs y guarda en caché el detalle (no repite los GET) ──────────────
import importlib
cp2 = importlib.reload(cp)
cp2.CRM_BASE = "https://x"
GETS = []
so._crm_get = lambda path, params=None: (GETS.append(path) or ({"records": [{"id": f"PO{i}"} for i in range(60)]} if path == "data/PurchaseOrder"
                                          else {"record": {"id": path.split('/')[-1], "name": "n", "from_so_id": "SO-" + path.split('/')[-1]}}))
m = cp2._mapa_ya_comprado()
assert len(m) == 60, len(m)                      # antes el tope eran 30
n1 = len(GETS)
cp2._mapa_ya_comprado()
assert len(GETS) - n1 == 1, "la segunda vez solo se pide la lista, no los 60 detalles"
print("OK test_compras_auditoria")
