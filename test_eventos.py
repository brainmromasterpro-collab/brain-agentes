"""Registro estructurado de eventos (eventos_negocio) + lecturas que lo combinan con los mensajes del chat. Supabase simulado."""
import json
import time

import agente_chat as ac
import compra_proveedor as cp
import eventos
import sales_order as so

MENSAJES = []       # filas de `mensajes`
EVENTOS = []        # filas de `eventos_negocio`
TABLA_EXISTE = {"v": True}
_seq = {"n": 0}


class _Q:
    def __init__(self, nombre):
        self.nombre, self.filtros, self.ins, self.orden = nombre, [], None, None

    def select(self, *a, **k):
        return self

    def ilike(self, col, patron):
        self.filtros.append(("ilike", col, patron.strip("%").lower()))
        return self

    def eq(self, col, v):
        self.filtros.append(("eq", col, v))
        return self

    def in_(self, col, vs):
        self.filtros.append(("in", col, set(vs)))
        return self

    def order(self, col, **k):
        self.orden = col
        return self

    def insert(self, row):
        self.ins = row
        return self

    def execute(self):
        if self.nombre == "eventos_negocio" and not TABLA_EXISTE["v"]:
            raise Exception("relation \"public.eventos_negocio\" does not exist")
        tabla = EVENTOS if self.nombre == "eventos_negocio" else MENSAJES
        if self.ins is not None:
            if self.nombre == "eventos_negocio" and self.ins.get("clave") and any(e.get("clave") == self.ins["clave"] for e in EVENTOS):
                raise Exception("duplicate key value violates unique constraint (23505)")
            _seq["n"] += 1
            fila = {"id": str(_seq["n"]), "created_at": f"2026-11-26T10:{_seq['n'] // 60:02d}:{_seq['n'] % 60:02d}+00:00", **self.ins}
            tabla.append(fila)
            return type("R", (), {"data": [fila]})
        out = []
        for r in tabla:
            ok = True
            for tipo, col, v in self.filtros:
                x = r.get(col)
                if tipo == "ilike" and v not in str(x or "").lower():
                    ok = False
                elif tipo == "eq" and x != v:
                    ok = False
                elif tipo == "in" and x not in v:
                    ok = False
            if ok:
                out.append(r)
        return type("R", (), {"data": sorted(out, key=lambda r: r.get("created_at", ""))})


class SB:
    def table(self, n):
        return _Q(n)


sb = SB()
_REAL_PAGADO, _REAL_RECIBIDO = ac._pagado_previo_map, ac._recibido_previo_po   # originales (se simulan en la sección 6)
ac.supabase = sb
eventos.configurar(sb)
ac._log_stream = lambda *a, **k: None
ac._guardar_doc_crm = lambda *a, **k: None
ac._joy_evento = lambda *a, **k: None


def msg(marcador, payload, stream="S1", ts=None):
    _seq["n"] += 1
    MENSAJES.append({"stream_id": stream, "role": "assistant", "content": f"[{marcador}]" + json.dumps(payload),
                     "created_at": ts or f"2026-11-26T09:{_seq['n'] // 60:02d}:{_seq['n'] % 60:02d}+00:00"})


def limpiar():
    MENSAJES.clear(); EVENTOS.clear()


# ── 1) Escritura: idempotente y a prueba de tabla ausente ────────────────────────────────────────
limpiar()
assert eventos.registrar("pago_registrado", "S1", clave="pago:P1", registro_id="B1", payment_id="P1", monto=100, moneda="EUR") is True
assert eventos.registrar("pago_registrado", "S1", clave="pago:P1", registro_id="B1", payment_id="P1", monto=100) is True   # misma clave
assert len(EVENTOS) == 1, "la misma clave no se registra dos veces"
assert eventos.registrar("tipo_inventado", "S1") is False, "solo tipos conocidos"
TABLA_EXISTE["v"] = False
eventos._disponible, eventos._reintentar_a = None, 0
assert eventos.registrar("pago_registrado", "S1", clave="x", payment_id="P2") is False      # no lanza
assert eventos.leer(["pago_registrado"]) == [] and eventos.disponible() is False
assert eventos.registrar("pago_registrado", "S1", clave="y", payment_id="P3") is False and len(EVENTOS) == 1, "mientras está caída no reintenta a cada llamada"
TABLA_EXISTE["v"] = True
eventos._reintentar_a = 0       # (pasaron los 10 min: se pudo crear la tabla)
assert eventos.registrar("pago_registrado", "S1", clave="pago:P2", registro_id="B1", payment_id="P2", monto=50) is True and len(EVENTOS) == 2

