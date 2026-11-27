"""Conexión con Alegra: borrador, creación, deshacer, candado de duplicados, moneda y sincronizador de cobros/estatus.
Alegra, 1CRM y Supabase simulados (nunca se toca nada real)."""
import json
import os

os.environ["ALEGRA_MODO"] = "produccion"   # las pruebas de producción; las de modo prueba lo cambian explícitamente
import agente_chat as ac
ac.eventos.configurar(None)
import alegra
import alegra_sync
import eventos
import pagos
import sales_order as so
import validador_sat

# ═════════════ Supabase simulado (mensajes + eventos_negocio) ═════════════
MENSAJES, EVENTOS = [], []
_seq = {"n": 0}


class _Q:
    def __init__(self, t):
        self.t, self.f, self.ins = t, [], None

    def select(self, *a, **k): return self
    def ilike(self, c, p): self.f.append(("ilike", c, p.strip("%").lower())); return self
    def eq(self, c, v): self.f.append(("eq", c, v)); return self
    def in_(self, c, v): self.f.append(("in", c, set(v))); return self
    def order(self, *a, **k): return self
    def insert(self, r): self.ins = r; return self

    def execute(self):
        tabla = EVENTOS if self.t == "eventos_negocio" else MENSAJES
        if self.ins is not None:
            if self.t == "eventos_negocio" and self.ins.get("clave") and any(e.get("clave") == self.ins["clave"] for e in EVENTOS):
                raise Exception("duplicate key value (23505)")
            _seq["n"] += 1
            tabla.append({"id": str(_seq["n"]), "created_at": f"2026-11-26T10:{_seq['n'] // 60:02d}:{_seq['n'] % 60:02d}+00:00", **self.ins})
            return type("R", (), {"data": []})
        out = []
        for r in tabla:
            ok = True
            for k, c, v in self.f:
                x = r.get(c)
                if (k == "ilike" and v not in str(x or "").lower()) or (k == "eq" and x != v) or (k == "in" and x not in v):
                    ok = False
            if ok:
                out.append(r)
        return type("R", (), {"data": out})


class SB:
    def table(self, n): return _Q(n)


SBX = SB()
ac.supabase = alegra_sync.supabase = SBX
ac._log_stream = lambda *a, **k: None
LEDGER = {"on": True}


def ledger(on: bool):
    LEDGER["on"] = on
    eventos.configurar(SBX if on else None)


# ═════════════ 1CRM simulado ═════════════
REG = {}


def _get(path, params=None):
    p = path.split("/")
    if len(p) == 3:
        return {"record": dict(REG.get((p[1], p[2]), {}))}
    return {"records": [dict(v, id=k[1]) for k, v in REG.items() if k[0] == p[1]]}


def _post(m, d):
    rid = f"{m}-{sum(1 for k in REG if k[0] == m) + 1}"
    REG[(m, rid)] = dict(d)
    if m == "Invoice":
        REG[(m, rid)].setdefault("line_items", [{"id": "L"}])
        REG[(m, rid)].setdefault("amount", REG[("SalesOrder", d.get("from_so_id"))].get("amount"))
    return {"id": rid}


def _patch(m, i, d):
    REG.setdefault((m, i), {}).update(d)
    return {}


so._crm_get, so._crm_post, so._crm_patch = _get, _post, _patch
so.CRM_BASE = pagos.CRM_BASE = "https://crm"
pagos.codigo_moneda = lambda cid: {"CUR-MXN": "MXN", "CUR-USD": "USD"}.get(cid, "")
import compra_proveedor as cp
cp._monedas_crm = lambda: {"MXN": {"id": "CUR-MXN", "codigo": "MXN", "nombre": "Peso"}, "USD": {"id": "CUR-USD", "codigo": "USD", "nombre": "Dólar"}}


