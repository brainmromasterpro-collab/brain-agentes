"""Piezas por paquete: el proveedor vende por paquete/caja y la venta y el stock cuentan PIEZAS (caso real: eBay «Set Screws … 20 Pcs»,
4 paquetes = 80 piezas, la SO 303 pide 58)."""
import agente_chat as ac
ac.eventos.configurar(None)
import compra_proveedor as cp
import sales_order as so

d = cp.detectar_piezas_por_paquete
assert d('Kmac Alloy Steel Set Screws, Brass Tip, 5/16-18 x 1/2" Thread Length, 20 Pcs') == 20
assert d("Pack of 50 bearings") == 50 and d("Box of 100 gloves") == 100
assert d("Caja de 100 piezas, guantes") == 100 and d("Paquete de 25 tornillos") == 25
assert d("Tornillo 20-pack") == 20 and d("100 count hex nuts") == 100 and d("2 units") == 2
assert d("Sensor inductivo M12 24 V") == 1, "números sueltos no son paquetes"
assert d("1 pc") == 1 and d("") == 1 and d(None, None) == 1
assert d("Servo Motor 2kW 220VAC 23Bit 3000RPM") == 1
assert d("nombre", "descripción con 12 pzas") == 12, "también mira la descripción"

# marca en el nombre de la línea del PO: ida y vuelta, sin duplicarse
n = cp.nombre_con_paquete("Set Screws 20 Pcs", 20)
assert n == "Set Screws 20 Pcs [paq. de 20 pzas]" and cp.separar_paquete(n) == ("Set Screws 20 Pcs", 20)
assert cp.nombre_con_paquete(n, 20) == n and cp.nombre_con_paquete(n, 1) == "Set Screws 20 Pcs", "sin duplicar; 1 pieza = sin marca"
assert cp.separar_paquete("Sensor sin marca") == ("Sensor sin marca", 1)

# ── Cotejo: cantidad en paquetes y comparación con lo que pide la venta (en piezas) ──────────────
SOS = [{"id": "SO1", "nombre": "Value Collection", "lines": [{"part_number": "BT-51618-500-AS", "part_compact": "BT51618500AS", "unit_price": 54.17,
        "quantity": 58, "descripcion": 'Tornillo opresor 5/16-18 x 1/2" Acero con punta de laton'}]}]
cp.CRM_BASE = "https://x"
cp.sales_orders_abiertas = lambda *a, **k: SOS
cp._so_detalle = lambda sid: {"so_number": "303", "so_stage": "In Manufacturing", "cliente": "C", "currency_id": "CUR-MXN", "tax_code_id": ""}
cp._mapa_ya_comprado = lambda: {}
cp._terminos_proveedor = lambda n: "100% Advance"
cp.proveedor_en_crm = lambda n: n
cp._cuenta_proveedor = lambda n: {}
cp._monedas_crm = lambda: {"USD": {"id": "CUR-USD", "codigo": "USD", "nombre": "US Dollar"}, "MXN": {"id": "CUR-MXN", "codigo": "MXN", "nombre": "MXN"}}
cp._llm_json = lambda p, max_tokens=400: {"coincidencias": [{"i": 0}]}
KMAC = {"ok": True, "nombre": 'Kmac Alloy Steel Set Screws, Brass Tip, 5/16-18 x 1/2" Thread Length, 20 Pcs', "marca": "", "part_number": "111730686870",
        "precio_costo": 18.63, "moneda": "USD", "descripcion": "", "proveedor": "eBay"}
ln = cp.buscar_sales_orders_candidatas([KMAC])["grupos"][0]["lineas"][0]
assert ln["piezas_por_paquete"] == 20 and ln["quantity"] == 3 and ln["cantidad_so"] == 58, ln      # 58 piezas → 3 paquetes (60), no 58 paquetes
ln = cp.buscar_sales_orders_candidatas([{**KMAC, "cantidad": 4}])["grupos"][0]["lineas"][0]
assert ln["quantity"] == 4 and ln["piezas_por_paquete"] == 20, "si el documento trae cantidad (4 paquetes), manda esa"
ln = cp.buscar_sales_orders_candidatas([{**KMAC, "nombre": 'Kmac Set Screws, Brass Tip, 5/16-18 x 1/2"'}])["grupos"][0]["lineas"][0]
# (el match semántico se simula arriba; sin «Pcs» no hay paquete y la cantidad sigue siendo lo que pide la venta)
assert ln["piezas_por_paquete"] == 1 and ln["quantity"] == 58, ln

