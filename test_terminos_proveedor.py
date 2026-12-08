"""Caso real (3-dic): la captura decía «Sand-Rite», la cuenta es «Sand-Rite Manufacturing Co.» (advance_100%) y el previo dijo que
no tenía Condiciones de pago; al escribir «100% advance» el chat respondió el mensaje genérico. 1CRM y Supabase simulados."""
import json

import agente_chat as ac
ac.eventos.configurar(None)
import compra_proveedor as cp
import sales_order as so

CUENTAS = ["Sand-Rite Manufacturing Co.", "Sandvik Coromant", "eBay", "Grainger Mexico", "MSC Industrial Supply",
           "Rockwell Automation Mexico", "Rockwell Collins"]
TERMINOS = {"Sand-Rite Manufacturing Co.": "advance_100%"}
REG = {}


def _get(path, params=None):
    p = path.split("/")
    if len(p) == 3:
        if p[1] == "Account":
            nombre = CUENTAS[int(p[2][1:])]
            return {"record": {"id": p[2], "name": nombre, "account_type": "Supplier", "payment_terms": TERMINOS.get(nombre, "")}}
        return {"record": dict(REG.get((p[1], p[2]), {}))}
    if p[1] == "Account":
        q = ((params or {}).get("filter_text") or "").lower()
        return {"records": [{"id": f"A{i}", "name": n} for i, n in enumerate(CUENTAS) if q in n.lower()]}
    return {"records": []}


so._crm_get = _get
so._crm_post = lambda m, d: REG.setdefault((m, f"{m}-1"), dict(d)) and {"id": f"{m}-1"}
so._crm_patch = lambda m, i, d: REG.setdefault((m, i), {}).update(d) or {}
cp.CRM_BASE = "https://x"

# ── 1) Nombre abreviado → la cuenta que existe ───────────────────────────────────────────────────
assert cp.proveedor_en_crm("Sand-Rite") == "Sand-Rite Manufacturing Co."
assert cp.proveedor_en_crm("SAND RITE") == "Sand-Rite Manufacturing Co."
assert cp.proveedor_en_crm("Sand-Rite Manufacturing") == "Sand-Rite Manufacturing Co."
assert cp.proveedor_en_crm("eBay") == "eBay"
assert cp.proveedor_en_crm("Rockwell") == "", "dos cuentas empiezan igual: no se adivina"
assert cp.proveedor_en_crm("Sand") == "", "nombre muy corto: no se adivina"
assert cp.proveedor_en_crm("MSC") == "", "siglas de 3 letras: no se adivina"
assert cp.proveedor_en_crm("Proveedor Nuevo SA") == ""
assert cp._terminos_proveedor(cp.proveedor_en_crm("Sand-Rite")) == "100% Advance"

# ── 2) Crear el PO con el nombre abreviado usa la cuenta existente (no da de alta un duplicado) ──
USADOS = []
cp._buscar_o_crear_proveedor = lambda n: USADOS.append(n) or "SUP"
cp._crear_lineas_po = lambda po, cur, lineas, tax="": len(lineas)
cp._monedas_crm = lambda: {"USD": {"id": "CUR-USD", "codigo": "USD", "nombre": "US Dollar"}}


def borrador(**extra):
    return {"so_id": "SO1", "proveedor_nombre": "Sand-Rite", "currency_id": "CUR-USD",
            "lineas": [{"name": "Drum", "mfr_part_no": "DR691", "quantity": 1, "unit_price": 277.12}], **extra}


r = cp.crear_po_y_ap(borrador())
assert r["ok"] and USADOS[-1] == "Sand-Rite Manufacturing Co." and r["terms"] == "100% Advance", (r, USADOS)

