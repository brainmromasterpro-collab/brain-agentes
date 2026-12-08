"""
COMPRA A PROVEEDOR — stream "compras", tarea `compra_proveedor`
=================================================================
El cliente sube uno o varios links de producto (eBay, etc.) al chat de compras. Este módulo:

  1. COTEJA (no escribe): busca en qué Sales Order(s) abiertas aparece cada producto —
     "si vamos a comprar algo es porque ya se lo vendimos a alguien". Agrupa los links por la
     Sales Order que machearon (una compra puede cubrir productos de varias ventas a la vez).
  2. ESCRIBE (solo tras aprobación, un grupo a la vez): crea el PurchaseOrder ligado a la Sales
     Order (`from_so_id`) y la Cuenta por Pagar (`Bill.related_purchase_order_id`) ligada al PO.

Mecánica de escritura 1CRM — VERIFICADA en vivo con prueba controlada create+delete:
  - PurchaseOrder: requiere `currency_id` y `amount` explícitos (sin default en BD). El array
    `line_items` en el POST de creación se IGNORA — las líneas se crean aparte:
    primero un `PurchaseOrderLineGroup` (`parent_id`=po_id), luego cada `PurchaseOrderLine`
    (`purchase_orders_id`=po_id, `line_group_id`=group_id).
  - Bill: requiere `currency_id`, `amount`, `bill_date`, `due_date`. A diferencia del PO, SÍ
    acepta `line_items` inline en el POST de creación (crea su propio BillLineGroup solo).
  - `from_so_id` (PurchaseOrder) y `related_purchase_order_id` (Bill) SÍ se guardan al mandarlos
    en el POST, pese a venir `editable:false` en la metadata — ese flag es solo convención de
    formularios UI, no bloquea la API (mismo hallazgo que `related_quote_id` en sales_order.py).
  - No existe un estado "ya comprado" en SalesOrder: se representa por la EXISTENCIA de un
    PurchaseOrder con `from_so_id` apuntando a esa SO (relación como fuente de verdad).

Regla de oro (igual que en sales_order.py): NO inventar. Si un link no machea ninguna Sales
Order, se reporta aparte (candidato a "gasto general"), nunca se fuerza un match dudoso.
"""

import os
import re
import logging
import datetime
import difflib
import math
from urllib.parse import urlparse

import sales_order  # reusa _crm_get/_crm_post/_crm_delete, _compact, _norm, _num, _match_item

log = logging.getLogger("compra_proveedor")

CRM_BASE = sales_order.CRM_BASE

# SO stages que ya no cuentan como "abiertas" para buscar candidatas de compra.
SO_STAGE_CERRADAS = {"Closed - Shipped and Invoiced"}

# Mapeo de dominios conocidos a nombre de proveedor "para nosotros" (a quién se le paga).
_DOMINIOS_PROVEEDOR = {
    "ebay.com": "eBay", "ebay.com.mx": "eBay",
    "amazon.com": "Amazon", "amazon.com.mx": "Amazon",
    "mercadolibre.com": "Mercado Libre", "mercadolibre.com.mx": "Mercado Libre",
    "aliexpress.com": "AliExpress",
}


def _proveedor_de_url(url: str) -> str:
    """Nombre del proveedor/vendor (a quién se le paga) a partir del dominio del link.
    OJO: esto NO es la marca/fabricante del producto (ese es otro dato, `marca`)."""
    try:
        host = urlparse(url).netloc.lower().removeprefix("www.")
    except Exception:
        return ""
    if host in _DOMINIOS_PROVEEDOR:
        return _DOMINIOS_PROVEEDOR[host]
    partes = host.split(".")
    base = partes[-2] if len(partes) >= 2 else host
    return base.capitalize()


# ─────────────────────────────────────────────────────────────
# 1. SALES ORDERS ABIERTAS (índice de líneas, mismo patrón que sales_order.cotizaciones_cliente)
# ─────────────────────────────────────────────────────────────
def sales_orders_abiertas(limite: int = 150) -> list[dict]:
    """Índice de líneas de Sales Orders recientes, para el match por part number.

    OJO: el endpoint de LISTA de 1CRM viene "delgado" — trae `line_items` completos pero NO
    `so_stage`/`billing_account`/`currency_id` a nivel del registro (mismo hallazgo ya documentado
    para Quote en sales_order._vigencia). Por eso aquí NO se filtra por stage ni se arma `cliente`/
    `currency_id` — eso se resuelve con un GET de detalle SOLO de los candidatos que ya matchearon
    (ver `_so_detalle`), no de los 150."""
    data = sales_order._crm_get("data/SalesOrder", {
        "order_by": "date_modified desc",
        "limit": limite,
    })
    out: list[dict] = []
    for so in data.get("records", []):
        lines = []
        for li in (so.get("line_items") or []):
            pn = li.get("mfr_part_no") or ""
            lines.append({
                "part_number": pn,
                "part_compact": sales_order._compact(pn),
                "unit_price": sales_order._num(li.get("unit_price")),
                "quantity": sales_order._num(li.get("quantity")),
                "descripcion": li.get("name", ""),
            })
        out.append({"id": so.get("id"), "nombre": so.get("name", ""), "lines": lines})
    return out


def vencimiento_bill(terminos: str, hoy: str) -> str:
    """Vencimiento de la cuenta por pagar = fecha de la cuenta + días de crédito de los términos del proveedor
    ('Net 15' → +15; anticipo/COD/sin términos → el mismo día). Antes siempre era el mismo día."""
    t = sales_order.terminos_so(terminos)
    if not t:
        return hoy
    return sales_order.fecha_vencimiento(t, datetime.date.fromisoformat(hoy))


def _terminos_para_po(cuenta_full: dict) -> str:
    """Condiciones de pago del PROVEEDOR para el PO/Bill. Prioridad: `default_purchase_terms`
    (Condiciones de la Compra) y luego `payment_terms` (así viene configurado eBay:
    "advance_100%"). NUNCA se usan `default_terms` (Condiciones de la Venta) ni nada de la cuenta
    del cliente: el PO es un trato con el proveedor, no con el cliente de la SO. Se normaliza al
    valor que acepta el enum de PurchaseOrder/Bill ("Net 30 Days" → "Net 30", "Net_30" → "Net 30")."""
    for campo in ("default_purchase_terms", "payment_terms"):
        v = (cuenta_full.get(campo) or "").strip()
        if not v:
            continue
        v = v.replace("_", " ")
        if v.lower().startswith("advance") and "100" in v:
            return "100% Advance"
        if v.lower().startswith("advance") and "50" in v:
            return "Advance 50% / 50%"
        v = re.sub(r"\s+days?$", "", v, flags=re.I)
        return v
    return ""


def _cuenta_proveedor(nombre: str) -> dict:
    """Registro completo de la cuenta Supplier con ESE nombre exacto; {} si no existe o falla la consulta."""
    nombre = (nombre or "").strip()
    if not nombre:
        return {}
    try:
        data = sales_order._crm_get("data/Account", {
            "filters[account_type]": "Supplier", "filter_text": nombre, "limit": 10})
        n = sales_order._norm(nombre)
        for r in data.get("records", []):
            if sales_order._norm(r.get("name", "")) == n:
                return sales_order._crm_get(f"data/Account/{r['id']}").get("record", {})
    except Exception:
        pass
    return {}


def _terminos_proveedor(nombre: str) -> str:
    """Condiciones de pago pactadas con el PROVEEDOR (el trato del PO es con él). Vacío si el
    proveedor no existe aún en 1CRM o no tiene términos configurados."""
    full = _cuenta_proveedor(nombre)
    return _terminos_para_po(full) if full else ""


_PAISES_NACIONALES = {"MEXICO", "MX", "MEX"}


_RE_NOMBRE_MX = re.compile(r"S\.?\s?A\.?\s?(P\.?\s?I\.?\s?)?DE\s?C\.?\s?V|S\.?\s?DE\s?R\.?\s?L|\bMEXICO\b|\bMX\b")
_ESTADOS_MX = {"AGUASCALIENTES", "BAJA CALIFORNIA", "BAJA CALIFORNIA SUR", "CAMPECHE", "CHIAPAS", "CHIHUAHUA", "CDMX",
               "CIUDAD DE MEXICO", "COAHUILA", "COLIMA", "DURANGO", "GUANAJUATO", "GUERRERO", "HIDALGO", "JALISCO",
               "ESTADO DE MEXICO", "EDOMEX", "MICHOACAN", "MORELOS", "NAYARIT", "NUEVO LEON", "OAXACA", "PUEBLA", "QUERETARO",
               "QUINTANA ROO", "SAN LUIS POTOSI", "SINALOA", "SONORA", "TABASCO", "TAMAULIPAS", "TLAXCALA", "VERACRUZ",
               "YUCATAN", "ZACATECAS"}


def _senales_nacional(full: dict, nombre: str) -> list:
    """Indicios de que la cuenta es de un proveedor MEXICANO aunque no tenga país capturado: razón social mexicana
    (S.A. de C.V., S. de R.L.), «México» en el nombre, estado mexicano, sitio .mx, teléfono +52 o RFC capturado."""
    out = []
    if _RE_NOMBRE_MX.search(sales_order._norm(nombre or full.get("name", ""))):
        out.append("razón social/nombre mexicano")
    estado = sales_order._norm(full.get("billing_address_state") or full.get("shipping_address_state") or "")
    if estado in _ESTADOS_MX or (full.get("billing_address_statecode") or "").startswith("MX-"):
        out.append("estado mexicano")
    if (full.get("website") or "").lower().rstrip("/").endswith(".mx"):
        out.append("sitio .mx")
    if re.match(r"\+?52", re.sub(r"[^\d+]", "", full.get("phone_office") or "")):
        out.append("teléfono +52")
    return out


def proveedor_extranjero(nombre: str, moneda: str = "") -> tuple:
    """(es_extranjero, motivo, seguro). Un proveedor del extranjero (eBay, Digi-Key, un distribuidor griego…) no cobra IVA
    mexicano: su PO va sin IVA, igual que su Bill; uno NACIONAL lleva IVA aunque cotice en USD. Criterio, en orden:
      1. el PAÍS de su cuenta en 1CRM (seguro);
      2. indicios de proveedor mexicano (razón social, estado, .mx, +52) → nacional (seguro);
      3. sin datos (42 de 77 proveedores no tienen país: eBay, Amazon USA…): por la moneda — USD/EUR = extranjero, MXN = nacional —
         y `seguro=False`: el previo lo marca para que lo confirmes."""
    full = _cuenta_proveedor(nombre)
    pais = sales_order._norm(full.get("billing_address_country") or full.get("shipping_address_country") or "")
    if pais:
        return pais not in _PAISES_NACIONALES, f"país del proveedor: {pais.title()}", True
    senales = _senales_nacional(full, nombre)
    if senales:
        return False, "proveedor nacional (" + ", ".join(senales) + ")", True
    moneda = (moneda or "").upper()
    if moneda and moneda != "MXN":
        return True, f"sin país en 1CRM; paga en {moneda}", False
    return False, "proveedor nacional" if moneda == "MXN" else "sin país ni moneda", moneda == "MXN"


_PALABRAS_LEGALES = {"SA", "S", "A", "DE", "CV", "RL", "SAPI", "LLC", "INC", "LTD", "GMBH", "CO", "CORP", "AG", "BV", "SRL",
                     "SPA", "OF", "THE", "AND", "ET", "OE", "EE", "AE", "LIMITED", "CORPORATION", "COMPANY"}