def nueva_so(sid, moneda="MXN", qty=2, precio=100.0, numero="500"):
    REG[("Account", "ACC")] = {"id": "ACC", "name": "Cliente SA", "rfc": "XAXX010101000", "fiscal_regime": "Persona Moral - General",
                               "billing_address_postalcode": "64000", "USOCFDI": "G03", "MetodoDpago": "PUE", "FormadePago": "01", "razon_social": "CLIENTE SA"}
    REG[("SalesOrder", sid)] = {"id": sid, "name": "Venta " + sid, "so_number": numero, "billing_account_id": "ACC", "currency_id": f"CUR-{moneda}",
                                "terms": "Net 30", "amount": qty * precio * 1.16,
                                "line_items": [{"name": "Sensor", "mfr_part_no": "S-1", "quantity": qty, "unit_price": precio, "line_tax_perc": "16"}]}


# ═════════════ Alegra simulado ═════════════
ALG = {"multi": False, "electronica": False, "puede_timbrar": True, "wizard": "completed", "invoices": {}, "contactos": [], "items": [], "n": 0, "posts_invoices": 0, "gets_invoice": 0}


def _req(method, path, body=None, params=None, timeout=40):
    path = path.lstrip("/")
    if path == "company":
        return 200, {"name": "MRO", "identification": "AAA010101AAA", "regimeKey": "GENERAL_REGIME_OF_MORAL_PEOPLE_LAW",
                     "address": {"zipCode": "25016"}, "multicurrency": ALG["multi"],
                     "settings": {"canStampInvoices": ALG["puede_timbrar"], "electronicInvoicing": ALG["puede_timbrar"],
                                  "electronicInvoicingWizardProgress": ALG["wizard"], "stampVersion": 4.0}}
    if path == "number-templates":
        return 200, [{"id": "1", "name": "Principal", "prefix": None, "nextInvoiceNumber": 1, "isDefault": True, "status": "active",
                      "isElectronic": ALG["electronica"], "documentType": "invoice"},
                     {"id": "12", "name": "MRO electrónica", "prefix": "MRO", "nextInvoiceNumber": 1, "isDefault": False, "status": "active",
                      "isElectronic": ALG.get("serie12", False), "documentType": "invoice"},
                     {"id": "6", "name": "Factura global", "prefix": "FG", "isElectronic": True, "documentType": "globalInvoice", "status": "active"}]
    if path == "taxes":
        return 200, [{"id": 2, "type": "IVA", "percentage": "16", "name": "IVA 16%"}]
    if path == "contacts" and method == "GET":
        q = (params or {}).get("query", "")
        return 200, [c for c in ALG["contactos"] if q.lower() in (c["name"] + c.get("identification", "")).lower()]
    if path == "contacts" and method == "POST":
        ALG["n"] += 1
        c = {"id": 100 + ALG["n"], **body}
        ALG["contactos"].append(c)
        return 201, c
    if path == "items" and method == "GET":
        return 200, []
    if path == "items" and method == "POST":
        ALG["n"] += 1
        return 201, {"id": 200 + ALG["n"], **body}
    if path == "invoices" and method == "POST" and ALG.get("folio_choque") and not (body.get("numberTemplate") or {}).get("id") == "12":
        return 400, {"message": "Ya existe una factura con el folio ingresado"}
    if path == "invoices" and method == "POST":
        ALG["posts_invoices"] += 1
        ALG["n"] += 1
        items, sub, imp = [], 0.0, 0.0
        for it in body["items"]:
            base = it["price"] * it["quantity"] * (1 - (it.get("discount") or 0) / 100)
            pct = [float(1 and 16)] if it.get("tax") else []
            items.append({"id": it["id"], "name": it["name"], "price": it["price"], "quantity": it["quantity"],
                          "tax": [{"id": "2", "percentage": "16.00", "amount": base * 0.16}] if it.get("tax") else []})
            sub += base
            imp += base * 0.16 if it.get("tax") else 0
        inv = {"id": 300 + ALG["n"], "status": body["status"], "subtotal": round(sub, 2), "total": round(sub + imp, 2), "totalPaid": 0,
               "client": {"id": body["client"]["id"], "name": "Cliente SA"}, "items": items, "cfdiUse": body.get("cfdiUse"),
               "paymentType": body.get("paymentType"), "paymentMethod": body.get("paymentMethod"), "observations": body.get("observations"),
               "numberTemplate": {"fullNumber": f"FAC-{ALG['n']}"}, "body": body, "stamp": None}
        ALG["invoices"][str(inv["id"])] = inv
        return 201, inv
    if path.startswith("invoices/"):
        iid = path.split("/")[1]
        inv = ALG["invoices"].get(iid)
        if method == "GET":
            ALG["gets_invoice"] += 1
            return (200, inv) if inv else (404, {"message": "no encontrada"})
        if method == "DELETE":
            ALG["invoices"].pop(iid, None)
            return 200, {}
    return 404, {"message": f"no simulado: {method} {path}"}