# ── 2) Pagos: mensajes + eventos sin duplicar y sin los deshechos ────────────────────────────────
limpiar()
msg("PAGO_REGISTRADO", {"ok": True, "registro_id": "B1", "payment_id": "P1", "monto": 100})          # solo en el chat (histórico)
assert ac._pagado_previo_map() == {"B1": 100.0}
eventos.registrar("pago_registrado", "S1", clave="pago:P1", registro_id="B1", payment_id="P1", monto=100)   # el MISMO pago en el registro
assert ac._pagado_previo_map() == {"B1": 100.0}, "el mismo pago en chat y registro no se cuenta dos veces"
eventos.registrar("pago_registrado", "S1", clave="pago:P2", registro_id="B1", payment_id="P2", monto=35)    # solo en el registro (chat borrado)
assert ac._pagado_previo_map() == {"B1": 135.0}
eventos.registrar("pago_deshecho", "S1", clave="pago_deshecho:P2", payment_id="P2")
assert ac._pagado_previo_map() == {"B1": 100.0}, "pago deshecho en el registro"
msg("ACCION_DESHECHA", {"ok": True, "que": "el pago registrado", "payment_id": "P1"})
assert ac._pagado_previo_map() == {}, "pago deshecho en el chat"
# si el chat se borra, el registro conserva el saldo
limpiar()
eventos.registrar("pago_registrado", "S1", clave="pago:P9", registro_id="B9", payment_id="P9", monto=77)
assert ac._pagado_previo_map() == {"B9": 77.0}

# ── 3) POs vigentes (candado de duplicados) desde chat, registro o ambos ─────────────────────────
limpiar()
msg("PO_CREADO", {"resultados": [{"ok": True, "po_id": "PO1", "so_id": "SO1", "proveedor": "A", "partes": ["X-1"], "po_url": "u1"}]})
eventos.registrar("po_creado", "S1", clave="po_creado:PO2", po_id="PO2", so_id="SO1", datos={"proveedor": "B", "partes": ["Y-2"], "po_url": "u2"})
assert {p["po_id"] for p in ac._pos_vigentes()} == {"PO1", "PO2"}
eventos.registrar("po_creado", "S1", clave="po_creado:PO1", po_id="PO1", so_id="SO1", datos={"proveedor": "A", "partes": ["X-1"]})
assert len(ac._pos_vigentes()) == 2, "PO1 está en chat y registro: se cuenta una vez"
eventos.registrar("po_deshecho", "S1", clave="po_deshecho:PO2", po_id="PO2")
assert {p["po_id"] for p in ac._pos_vigentes()} == {"PO1"}
assert ac._po_duplicado({"so_id": "SO1", "proveedor_nombre": "b", "lineas": [{"mfr_part_no": "Y-2"}]}) is None, "deshecho: ya no bloquea"
eventos.registrar("po_creado", "S1", clave="po_creado:PO3", po_id="PO3", so_id="SO9", datos={"proveedor": "Z", "partes": ["Q-1"]})
assert ac._po_duplicado({"so_id": "SO9", "proveedor_nombre": "z", "lineas": [{"mfr_part_no": "q 1"}]})["po_id"] == "PO3", "el registro solo ya basta para el candado"