def _palabras_proveedor(nombre: str) -> list:
    """Palabras comparables de un nombre de proveedor: sin acentos ni sufijos legales y con la transliteración más común."""
    n = sales_order._norm(nombre or "").upper()
    return [w.replace("PH", "F").replace("C", "K").replace("Y", "I")
            for w in re.findall(r"[A-Z0-9]+", n) if w not in _PALABRAS_LEGALES]


def _clave_proveedor(nombre: str) -> str:
    """Forma comparable de un nombre de proveedor: sin acentos ni sufijos legales y con la transliteración más común
    (C→K, PH→F, Y→I) — el mismo proveedor aparece como «ELECTRAPOTHIKI S.A.» en su documento y «ELEKTRAPOTHEKA OF
    THESSALONIKI» en el CRM."""
    return "".join(_palabras_proveedor(nombre))


def proveedor_en_crm(nombre: str) -> str:
    """Nombre EXACTO de la cuenta Supplier del CRM que corresponde a `nombre` (el que leyó la visión o el que trae un
    link): coincidencia exacta; nombre ABREVIADO (las palabras leídas son el comienzo del nombre de UNA sola cuenta, p. ej.
    «Sand-Rite» → «Sand-Rite Manufacturing Co.»); o muy parecida (≥0.85 y claramente la mejor, con ≥8 letras). '' si no
    hay o si hay varias posibles. Solo lectura; el resultado se muestra en el previo y el usuario puede cambiarlo."""
    nombre = (nombre or "").strip()
    if not nombre:
        return ""
    n_exacto = sales_order._norm(nombre)
    clave = _clave_proveedor(nombre)
    palabras = _palabras_proveedor(nombre)
    abreviadas = []
    puntajes = []
    try:
        offset = 0
        while offset < 1000:
            page = sales_order._crm_get("data/Account", {"filters[account_type]": "Supplier", "limit": 100, "offset": offset}).get("records", [])
            for r in page:
                nom = r.get("name", "")
                if not nom:
                    continue
                if sales_order._norm(nom) == n_exacto:
                    return nom
                # nombre abreviado: todas las palabras leídas (≥6 letras en total) abren el nombre de la cuenta
                if len(clave) >= 6 and _palabras_proveedor(nom)[:len(palabras)] == palabras:
                    abreviadas.append(nom)
                if len(clave) >= 8:
                    puntajes.append((difflib.SequenceMatcher(None, clave, _clave_proveedor(nom)).ratio(), nom))
            if len(page) < 100:
                break
            offset += 100
    except Exception as e:
        log.warning(f"proveedor_en_crm({nombre!r}): {e}")
        return ""
    if len(abreviadas) == 1:
        return abreviadas[0]
    if len(abreviadas) > 1:
        return ""       # varias cuentas empiezan igual: no se adivina
    puntajes.sort(reverse=True)
    if puntajes and puntajes[0][0] >= 0.85 and (len(puntajes) == 1 or puntajes[0][0] - puntajes[1][0] >= 0.05):
        return puntajes[0][1]
    return ""


_ALIAS_MONEDA = {
    "MXN": "MXN", "MN": "MXN", "M.N.": "MXN", "MXP": "MXN", "PESO": "MXN", "PESOS": "MXN", "MX$": "MXN", "$MXN": "MXN",
    "USD": "USD", "US$": "USD", "USD$": "USD", "U$S": "USD", "DLLS": "USD", "DLS": "USD", "DOLAR": "USD", "DOLARES": "USD",
    "DOLLAR": "USD", "DOLLARS": "USD", "EUR": "EUR", "€": "EUR", "EURO": "EUR", "EUROS": "EUR",
}


def normalizar_moneda(valor) -> str:
    """Código de moneda a partir de lo que lea la visión: 'MXN', 'USD' o 'EUR' (las que se manejan; con alias como 'M.N.',
    'pesos', 'US$', 'dólares', '€'). Un código ISO de 3 letras distinto se respeta; el símbolo «$» solo NO decide nada
    (puede ser pesos o dólares) → ''."""
    v = sales_order._norm(str(valor or "")).replace(" ", "")
    if not v or v == "$":
        return ""
    if v in _ALIAS_MONEDA:
        return _ALIAS_MONEDA[v]
    return v if re.fullmatch(r"[A-Z]{3}", v) else ""


# ── Piezas por paquete ───────────────────────────────────────────────────────────────────────────
# El proveedor vende por paquete/caja («Set Screws … 20 Pcs») y la venta (y el catálogo/stock) cuenta PIEZAS. La línea del PO
# queda en paquetes (cantidad y precio del proveedor) con una marca visible en su nombre, «[paq. de 20 pzas]», que la
# recepción, el stock y el cotejo leen para trabajar en piezas.
_RE_PAQ_NOMBRE = re.compile(r"\s*\[paq\. de (\d+) pzas\]\s*$", re.I)
_RE_PAQ_TEXTO = [
    re.compile(r"\b(\d{1,5})\s*[- ]?(?:pcs|pc|pieces|piece|pzs|pzas|pza|piezas|pieza|units|unidades|ct|count)\b", re.I),
    re.compile(r"\b(?:pack|box|lot|set|bag|case|kit)\s+of\s+(\d{1,5})\b", re.I),
    re.compile(r"\b(?:paquete|caja|bolsa|juego|lote|kit|empaque)\s+de\s+(\d{1,5})\b", re.I),
    re.compile(r"\b(\d{1,5})\s*[- ]?(?:pack|pk)\b", re.I),
]


def _paq_de(link: dict) -> int:
    """Piezas por paquete del producto de un link/documento del proveedor (por su nombre y descripción); 1 si no dice."""
    return detectar_piezas_por_paquete(link.get("nombre"), link.get("descripcion")) or 1


def detectar_piezas_por_paquete(*textos: str) -> int:
    """Piezas por paquete que declara el texto del producto («20 Pcs», «pack of 20», «caja de 100», «20-pack»); 1 si no dice.
    Solo valores entre 2 y 10,000. Es una sugerencia: el usuario la confirma o corrige en el previo."""
    t = " ".join(str(x or "") for x in textos)
    for rx in _RE_PAQ_TEXTO:
        m = rx.search(t)
        if m and 2 <= int(m.group(1)) <= 10000:
            return int(m.group(1))
    return 1


def nombre_con_paquete(nombre: str, piezas: int) -> str:
    """Nombre de la línea del PO con la marca «[paq. de N pzas]» (sin duplicarla); sin marca si N <= 1."""
    base = separar_paquete(nombre)[0]
    return f"{base} [paq. de {int(piezas)} pzas]" if piezas and int(piezas) > 1 else base


def separar_paquete(nombre: str) -> tuple:
    """(nombre sin la marca, piezas por paquete) de un nombre de línea de PO; (nombre, 1) si no trae marca."""
    m = _RE_PAQ_NOMBRE.search(nombre or "")
    if not m:
        return (nombre or ""), 1
    return (nombre or "")[:m.start()].rstrip(), max(1, int(m.group(1)))


_MONEDAS_NOMBRE = {"USD": "US Dollar", "MXN": "Mexican Peso", "EUR": "Euro", "CAD": "Canadian Dollar",
                   "GBP": "UK Pound", "CNY": "Chinese Yuan Renminbi", "JPY": "Japanese Yen"}
_monedas_cache: dict = {}


def _monedas_crm() -> dict:
    """{codigo ISO: {id, codigo, nombre}} de las monedas de 1CRM (nombre inglés → código)."""
    if not _monedas_cache:
        try:
            recs = sales_order._crm_get("data/Currency", {"limit": 50}).get("records", [])
            por_nombre = {r.get("name"): r.get("id") for r in recs}
            for cod, nom in _MONEDAS_NOMBRE.items():
                if por_nombre.get(nom):
                    _monedas_cache[cod] = {"id": por_nombre[nom], "codigo": cod, "nombre": nom}
        except Exception:
            pass
    return _monedas_cache


def _modelo_en_titulo(link: dict) -> str:
    """Número de parte para la línea del PO cuando ni el link ni la SO lo traen separado: el código
    del título del link que aparece dentro de la línea de la SO (ej. "BI2-M12-AP6X")."""
    dc = sales_order._compact(link.get("descripcion_so", ""))
    for tok in re.findall(r"[A-Za-z0-9][A-Za-z0-9\-_./]{3,}[A-Za-z0-9]", link.get("nombre", "") or ""):
        c = sales_order._compact(tok)
        if len(c) >= 5 and re.search(r"[A-Z]", c) and re.search(r"\d", c) and c in dc:
            return tok.upper()
    return ""


def _so_detalle(so_id: str) -> dict:
    """Detalle completo de UNA Sales Order candidata (so_stage, cliente, currency_id, so_number,
    términos y perfil fiscal de la cuenta) — se llama solo para las pocas que ya matchearon, no
    para las 150 del índice. `billing_account` viene vacío en la API (verificado en vivo) — el
    nombre del cliente hay que resolverlo aparte con `billing_account_id`.

    Las condiciones de pago NO se toman de aquí: el PO es un trato con el proveedor y salen de la
    cuenta del proveedor (`_terminos_proveedor`). Sí se trae `tax_code_id` (perfil fiscal de
    la cuenta) para aplicarlo a las líneas del PO."""
    d = sales_order._crm_get(f"data/SalesOrder/{so_id}")
    rec = d.get("record", d)
    billing_account_id = rec.get("billing_account_id", "")
    cuenta = sales_order.cuenta_por_id(billing_account_id)
    cuenta_full = sales_order._crm_get(f"data/Account/{billing_account_id}").get("record", {}) if billing_account_id else {}
    return {
        "so_stage": rec.get("so_stage", ""),
        "so_number": rec.get("so_number"),
        "cliente": (cuenta or {}).get("nombre", ""),
        "currency_id": rec.get("currency_id") or "",
        "tax_code_id": cuenta_full.get("tax_code_id") or "",
    }


_CACHE_PO_SO: dict = {}   # po_id → (from_so_id, nombre): el from_so_id de un PO no cambia, así no se repiten los GET de detalle


def _mapa_ya_comprado(limite: int = 80) -> dict:
    """Mapa {so_id: {id, nombre, url}} de PurchaseOrders recientes que ya están ligados a una
    Sales Order, para marcar "ya comprado". LIMITACIÓN CONOCIDA: `filters[from_so_id]` de la API
    de 1CRM NO filtra de verdad (verificado en vivo — devuelve el mismo set sin importar el valor,
    probablemente porque el campo viene `reportable:false` en su metadata). Y la lista de
    PurchaseOrder viene "delgada" (sin from_so_id) — por eso se pide detalle de los N más
    recientes UNA sola vez por corrida, no por candidato. Solo cubre compras recientes; una compra
    vieja para esa SO podría no aparecer aquí — está bien, es un cross-check adicional, no la
    única fuente de verdad (el usuario igual ve el link/producto y puede confirmar si ya compró)."""
    data = sales_order._crm_get("data/PurchaseOrder", {"order_by": "date_modified desc", "limit": limite})
    mapa: dict = {}
    for po in data.get("records", []):
        po_id = po.get("id")
        if not po_id:
            continue
        if po_id in _CACHE_PO_SO:
            so_id, nombre_po = _CACHE_PO_SO[po_id]
        else:
            d = sales_order._crm_get(f"data/PurchaseOrder/{po_id}")
            rec = d.get("record", d)
            so_id, nombre_po = rec.get("from_so_id"), rec.get("name", "")
            _CACHE_PO_SO[po_id] = (so_id, nombre_po)
        if so_id and so_id not in mapa:
            mapa[so_id] = {"id": po_id, "nombre": nombre_po,
                           "url": f"{CRM_BASE}/index.php?module=PurchaseOrders&action=DetailView&record={po_id}"}
    return mapa