alegra._req = _req
alegra.configurado = lambda: True


def reset(multi=False):
    MENSAJES.clear(); EVENTOS.clear(); REG.clear()
    ALG.pop("folio_choque", None); os.environ.pop("ALEGRA_NUMERACION_ID", None)
    ALG.update(multi=multi, electronica=False, puede_timbrar=True, wizard="completed", invoices={}, contactos=[], items=[], n=0, posts_invoices=0, gets_invoice=0)
    alegra_sync._terminadas.clear()
    ledger(True)


# ── 1) Moneda: las facturas son SOLO en pesos ────────────────────────────────────────────────────
reset()
nueva_so("SO1", "MXN")
b = alegra.borrador_desde_so("SO1")
assert b["puede_crear"] is True and b["bloqueos"] == [] and b["moneda"] == "MXN" and b["total"] == 232.0, b
nueva_so("SO2", "USD")
b = alegra.borrador_desde_so("SO2")
assert b["puede_crear"] is False and b["timbrable"] is False and "solo en pesos (MXN)" in b["bloqueos"][0], b["bloqueos"]
assert "multimoneda" not in b["bloqueos"][0].lower(), "ya no se habla de multimoneda"
r = alegra.crear_factura(b)
assert r["ok"] is False and "solo en pesos" in r["error"] and ALG["posts_invoices"] == 0, "el servidor también lo bloquea: no se creó nada"
nueva_so("SO3", "EUR")
assert alegra.borrador_desde_so("SO3")["puede_crear"] is False
reset(); nueva_so("SO1", "MXN")
r = alegra.crear_factura(alegra.borrador_desde_so("SO1"))
body = list(ALG["invoices"].values())[0]["body"]
assert r["ok"] and "currency" not in body and body["status"] == "draft" and body["items"][0]["tax"] == [{"id": "2"}], body

# ── 2) Timbrar: solo con el borrador sin errores fiscales ────────────────────────────────────────
reset(); nueva_so("SO1")
validador_sat._orig = validador_sat.validar_draft
validador_sat.validar_draft = lambda d: {"errores": ["RFC inválido"], "avisos": []}
r = alegra.crear_factura(alegra.borrador_desde_so("SO1"), timbrar=True)
assert r["ok"] is False and "No se timbró" in r["error"] and ALG["posts_invoices"] == 0
validador_sat.validar_draft = lambda d: {"errores": [], "avisos": []}
r = alegra.crear_factura(alegra.borrador_desde_so("SO1"), timbrar=True)
assert r["ok"] and list(ALG["invoices"].values())[0]["body"]["stamp"] == {"generateStamp": True, "version": "4.0"}
validador_sat.validar_draft = validador_sat._orig