# ── 4) Recepciones: una recepción DESHECHA deja de contar (antes seguía contando) ────────────────
limpiar()
msg("RECEIVING_CONFIRMADO", {"ok": True, "po_id": "PO1", "cantidades": {"ABC1": 2}, "completo": False})                    # histórico sin id
msg("RECEIVING_CONFIRMADO", {"ok": True, "po_id": "PO1", "recepcion_id": "R1", "cantidades": {"ABC1": 3}, "completo": False})
eventos.registrar("recepcion_confirmada", "S1", clave="recepcion:R1", po_id="PO1", recepcion_id="R1", datos={"cantidades": {"ABC1": 3}, "completo": False})
assert ac._recibido_previo_po("S1", "PO1") == {"ABC1": 5}, "2 (histórica) + 3 (R1, una sola vez aunque esté en chat y registro)"
eventos.registrar("recepcion_deshecha", "S1", clave="recepcion_deshecha:R1", po_id="PO1", recepcion_id="R1")
assert ac._recibido_previo_po("S1", "PO1") == {"ABC1": 2}, "R1 deshecha ya no cuenta"
msg("ACCION_DESHECHA", {"ok": True, "que": "esta recepción", "po_id": "PO1", "recepcion_id": "R0"})
assert ac._recibido_previo_po("S1", "PO1") == {"ABC1": 2}
# recepción que solo existe en el registro (chat borrado)
eventos.registrar("recepcion_confirmada", "S1", clave="recepcion:R2", po_id="PO1", recepcion_id="R2", datos={"cantidades": {"ABC1": 4}, "completo": True})
assert ac._recibido_previo_po("S1", "PO1") == {"ABC1": 6}

# ── 5) Receivings activos: el más reciente manda (chat + registro) y se cierra con una entrega completa VIGENTE ─
limpiar()
msg("RECEIVING_ESTADO", {"po_id": "PO1", "po_nombre": "PO uno", "estatus": "esperando"}, ts="2026-11-26T08:00:00+00:00")
EVENTOS.append({"id": "e1", "created_at": "2026-11-26T08:30:00+00:00", "tipo": "receiving_estado", "stream_id": "S1", "po_id": "PO1",
                "datos": {"po_id": "PO1", "po_nombre": "PO uno", "estatus": "en_transito", "tracking": "T1"}})
act = ac._receivings_activos("S1")
assert len(act) == 1 and act[0]["estatus"] == "en_transito", act
EVENTOS.append({"id": "e2", "created_at": "2026-11-26T09:00:00+00:00", "tipo": "recepcion_confirmada", "stream_id": "S1", "po_id": "PO1",
                "recepcion_id": "RC", "datos": {"cantidades": {"A": 1}, "completo": True}})
assert ac._receivings_activos("S1") == [], "entrega completa → el receiving ya no está activo"
EVENTOS.append({"id": "e3", "created_at": "2026-11-26T09:10:00+00:00", "tipo": "recepcion_deshecha", "stream_id": "S1", "po_id": "PO1", "recepcion_id": "RC"})
assert len(ac._receivings_activos("S1")) == 1, "si se deshace la entrega que lo completó, vuelve a estar activo"

# ── 6) Cada acción de negocio escribe su evento (y no depende de que la tabla exista) ────────────
limpiar()
so._crm_get = lambda p, params=None: {"record": {"id": "B1", "name": "AP", "currency_id": "C", "supplier_id": "S", "amount": "100"}}
so._crm_post = lambda m, d: {"id": "PAY1"}
import pagos
pagos.CRM_BASE = "https://x"; pagos.codigo_moneda = lambda c: "EUR"
ac._confirmar_pago("S1", "bill", "B1", 100.0, {"moneda": "EUR", "referencia": "R1", "fecha": "2026-11-26"})
ev = [e for e in EVENTOS if e["tipo"] == "pago_registrado"]
assert len(ev) == 1 and ev[0]["payment_id"] == "PAY1" and ev[0]["registro_id"] == "B1" and ev[0]["moneda"] == "EUR" and ev[0]["clave"] == "pago:PAY1", EVENTOS
pagos.deshacer_pago = lambda pid: {"ok": True}
ac._deshacer_pago("S1", "PAY1")
assert any(e["tipo"] == "pago_deshecho" and e["payment_id"] == "PAY1" for e in EVENTOS)
assert ac._pagado_previo_map() == {}, "pagar y deshacer deja el saldo en cero, sin leer el chat"