# ─────────────────────────────────────────────────────────────
# 1b. CAPTURA DE COMPRA EN LÍNEA (screenshot/PDF del checkout o confirmación de una tienda)
# Mismo destino que pegar el link: se convierte en "links" sintéticos y entra al mismo cotejo
# contra Sales Orders abiertas (buscar_sales_orders_candidatas) → borrador de PO para aprobar.
# ─────────────────────────────────────────────────────────────
_INSTR_CAPTURA = (
    "Clasifica esta imagen del flujo de compras de una empresa y extrae datos. Devuelve SOLO un JSON "
    "(sin ``` ni explicaciones) con el esquema exacto:\n"
    '{"tipo": "compra_online"|"cotizacion_proveedor"|"order_confirmation"|"comprobante_pago"|"packing_tracking"|"otro", '
    '"tienda": "nombre de la tienda/vendedor/proveedor que EMITE el documento y a quien se le compra (eBay, '
    'Amazon, Mercado Libre, Grainger, un distribuidor, etc.) o \"\" — NUNCA el cliente/destinatario del documento", '
    '"terminos_pago": "condiciones de pago que indique el documento (ej. 100% in advance) o \"\"", '
    '"orden_numero": "número de pedido si aparece o \"\"", "moneda": "USD"|"MXN"|"EUR"|"" '
    '(solo esas tres; el símbolo $ solo no basta: pesos/M.N./proveedor mexicano → MXN, dólares/US$/tienda de EE.UU. → USD, '
    '€ → EUR; si no se puede saber, \"\"), '
    '"total": number o null, "envio": number o null, '
    '"items": [{"nombre": "título del producto tal cual", "marca": "", "part_number": "modelo/SKU/MPN '
    'si aparece, o \"\"", "cantidad": number, "precio_unitario": number o null}]}\n'
    "Definiciones: compra_online = carrito, checkout, resumen de pedido o página de pago de una TIENDA "
    "EN LÍNEA con productos y precios (aunque aún no se pague); cotizacion_proveedor = cotización, proforma "
    "invoice (PI), factura proforma, pedido/orden de venta o factura que un PROVEEDOR le emite a nuestra empresa "
    "(MRO / MRO Master Pro / MRO Online 4U) con productos, cantidades y precios que aún hay que comprar o pagar "
    "(en cualquier idioma); order_confirmation = correo/página de "
    "pedido ya confirmado; comprobante_pago = recibo/transferencia bancaria sin lista de productos (un documento "
    "CON lista de productos y precios emitido por un proveedor NO es comprobante_pago: es cotizacion_proveedor); "
    "packing_tracking = packing list, guía o foto de paquete. Si hay varios productos, lista todos. "
    "El precio_unitario es por pieza (si solo ves el total de la línea, divídelo entre la cantidad). "
    "Extrae los productos SIEMPRE que el documento los traiga, sea del tipo que sea (aunque no estés seguro del "
    "tipo): una lista de productos con precios no es un comprobante de pago. El documento puede tener varias "
    "páginas/imágenes: junta los productos de todas, uno por renglón, sin omitir ninguno. "
    "NO inventes: si algo no es legible usa \"\" o null."
)


def leer_captura_compra(imagenes: list[bytes], model_id: str = "") -> dict:
    """Clasifica una captura/PDF del flujo de compras y, si es una compra en línea, extrae tienda,
    productos, cantidades y precios (visión de Claude)."""
    # 4000 tokens: con 1500 una cotización de ~10 renglones se cortaba a media JSON, no se podía leer y el archivo
    # caía al flujo de comprobante de pago.
    datos = _leer_con_vision(imagenes, _INSTR_CAPTURA, model_id, max_tokens=4000)
    if datos.get("error"):
        return datos
    datos.setdefault("tipo", "otro")
    datos.setdefault("items", [])
    return datos


def captura_a_links(datos: dict) -> list[dict]:
    """Convierte los productos leídos de la captura al mismo formato de 'link leído' que produce
    _extraer_producto_link, para reusar buscar_sales_orders_candidatas sin duplicar el cotejo."""
    out = []
    for it in (datos.get("items") or []):
        nombre = (it.get("nombre") or "").strip()
        if not nombre:
            continue
        out.append({
            "ok": True, "url": "", "nombre": nombre, "marca": it.get("marca") or "",
            "part_number": (it.get("part_number") or "").strip(),
            "precio_costo": sales_order._num(it.get("precio_unitario")) or 0,
            "moneda": normalizar_moneda(datos.get("moneda")),
            "descripcion": "", "cantidad": sales_order._num(it.get("cantidad")) or 1,
            "proveedor": (datos.get("tienda") or "").strip(),
            "terminos_documento": (datos.get("terminos_pago") or "").strip(),   # lo que dice el documento del proveedor
            "origen": "captura",
        })
    return out

# ─────────────────────────────────────────────────────────────
# 1c. MATCH SEMÁNTICO (otro idioma / otra redacción) — último recurso del cotejo
# ─────────────────────────────────────────────────────────────
_RE_ESPEC = re.compile(r"\d+(?:[/.,\-]\d+)+[a-z]*|\d+[a-z]+|[a-z]+\d+[a-z0-9]*")


def _especificaciones(texto: str) -> set:
    """Especificaciones literales de un texto (medidas, roscas, voltajes, modelos): '5/16-18', '1/2', '24t', '220vac'…
    Sirven de barrera: el producto de un documento y la línea de una venta solo se comparan con IA si comparten alguna,
    así el modelo no puede «inventar» coincidencias entre productos sin relación."""
    t = (texto or "").lower().replace('"', " ").replace("″", " ").replace("”", " ")
    return {m for m in _RE_ESPEC.findall(t) if len(m) >= 2}


def _llm_json(prompt: str, max_tokens: int = 400) -> dict:
    """Llamada de texto a Haiku que devuelve JSON ({} si falla). Aparte para poder simularla en pruebas."""
    import json as _json
    import anthropic
    try:
        resp = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY", "")).messages.create(
            model=os.environ.get("PO_MODEL", "claude-haiku-4-5-20251001"), max_tokens=max_tokens, temperature=0,
            messages=[{"role": "user", "content": prompt}])
        raw = (resp.content[0].text if resp.content else "").strip()
        i, j = raw.find("{"), raw.rfind("}")
        return _json.loads(raw[i:j + 1]) if i >= 0 and j > i else {}
    except Exception as e:
        log.warning(f"_llm_json: {e}")
        return {}


def match_semantico(link: dict, sos: list, max_candidatas: int = 40) -> list:
    """El producto del documento (p. ej. «Alloy Steel Set Screws, Brass Tip, 5/16-18 x 1/2"», eBay) puede ser la MISMA cosa
    que la línea de una venta escrita en español y sin su número de parte («Tornillo opresor 5/16-18 x 1/2" Acero con punta
    de latón»): ni el modelo ni las palabras coinciden. Barrera determinista: solo se consideran las líneas que comparten al
    menos una especificación literal con el producto; entre ellas decide Haiku cuáles son el mismo producto (solo si está
    seguro). Devuelve [(so, línea)]; [] si no hay o si algo falla. Siempre queda marcado «≈ verificar» para que el usuario lo apruebe."""
    texto = " ".join(str(link.get(k) or "") for k in ("nombre", "marca", "part_number", "descripcion"))
    esp = _especificaciones(texto)
    if not esp:
        return []
    cand = []
    for so in sos:
        for ln in so["lines"]:
            comunes = esp & _especificaciones(f"{ln.get('part_number', '')} {ln.get('descripcion', '')}")
            if comunes:
                cand.append((len(comunes), so, ln))
    cand.sort(key=lambda t: -t[0])
    cand = cand[:max_candidatas]
    if not cand:
        return []
    lineas = "\n".join(f"{i}: [{c[1]['nombre'][:40]}] {c[2].get('part_number', '')} | {str(c[2].get('descripcion', ''))[:140]}"
                       for i, c in enumerate(cand))
    prompt = (
        "Eres analista de compras. Un documento de un proveedor trae este producto:\n"
        f"«{texto.strip()[:300]}»\n\n"
        "Estas son líneas de ventas (Sales Orders) abiertas, a veces escritas en otro idioma (español) y sin número de parte:\n"
        f"{lineas}\n\n"
        "¿Cuáles líneas son EXACTAMENTE el mismo producto (mismo tipo de artículo y mismas especificaciones: medidas, rosca, "
        "material, punta, voltaje…)? Traduce mentalmente entre idiomas. Si no estás seguro de una línea, NO la incluyas; es "
        "preferible no devolver ninguna. Responde SOLO un JSON: "
        '{"coincidencias": [{"i": <número de línea>, "evidencia": "qué especificaciones coinciden"}]}'
    )
    data = _llm_json(prompt)
    out, vistos = [], set()
    for c in (data.get("coincidencias") or []):
        try:
            i = int(c.get("i"))
        except (TypeError, ValueError):
            continue
        if 0 <= i < len(cand) and i not in vistos:
            vistos.add(i)
            out.append((cand[i][1], cand[i][2]))
    return out