# ── 2b) ¿Se puede timbrar? Manda la bandera de la empresa en Alegra, no la marca de la serie ──────
reset()
ec = alegra.estado_cuenta()
assert ec["timbrado_listo"] is True and ec["faltan_para_timbrar"] == [] and ec["puede_timbrar_alegra"] is True, ec
assert ec["serie_electronica"] is False and "Ninguna serie" in ec["avisos"][0], "la serie sin marca electrónica es solo un aviso, no bloquea"
ALG["puede_timbrar"] = False
ec = alegra.estado_cuenta()
assert ec["timbrado_listo"] is False and any("facturación electrónica activa" in f for f in ec["faltan_para_timbrar"]), ec
ALG.update(puede_timbrar=True, wizard="pending")
ec = alegra.estado_cuenta()
assert ec["timbrado_listo"] is False and any("asistente" in f for f in ec["faltan_para_timbrar"]), ec
# desde el chat: con la cuenta lista «Crear y timbrar» sí timbra; sin cuenta lista se crea como borrador
validador_sat._orig2 = validador_sat.validar_draft
validador_sat.validar_draft = lambda d: {"errores": [], "avisos": []}
reset(); nueva_so("SO1")
ac._confirmar_cierre_venta = lambda *a, **k: None
ac._alegra_crear("S1", alegra.borrador_desde_so("SO1"), True)
assert list(ALG["invoices"].values())[0]["body"]["status"] == "open", "cuenta lista: se mandó a timbrar"
reset(); nueva_so("SO1"); ALG["puede_timbrar"] = False
ac._alegra_crear("S1", alegra.borrador_desde_so("SO1"), True)
assert list(ALG["invoices"].values())[0]["body"]["status"] == "draft", "cuenta sin facturación electrónica: borrador"
validador_sat.validar_draft = validador_sat._orig2

# ── 3) Candado de duplicados y deshacer ──────────────────────────────────────────────────────────
reset(); nueva_so("SO1")
ac._confirmar_cierre_venta = lambda *a, **k: None
draft = alegra.borrador_desde_so("SO1")
ac._alegra_crear("S1", draft, False)
assert ALG["posts_invoices"] == 1
crea = [json.loads(m["content"][len("[ALEGRA_CREADA]"):]) for m in MENSAJES if m["content"].startswith("[ALEGRA_CREADA]")]
assert len(crea) == 1 and crea[0]["ok"] and crea[0]["crm_invoice"]["ok"], crea
aid, crm_id = crea[0]["invoice_id"], crea[0]["crm_invoice"]["id"]
assert any(e["tipo"] == "alegra_factura_creada" and e["datos"]["alegra_id"] == aid and e["so_id"] == "SO1" for e in EVENTOS)
ac._alegra_crear("S1", draft, False)      # segundo intento (doble clic / recarga)
assert ALG["posts_invoices"] == 1 and "ya tiene la factura" in MENSAJES[-1]["content"], "no se crea otra factura"
assert sum(1 for k in REG if k[0] == "Invoice") == 1, "ni otra Invoice espejo en 1CRM"
# deshacer: elimina el borrador, cancela el espejo, la factura deja de vigilarse y se puede volver a crear
ac._alegra_deshacer("S1", aid, crm_id)
d = json.loads(MENSAJES[-1]["content"][len("[ACCION_DESHECHA]"):])
assert d["ok"] and d["invoice_id"] == aid and d["espejo_cancelado"] is True and REG[("Invoice", crm_id)]["cancelled"] is True, d
assert aid not in alegra_sync.facturas_vigiladas(), "deshecha: ya no se vigila"
ac._alegra_crear("S1", draft, False)
assert ALG["posts_invoices"] == 2, "tras deshacer sí se puede crear de nuevo"
# si el espejo no se puede cancelar, se dice
reset(); nueva_so("SO1")
ac._alegra_crear("S1", draft, False)
aid, crm_id = [json.loads(m["content"][len("[ALEGRA_CREADA]"):]) for m in MENSAJES if m["content"].startswith("[ALEGRA_CREADA]")][0]["invoice_id"], "Invoice-1"
alegra.cancelar_espejo_1crm = lambda i: {"ok": False}
ac._alegra_deshacer("S1", aid, crm_id)
d = json.loads(MENSAJES[-1]["content"][len("[ACCION_DESHECHA]"):])
assert d["ok"] and "NO pude cancelar la Invoice espejo" in d["error"] and d["espejo_cancelado"] is False, d
import importlib
importlib.reload(alegra)
alegra._req, alegra.configurado = _req, lambda: True
# una factura emitida NO se puede eliminar por «deshacer»
reset(); nueva_so("SO1")
ac._alegra_crear("S1", draft, False)
aid = list(ALG["invoices"])[0]
ALG["invoices"][aid]["status"] = "open"
r = alegra.eliminar_borrador(aid)
assert r["ok"] is False and "solo se eliminan borradores" in r["error"] and aid in ALG["invoices"]
# si alguien la eliminó o anuló en Alegra, ya no bloquea
ALG["invoices"][aid]["status"] = "void"
assert ac._factura_vigente_de_so("SO1") is None
ALG["invoices"][aid]["status"] = "draft"
assert ac._factura_vigente_de_so("SO1")["alegra_id"] == aid
del ALG["invoices"][aid]
assert ac._factura_vigente_de_so("SO1") is None