# ── Crear el PO: la línea lleva la marca; la Bill no ─────────────────────────────────────────────
REG, POSTS = {}, []
so._crm_get = lambda p, params=None: ({"record": dict(REG.get((p.split("/")[1], p.split("/")[2]), {}))} if p.count("/") == 2 else {"records": []})
so._crm_post = lambda m, dd: POSTS.append((m, dd)) or REG.setdefault((m, f"{m}-{len(POSTS)}"), dict(dd)) and {"id": f"{m}-{len(POSTS)}"}
so._crm_patch = lambda m, i, dd: REG.setdefault((m, i), {}).update(dd) or {}
CAPT = []
cp._buscar_o_crear_proveedor = lambda n: "SUP-1"
cp._crear_lineas_po = lambda po, cur, lineas, tax="": CAPT.append(lineas) or len(lineas)
r = cp.crear_po_y_ap({"so_id": "SO1", "proveedor_nombre": "eBay", "currency_id": "CUR-USD", "tax_code_id": "T",
                      "lineas": [{"name": 'Set Screws 20 Pcs', "mfr_part_no": "BT-51618-500-AS", "quantity": 4, "unit_price": 18.63, "piezas_por_paquete": 20},
                                 {"name": "Otro", "mfr_part_no": "Z-1", "quantity": 1, "unit_price": 5}]})
assert r["ok"], r
assert CAPT[0][0]["name"] == "Set Screws 20 Pcs [paq. de 20 pzas]" and CAPT[0][1]["name"] == "Otro", CAPT
assert r["total"] == 4 * 18.63 + 5, "el total sigue siendo paquetes × precio del paquete"
bill = next(dd for m, dd in POSTS if m == "Bill")
assert all("paq." not in x["name"] for x in bill["line_items"]), "la Bill no lleva la marca"

# ── Recepción en PIEZAS ──────────────────────────────────────────────────────────────────────────
STOCK = {"BT-51618-500-AS": 0.0}
cp._ajustar_stock = lambda pn, delta: ({"ok": True, "part_number": pn, "delta": delta, "stock_nuevo": STOCK.__setitem__(pn, STOCK[pn] + delta) or STOCK[pn]}
                                       if pn in STOCK else {"ok": False, "part_number": pn})
REG[("PurchaseOrder", "PO1")] = {"id": "PO1", "shipping_stage": "Ordered",
                                 "line_items": [{"mfr_part_no": "BT-51618-500-AS", "name": "Set Screws 20 Pcs [paq. de 20 pzas]", "quantity": "4"}]}
esp = cp.cantidades_esperadas_po("PO1", {"BT51618500AS": 30})
assert esp[0]["cantidad_esperada"] == 80 and esp[0]["cantidad_restante"] == 50 and esp[0]["paquetes"] == 4 and esp[0]["piezas_por_paquete"] == 20, esp
r = cp.confirmar_recepcion_parcial("PO1", {"BT51618500AS": 81}, {})
assert "error" in r and STOCK["BT-51618-500-AS"] == 0, "81 piezas pasan las 80 pedidas"
r = cp.confirmar_recepcion_parcial("PO1", {"BT51618500AS": 30}, {})
assert r["ok"] and r["completo"] is False and STOCK["BT-51618-500-AS"] == 30.0, (r, STOCK)
r = cp.confirmar_recepcion_parcial("PO1", {"BT51618500AS": 50}, {"BT51618500AS": 30})
assert r["ok"] and r["completo"] and r["shipping_stage"] == "Received" and STOCK["BT-51618-500-AS"] == 80.0, (r, STOCK)
# un PO sin marca se comporta exactamente como antes (1 pieza por unidad)
REG[("PurchaseOrder", "PO2")] = {"id": "PO2", "shipping_stage": "Ordered", "line_items": [{"mfr_part_no": "BT-51618-500-AS", "name": "Tornillo", "quantity": "5"}]}
assert cp.cantidades_esperadas_po("PO2")[0]["cantidad_esperada"] == 5

# ── El match de recepción por nombre ignora la marca ─────────────────────────────────────────────
pos = [{"id": "PO1", "lineas": [{"name": 'Kmac Alloy Steel Set Screws, Brass Tip, 5/16-18 x 1/2" Thread Length, 20 Pcs [paq. de 20 pzas]', "mfr_part_no": ""}]}]
assert cp.coincidencias_recepcion(pos, 'Kmac Alloy Steel Set Screws, Brass Tip, 5/16-18 x 1/2" Thread Length, 20 Pcs') == pos
print("OK test_paquetes")