# ─────────────────────────────────────────────────────────────
# 2. COTEJO — agrupa los links por la Sales Order que machearon
# ─────────────────────────────────────────────────────────────
def buscar_sales_orders_candidatas(links_data: list[dict]) -> dict:
    """Recibe una lista de productos ya leídos (ver _extraer_producto_link en agente_chat.py):
    [{ok, url, nombre, marca, part_number, precio_costo, moneda, descripcion, imagen_url}, ...]

    Devuelve {ok, grupos: [{so, ya_comprado, links: [...]}], sin_match: [...], resumen}.
    NO escribe nada al CRM."""
    if not CRM_BASE:
        return {"error": "1CRM no configurado"}

    validos = [l for l in (links_data or []) if l and l.get("ok")]
    if not validos:
        return {"error": "no se pudo leer ningún producto de los links dados"}

    sos = sales_orders_abiertas()
    indice: dict[str, list[tuple[dict, dict]]] = {}
    for so in sos:
        for ln in so["lines"]:
            if ln["part_compact"]:
                indice.setdefault(ln["part_compact"], []).append((so, ln))

    grupos: dict[str, dict] = {}   # so_id -> {so, links: [...]}
    sin_match: list[dict] = []

    for link in validos:
        pn = link.get("part_number", "")
        pc = sales_order._compact(pn)
        texto_busqueda = f"{link.get('nombre','')} {link.get('descripcion','')}"
        candidatos, tipo_match = sales_order._match_item(pc, texto_busqueda, indice)

        # Respaldo para códigos CORTOS (<6 chars, ej. "NE555"): sales_order._match_item exige
        # min 6 chars en el escaneo por descripción para evitar falsos positivos, lo cual excluye
        # códigos cortos válidos. Aquí se permite desde 4 chars pero exigiendo coincidencia de
        # PALABRA COMPLETA (no substring suelto) en el título/descripción del link — frecuente en
        # anuncios de dropshipping donde el part_number no viene limpio en ningún campo separado.
        if not candidatos:
            texto_norm = re.sub(r'[^A-Z0-9\s]', ' ', texto_busqueda.upper())
            palabras = set(texto_norm.split())
            for k, v in indice.items():
                if 4 <= len(k) < 6 and k in palabras:
                    candidatos.extend(v)
                    tipo_match = "descripcion"

        # Respaldo 2: líneas de SO SIN número de parte (el modelo viene solo dentro del nombre, ej.
        # "46050 Turck BI2-M12-AP6X") — el índice solo tiene líneas con mfr_part_no, así que el link
        # nunca podía coincidir (bug real: SO2026-1008-289 ↔ link de Turck BI2-M12-AP6X). Se busca el
        # part number del link (>=5 chars, compacto) DENTRO de la descripción compacta de cada línea,
        # y también cada código del título del link dentro de la línea.
        # Los anuncios (eBay, etc.) suelen NO traer part_number separado: el modelo solo está en el
        # TÍTULO ("Turck BI2-M12-AP6X Inductive Sensor", part_number=""). Se sacan del título los
        # códigos tipo modelo (mezcla de letras y dígitos, >=5 chars) y se buscan en ambos sentidos.
        codigos = []
        if pc:
            codigos.append(pc)
        for tok in re.findall(r"[A-Za-z0-9][A-Za-z0-9\-_./]{3,}[A-Za-z0-9]", texto_busqueda):
            c = sales_order._compact(tok)
            if len(c) >= 5 and re.search(r"[A-Z]", c) and re.search(r"\d", c) and c not in codigos:
                codigos.append(c)
        if not candidatos and codigos:
            titulo_c = sales_order._compact(texto_busqueda)
            for so in sos:
                for ln in so["lines"]:
                    dc = sales_order._compact(ln["descripcion"])
                    # (a) código del link dentro de la línea de la SO
                    hit = any(c in dc for c in codigos)
                    # (b) código de la línea de la SO (en su nombre) dentro del título del link
                    if not hit:
                        for tok in re.findall(r"[A-Za-z0-9][A-Za-z0-9\-_./]{3,}[A-Za-z0-9]", ln["descripcion"]):
                            c = sales_order._compact(tok)
                            if len(c) >= 5 and re.search(r"[A-Z]", c) and re.search(r"\d", c) and c in titulo_c:
                                hit = True
                                break
                    if hit:
                        candidatos.append((so, ln))
                        tipo_match = "descripcion"

        # Respaldo 3: sin número de parte en ningún lado (capturas de tiendas, anuncios genéricos,
        # ej. "Sand-Rite Pump Bag Pneumatic Inflatable Sanding Drum" ↔ línea "6x9 Drum Sand-Rite
        # Pneumatic sanding drums 1in"). Se compara por palabras significativas compartidas: al
        # menos 3 y la mitad de las del texto más corto. Sale marcado "≈ verificar" y el usuario
        # lo aprueba/descarta en el borrador — nunca se asume en silencio.
        if not candidatos:
            tl = sales_order._tokens(f"{link.get('nombre','')} {link.get('marca','')}")
            puntuados = []
            for so in sos:
                for ln in so["lines"]:
                    tn = sales_order._tokens(ln["descripcion"])
                    comun = tl & tn
                    if len(comun) >= 3 and len(comun) / max(1, min(len(tl), len(tn))) >= 0.5:
                        puntuados.append((len(comun) / max(1, min(len(tl), len(tn))), so, ln))
            for _, so, ln in sorted(puntuados, key=lambda x: -x[0]):
                candidatos.append((so, ln))
                tipo_match = "descripcion"

        # Respaldo 4: el mismo producto escrito en otro idioma / sin número de parte (eBay en inglés ↔ venta en español).
        # Último recurso, con barrera de especificaciones literales; siempre sale «≈ verificar».
        if not candidatos:
            sem = match_semantico(link, sos)
            if sem:
                candidatos = list(sem)
                tipo_match = "ia"

        if not candidatos:
            sin_match.append({**link, "motivo": "ningún producto de una Sales Order abierta coincide"})
            continue

        # Elegir el mejor candidato: 1 por SO (la primera línea que machee de esa SO).
        vistos_so: set = set()
        for so, ln in candidatos:
            if so["id"] in vistos_so:
                continue
            vistos_so.add(so["id"])
            g = grupos.setdefault(so["id"], {"so": so, "links": []})
            g["links"].append({
                **link,
                "part_number_so": ln["part_number"],
                "descripcion_so": ln["descripcion"],
                "cantidad_so": ln.get("quantity"),
                "tipo_match": tipo_match,
                "match_parcial": tipo_match in ("parcial", "descripcion", "ia"),
            })

    mapa_comprado = _mapa_ya_comprado()
    grupos_out = []
    for so_id, g in grupos.items():
        detalle = _so_detalle(so_id)
        if detalle["so_stage"] in SO_STAGE_CERRADAS:
            continue  # la SO ya se cerró (entregada y facturada) — no tiene caso comprar para ella
        yc = mapa_comprado.get(so_id)
        links = g["links"]
        # Proveedor sugerido = dominio del primer link (normalmente todos vienen del mismo
        # marketplace en una sola compra); el usuario lo puede corregir en el widget.
        proveedor_sugerido = (links[0].get("proveedor") or _proveedor_de_url(links[0].get("url", ""))) if links else ""
        cods = {normalizar_moneda(l.get("moneda")) for l in links if normalizar_moneda(l.get("moneda"))}
        moneda_po = _monedas_crm().get(next(iter(cods))) if len(cods) == 1 else None
        proveedor_leido = proveedor_sugerido
        # El proveedor puede estar en el CRM con otro nombre (el documento dice «ELECTRAPOTHIKI S.A.», la cuenta se
        # llama «ELEKTRAPOTHEKA OF THESSALONIKI»): se propone la cuenta existente (se ve en el previo, editable).
        proveedor_sugerido = proveedor_en_crm(proveedor_sugerido) or proveedor_sugerido
        terminos_prov = _terminos_proveedor(proveedor_sugerido)
        terminos_g = terminos_prov
        terminos_doc = sales_order.terminos_so(links[0].get("terminos_documento", "")) if links else ""
        # Proveedor sin términos en 1CRM (o que aún no existe) pero el documento que mandó (cotización/proforma) los
        # trae: se proponen esos, y se ven en el previo marcados como «del documento».
        if not terminos_g and terminos_doc:
            terminos_g = terminos_doc
        extr, extr_motivo, extr_seguro = proveedor_extranjero(proveedor_sugerido, moneda_po["codigo"] if moneda_po else "")
        lineas_sugeridas = [{
            "name": l.get("nombre") or l.get("descripcion_so") or "Producto",
            # Si la coincidencia con la venta NO fue por número de parte (IA, descripción, prefijo…), el número del proveedor
            # puede ser solo un código suyo (p. ej. el nº de anuncio de eBay): se usa el de la VENTA, que es el del catálogo
            # (así la recepción encuentra el producto y suma stock). Con match exacto son el mismo.
            "mfr_part_no": (l.get("part_number_so") if (l.get("tipo_match") in ("ia", "descripcion", "parcial", "similar", "precio")
                                                        and l.get("part_number_so"))
                            else (l.get("part_number") or l.get("part_number_so") or _modelo_en_titulo(l))),
            # Cantidad EN PAQUETES (la unidad del proveedor): la que traiga su documento; si no trae, lo que pide la venta (en
            # PIEZAS) convertido a paquetes completos. Editable en el borrador.
            "quantity": (l.get("cantidad")
                         or (math.ceil((sales_order._num(l.get("cantidad_so")) or 1) / _paq_de(l)) if l.get("cantidad_so") else 1)),
            "unit_price": sales_order._num(l.get("precio_costo")) or 0,
            "piezas_por_paquete": _paq_de(l),
            "cantidad_so": sales_order._num(l.get("cantidad_so")),   # piezas que pide la venta (para comparar en el previo)
        } for l in links]
        grupos_out.append({
            "so_id": so_id,
            "so_nombre": g["so"]["nombre"],
            "so_numero": detalle["so_number"],
            "so_url": f"{CRM_BASE}/index.php?module=SalesOrders&action=DetailView&record={so_id}",
            "cliente": detalle["cliente"],
            # La moneda del PO es la del PROVEEDOR (en la que se paga el link, ej. eBay en USD), no
            # la de la Sales Order del cliente (puede ser MXN) — mismo criterio que las condiciones.
            # Si el proveedor no declara moneda NO se usa la de la venta en silencio (el precio de un proveedor en USD se
            # guardaba como MXN): queda vacía y el widget exige elegirla.
            "currency_id": moneda_po["id"] if moneda_po else "",
            "sin_moneda": not moneda_po,
            "moneda_codigo": moneda_po["codigo"] if moneda_po else "",
            # IVA de las líneas del PO: proveedor extranjero = sin IVA (igual que su Bill); nacional = perfil fiscal del cliente.
            "proveedor_extranjero": extr,
            "iva_incierto": not extr_seguro,   # sin país ni indicios: se decidió por la moneda → el previo pide confirmar
            "iva_texto": (f"Sin IVA ({extr_motivo})" if extr else f"Con IVA según el perfil fiscal de la cuenta del cliente ({extr_motivo})"),
            "moneda_so_id": detalle["currency_id"],
            "monedas_opciones": list(_monedas_crm().values()),
            "terminos_pago": terminos_g,
            "terminos_origen": "proveedor" if terminos_prov else ("documento" if terminos_doc else "proveedor"),
            "terminos_documento": terminos_doc,
            "proveedor_documento": proveedor_sugerido,
            "proveedor_leido": proveedor_leido if proveedor_leido != proveedor_sugerido else "",   # lo que decía el documento, si difiere
            "tax_code_id": detalle["tax_code_id"],
            # Condiciones de pago es un campo OBLIGATORIO en 1CRM (pedido explícito de Gabriel:
            # nunca crear el PO en silencio sin esto) — se avisa aquí para que el usuario lo
            # configure en la cuenta del cliente antes de confirmar; crear_po_y_ap también lo
            # bloquea como segunda barrera aunque el frontend ya lo prevenga.
            "sin_terminos_pago": not terminos_g,
            "ya_comprado": yc,
            "proveedor_nombre": proveedor_sugerido,
            "lineas": lineas_sugeridas,
            "links": links,
        })
    # Orden: los que no tienen compra previa primero (los que sí, se muestran pero al final).
    grupos_out.sort(key=lambda x: x["ya_comprado"] is not None)

    return {
        "ok": True,
        "grupos": grupos_out,
        "sin_match": sin_match,
        "resumen": f"{len(validos)} producto(s) leído(s); {len(grupos_out)} Sales Order(s) candidata(s); "
                   f"{len(sin_match)} sin match (candidato a gasto general).",
    }