# ── 4) Sincronizador: cobros, sin duplicar, y restan del saldo del conciliador ───────────────────
def preparar():
    reset(); nueva_so("SO1")
    ac._alegra_crear("S1", alegra.borrador_desde_so("SO1"), False)
    aid = list(ALG["invoices"])[0]
    crm = [json.loads(m["content"][len("[ALEGRA_CREADA]"):]) for m in MENSAJES if m["content"].startswith("[ALEGRA_CREADA]")][0]["crm_invoice"]["id"]
    REG[("Invoice", crm)].update({"id": crm, "currency_id": "CUR-MXN", "billing_account_id": "ACC", "name": "Inv"})
    return aid, crm


def pagos_en_crm():
    return [(k, v) for k, v in REG.items() if k[0] == "Payment"]


CIERRES = []
alegra_sync._confirmar_cierre_venta = lambda *a, **k: CIERRES.append(a)
alegra_sync._facturado_so = lambda *a, **k: False

aid, crm = preparar()
r = alegra_sync.sincronizar()
assert r["cobros"] == 0 and r["timbradas"] == 0 and not pagos_en_crm(), r     # sigue en borrador, sin cobros
ALG["invoices"][aid].update(status="open", totalPaid=100.0)
r = alegra_sync.sincronizar()
assert r["timbradas"] == 1 and r["cobros"] == 1 and len(pagos_en_crm()) == 1 and len(CIERRES) == 1, (r, pagos_en_crm())
pay = pagos_en_crm()[0][1]
assert pay["amount"] == 100.0 and pay["related_invoice_id"] == crm and pay["direction"] == "incoming", pay
# el cobro de Alegra RESTA del saldo que ve el conciliador (antes no)
assert ac._pagado_previo_map() == {crm: 100.0}, ac._pagado_previo_map()
r = alegra_sync.sincronizar()
assert r["cobros"] == 0 and len(pagos_en_crm()) == 1, "una segunda pasada no duplica el Payment"
ALG["invoices"][aid]["totalPaid"] = 150.0
r = alegra_sync.sincronizar()
assert r["cobros"] == 1 and len(pagos_en_crm()) == 2 and ac._pagado_previo_map() == {crm: 150.0}, (r, ac._pagado_previo_map())
# el conciliador: si el usuario deshace ese pago en 1CRM, el saldo vuelve
pid = [e["payment_id"] for e in EVENTOS if e["tipo"] == "pago_registrado" and e["monto"] == 50.0][0]
eventos.registrar("pago_deshecho", "S1", clave=f"pago_deshecho:{pid}", payment_id=pid)
assert ac._pagado_previo_map() == {crm: 100.0}

# falla el aviso en el chat DESPUÉS de crear el Payment: la siguiente pasada no lo duplica (el registro ya lo sabe)
aid, crm = preparar()
ALG["invoices"][aid].update(status="open", totalPaid=80.0)
_orig_emitir = alegra_sync._emitir
def _emitir_falla(stream, marker, payload):
    if marker == "[ALEGRA_COBRO]":
        raise Exception("supabase caído")
    return _orig_emitir(stream, marker, payload)
alegra_sync._emitir = _emitir_falla
alegra_sync.sincronizar()
assert len(pagos_en_crm()) == 1
alegra_sync._emitir = _orig_emitir
alegra_sync.sincronizar()
assert len(pagos_en_crm()) == 1, "con el registro de eventos, el reintento no duplica aunque el mensaje no se haya guardado"
# sin la tabla de eventos todo sigue funcionando con los mensajes
aid, crm = preparar()
ledger(False)
ALG["invoices"][aid].update(status="open", totalPaid=60.0)
alegra_sync.sincronizar(); alegra_sync.sincronizar()
assert len(pagos_en_crm()) == 1 and ac._pagado_previo_map() == {crm: 60.0}, "respaldo sin tabla: el [ALEGRA_COBRO] también resta del saldo"
ledger(True)