# ── 3) Términos que el usuario escribió: valen solo para ese proveedor y si la cuenta no los tiene ─
TERMINOS.clear(); REG.clear()
r = cp.crear_po_y_ap(borrador(proveedor_nombre="Grainger Mexico", terminos_usuario="Net 30", proveedor_documento="Grainger Mexico"))
assert r["ok"] and r["terms"] == "Net 30", r
REG.clear()
r = cp.crear_po_y_ap(borrador(proveedor_nombre="eBay", terminos_usuario="Net 30", proveedor_documento="Grainger Mexico"))
assert "error" in r, "si cambió de proveedor en el previo, los términos escritos no se arrastran"
TERMINOS["Sand-Rite Manufacturing Co."] = "advance_100%"

# ── 4) El chat entiende «100% advance» cuando un previo está esperando términos ───────────────────
MENSAJES = []


class _Q:
    def __init__(self):
        self.filtro, self.ins = "", None

    def select(self, *a, **k): return self
    def eq(self, *a, **k): return self
    def order(self, *a, **k): return self
    def ilike(self, c, p): self.filtro = p.strip("%"); return self
    def insert(self, r): self.ins = r; return self

    def execute(self):
        if self.ins is not None:
            MENSAJES.append({"created_at": f"2026-12-03T18:{len(MENSAJES):02d}:00", **self.ins})
            return type("R", (), {"data": []})
        return type("R", (), {"data": [m for m in MENSAJES if self.filtro in m["content"]]})


ac.supabase = type("SB", (), {"table": lambda self, n: _Q()})()
ac._log_stream = lambda *a, **k: None


def previo(proveedor, pendiente=True):
    g = {"so_id": "SO1", "so_numero": "310", "proveedor_nombre": proveedor, "moneda_codigo": "USD", "terminos_pago": "" if pendiente else "Net 30",
         "sin_terminos_pago": pendiente, "lineas": [], "links": []}
    ac.supabase.table("mensajes").insert({"content": "[COTEJO_PROVEEDOR]" + json.dumps({"links": [], "cotejo": {"grupos": [g]}})}).execute()


def ultimo_grupo():
    c = [m for m in MENSAJES if m["content"].startswith("[COTEJO_PROVEEDOR]")][-1]["content"]
    return json.loads(c[len("[COTEJO_PROVEEDOR]"):])["cotejo"]["grupos"][0]


# a) el caso real: la cuenta SÍ los tenía → se usa la cuenta correcta y sus términos
previo("Sand-Rite")
assert ac._manejar_compras({}, "S1", "100% advance", {}) is True
g = ultimo_grupo()
assert g["proveedor_nombre"] == "Sand-Rite Manufacturing Co." and g["terminos_pago"] == "100% Advance" and g["terminos_origen"] == "proveedor" \
    and g["sin_terminos_pago"] is False and g["proveedor_leido"] == "Sand-Rite", g
assert not any("Mándame el link" in m["content"] for m in MENSAJES), "ya no responde el mensaje genérico"
# b) proveedor sin términos en 1CRM → se anotan los que escribió, solo para este PO
MENSAJES.clear()
previo("Proveedor Nuevo")
ac._manejar_compras({}, "S1", "net 30", {})
g = ultimo_grupo()
assert g["terminos_pago"] == "Net 30" and g["terminos_origen"] == "usuario" and g["terminos_usuario"] == "Net 30" and g["proveedor_documento"] == "Proveedor Nuevo", g
assert "no cambié su cuenta" in [m for m in MENSAJES if m["content"].startswith("Listo")][-1]["content"]
# c) no aplica: texto que no son condiciones, sin previo pendiente, o ya con PO creado después
MENSAJES.clear()
assert ac._aplicar_terminos_usuario("S1", "net 30") is False, "sin previo"
previo("Proveedor Nuevo")
assert ac._aplicar_terminos_usuario("S1", "hola, gracias") is False
previo("Proveedor Nuevo", pendiente=False)
assert ac._aplicar_terminos_usuario("S1", "net 30") is False, "el último previo no espera términos"
MENSAJES.clear()
previo("Proveedor Nuevo")
ac.supabase.table("mensajes").insert({"content": "[PO_CREADO]" + json.dumps({"resultados": []})}).execute()
assert ac._aplicar_terminos_usuario("S1", "net 30") is False, "ese previo ya se usó"
print("OK test_terminos_proveedor")