# ─────────────────────────────────────────────────────────────
# 3. ESCRITURA — crear el PurchaseOrder + Bill de UN grupo (tras aprobación)
# ─────────────────────────────────────────────────────────────
def _crear_lineas_po(po_id: str, currency_id: str, lineas: list[dict], tax_class_id: str = "") -> int:
    """PurchaseOrder no auto-crea líneas desde el POST de creación (verificado en vivo):
    hace falta un PurchaseOrderLineGroup y luego cada PurchaseOrderLine apuntando a él.

    CAUSA REAL del "Subtotal/Total: NaN" en la vista normal (confirmada en vivo viendo la UI):
    `PurchaseOrderLineGroup` tiene sus PROPIOS campos `subtotal`/`subtotal_usd`/`total`/`total_usd`
    — la vista los usa para la fila de totales del grupo, NO los suma de las líneas ni lee el
    subtotal del PO padre. Sin ellos (solo se mandaba `parent_id`) quedan en None → NaN al
    sumarlos en el front. También cada línea necesita `unit_price_usd`/`ext_price_usd` propios
    (mismo principio: nada se deriva solo)."""
    # Se calcula el total del grupo ANTES de crearlo (ya se tienen todas las líneas) para
    # mandar subtotal/total en el mismo POST de creación, no un PATCH aparte.
    exchange_rate = 1.0
    po_rec = sales_order._crm_get(f"data/PurchaseOrder/{po_id}").get("record", {})
    if po_rec.get("exchange_rate"):
        exchange_rate = sales_order._num(po_rec["exchange_rate"]) or 1.0
    total_grupo = sum(float(ln.get("unit_price") or ln.get("precio_costo") or 0) * float(ln.get("quantity", 1) or 1)
                      for ln in lineas)

    grp = sales_order._crm_post("PurchaseOrderLineGroup", {
        "parent_id": po_id,
        "subtotal": total_grupo, "subtotal_usd": total_grupo / exchange_rate,
        "total": total_grupo, "total_usd": total_grupo / exchange_rate,
    })
    grp_id = grp.get("id")
    if not grp_id:
        log.error(f"No se pudo crear PurchaseOrderLineGroup para PO {po_id}: {grp}")
        return 0

    creadas = 0
    for ln in lineas:
        cantidad = ln.get("quantity", 1) or 1
        precio_unit = ln.get("unit_price") or ln.get("precio_costo") or 0
        ext = float(precio_unit) * float(cantidad)
        payload = {
            "purchase_orders_id": po_id,
            "line_group_id": grp_id,
            "name": ln.get("name") or ln.get("nombre") or "Producto",
            "mfr_part_no": ln.get("mfr_part_no") or ln.get("part_number") or "",
            "quantity": cantidad,
            "unit_price": precio_unit,
            # 1CRM NO calcula el extendido solo (verificado en vivo: unit_price*quantity con
            # ext_price ausente se queda en None) — hay que mandarlo explícito.
            "ext_price": ext,
            "unit_price_usd": float(precio_unit) / exchange_rate,
            "ext_price_usd": ext / exchange_rate,
        }
        # Perfil fiscal del cliente de la Sales Order (pedido de Gabriel): aplica su tax_code a
        # cada línea para que el PO calcule impuestos según ESE cliente, no un default genérico.
        if tax_class_id:
            payload["tax_class_id"] = tax_class_id
        r = sales_order._crm_post("PurchaseOrderLine", payload)
        if r.get("id"):
            creadas += 1
        else:
            log.error(f"No se pudo crear PurchaseOrderLine en PO {po_id}: {r}")
    return creadas


def _buscar_o_crear_proveedor(nombre: str) -> str | None:
    """Busca una Account tipo Supplier por nombre; si no existe, la da de alta (mismo patrón
    de alta de cliente del MODO 12, pero con account_type=Supplier)."""
    nombre = (nombre or "").strip()
    if not nombre:
        return None
    data = sales_order._crm_get("data/Account", {
        "filters[account_type]": "Supplier", "filter_text": nombre, "limit": 10,
    })
    n = sales_order._norm(nombre)
    for r in data.get("records", []):
        if sales_order._norm(r.get("name", "")) == n:
            return r.get("id")
    r = sales_order._crm_post("Account", {"name": nombre, "account_type": "Supplier"})
    return r.get("id")


def crear_po_y_ap(draft: dict) -> dict:
    """Crea el PurchaseOrder (ligado a la Sales Order si `so_id` viene en el draft) y la Bill
    (cuenta por pagar) ligada al PO. Se llama UNA VEZ POR GRUPO ya aprobado por el usuario.

    draft = {
      so_id: str | None,      # None => tarea gasto_general (compra sin venta asociada)
      proveedor_nombre: str,  # ej. "eBay" — a quién se le paga, no la marca del producto
      currency_id: str,
      lineas: [{name, mfr_part_no, quantity, unit_price}],
    }
    """
    if not CRM_BASE:
        return {"error": "1CRM no configurado"}
    lineas = draft.get("lineas") or []
    if not lineas:
        return {"error": "faltan líneas para crear la orden de compra"}
    # Validaciones ANTES de escribir nada: moneda elegida y cantidad/precio > 0 en cada línea.
    if not (draft.get("currency_id") or "").strip():
        return {"error": "falta la moneda del proveedor: elígela en el previo (el precio del proveedor no debe guardarse en la moneda de la venta por defecto)"}
    malas = [(ln.get("name") or ln.get("nombre") or "Producto")[:40] for ln in lineas
             if not ((sales_order._num(ln.get("quantity")) or 0) > 0 and (sales_order._num(ln.get("unit_price") or ln.get("precio_costo")) or 0) > 0)]
    if malas:
        return {"error": f"cantidad y precio deben ser mayores a cero en cada línea (revisa: {', '.join(malas)})"}
    # El nombre puede venir abreviado («Sand-Rite»): se usa la cuenta que ya existe en el CRM en vez de dar de alta un duplicado.
    _existente = proveedor_en_crm(draft.get("proveedor_nombre", ""))
    if _existente:
        draft = {**draft, "proveedor_nombre": _existente}
    supplier_id = _buscar_o_crear_proveedor(draft.get("proveedor_nombre", ""))
    if not supplier_id:
        return {"error": "no se pudo resolver ni dar de alta el proveedor"}

    # Condiciones de pago es obligatorio en 1CRM (pedido explícito de Gabriel). El trato del PO es
    # con el PROVEEDOR: si él tiene términos, esos mandan (el usuario pudo cambiar el proveedor en
    # el widget). Los del cliente de la SO NO se usan. Solo se exige cuando hay SO de por medio.
    terminos = _terminos_proveedor(draft.get("proveedor_nombre", ""))
    if not terminos:
        # Sin términos en 1CRM: valen los que trae el documento del proveedor (cotización/proforma), pero solo si el
        # proveedor del PO sigue siendo el del documento (si el usuario lo cambió en el widget, no se arrastran).
        # Prioridad: lo que el usuario escribió en el chat para este PO, luego lo del documento.
        td = (sales_order.terminos_so(draft.get("terminos_usuario", ""))
              or sales_order.terminos_so(draft.get("terminos_documento", "")))
        if td and sales_order._norm(draft.get("proveedor_nombre", "")) == sales_order._norm(draft.get("proveedor_documento", "")):
            terminos = td
    draft = {**draft, "terminos_pago": terminos}
    if draft.get("so_id") and not terminos:
        return {"error": f"El proveedor «{draft.get('proveedor_nombre','')}» no tiene Condiciones de pago "
                         "configuradas en 1CRM (campo obligatorio) — configúralas en la cuenta del "
                         "proveedor antes de crear la orden de compra."}

    currency_id = draft.get("currency_id") or ""
    total = sum(float(ln.get("unit_price") or 0) * float(ln.get("quantity") or 1) for ln in lineas)
    hoy = datetime.date.today().isoformat()
    so_id = draft.get("so_id") or ""

    # El título tiene que traer el/los número(s) de parte — no solo el nombre de la SO/cliente,
    # para poder identificar el PO de un vistazo (mismo criterio que ya usan los nombres reales
    # de PO/SO en el CRM, ej. "SC0516 IFM Flow monitor...").
    partes = [ln.get("mfr_part_no") or ln.get("part_number") for ln in lineas]
    partes = [p for p in partes if p]
    modelos = ", ".join(dict.fromkeys(partes))  # sin duplicados, conserva el orden
    nombre_base = draft.get("nombre") or f"Compra {draft.get('proveedor_nombre','')}"
    nombre_po = f"{modelos} — {nombre_base}" if modelos else nombre_base

    po_payload = {
        "name": nombre_po,
        "supplier_id": supplier_id,
        "shipping_stage": "Ordered",
        "currency_id": currency_id,
        "amount": total,
        # 1CRM NO deriva subtotal/pretax de las líneas (verificado en vivo: se quedan en 0 aunque
        # las líneas ya traigan su ext_price) — hay que mandarlos explícitos, igual que amount.
        "subtotal": total,
        "pretax": total,
    }
    if draft.get("terminos_pago"):
        po_payload["terms"] = draft["terminos_pago"]
    if so_id:
        po_payload["from_so_id"] = so_id
    r = sales_order._crm_post("PurchaseOrder", po_payload)
    po_id = r.get("id")
    if not po_id:
        return {"error": f"no se pudo crear el Purchase Order: {r}"}

    # IVA: un proveedor extranjero no cobra IVA mexicano → líneas sin impuesto (el PO cuadra con su Bill); uno nacional
    # lleva el perfil fiscal del cliente de la venta.
    moneda_codigo = next((k for k, m in _monedas_crm().items() if m.get("id") == currency_id), "")
    extranjero, motivo_ext, _seguro = proveedor_extranjero(draft.get("proveedor_nombre", ""), moneda_codigo)
    # El usuario puede forzarlo en el previo (los proveedores sin país en 1CRM son ambiguos): su elección manda.
    _iva = (draft.get("iva") or "auto").lower()
    if _iva == "con":
        extranjero, motivo_ext = False, "con IVA por elección tuya"
    elif _iva == "sin":
        extranjero, motivo_ext = True, "sin IVA por elección tuya"
    # Las líneas del PO quedan en PAQUETES (cantidad y precio del proveedor); si traen piezas por paquete, se marca en el nombre
    # («[paq. de 20 pzas]») para que la recepción y el stock cuenten PIEZAS.
    lineas_po = [{**ln, "name": nombre_con_paquete(ln.get("name") or ln.get("nombre") or "Producto",
                                                    int(sales_order._num(ln.get("piezas_por_paquete")) or 1))} for ln in lineas]
    n_lineas = _crear_lineas_po(po_id, currency_id, lineas_po, "" if extranjero else draft.get("tax_code_id", ""))
    if n_lineas != len(lineas):
        log.error(f"PO {po_id}: se crearon {n_lineas} de {len(lineas)} líneas")
    if n_lineas == 0:
        sales_order._crm_delete("PurchaseOrder", po_id)   # un PO sin líneas no sirve: no se deja a medias
        return {"error": "no se pudieron crear las líneas del Purchase Order; no se creó nada"}

    bill_payload = {
        "name": f"AP — {draft.get('proveedor_nombre','')} — {nombre_po}".strip(" —"),
        "supplier_id": supplier_id,
        "related_purchase_order_id": po_id,
        "currency_id": currency_id,
        "amount": total,
        "bill_date": hoy,
        "due_date": vencimiento_bill(draft.get("terminos_pago", ""), hoy),   # hoy + días de crédito del proveedor
        **({"terms": draft["terminos_pago"]} if draft.get("terminos_pago") else {}),
        "line_items": [{
            "name": ln.get("name") or ln.get("nombre") or "Producto",
            "quantity": ln.get("quantity", 1),
            "unit_price": ln.get("unit_price") or ln.get("precio_costo") or 0,
        } for ln in lineas],
    }
    rb = sales_order._crm_post("Bill", bill_payload)
    bill_id = rb.get("id")
    if not bill_id:
        return {"error": f"Purchase Order creado ({po_id}) pero no se pudo crear la cuenta por pagar: {rb}",
                "po_id": po_id}

    # Reafirmar términos (y vencimiento del Bill): 1CRM puede copiar los de la SO ligada (from_so_id) en vez de los
    # que mandamos, así que se verifica lo realmente guardado y, si no coincide, se corrige (igual que en la SO).
    terms_fin = draft.get("terminos_pago", "")
    terms_guardados = {"po": terms_fin, "bill": terms_fin}
    if terms_fin:
        for modelo, rec_id, esperado, clave in (
                ("PurchaseOrder", po_id, {"terms": terms_fin}, "po"),
                ("Bill", bill_id, {"terms": terms_fin, "due_date": bill_payload["due_date"]}, "bill")):
            try:
                act = sales_order._crm_get(f"data/{modelo}/{rec_id}").get("record", {})
                parche = {k: v for k, v in esperado.items() if (act.get(k) or "") != v}
                if parche:
                    antes = {k: act.get(k) for k in parche}
                    sales_order._crm_patch(modelo, rec_id, parche)
                    log.info(f"{modelo} {rec_id}: reafirmado {parche} (1CRM había dejado {antes})")
                    terms_guardados[clave] = sales_order._crm_get(f"data/{modelo}/{rec_id}").get("record", {}).get("terms", "")
            except Exception as e:
                log.warning(f"No se pudieron reafirmar los términos de {modelo} {rec_id}: {e}")

    return {
        "ok": True,
        "po_id": po_id,
        "po_url": f"{CRM_BASE}/index.php?module=PurchaseOrders&action=DetailView&record={po_id}",
        "bill_id": bill_id,
        "bill_url": f"{CRM_BASE}/index.php?module=Bills&action=DetailView&record={bill_id}",
        "so_id": so_id or None,
        "so_url": f"{CRM_BASE}/index.php?module=SalesOrders&action=DetailView&record={so_id}" if so_id else None,
        "proveedor": draft.get("proveedor_nombre", ""),
        "total": total,
        "moneda": moneda_codigo,
        "po_nombre": nombre_po,
        "partes": list(dict.fromkeys(partes)),
        "lineas_creadas": n_lineas, "lineas_esperadas": len(lineas),
        "iva": f"sin IVA ({motivo_ext})" if extranjero else f"con IVA según el perfil fiscal del cliente ({motivo_ext})",
        "terms": terms_guardados["po"],
        "bill_terms": terms_guardados["bill"],
        "bill_due_date": bill_payload["due_date"],
    }