# anulada en Alegra → se cancela el espejo una sola vez y deja de consultarse
aid, crm = preparar()
ALG["invoices"][aid]["status"] = "void"
r = alegra_sync.sincronizar()
assert r["anuladas"] == 1 and REG[("Invoice", crm)]["cancelled"] is True
n = ALG["gets_invoice"]
r = alegra_sync.sincronizar()
assert r["anuladas"] == 0 and r["omitidas"] == 1 and ALG["gets_invoice"] == n, "una factura anulada ya no se vuelve a consultar"

# cobrada por completo y reportada → terminada: no se consulta más
aid, crm = preparar()
ALG["invoices"][aid].update(status="closed", totalPaid=232.0)
alegra_sync.sincronizar()
n = ALG["gets_invoice"]
r = alegra_sync.sincronizar()
assert r["omitidas"] == 1 and ALG["gets_invoice"] == n, "cobrada por completo: terminada"

# una factura deshecha no se vigila
aid, crm = preparar()
ac._alegra_deshacer("S1", aid, crm)
n = ALG["gets_invoice"]
r = alegra_sync.sincronizar()
assert r["revisadas"] == 0 and ALG["gets_invoice"] == n
# ── 5) VERIFICADOR: se relee la factura tal como la guardó Alegra y se compara ───────────────────
reset(); nueva_so("SO1")
d1 = alegra.borrador_desde_so("SO1")
r = alegra.crear_factura(d1)
assert r["verificacion"] == {"ok": True, "diferencias": [], "total_alegra": 232.0}, r["verificacion"]
aid = r["invoice_id"]
inv = ALG["invoices"][aid]
cli = inv["client"]["id"]
for cambio, texto in ((lambda: inv["items"][0].update(price=101.0), "precio"), (lambda: inv["items"][0].update(quantity=3), "cantidad"),
                      (lambda: inv["items"][0].update(tax=[]), "impuestos"), (lambda: inv.update(total=300.0), "total"),
                      (lambda: inv.update(cfdiUse="G01"), "cfdiUse")):
    reset(); nueva_so("SO1")
    d1 = alegra.borrador_desde_so("SO1"); r = alegra.crear_factura(d1); aid = r["invoice_id"]
    inv = ALG["invoices"][aid]
    cambio()
    v = alegra.verificar_factura(aid, d1)
    assert v["ok"] is False and any(texto in x for x in v["diferencias"]), (texto, v)
v = alegra.verificar_factura(aid, d1, cliente_id="OTRO")
assert any("cliente" in x for x in v["diferencias"])
v = alegra.verificar_factura("9999", d1)
assert v["ok"] is False and "no pude releer" in v["diferencias"][0]
# varias líneas y descuento
reset(); nueva_so("SO1")
REG[("SalesOrder", "SO1")]["line_items"] = [{"name": "A", "mfr_part_no": "A-1", "quantity": 2, "unit_price": 100, "line_tax_perc": "16"},
                                              {"name": "B", "mfr_part_no": "B-1", "quantity": 1, "unit_price": 50, "line_tax_perc": "16", "line_discount_perc": "10"}]
d2 = alegra.borrador_desde_so("SO1")
r = alegra.crear_factura(d2)
assert r["verificacion"]["ok"] is True and r["verificacion"]["total_alegra"] == round((200 + 45) * 1.16, 2), r["verificacion"]