limpiar()
cp.crear_po_y_ap = lambda d: {"ok": True, "po_id": "PO7", "bill_id": "B7", "so_id": d["so_id"], "proveedor": d["proveedor_nombre"], "total": 10.0,
                              "moneda": "USD", "partes": ["P-1"], "po_url": "u", "po_nombre": "n", "iva": "x", "lineas_creadas": 1, "lineas_esperadas": 1}
ac._crear_po_confirmado("S1", [{"so_id": "SO1", "proveedor_nombre": "Acme", "currency_id": "CUR", "lineas": [{"mfr_part_no": "P-1", "name": "x", "quantity": 1, "unit_price": 10}]}])
e = [x for x in EVENTOS if x["tipo"] == "po_creado"]
assert len(e) == 1 and e[0]["po_id"] == "PO7" and e[0]["bill_id"] == "B7" and e[0]["so_id"] == "SO1" and e[0]["monto"] == 10.0, EVENTOS
# el candado ya funciona con el registro aunque el mensaje [PO_CREADO] no se encuentre
MENSAJES.clear()
LL = []
cp.crear_po_y_ap = lambda d: LL.append(d) or {"ok": True, "po_id": "PO8"}
ac._crear_po_confirmado("S1", [{"so_id": "SO1", "proveedor_nombre": "Acme", "currency_id": "CUR", "lineas": [{"mfr_part_no": "P-1", "name": "x", "quantity": 1, "unit_price": 10}]}])
assert not LL, "segundo intento idéntico: bloqueado por el registro"
ac._pagado_previo_map = lambda: {}
ac._recibido_previo_po = lambda s, p: {}
cp.deshacer_po_y_ap = lambda po, b: {"ok": True}
ac._deshacer_po("S1", "PO7", "B7")
assert any(x["tipo"] == "po_deshecho" and x["po_id"] == "PO7" for x in EVENTOS)

limpiar()
cp.confirmar_recepcion_parcial = lambda po, c, prev: {"ok": True, "po_id": po, "completo": False, "estatus_receiving": "parcial", "ajustes_stock": []}
ac._confirmar_recepcion_checklist("S1", "PO1", {"ABC-1": 2}, "Ordered")
rc = [x for x in EVENTOS if x["tipo"] == "recepcion_confirmada"]
payload = json.loads([m for m in MENSAJES if m["content"].startswith("[RECEIVING_CONFIRMADO]")][-1]["content"][len("[RECEIVING_CONFIRMADO]"):])
assert len(rc) == 1 and payload["recepcion_id"] == rc[0]["recepcion_id"] and rc[0]["datos"]["cantidades"] == {"ABC1": 2}, (rc, payload)
cp.deshacer_recepcion_parcial = lambda po, c, ant: {"ok": True, "po_id": po, "ajustes_stock": []}
ac._deshacer_receiving("S1", "PO1", {"ABC1": 2}, "Ordered", payload["recepcion_id"])
assert any(x["tipo"] == "recepcion_deshecha" and x["recepcion_id"] == payload["recepcion_id"] for x in EVENTOS)

# ── 7) Con la tabla ausente nada se rompe: todo sigue con los mensajes ───────────────────────────
limpiar()
TABLA_EXISTE["v"] = False
eventos._disponible, eventos._reintentar_a = None, 0
ac._pagado_previo_map, ac._recibido_previo_po = _REAL_PAGADO, _REAL_RECIBIDO
msg("PAGO_REGISTRADO", {"ok": True, "registro_id": "B5", "payment_id": "P5", "monto": 20})
assert ac._pagado_previo_map() == {"B5": 20.0}
print("OK test_eventos")