def _leer_con_vision(imagenes: list[bytes], instruccion: str, model_id: str = "", max_tokens: int = 500) -> dict:
    """Helper compartido: manda imágenes + una instrucción a Claude vision y parsea el JSON de
    respuesta. Usado por leer_comprobante y leer_contenido_paquete (mismo patrón que
    orden_compra.normalizar_vision)."""
    if not imagenes:
        return {"error": "sin imágenes que leer"}
    import base64
    import json as _json
    import anthropic
    contenido: list = [{"type": "text", "text": instruccion}]
    for img in imagenes:
        contenido.append({"type": "image", "source": {
            "type": "base64", "media_type": "image/png", "data": base64.b64encode(img).decode()}})
    try:
        client = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY", ""))
        resp = client.messages.create(
            model=model_id or os.environ.get("PO_MODEL", "claude-haiku-4-5-20251001"),
            max_tokens=max_tokens, temperature=0,
            messages=[{"role": "user", "content": contenido}],
        )
        raw = (resp.content[0].text if resp.content else "").strip()
        i, j = raw.find("{"), raw.rfind("}")
        if i >= 0 and j > i:
            raw = raw[i:j + 1]
        return _json.loads(raw)
    except Exception as e:
        log.error(f"_leer_con_vision: {e}")
        return {"error": f"no pude leer la imagen: {e}"}


# ─────────────────────────────────────────────────────────────
# 4. PAGOS (Etapa 2) — MOVIDO a pagos.py (generalizado a Bill+Invoice, con saldo ajustado por
# pagos previos del historial). Se deja aquí solo _leer_con_vision (helper compartido con
# receiving) — pagos.py lo importa de este módulo.
# ─────────────────────────────────────────────────────────────


# ─────────────────────────────────────────────────────────────
# 5. RECEPCIÓN (Etapa 3) — tracking + confirmación de contenido → cierra el PurchaseOrder
# ─────────────────────────────────────────────────────────────
# PurchaseOrder no tiene un campo dedicado a tracking number — se guarda como nota en
# `description` (campo libre, siempre presente). `shipping_stage` SÍ es nativo y su PATCH está
# VERIFICADO en vivo (Draft/Ordered/Partially Received/Received) — es lo que cierra el PO.
def pos_esperando_recepcion(limite: int = 40) -> list[dict]:
    """Purchase Orders con mercancía en tránsito (shipping_stage Ordered o Partially Received),
    con el Sales Order/cliente vinculado — pedido explícito de Gabriel: al elegir a cuál PO
    corresponde una recepción, se tiene que ver también la venta detrás ("recuerda que hay
    también un sales order vinculado")."""
    data = sales_order._crm_get("data/PurchaseOrder", {"order_by": "date_modified desc", "limit": limite})
    out: list[dict] = []
    for po in data.get("records", []):
        pid = po.get("id")
        if not pid:
            continue
        d = sales_order._crm_get(f"data/PurchaseOrder/{pid}")
        rec = d.get("record", d)
        if rec.get("shipping_stage") not in ("Ordered", "Partially Received"):
            continue
        cuenta = sales_order.cuenta_por_id(rec.get("supplier_id", ""))
        so_id = rec.get("from_so_id") or ""
        so_nombre, so_cliente = "", ""
        if so_id:
            so_rec = sales_order._crm_get(f"data/SalesOrder/{so_id}").get("record", {})
            so_nombre = so_rec.get("name", "")
            so_cuenta = sales_order.cuenta_por_id(so_rec.get("billing_account_id", ""))
            so_cliente = (so_cuenta or {}).get("nombre", "")
        out.append({
            "id": pid, "nombre": rec.get("name", ""), "shipping_stage": rec.get("shipping_stage"),
            "proveedor": (cuenta or {}).get("nombre", ""), "description": rec.get("description", ""),
            "url": f"{CRM_BASE}/index.php?module=PurchaseOrders&action=DetailView&record={pid}",
            "so_id": so_id, "so_nombre": so_nombre, "so_cliente": so_cliente,
            "so_url": f"{CRM_BASE}/index.php?module=SalesOrders&action=DetailView&record={so_id}" if so_id else "",
            "lineas": [{"name": li.get("name"), "mfr_part_no": li.get("mfr_part_no"),
                        "quantity": li.get("quantity")} for li in (rec.get("line_items") or [])],
        })
    return out


def coincidencias_recepcion(pos: list[dict], texto_detectado: str = "", tracking: str = "") -> list[dict]:
    """POs en tránsito cuyas líneas COINCIDEN con lo detectado (número de parte o nombre dentro del texto). Estricto: [] si
    ninguno — sin el relleno de «los más recientes» de filtrar_candidatos_recepcion. Es la evidencia de que un documento es
    de un PO que ya existe."""
    texto = sales_order._compact(f"{texto_detectado} {tracking}")
    if len(texto) < 4:
        return []
    out = []
    for po in pos:
        for ln in (po.get("lineas") or []):
            pn = sales_order._compact(ln.get("mfr_part_no") or "")
            nm = sales_order._compact(separar_paquete(ln.get("name") or "")[0])   # sin la marca «[paq. de N pzas]»
            if (pn and len(pn) >= 4 and pn in texto) or (nm and len(nm) >= 6 and nm in texto):
                out.append(po)
                break
    return out


def filtrar_candidatos_recepcion(pos: list[dict], texto_detectado: str = "", tracking: str = "",
                                 max_fallback: int = 8) -> list[dict]:
    """Angosta los PO's candidatos matcheando lo detectado en la foto (o el tracking) contra
    part number/nombre de sus líneas — mismo criterio de coincidencia por substring que
    sales_order._match_item. Con muchos PO's abiertos reales, mostrar los 40 sin filtrar es
    inservible: el usuario tendría que buscar a mano el correcto entre docenas.
    Si NADA matchea, se devuelven los `max_fallback` más recientes (mejor limitado y honesto
    que una lista larga) — nunca se oculta el correcto quedándose en cero candidatos."""
    texto = sales_order._compact(f"{texto_detectado} {tracking}")
    if len(texto) >= 4:
        coincidencias = []
        for po in pos:
            for ln in (po.get("lineas") or []):
                pn = sales_order._compact(ln.get("mfr_part_no") or "")
                nm = sales_order._compact(separar_paquete(ln.get("name") or "")[0])   # sin la marca «[paq. de N pzas]»
                if (pn and len(pn) >= 4 and pn in texto) or (nm and len(nm) >= 6 and nm in texto):
                    coincidencias.append(po)
                    break
        if coincidencias:
            return coincidencias
    return pos[:max_fallback]


def registrar_tracking(po_id: str, tracking: str) -> dict:
    """Anota el tracking en la descripción del PO (no hay campo nativo de tracking en
    PurchaseOrder — se deja como nota legible)."""
    d = sales_order._crm_get(f"data/PurchaseOrder/{po_id}")
    rec = d.get("record", d)
    if not rec.get("id"):
        return {"error": f"no encontré el Purchase Order {po_id}"}
    desc_actual = (rec.get("description") or "").strip()
    nota = f"Tracking: {tracking}"
    if nota in desc_actual:
        # Ya estaba anotada (activar con guía y luego marcar en tránsito la mandaba dos veces): no se duplica.
        return {"ok": True, "po_id": po_id,
                "po_url": f"{CRM_BASE}/index.php?module=PurchaseOrders&action=DetailView&record={po_id}", "tracking": tracking, "ya_estaba": True}
    nueva_desc = f"{desc_actual}\n{nota}" if desc_actual else nota
    r = sales_order._crm_patch("PurchaseOrder", po_id, {"description": nueva_desc})
    return {"ok": "error" not in r, "po_id": po_id,
            "po_url": f"{CRM_BASE}/index.php?module=PurchaseOrders&action=DetailView&record={po_id}", "tracking": tracking}


_INSTR_PAQUETE = (
    "Esta es una foto de un paquete/mercancía RECIBIDA de un proveedor. Describe QUÉ productos y "
    "CUÁNTAS piezas de cada uno se alcanzan a ver (colores, modelos, cantidades visibles). "
    "Devuelve SOLO un JSON: "
    '{"items_detectados": ["ej: 2 sensores rojos", "1 sensor verde"], "notas": ""}. '
    "No inventes cantidades que no se vean con claridad — dilo en notas."
)


def leer_contenido_paquete(imagenes: list[bytes], model_id: str = "") -> dict:
    """Describe con visión lo que se ve en la foto del paquete recibido. NUNCA decide solo si
    coincide con el PO esperado — el usuario confirma en el widget viendo ambos lados uno junto
    al otro (mismas reglas de 'no inventar' que el resto del sistema)."""
    datos = _leer_con_vision(imagenes, _INSTR_PAQUETE, model_id)
    datos.setdefault("items_detectados", [])
    return datos


def confirmar_recepcion(po_id: str) -> dict:
    """Cierra el Purchase Order (shipping_stage=Received) — solo tras confirmación del usuario de
    que el contenido coincide con lo esperado. Lo que llega a recepción SUMA al stock del
    catálogo (pedido de Gabriel). NOTA: esta versión asume que TODO el PO llegó de una sola vez —
    para el flujo real de "puede venir en varios pedidos diferentes" usar
    `confirmar_recepcion_parcial`, que sí lleva la cuenta de entregas previas."""
    r = sales_order._crm_patch("PurchaseOrder", po_id, {"shipping_stage": "Received"})
    ok = "error" not in r
    ajustes: list = []
    if ok:
        rec = sales_order._crm_get(f"data/PurchaseOrder/{po_id}").get("record", {})
        for li in (rec.get("line_items") or []):
            pn = li.get("mfr_part_no")
            cantidad = sales_order._num(li.get("quantity")) or 0
            if pn and cantidad:
                ajustes.append(_ajustar_stock(pn, cantidad))
    return {"ok": ok, "po_id": po_id,
            "po_url": f"{CRM_BASE}/index.php?module=PurchaseOrders&action=DetailView&record={po_id}",
            "ajustes_stock": ajustes}