# ── 6) MODO PRUEBA (por defecto): solo borrador «[PRUEBA]», nada en 1CRM, nada que vigilar ─────────
os.environ["ALEGRA_MODO"] = "prueba"
assert alegra.modo() == "prueba"
del os.environ["ALEGRA_MODO"]
assert alegra.modo() == "prueba", "sin configurar, el modo es PRUEBA"
reset(); nueva_so("SO1")
b = alegra.borrador_desde_so("SO1")
assert b["modo"] == "prueba" and b["timbrable"] is False, "en prueba no se puede timbrar aunque no haya avisos"
r = alegra.crear_factura(b, timbrar=True)           # aunque se pida timbrar
body = list(ALG["invoices"].values())[0]["body"]
assert r["ok"] and r["prueba"] is True and r["timbrada"] is False and body["status"] == "draft" and "stamp" not in body, body
assert body["observations"].startswith("[PRUEBA] ") and "MODO PRUEBA" in r["aviso"] and r["verificacion"]["ok"], (body, r)
# desde el chat: sin Invoice espejo, sin evento, sin vigilar, sin tocar la SO
reset(); nueva_so("SO1")
ac._alegra_crear("S1", alegra.borrador_desde_so("SO1"), True)
crea = [json.loads(m["content"][len("[ALEGRA_CREADA]"):]) for m in MENSAJES if m["content"].startswith("[ALEGRA_CREADA]")][0]
assert crea["ok"] and crea["prueba"] and crea["crm_invoice"] == {"ok": False, "omitido": "modo prueba"}, crea
assert not [k for k in REG if k[0] == "Invoice"], "NO se creó la Invoice espejo en 1CRM (sería una cuenta por cobrar falsa)"
assert not [e for e in EVENTOS if e["tipo"] == "alegra_factura_creada"] and alegra_sync.facturas_vigiladas() == {}, "no se vigila"
assert alegra_sync.sincronizar()["revisadas"] == 0
n = ALG["posts_invoices"]
ac._alegra_crear("S1", alegra.borrador_desde_so("SO1"), False)     # otro borrador de prueba no se bloquea por el anterior
assert ALG["posts_invoices"] == n + 1
# deshacer el borrador de prueba (no hay espejo)
ac._alegra_deshacer("S1", crea["invoice_id"], "")
d = json.loads(MENSAJES[-1]["content"][len("[ACCION_DESHECHA]"):])
assert d["ok"] and crea["invoice_id"] not in ALG["invoices"], d
# producción: ya sí puede timbrar (sin avisos fiscales) y crea todo
os.environ["ALEGRA_MODO"] = "produccion"
reset(); nueva_so("SO1")
assert alegra.borrador_desde_so("SO1")["timbrable"] is True

# ── 7) Numeración (folio): el caso real de la prueba del 27-nov ──────────────────────────────────
# La numeración por defecto («Principal», sin prefijo) arranca en el folio 1 y ya existe una factura con ese folio → Alegra rechaza.
os.environ["ALEGRA_MODO"] = "prueba"
reset(); nueva_so("SO1"); ALG["folio_choque"] = True
r = alegra.crear_factura(alegra.borrador_desde_so("SO1"))
assert r["ok"] is False and "ALEGRA_NUMERACION_ID" in r["error"] and "MRO electrónica" in r["error"] and "Principal" in r["error"], r
assert "Factura global" not in r["error"], "solo se listan numeraciones de factura de venta"
assert ALG["posts_invoices"] == 0 and not ALG["invoices"], "no quedó nada a medias"
# con la numeración propia configurada, el borrador se crea y se manda esa numeración
os.environ["ALEGRA_NUMERACION_ID"] = "12"
r = alegra.crear_factura(alegra.borrador_desde_so("SO1"))
assert r["ok"] and r["verificacion"]["ok"] and list(ALG["invoices"].values())[0]["body"]["numberTemplate"] == {"id": "12"}, r
os.environ.pop("ALEGRA_NUMERACION_ID")
reset(); nueva_so("SO1")
alegra.crear_factura(alegra.borrador_desde_so("SO1"))
assert "numberTemplate" not in list(ALG["invoices"].values())[0]["body"], "sin configurar no se manda numeración (la de Alegra por defecto)"
assert [n["id"] for n in alegra.numeraciones_factura()] == ["1", "12"]
os.environ["ALEGRA_MODO"] = "produccion"

print("OK test_alegra")