_INSTR_PACKING_LIST = (
    "Esta imagen puede ser un PACKING LIST (lista de empaque) de un proveedor, o solo una foto/"
    "captura de un envío en camino. Si es un packing list o se alcanzan a leer productos y "
    "cantidades con claridad, devuelve SOLO un JSON:\n"
    '{"es_packing_list": true, "items": [{"nombre": "...", "mfr_part_no": "... o \\"\\"", '
    '"cantidad": number}], "notas": ""}\n'
    "Si NO se alcanzan a leer cantidades/productos con claridad (ej. solo es una captura de "
    "tracking o una foto genérica), devuelve:\n"
    '{"es_packing_list": false, "items": [], "notas": "breve descripción de qué se ve"}\n'
    "NO inventes cantidades ni números de parte que no estén legibles."
)


def leer_packing_list(imagenes: list[bytes], model_id: str = "") -> dict:
    """Lee un packing list (o detecta que NO lo es) con visión — a diferencia de
    leer_contenido_paquete (que solo describe en texto libre), esto extrae cantidades
    ESTRUCTURADAS por producto, necesarias para saber cuánto sumar al stock de ESTA entrega
    específica (puede no ser el PO completo — "pueden venir en varios pedidos diferentes")."""
    datos = _leer_con_vision(imagenes, _INSTR_PACKING_LIST, model_id)
    datos.setdefault("es_packing_list", False)
    datos.setdefault("items", [])
    return datos


_INSTR_DOC_RECEIVING = (
    "Esta imagen es un documento relacionado con la recepción de mercancía de un proveedor. "
    "Clasifícala en UNO de estos tipos y extrae lo que puedas:\n"
    "- 'packing_list': lista de empaque con productos y cantidades que vienen en el envío.\n"
    "- 'order_confirmation': confirmación/acuse de pedido del proveedor (confirma que va a surtir "
    "la orden), normalmente SIN indicar todavía que se envió.\n"
    "- 'recepcion_paquete': FOTO de un paquete/caja físico ya recibido (se ve la mercancía o la "
    "caja), normalmente con una etiqueta/guía de envío pegada.\n"
    "- 'tracking': etiqueta de envío o captura donde lo principal es un número de guía/tracking, "
    "sin lista de productos.\n"
    "- 'otro': cualquier otra cosa.\n"
    "Devuelve SOLO un JSON:\n"
    '{"tipo": "packing_list|order_confirmation|recepcion_paquete|tracking|otro", '
    '"items": [{"nombre": "...", "mfr_part_no": "... o \\"\\"", "cantidad": number}], '
    '"tracking": "número de guía si se ve, o \\"\\"", "notas": "breve descripción"}\n'
    "Incluye items[] SOLO cuando se lean productos+cantidades con claridad (típico del packing "
    "list). NO inventes cantidades, números de parte ni guías que no estén legibles."
)


def leer_documento_receiving(imagenes: list[bytes], model_id: str = "") -> dict:
    """Clasifica con visión un documento de recepción en un tipo (packing_list / order_confirmation
    / recepcion_paquete / tracking / otro) y extrae items+guía cuando se puedan leer. Un solo punto
    de entrada para todo el ciclo de receiving v2 — el router decide qué hacer según `tipo`."""
    datos = _leer_con_vision(imagenes, _INSTR_DOC_RECEIVING, model_id)
    datos.setdefault("tipo", "otro")
    datos.setdefault("items", [])
    datos.setdefault("tracking", "")
    return datos


def cantidades_esperadas_po(po_id: str, ya_recibido: dict[str, float] | None = None) -> list[dict]:
    """Cuánto falta por recibir de cada línea del PO, descontando lo ya confirmado en entregas
    previas (`ya_recibido`, calculado por el llamador desde el historial de recepciones
    confirmadas de este PO). Base para la tabla editable del widget de confirmación."""
    ya_recibido = ya_recibido or {}
    rec = sales_order._crm_get(f"data/PurchaseOrder/{po_id}").get("record", {})
    out = []
    for li in (rec.get("line_items") or []):
        pn = li.get("mfr_part_no") or ""
        pc = sales_order._compact(pn)
        paquetes = sales_order._num(li.get("quantity")) or 0
        _, por_paq = separar_paquete(li.get("name", ""))
        esperado = paquetes * por_paq          # EN PIEZAS (el stock del catálogo cuenta piezas)
        recibido_previo = ya_recibido.get(pc, 0) or 0
        out.append({
            "name": li.get("name", ""), "mfr_part_no": pn,
            "cantidad_esperada": esperado, "cantidad_recibida_previo": recibido_previo,
            "cantidad_restante": max(0, esperado - recibido_previo),
            "paquetes": paquetes, "piezas_por_paquete": por_paq,
        })
    return out


def confirmar_recepcion_parcial(po_id: str, cantidades_esta_entrega: dict[str, float],
                                ya_recibido_previo: dict[str, float] | None = None) -> dict:
    """Confirma UNA entrega (puede ser parcial — "pueden venir en varios pedidos diferentes" para
    completar el mismo PO). Suma `cantidades_esta_entrega` (claves = part_number COMPACTADO) al
    stock del catálogo SIEMPRE (inventario físico real, aparte del estado del PO).

    REGLA de Gabriel: el `shipping_stage` NATIVO del PO NO se toca en entregas parciales — se queda
    como está (Ordered) y el avance vive como estatus DERIVADO del historial. Solo cuando el ciclo
    está COMPLETO (todas las líneas cubiertas por entregas previas + esta) se hace el PATCH a
    `Received`. Nunca se escribe `Partially Received` nativo."""
    ya_recibido_previo = ya_recibido_previo or {}
    rec = sales_order._crm_get(f"data/PurchaseOrder/{po_id}").get("record", {})
    if not rec.get("id"):
        return {"error": f"no encontré el Purchase Order {po_id}"}

    # 1) VALIDAR todo antes de tocar el stock: no se recibe más de lo pedido (hay que ajustar primero el PO si el
    #    proveedor mandó de más) ni cantidades que no son de ninguna línea del PO.
    lineas = rec.get("line_items") or []
    pcs_po = {sales_order._compact(li.get("mfr_part_no") or "") for li in lineas}
    ajenas = [pc for pc, c in cantidades_esta_entrega.items() if (c or 0) > 0 and pc not in pcs_po]
    if ajenas:
        return {"error": f"estas partes no están en el PO: {', '.join(ajenas)}"}
    excesos = []
    for li in lineas:
        pc = sales_order._compact(li.get("mfr_part_no") or "")
        esperado = (sales_order._num(li.get("quantity")) or 0) * separar_paquete(li.get("name", ""))[1]   # en PIEZAS
        previo = ya_recibido_previo.get(pc, 0) or 0
        esta = cantidades_esta_entrega.get(pc, 0) or 0
        if esta and previo + esta > esperado + 1e-9:
            excesos.append(f"{li.get('mfr_part_no') or li.get('name', '')}: pedido {esperado:g}, ya recibido {previo:g}, esta entrega {esta:g}")
    if excesos:
        return {"error": "esa recepción pasaría lo pedido (" + "; ".join(excesos) + "). Si el proveedor mandó de más, ajusta primero el PO."}

    ajustes: list = []
    completo = True
    for li in lineas:
        pn = li.get("mfr_part_no") or ""
        pc = sales_order._compact(pn)
        esperado = (sales_order._num(li.get("quantity")) or 0) * separar_paquete(li.get("name", ""))[1]   # en PIEZAS
        cantidad_esta_vez = cantidades_esta_entrega.get(pc, 0) or 0
        if cantidad_esta_vez:
            ajustes.append(_ajustar_stock(pn, cantidad_esta_vez))
        recibido_total = (ya_recibido_previo.get(pc, 0) or 0) + cantidad_esta_vez
        if recibido_total < esperado:
            completo = False

    stage_previo = rec.get("shipping_stage") or "Ordered"
    if completo:
        r = sales_order._crm_patch("PurchaseOrder", po_id, {"shipping_stage": "Received"})
        ok, shipping_stage = ("error" not in r), "Received"
        if not ok:
            # No se deja el stock sumado con el PO sin cerrar (un reintento lo sumaría otra vez): se revierte.
            for a in ajustes:
                if a.get("ok") and a.get("delta"):
                    _ajustar_stock(a["part_number"], -a["delta"])
            return {"error": f"no pude marcar el PO como Received ({r}); revertí el stock sumado", "po_id": po_id}
    else:
        # Entrega parcial: el PO nativo se queda como está — el "parcial" es estatus derivado.
        ok, shipping_stage = True, stage_previo
    return {"ok": ok, "po_id": po_id, "shipping_stage": shipping_stage, "completo": completo,
            "estatus_receiving": "recibido" if completo else "parcial",
            "ajustes_stock": ajustes,
            "po_url": f"{CRM_BASE}/index.php?module=PurchaseOrders&action=DetailView&record={po_id}"}


# ─────────────────────────────────────────────────────────────
# 6. CIERRE DE VENTA (Etapa 4) — entrega + factura firmada → cierra la Sales Order
# ─────────────────────────────────────────────────────────────
# so_stage (nativo, PATCH VERIFICADO en vivo) ya modela justo esta distinción: entregado sin
# facturar / facturado sin entregar / cerrado con ambos — no hace falta inventar un campo nuevo.
_SO_STAGE_CIERRE = {
    (True, True):   "Closed - Shipped and Invoiced",
    (True, False):  "Shipped and not Invoiced",
    (False, True):  "Invoiced NOT SHIPPED",
}


def sos_pendientes_cierre(limite: int = 40) -> list[dict]:
    """Sales Orders que aún no están cerradas (Closed - Shipped and Invoiced)."""
    data = sales_order._crm_get("data/SalesOrder", {"order_by": "date_modified desc", "limit": limite})
    out: list[dict] = []
    for so in data.get("records", []):
        sid = so.get("id")
        if not sid:
            continue
        d = sales_order._crm_get(f"data/SalesOrder/{sid}")
        rec = d.get("record", d)
        if rec.get("so_stage") in SO_STAGE_CERRADAS:
            continue
        cuenta = sales_order.cuenta_por_id(rec.get("billing_account_id", ""))
        out.append({"id": sid, "nombre": rec.get("name", ""), "so_stage": rec.get("so_stage"),
                    "so_number": rec.get("so_number"),
                    "cliente": (cuenta or {}).get("nombre", ""),
                    "url": f"{CRM_BASE}/index.php?module=SalesOrders&action=DetailView&record={sid}"})
    return out


def cerrar_venta(so_id: str, entregado: bool, facturado: bool) -> dict:
    """Mueve so_stage según lo que el usuario confirma que ya pasó (entrega y/o firma de
    factura) — VERIFICADO en vivo. Si ninguno de los dos ocurrió, no hay nada que mover.
    NOTA (reconciliación con el módulo Shipping): el stock YA NO se toca aquí. El descuento de
    stock se hace al ENVIAR (sales_shipping.marcar_enviado), no al facturar — la factura quedó
    como movimiento puramente financiero (decisión de Gabriel). Esta función sobrevive para el
    caso simple de "cerrar" el so_stage cuando no se usa el flujo de Shipping detallado."""
    nuevo_stage = _SO_STAGE_CIERRE.get((entregado, facturado))
    if not nuevo_stage:
        return {"error": "ni entregado ni facturado — no hay nada que actualizar"}
    r = sales_order._crm_patch("SalesOrder", so_id, {"so_stage": nuevo_stage})
    ok = "error" not in r
    return {"ok": ok, "so_id": so_id, "so_stage": nuevo_stage,
            "so_url": f"{CRM_BASE}/index.php?module=SalesOrders&action=DetailView&record={so_id}",
            "ajustes_stock": []}


# ─────────────────────────────────────────────────────────────
# 7. DESHACER — cada confirmación puede revertirse con un clic (el usuario puede equivocarse
#    de candidata al confirmar). Un "deshacer" nunca es silencioso: siempre reporta ok/error.
# ─────────────────────────────────────────────────────────────
def deshacer_po_y_ap(po_id: str, bill_id: str = "") -> dict:
    """Revierte la Etapa 1: borra el Bill y el PurchaseOrder (con sus líneas/grupo)."""
    errores: list = []

    def _borrar(modelo: str, rid: str) -> None:
        r = sales_order._crm_delete(modelo, rid)
        if isinstance(r, dict) and ("error" in r or (isinstance(r.get("status"), int) and r["status"] >= 400)):
            errores.append(f"{modelo} {str(rid)[:8]}: {r.get('error') or r.get('message') or r}")

    if po_id:
        d = sales_order._crm_get(f"data/PurchaseOrder/{po_id}")
        rec = d.get("record", d)
        grupos = set()
        for li in (rec.get("line_items") or []):
            _borrar("PurchaseOrderLine", li["id"])
            if li.get("line_group_id"):
                grupos.add(li["line_group_id"])
        for g in grupos:
            _borrar("PurchaseOrderLineGroup", g)
    if bill_id:
        _borrar("Bill", bill_id)
    if po_id:
        _borrar("PurchaseOrder", po_id)
    # Nunca silencioso: si algo no se pudo borrar, se dice (antes siempre respondía ok).
    return {"ok": not errores, "po_id": po_id, "bill_id": bill_id, **({"errores": errores} if errores else {})}


def deshacer_recepcion(po_id: str, estado_anterior: str = "") -> dict:
    """Revierte la Etapa 3: regresa shipping_stage al valor que tenía antes de confirmar, y
    resta del stock lo que `confirmar_recepcion` había sumado (reversión simétrica)."""
    if not po_id:
        return {"error": "falta po_id"}
    rec = sales_order._crm_get(f"data/PurchaseOrder/{po_id}").get("record", {})
    ajustes: list = []
    for li in (rec.get("line_items") or []):
        pn = li.get("mfr_part_no")
        cantidad = sales_order._num(li.get("quantity")) or 0
        if pn and cantidad:
            ajustes.append(_ajustar_stock(pn, -cantidad))
    r = sales_order._crm_patch("PurchaseOrder", po_id, {"shipping_stage": estado_anterior or "Ordered"})
    return {"ok": "error" not in r, "po_id": po_id, "ajustes_stock": ajustes}


def deshacer_recepcion_parcial(po_id: str, cantidades_a_revertir: dict[str, float],
                               estado_anterior: str = "") -> dict:
    """Revierte UNA entrega parcial específica (no todo el PO — puede haber otras entregas
    confirmadas antes o después): resta del stock solo `cantidades_a_revertir` (claves = part
    number compactado) y regresa shipping_stage al valor que tenía ANTES de esa entrega."""
    if not po_id:
        return {"error": "falta po_id"}
    rec = sales_order._crm_get(f"data/PurchaseOrder/{po_id}").get("record", {})
    ajustes: list = []
    for li in (rec.get("line_items") or []):
        pn = li.get("mfr_part_no") or ""
        pc = sales_order._compact(pn)
        cantidad = cantidades_a_revertir.get(pc, 0) or 0
        if pn and cantidad:
            ajustes.append(_ajustar_stock(pn, -cantidad))
    r = sales_order._crm_patch("PurchaseOrder", po_id, {"shipping_stage": estado_anterior or "Ordered"})
    return {"ok": "error" not in r, "po_id": po_id, "ajustes_stock": ajustes}


def deshacer_cierre(so_id: str, estado_anterior: str = "") -> dict:
    """Revierte la Etapa 4: regresa so_stage al valor que tenía antes de confirmar. Ya NO toca el
    stock — el stock lo maneja el módulo Shipping (se resta al enviar, se regresa al deshacer el
    envío), la factura quedó como movimiento puramente financiero (reconciliación con Shipping)."""
    if not so_id:
        return {"error": "falta so_id"}
    r = sales_order._crm_patch("SalesOrder", so_id, {"so_stage": estado_anterior or "Ordered"})
    return {"ok": "error" not in r, "so_id": so_id, "ajustes_stock": []}


# ─────────────────────────────────────────────────────────────
# 8. ESTADO OPERATIVO — rollup Vendido→Comprado→Pagado→Recibido→Facturado de una Sales Order
# ─────────────────────────────────────────────────────────────
# HALLAZGO EN VIVO: el endpoint de LISTA de PurchaseOrder/Bill/Payment con order_by=date_modified
# desc + limit NO refleja registros recién creados de forma confiable (probado: un PO creado y
# verificado por GET directo minutos antes no aparecía entre los primeros 60 de la lista, con solo
# 26 resultados devueltos pese a limit=60 — huele a caché o a que order_by/limit no se respetan de
# verdad en este endpoint, mismo espíritu que el hallazgo de filters[x] ya documentado). Por eso
# esta función NO escanea listas: recibe los po_ids/bill_ids YA CONOCIDOS (el llamador los saca
# del historial de mensajes de Supabase, que es la fuente de verdad confiable) y solo hace GET
# de detalle por id — eso sí funciona siempre, confirmado repetidas veces en la sesión.
def estado_operativo_so(so_id: str, po_ids: list[str] | None = None, bill_ids: list[str] | None = None,
                        bill_ids_pagadas: set[str] | None = None, pagado_por_bill: dict | None = None) -> dict:
    """Arma el rollup de una Sales Order a partir de los PO's/Bills que YA SE SABE que le
    pertenecen (por el historial de la conversación) — no intenta redescubrirlos escaneando 1CRM.
    `bill_ids_pagadas` = subconjunto de bill_ids para los que ya se registró un Payment (el
    llamador lo saca del historial también — amount_due no sirve, ver nota arriba)."""
    bill_ids_pagadas = bill_ids_pagadas or set()
    pagado_por_bill = pagado_por_bill or {}
    d = sales_order._crm_get(f"data/SalesOrder/{so_id}")
    so = d.get("record", d)
    if not so.get("id"):
        return {"error": f"no encontré la Sales Order {so_id}"}
    cuenta = sales_order.cuenta_por_id(so.get("billing_account_id", ""))

    pos_ligados = []
    for pid in (po_ids or []):
        rec = sales_order._crm_get(f"data/PurchaseOrder/{pid}").get("record", {})
        if rec.get("id"):
            pos_ligados.append(rec)

    bills_ligadas = []
    for bid in (bill_ids or []):
        rec = sales_order._crm_get(f"data/Bill/{bid}").get("record", {})
        if rec.get("id"):
            bills_ligadas.append(rec)

    total_po = len(pos_ligados)
    recibidos = sum(1 for p in pos_ligados if p.get("shipping_stage") == "Received")
    total_bill = len(bills_ligadas)
    # amount_due no sirve para saber si está pagada (verificado: no se actualiza solo — ver
    # deshacer_pago/registrar_pago) — "pagada" se decide por si el historial ya registró un
    # Payment para esa Bill, que el llamador pasa en bill_ids_pagadas.
    # «Pagada» = lo acumulado en pagos vigentes (global, sin los deshechos) cubre el monto de la Bill; con pagos que no
    # alcanzan es «parcial». (Antes: cualquier pago contaba como pagada, y la clave que se buscaba nunca existía.)
    def _pagado(b: dict) -> float:
        return float(pagado_por_bill.get(b["id"], 0) or 0)

    def _monto(b: dict) -> float:
        return sales_order._num(b.get("amount")) or 0.0
    pagadas = sum(1 for b in bills_ligadas
                  if (_monto(b) > 0 and _pagado(b) >= _monto(b) * 0.99) or (b["id"] in bill_ids_pagadas and not pagado_por_bill))
    parciales = sum(1 for b in bills_ligadas if 0 < _pagado(b) < _monto(b) * 0.99)

    return {
        "so_id": so_id, "so_nombre": so.get("name", ""), "so_numero": so.get("so_number"),
        "so_stage": so.get("so_stage", ""), "cliente": (cuenta or {}).get("nombre", ""),
        "so_url": f"{CRM_BASE}/index.php?module=SalesOrders&action=DetailView&record={so_id}",
        "comprado": {"total": total_po, "hecho": total_po,
                     "pos": [{"id": p["id"], "nombre": p.get("name", ""),
                              "url": f"{CRM_BASE}/index.php?module=PurchaseOrders&action=DetailView&record={p['id']}"}
                             for p in pos_ligados]},
        "pagado": {"total": total_bill, "hecho": pagadas, "parcial": parciales},
        "recibido": {"total": total_po, "hecho": recibidos},
        "facturado": so.get("so_stage") == "Closed - Shipped and Invoiced",
    }


# ─────────────────────────────────────────────────────────────
# 9. STOCK — recepción SUMA al catálogo, facturación RESTA (pedido explícito de Gabriel)
# ─────────────────────────────────────────────────────────────
# Módulo real del catálogo: "Product" (no "AOS_Products" — verificado en vivo, meta/modules
# muestra module=ProductCatalog/primary_model=Product). `all_stock` ("Cantidad en stock, todos
# los almacenes") viene `editable:false` en la metadata pero SÍ acepta PATCH directo (mismo
# patrón de "editable:false no bloquea la API" de todo este proyecto — probado con create+patch
# controlado). No existe un módulo de Warehouse/Inventory separado expuesto por la API — el stock
# vive solo en este campo agregado del producto.
def _buscar_producto_catalogo(part_number: str) -> dict | None:
    """Busca UN producto del catálogo por número de parte. `filter_text` es el único parámetro
    que sí filtra de verdad para este módulo (verificado en vivo) — `search[manufacturers_part_no]`
    NO filtra, devuelve la lista completa sin filtrar."""
    part_number = (part_number or "").strip()
    if not part_number:
        return None
    data = sales_order._crm_get("data/Product", {"filter_text": part_number, "max_num": 5})
    pc = sales_order._compact(part_number)
    for r in data.get("records", []):
        rid = r.get("id")
        if not rid:
            continue
        rec = sales_order._crm_get(f"data/Product/{rid}").get("record", {})
        if pc and (sales_order._compact(rec.get("manufacturers_part_no", "")) == pc
                   or sales_order._compact(rec.get("model", "")) == pc):
            return {"id": rid, "all_stock": sales_order._num(rec.get("all_stock")) or 0, "nombre": rec.get("name", "")}
    return None


def _ajustar_stock(part_number: str, delta: float) -> dict:
    """Suma (recepción, delta>0) o resta (facturación, delta<0) del stock del producto del
    catálogo que matchee ese número de parte. NO es fatal si no se encuentra — el flujo de
    compras/ventas no depende de que el producto esté en el catálogo, solo se reporta."""
    prod = _buscar_producto_catalogo(part_number)
    if not prod:
        return {"ok": False, "part_number": part_number, "motivo": "producto no encontrado en el catálogo"}
    nuevo = (prod["all_stock"] or 0) + delta
    r = sales_order._crm_patch("Product", prod["id"], {"all_stock": nuevo})
    return {"ok": "error" not in r, "part_number": part_number, "producto": prod["nombre"],
            "stock_anterior": prod["all_stock"], "stock_nuevo": nuevo, "delta": delta}
