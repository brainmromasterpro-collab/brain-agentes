"""Alegra (facturación electrónica México) — cliente REST + puente desde 1CRM.

POR QUÉ REST Y NO EL MCP: mcp.alegra.com solo deja autorizar OAuth desde claude.ai (rechaza cualquier
otro redirect_uri, verificado en vivo), así que un backend en Railway no puede usarlo. La API REST
(https://api.alegra.com/api/v1, Basic auth) sí. Credenciales: ALEGRA_EMAIL + ALEGRA_TOKEN, donde
ALEGRA_TOKEN es el `api_key` de 20 caracteres (NO el JWT largo, que la API rechaza con 401).

Flujo: Sales Order de 1CRM -> BORRADOR (borrador_desde_so, no escribe nada) -> con el sí del usuario
-> crear_factura (en Alegra queda como borrador; timbrar es un paso aparte y explícito, porque un
CFDI timbrado solo se corrige cancelándolo ante el SAT).

Hallazgos verificados en vivo (cuenta de pruebas "MRO ONLINE 4U", 2026-10-27):
  - GET company/contacts/items/taxes/invoices/payments/number-templates: 200.
  - bills y bank-accounts: 402 "no se puede realizar en tu plan actual" (plan sin compras/bancos).
  - La empresa no tenía RFC/régimen/domicilio, y la numeración principal no es electrónica -> aún
    no se puede timbrar. `estado_cuenta()` lo reporta para que el widget avise.
"""
import base64
import datetime
import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request

import sales_order
import validador_sat

log = logging.getLogger("alegra")

BASE = "https://api.alegra.com/api/v1"
APP_URL = "https://app.alegra.com"

# 1CRM (fiscal_regime) -> clave SAT que Alegra pide en `regimeClient` (CFDI 4.0).
_REGIMEN_SAT = {
    "Persona Moral - General": "601",
    "Persona Moral - RESICO": "626",
    "Persona Moral - No Lucrativa": "603",
    "Persona Fisica - RESICO": "626",
    "Persona Fisica - Actividad Empresarial": "612",
    "Persona Fisica - Arrendamiento": "606",
    "Extranjero / Internacional": "616",
}
# 1CRM (fiscal_regime) -> clave de régimen que Alegra pide EN EL CONTACTO (`regime` + `regimeObject`).
# Lista de la doc de Alegra; el RFC de 12 caracteres (moral) y de 13 (física) admiten claves distintas.
_REGIMEN_ALEGRA = {
    "Persona Moral - General": "GENERAL_REGIME_OF_MORAL_PEOPLE_LAW",
    "Persona Moral - RESICO": "SIMPLIFIED_REGIME",
    "Persona Moral - No Lucrativa": "REGIME_OF_MORAL_PEOPLE_NOT_PROFIT",
    "Persona Fisica - RESICO": "SIMPLIFIED_REGIME",
    "Persona Fisica - Actividad Empresarial": "BUSINESS_ACTIVITIES_REGIME",
    "Persona Fisica - Arrendamiento": "LEASEHOLD_REGIME",
    "Extranjero / Internacional": "SIMPLIFIED_REGIME",
}
RFC_EXTRANJERO = "XEXX010101000"
RFC_PUBLICO_GENERAL = "XAXX010101000"

_cache: dict = {}


def configurado() -> bool:
    return bool(os.environ.get("ALEGRA_EMAIL") and os.environ.get("ALEGRA_TOKEN"))


def modo() -> str:
    """'prueba' (POR DEFECTO) o 'produccion' (ALEGRA_MODO=produccion). La empresa de Alegra es la REAL (no un RFC de pruebas del
    SAT): un CFDI timbrado es fiscal y solo se corrige cancelándolo ante el SAT. En modo prueba el sistema solo crea BORRADORES
    marcados «[PRUEBA]» en Alegra: no timbra, no crea la Invoice espejo en 1CRM, no marca la SO como facturada y no vigila cobros."""
    return "produccion" if os.environ.get("ALEGRA_MODO", "prueba").strip().lower() == "produccion" else "prueba"


def numeracion_id() -> str:
    """Id de la numeración (serie de folios) de Alegra con la que salen las facturas de este sistema: env ALEGRA_NUMERACION_ID.
    Vacío = la numeración por defecto de Alegra («Principal»). Se configura cuando esa por defecto no sirve (p. ej. arranca en el
    folio 1 sin prefijo y ese folio ya existe)."""
    return os.environ.get("ALEGRA_NUMERACION_ID", "").strip()


def numeraciones_factura() -> list[dict]:
    """Numeraciones de facturas de venta activas en Alegra: [{id, nombre, prefijo, siguiente, por_defecto, electronica}]."""
    st, nt = _req("GET", "number-templates")
    return [{"id": str(t.get("id")), "nombre": t.get("name"), "prefijo": t.get("prefix") or "", "siguiente": t.get("nextInvoiceNumber"),
             "por_defecto": bool(t.get("isDefault")), "electronica": bool(t.get("isElectronic"))}
            for t in (nt if isinstance(nt, list) else [])
            if t.get("documentType") == "invoice" and t.get("status", "active") == "active"]


def _error_folio(data: object) -> str:
    """Mensaje claro cuando Alegra rechaza el folio (la numeración elegida ya tiene ese folio)."""
    opciones = "; ".join(f"id {n['id']} «{n['nombre']}» prefijo «{n['prefijo'] or '—'}» siguiente {n['siguiente']}" for n in numeraciones_factura())
    return (f"Alegra rechazó el folio: {_msg(data)}. La numeración {'ALEGRA_NUMERACION_ID=' + numeracion_id() if numeracion_id() else 'por defecto («Principal»)'} "
            f"arranca en un folio que ya existe en la cuenta. Crea en Alegra una numeración de facturas de venta con un prefijo propio y "
            f"pon su id en ALEGRA_NUMERACION_ID. Numeraciones de factura hoy: {opciones or 'no pude listarlas'}.")


def _auth() -> str:
    cred = f"{os.environ.get('ALEGRA_EMAIL', '')}:{os.environ.get('ALEGRA_TOKEN', '')}"
    return "Basic " + base64.b64encode(cred.encode()).decode()


def _req(method: str, path: str, body: dict | None = None, params: dict | None = None,
         timeout: int = 40) -> tuple[int, object]:
    """Llamada a la API de Alegra. Devuelve (status, json|texto). Nunca lanza por HTTP != 2xx."""
    if not configurado():
        return 0, {"message": "Alegra no configurado (faltan ALEGRA_EMAIL / ALEGRA_TOKEN)"}
    url = f"{BASE}/{path.lstrip('/')}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": _auth(), "accept": "application/json", "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"message": raw[:300].decode(errors="replace")}
    except Exception as e:
        return 0, {"message": f"sin conexión con Alegra: {e}"}


def _msg(data: object) -> str:
    if isinstance(data, dict):
        return str(data.get("message") or data.get("error") or data)[:400]
    return str(data)[:400]


# ─────────────────────────────────────────────────────────────
# 1. ESTADO DE LA CUENTA — ¿ya se puede timbrar?
# ─────────────────────────────────────────────────────────────
def estado_cuenta() -> dict:
    """Diagnóstico de la cuenta de Alegra para avisar al usuario qué falta antes de timbrar."""
    st, emp = _req("GET", "company")
    if st != 200 or not isinstance(emp, dict):
        return {"ok": False, "error": _msg(emp)}
    st2, plantillas = _req("GET", "number-templates")
    # Señal PRINCIPAL: las banderas de la propia empresa en Alegra (settings). Antes se exigía que una serie de facturas viniera
    # marcada `isElectronic`, pero en esta cuenta la facturación electrónica puede estar activa (canStampInvoices, asistente
    # completado, CFDI 4.0) y la serie «Principal» seguir reportando isElectronic=False: daba un falso «no se puede timbrar».
    ajustes = emp.get("settings") if isinstance(emp.get("settings"), dict) else {}
    puede_timbrar = bool(ajustes.get("canStampInvoices")) and bool(ajustes.get("electronicInvoicing"))
    asistente_completo = (ajustes.get("electronicInvoicingWizardProgress") or "") == "completed"
    serie_electronica = any(t.get("isElectronic") and t.get("documentType") == "invoice"
                            for t in (plantillas if isinstance(plantillas, list) else []))
    faltan = []
    if not emp.get("identification"):
        faltan.append("RFC de la empresa")
    if (emp.get("regimeKey") or "NO_REGIME") == "NO_REGIME":
        faltan.append("régimen fiscal de la empresa")
    if not (emp.get("address") or {}).get("zipCode"):
        faltan.append("domicilio fiscal (código postal)")
    if not puede_timbrar:
        faltan.append("facturación electrónica activa en Alegra (certificado CSD)")
    elif not asistente_completo:
        faltan.append("terminar el asistente de facturación electrónica de Alegra")
    avisos = []
    if puede_timbrar and not serie_electronica:
        # Informativo, no bloquea: si al timbrar Alegra rechaza la numeración, hay que convertir la serie de facturas a electrónica.
        avisos.append("Ninguna serie de facturas de venta está marcada como electrónica en Alegra; si al timbrar falla por la numeración, conviértela.")
    return {"ok": True, "empresa": emp.get("name"), "rfc": emp.get("identification"),
            "regimen": emp.get("regime"), "timbrado_listo": not faltan, "faltan_para_timbrar": faltan,
            "puede_timbrar_alegra": puede_timbrar, "serie_electronica": serie_electronica,
            "version_cfdi": ajustes.get("stampVersion"), "avisos": avisos}


# ─────────────────────────────────────────────────────────────
# 2. CLIENTES E ÍTEMS
# ─────────────────────────────────────────────────────────────
def _norm(s: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", sales_order._norm(s or "").upper())


def buscar_cliente(rfc: str = "", nombre: str = "") -> dict | None:
    """Busca un contacto tipo cliente por RFC (prioridad) o por nombre normalizado."""
    for q in [x for x in (rfc, nombre) if x]:
        st, data = _req("GET", "contacts", params={"query": q, "type": "client", "limit": 30})
        if st != 200 or not isinstance(data, list):
            continue
        if rfc:
            for c in data:
                if _norm(c.get("identification") or "") == _norm(rfc):
                    return c
        if nombre:
            for c in data:
                if _norm(c.get("name") or "") == _norm(nombre):
                    return c
    return None


def crear_cliente(c: dict) -> dict:
    """Da de alta un cliente en Alegra desde los datos de la cuenta de 1CRM."""
    body = {
        "name": c["nombre"], "type": ["client"], "identification": c.get("rfc") or "",
        "email": c.get("email") or "",
        "address": {"zipCode": c.get("cp") or "", "street": c.get("calle") or "",
                    "municipality": c.get("ciudad") or "", "state": c.get("estado") or "",
                    "country": "MEX"},
    }
    if c.get("regimeAlegra"):
        body["regime"] = c["regimeAlegra"]
        body["regimeObject"] = [c["regimeAlegra"]]
    body = {k: v for k, v in body.items() if v not in ("", None)}
    st, data = _req("POST", "contacts", body)
    if st in (200, 201) and isinstance(data, dict) and data.get("id"):
        return {"ok": True, "id": str(data["id"]), "data": data}
    return {"ok": False, "error": _msg(data), "status": st}


def _iva16_id() -> str:
    if "iva16" not in _cache:
        st, taxes = _req("GET", "taxes")
        _cache["iva16"] = next((str(t["id"]) for t in (taxes if isinstance(taxes, list) else [])
                                if t.get("type") == "IVA" and str(t.get("percentage")) in ("16", "16.00")
                                and "no acreditable" not in (t.get("name") or "").lower()), "")
    return _cache["iva16"]


def _tax_id_por_pct(pct: float) -> str:
    if abs(pct - 16) < 0.01:
        return _iva16_id()
    st, taxes = _req("GET", "taxes")
    for t in (taxes if isinstance(taxes, list) else []):
        if t.get("type") == "IVA" and abs(float(t.get("percentage") or -1) - pct) < 0.01 \
                and "no acreditable" not in (t.get("name") or "").lower():
            return str(t["id"])
    return ""


CLAVE_SAT_GENERICA = os.environ.get("ALEGRA_CLAVE_SAT_DEFAULT", "01010101")  # "No existe en el catálogo"


def buscar_o_crear_item(nombre: str, referencia: str, precio: float, tax_id: str,
                        clave_sat: str = "") -> dict:
    """Ítem de Alegra para una línea de la SO: se reusa por referencia (no. de parte) o nombre
    exacto; si no existe se crea. (La clave SAT del producto se completa en Alegra para timbrar.)"""
    for q in [x for x in (referencia, nombre) if x]:
        st, data = _req("GET", "items", params={"query": q[:60], "limit": 30})
        if st == 200 and isinstance(data, list):
            for it in data:
                if (referencia and _norm(it.get("reference") or "") == _norm(referencia)) or \
                        _norm(it.get("name") or "") == _norm(nombre):
                    return {"ok": True, "id": str(it["id"]), "nuevo": False}
    body = {"name": nombre[:150], "reference": (referencia or "")[:50], "price": precio,
            "productKey": clave_sat or CLAVE_SAT_GENERICA, "inventory": {"unit": "H87"}}
    if tax_id:
        body["tax"] = [{"id": tax_id}]
    body = {k: v for k, v in body.items() if v not in ("", None)}
    st, data = _req("POST", "items", body)
    if st in (200, 201) and isinstance(data, dict) and data.get("id"):
        return {"ok": True, "id": str(data["id"]), "nuevo": True}
    return {"ok": False, "error": _msg(data), "status": st}


# ─────────────────────────────────────────────────────────────
# 3. BORRADOR DESDE UNA SALES ORDER DE 1CRM (no escribe nada)
# ─────────────────────────────────────────────────────────────
def _codigo_moneda(currency_id: str) -> str:
    try:
        import compra_proveedor
        for cod, m in compra_proveedor._monedas_crm().items():
            if m["id"] == currency_id:
                return cod
    except Exception:
        pass
    return ""     # moneda que no se pudo determinar: NO se asume MXN (se bloquea la factura)


def _dias_credito(terminos: str) -> int:
    m = re.search(r"(\d+)", terminos or "")
    return int(m.group(1)) if m and "advance" not in (terminos or "").lower() else 0


# Datos de facturación del cliente (Excel "Clientes-Factura"): viven en los campos de la cuenta de 1CRM
# (USOCFDI, FormadePago, MetodoDpago). Si la cuenta aún no los tiene, se cae al bloque legible de la
# Descripción ([DATOS DE FACTURACIÓN] ... [/DATOS DE FACTURACIÓN]) que se cargó antes de existir esos campos.
_USO_CFDI = {"adquisicion de mercancias": "G01", "gastos en general": "G03"}
_FORMA_PAGO = {"transferencia electronica de fondos": "transfer", "por definir": "other",
               "tarjeta de credito": "credit-card", "tarjeta de debito": "debit-card", "efectivo": "cash",
               "cheque nominativo": "check"}


# Códigos de la lista FormadePago de 1CRM → forma de pago de Alegra (los valores "0".."7" son los de esa lista).
_FORMA_PAGO_CAMPO = {"01": "cash", "02": "check", "03": "transfer", "04": "credit-card", "0": "debit-card", "1": "other"}


def datos_facturacion_cuenta(acc: dict) -> dict:
    """Datos de facturación desde los campos de la cuenta; si no hay ninguno, desde el bloque de la Descripción."""
    uso, forma, metodo = (acc.get("USOCFDI") or ""), (acc.get("FormadePago") or ""), (acc.get("MetodoDpago") or "")
    if not (uso or forma or metodo):
        return datos_facturacion(acc.get("description") or "")
    return {"razon_social": acc.get("razon_social") or "", "metodo": metodo.upper(),
            "cfdiUse": uso if uso in ("G01", "G03") else "",
            "paymentMethod": _FORMA_PAGO_CAMPO.get(forma, "other" if forma else "")}


def datos_facturacion(descripcion: str) -> dict:
    m = re.search(r"\[DATOS DE FACTURACI[ÓO]N\](.*?)\[/DATOS DE FACTURACI[ÓO]N\]", descripcion or "", re.S)
    if not m:
        return {}
    d = {}
    for ln in m.group(1).splitlines():
        if ":" in ln:
            k, v = ln.split(":", 1)
            d[sales_order._norm(k).strip().lower()] = v.strip()
    out = {"razon_social": d.get("razon social", ""), "metodo": (d.get("metodo de pago") or "").upper()}
    out["cfdiUse"] = _USO_CFDI.get(sales_order._norm(d.get("uso de cfdi", "")).strip().lower(), "")
    out["paymentMethod"] = _FORMA_PAGO.get(sales_order._norm(d.get("forma de pago", "")).strip().lower(), "")
    return out


def borrador_desde_so(so_id: str) -> dict:
    """Arma el borrador de la factura de venta de Alegra a partir de la SO de 1CRM, con avisos de
    todo lo que falte (RFC, régimen, etc.). NO escribe en Alegra ni en 1CRM."""
    so = sales_order._crm_get(f"data/SalesOrder/{so_id}").get("record", {})
    if not so.get("id"):
        return {"error": f"no encontré la Sales Order {so_id} en 1CRM"}
    acc = sales_order._crm_get(f"data/Account/{so.get('billing_account_id')}").get("record", {}) \
        if so.get("billing_account_id") else {}
    avisos: list[str] = []

    rfc = (acc.get("rfc") or "").strip().upper()
    regimen_1crm = acc.get("fiscal_regime") or ""
    regime_sat = _REGIMEN_SAT.get(regimen_1crm, "")
    if regimen_1crm == "Extranjero / Internacional" and not rfc:
        rfc = RFC_EXTRANJERO
    if not regime_sat:
        avisos.append("La cuenta del cliente no tiene Régimen fiscal en 1CRM — se necesita para timbrar (CFDI 4.0).")
    cp = (acc.get("billing_address_postalcode") or "").strip()

    lineas = []
    for li in so.get("line_items") or []:
        qty = sales_order._num(li.get("quantity")) or 0
        precio = sales_order._num(li.get("unit_price")) or 0
        if qty <= 0:
            continue
        lineas.append({
            "nombre": (li.get("name") or "Producto").strip(),
            "referencia": (li.get("mfr_part_no") or "").strip(),
            "cantidad": qty, "precio": precio,
            "iva_pct": sales_order._num(li.get("line_tax_perc")) or 0,
            "descuento_pct": sales_order._num(li.get("line_discount_perc")) or 0,
        })
    if not lineas:
        avisos.append("La Sales Order no tiene líneas.")
    sub = round(sum(l["cantidad"] * l["precio"] * (1 - l["descuento_pct"] / 100) for l in lineas), 2)
    iva = round(sum(l["cantidad"] * l["precio"] * (1 - l["descuento_pct"] / 100) * l["iva_pct"] / 100 for l in lineas), 2)

    moneda = _codigo_moneda(so.get("currency_id") or "")
    # MONEDA: las facturas se emiten SOLO en pesos (MXN). Una venta en otra moneda NO se factura (saldría en pesos con el MISMO
    # importe, ~20× menos): se bloquea con un mensaje claro hasta que la venta esté en MXN o se facture aparte.
    bloqueos: list[str] = []
    if moneda != "MXN":
        bloqueos.append(f"La Sales Order está en {moneda or 'una moneda que no pude determinar'} y las facturas se emiten solo en pesos (MXN): "
                        f"no se puede facturar así porque saldría en pesos con el mismo importe. Pásala a MXN en 1CRM (con su importe en "
                        f"pesos) o factúrala fuera del sistema.")
    dias = _dias_credito(so.get("terms") or "")
    hoy = datetime.date.today()
    # Datos con los que SE LE FACTURA a este cliente (de su ficha); si no hay, se deduce de las condiciones.
    fact = datos_facturacion_cuenta(acc)
    pay_type = fact.get("metodo") if fact.get("metodo") in ("PUE", "PPD") else ("PUE" if dias == 0 else "PPD")
    pay_method = fact.get("paymentMethod") or ("transfer" if pay_type == "PUE" else "other")
    if pay_type == "PPD":
        pay_method = "other"          # Alegra: con PPD solo se admite "Por definir"
    elif pay_method == "other":
        pay_method = "transfer"       # PUE no puede ir "Por definir"
    cfdi_use = fact.get("cfdiUse") or "G03"
    if fact and not fact.get("cfdiUse"):
        avisos.append("La ficha del cliente no tiene uso de CFDI; se usó G03 (Gastos en general).")
    if pay_type == "PPD" and fact.get("paymentMethod") not in (None, "", "other"):
        avisos.append("La ficha del cliente trae una forma de pago distinta de «Por definir» con método PPD; el SAT exige «Por definir», se usó esa.")
    if not fact:
        avisos.append("La ficha del cliente no trae sus datos de facturación (uso de CFDI, forma y método de pago); se usan valores por defecto.")
    cuenta = estado_cuenta()
    existente = buscar_cliente(rfc, acc.get("name") or "") if configurado() else None
    borrador = {
        "so_id": so_id, "so_nombre": so.get("name"), "so_numero": so.get("so_number"),
        "so_url": f"{sales_order.CRM_BASE}/index.php?module=SalesOrders&action=DetailView&record={so_id}",
        "po_cliente": so.get("purchase_order_num") or "",
        "cliente": {"nombre": acc.get("name") or "", "rfc": rfc, "regimeClient": regime_sat,
                    "regimeAlegra": _REGIMEN_ALEGRA.get(regimen_1crm, ""),
                    "regimen_1crm": regimen_1crm, "email": acc.get("email1") or "", "cp": cp,
                    "calle": acc.get("billing_address_street") or "", "ciudad": acc.get("billing_address_city") or "",
                    "estado": acc.get("billing_address_state") or "",
                    "alegra_id": str(existente["id"]) if existente else ""},
        "moneda": moneda, "fecha": hoy.isoformat(),
        "vence": (hoy + datetime.timedelta(days=dias)).isoformat(), "terminos": so.get("terms") or "",
        # PUE = pago en una sola exhibición (contado); PPD = a crédito/diferido.
        "paymentType": pay_type, "paymentMethod": pay_method, "cfdiUse": cfdi_use,
        "facturacion_de_ficha": bool(fact),
        "lineas": lineas, "subtotal": sub, "iva": iva, "total": round(sub + iva, 2),
        "avisos": avisos, "modo": modo(),
        "timbrable": bool(not avisos and not bloqueos and cuenta.get("timbrado_listo") and modo() == "produccion"),
        "cuenta_alegra": cuenta,
        "bloqueos": bloqueos, "puede_crear": not bloqueos,
    }
    borrador["cliente"]["razon_social"] = (acc.get("razon_social") or "").strip()
    # Validación fiscal contra reglas/catálogos del SAT: SIEMPRE al armar la factura.
    val = validador_sat.validar_draft(borrador)
    borrador["validacion"] = val
    borrador["avisos"] = avisos + val["errores"] + val["avisos"]
    borrador["timbrable"] = bool(not borrador["avisos"] and not bloqueos and cuenta.get("timbrado_listo") and modo() == "produccion")
    return borrador


# ─────────────────────────────────────────────────────────────
# 4. ESCRITURA EN ALEGRA (tras aprobación)
# ─────────────────────────────────────────────────────────────
def crear_factura(draft: dict, timbrar: bool = False) -> dict:
    """Crea la factura de venta en Alegra: cliente (se reusa o se da de alta), ítems y factura.
    Sin `timbrar` queda como BORRADOR (reversible: se puede eliminar). Con `timbrar`, Alegra la
    timbra con CFDI 4.0; si el timbrado falla, queda en borrador y se devuelve el error."""
    if not configurado():
        return {"ok": False, "error": "Alegra no está configurado (ALEGRA_EMAIL / ALEGRA_TOKEN)."}
    en_prueba = modo() != "produccion"
    timbrar_pedido = timbrar
    if en_prueba:
        timbrar = False          # en modo prueba NUNCA se timbra (el CFDI sería real)
    # Validación fiscal (SAT) también al crear: el borrador pudo editarse o envejecer desde que se mostró.
    val = validador_sat.validar_draft(draft)
    if timbrar and val["errores"]:
        return {"ok": False, "validacion": val,
                "error": "No se timbró: " + " ".join(val["errores"]) + " Corrige los datos fiscales del cliente en 1CRM o crea la factura como borrador."}
    # Moneda (también en el servidor: el borrador pudo venir de otra versión o editarse): solo se factura en MXN.
    moneda = (draft.get("moneda") or "").upper()
    if moneda != "MXN":
        return {"ok": False, "error": f"La venta está en {moneda or 'una moneda que no pude determinar'} y las facturas se emiten solo en pesos (MXN): no se creó la factura "
                                     f"porque saldría en pesos con el mismo importe."}
    cli = draft.get("cliente") or {}
    cliente_id = cli.get("alegra_id") or ""
    cliente_nuevo = False
    if not cliente_id:
        ex = buscar_cliente(cli.get("rfc", ""), cli.get("nombre", ""))
        if ex:
            cliente_id = str(ex["id"])
        else:
            r = crear_cliente(cli)
            if not r.get("ok"):
                return {"ok": False, "error": f"No pude dar de alta al cliente en Alegra: {r.get('error')}"}
            cliente_id, cliente_nuevo = r["id"], True

    items = []
    for ln in draft.get("lineas") or []:
        tax_id = _tax_id_por_pct(float(ln.get("iva_pct") or 0)) if ln.get("iva_pct") else ""
        it = buscar_o_crear_item(ln["nombre"], ln.get("referencia", ""), float(ln["precio"]), tax_id,
                                 ln.get("clave_sat", ""))
        if not it.get("ok"):
            return {"ok": False, "error": f"No pude crear el producto «{ln['nombre'][:50]}» en Alegra: {it.get('error')}"}
        row = {"id": it["id"], "name": ln["nombre"][:150], "price": float(ln["precio"]),
               "quantity": float(ln["cantidad"])}
        if ln.get("referencia"):
            row["reference"] = ln["referencia"][:50]
        if tax_id:
            row["tax"] = [{"id": tax_id}]
        if ln.get("descuento_pct"):
            row["discount"] = float(ln["descuento_pct"])
        items.append(row)

    notas = ("[PRUEBA] " if en_prueba else "") + f"Sales Order {draft.get('so_numero') or ''}".strip()
    if draft.get("po_cliente"):
        notas += f" · PO cliente {draft['po_cliente']}"
    body = {
        "date": draft.get("fecha") or datetime.date.today().isoformat(),
        "dueDate": draft.get("vence") or draft.get("fecha") or datetime.date.today().isoformat(),
        "client": {"id": cliente_id}, "items": items,
        "paymentType": draft.get("paymentType", "PUE"), "paymentMethod": draft.get("paymentMethod", "transfer"),
        "cfdiUse": draft.get("cfdiUse", "G03"),
        "observations": notas, "anotation": notas,
    }
    if cli.get("regimeClient"):
        body["regimeClient"] = cli["regimeClient"]
    if numeracion_id():
        body["numberTemplate"] = {"id": numeracion_id()}
    if timbrar:
        body["status"] = "open"
        body["stamp"] = {"generateStamp": True, "version": "4.0"}
    else:
        body["status"] = "draft"
    st, data = _req("POST", "invoices", body)
    inv = data.get("invoice") if isinstance(data, dict) and isinstance(data.get("invoice"), dict) else data
    if st in (200, 201) and isinstance(inv, dict) and inv.get("id"):
        return {"ok": True, **_resumen_factura(inv), "timbrada": bool(timbrar),
                "cliente_nuevo": cliente_nuevo, "so_id": draft.get("so_id"), "validacion": val, "prueba": en_prueba,
                **({"aviso": "MODO PRUEBA: se creó solo como borrador marcado «[PRUEBA]»; no se timbró ni se creó nada en 1CRM."}
                   if en_prueba else {}),
                "verificacion": verificar_factura(str(inv.get("id")), draft, cliente_id)}
    if isinstance(inv, dict) and inv.get("id"):  # timbrado falló: la factura quedó en borrador
        return {"ok": True, **_resumen_factura(inv), "timbrada": False, "cliente_nuevo": cliente_nuevo,
                "so_id": draft.get("so_id"), "aviso": f"No se pudo timbrar, quedó en borrador: {_msg(data.get('error') if isinstance(data, dict) else data)}"}
    if "folio" in _msg(data).lower():
        return {"ok": False, "error": _error_folio(data), "status": st}
    return {"ok": False, "error": _msg(data), "status": st}


def verificar_factura(invoice_id: str, draft: dict, cliente_id: str = "") -> dict:
    """Relee la factura tal como la guardó Alegra y la compara con lo que se pretendía crear (cliente, líneas, cantidades, precios,
    IVA, subtotal, total, uso de CFDI y forma de pago). {'ok', 'diferencias': [...], 'total_alegra'}. Es la prueba de que la
    integración mandó lo correcto: se corre con cada factura, en prueba y en producción."""
    st, inv = _req("GET", f"invoices/{invoice_id}")
    if st != 200 or not isinstance(inv, dict):
        return {"ok": False, "diferencias": [f"no pude releer la factura en Alegra: {_msg(inv)}"]}
    dif: list[str] = []

    def cerca(a, b, tol=0.02) -> bool:
        try:
            return abs(float(a) - float(b)) <= tol
        except (TypeError, ValueError):
            return False

    if cliente_id and str((inv.get("client") or {}).get("id")) != str(cliente_id):
        dif.append("el cliente de la factura no es el esperado")
    lineas = draft.get("lineas") or []
    got = inv.get("items") or []
    if len(got) != len(lineas):
        dif.append(f"hay {len(got)} línea(s) en Alegra y se esperaban {len(lineas)}")
    else:
        for n, (ln, it) in enumerate(zip(lineas, got), 1):
            if not cerca(it.get("quantity"), ln.get("cantidad"), 0.0001):
                dif.append(f"línea {n}: cantidad {it.get('quantity')} ≠ {ln.get('cantidad')}")
            if not cerca(it.get("price"), ln.get("precio")):
                dif.append(f"línea {n}: precio {it.get('price')} ≠ {ln.get('precio')}")
            pcts = sorted(float(t.get("percentage") or 0) for t in (it.get("tax") or []) if isinstance(t, dict))
            esperado = [float(ln.get("iva_pct") or 0)] if ln.get("iva_pct") else []
            if pcts != esperado:
                dif.append(f"línea {n}: impuestos {pcts or 'ninguno'} ≠ {esperado or 'ninguno'}")
    if draft.get("subtotal") is not None and not cerca(inv.get("subtotal"), draft.get("subtotal")):
        dif.append(f"subtotal {inv.get('subtotal')} ≠ {draft.get('subtotal')}")
    if draft.get("total") is not None and not cerca(inv.get("total"), draft.get("total")):
        dif.append(f"total {inv.get('total')} ≠ {draft.get('total')}")
    for campo_a, campo_d in (("cfdiUse", "cfdiUse"), ("paymentType", "paymentType"), ("paymentMethod", "paymentMethod")):
        if draft.get(campo_d) and inv.get(campo_a) and str(inv.get(campo_a)) != str(draft.get(campo_d)):
            dif.append(f"{campo_a} {inv.get(campo_a)} ≠ {draft.get(campo_d)}")
    return {"ok": not dif, "diferencias": dif, "total_alegra": inv.get("total")}


def _resumen_factura(inv: dict) -> dict:
    nt = inv.get("numberTemplate")
    nt = nt[0] if isinstance(nt, list) and nt else (nt if isinstance(nt, dict) else {})
    return {"invoice_id": str(inv.get("id")), "estado": inv.get("status"),
            "numero": nt.get("fullNumber") or nt.get("number") or "", "total": inv.get("total"),
            "url": f"{APP_URL}/invoice/view/id/{inv.get('id')}",
            "cliente": (inv.get("client") or {}).get("name", "")}


def eliminar_borrador(invoice_id: str) -> dict:
    """Deshacer: elimina una factura que sigue en borrador. Una timbrada NO se borra (se cancela
    en Alegra siguiendo el proceso del SAT)."""
    st, inv = _req("GET", f"invoices/{invoice_id}")
    if st != 200 or not isinstance(inv, dict):
        return {"ok": False, "error": _msg(inv)}
    if inv.get("status") != "draft":
        return {"ok": False, "error": f"La factura está «{inv.get('status')}»; solo se eliminan borradores. Si ya está timbrada, cancélala en Alegra."}
    st, data = _req("DELETE", f"invoices/{invoice_id}")
    return {"ok": st in (200, 204), "error": "" if st in (200, 204) else _msg(data)}


# ─────────────────────────────────────────────────────────────
# 5. ESTATUS Y PAGOS ← ALEGRA
# ─────────────────────────────────────────────────────────────
def estado_factura(invoice_id: str) -> dict:
    st, inv = _req("GET", f"invoices/{invoice_id}")
    if st != 200 or not isinstance(inv, dict):
        return {"ok": False, "error": _msg(inv)}
    total, pagado = float(inv.get("total") or 0), float(inv.get("totalPaid") or 0)
    return {"ok": True, "invoice_id": str(inv.get("id")), "estado": inv.get("status"),
            "total": total, "pagado": pagado, "saldo": round(total - pagado, 2),
            "uuid": ((inv.get("stamp") or {}).get("uuid") if isinstance(inv.get("stamp"), dict) else None),
            "url": f"{APP_URL}/invoice/view/id/{inv.get('id')}"}


def facturas_con_movimiento(limite: int = 30) -> list[dict]:
    """Facturas recientes de Alegra con su estatus y lo cobrado (para reflejar pagos en 1CRM)."""
    st, data = _req("GET", "invoices", params={"limit": limite, "order_direction": "DESC", "order_field": "id"})
    if st != 200 or not isinstance(data, list):
        return []
    out = []
    for inv in data:
        total, pagado = float(inv.get("total") or 0), float(inv.get("totalPaid") or 0)
        out.append({"invoice_id": str(inv.get("id")), "estado": inv.get("status"), "total": total,
                    "pagado": pagado, "saldo": round(total - pagado, 2),
                    "cliente": (inv.get("client") or {}).get("name", ""),
                    "observaciones": inv.get("observations") or ""})
    return out

# ─────────────────────────────────────────────────────────────
# 6. ESPEJO EN 1CRM — la Invoice (cuenta por cobrar) ligada a la Sales Order
# Verificado en vivo (2026-10-28): POST data/Invoice con from_so_id AUTO-COPIA las líneas y los montos
# de la SO (igual que related_quote_id en SalesOrder). DELETE no existe para Invoice (404): deshacer
# = PATCH cancelled=true. OJO: Invoice.amount_due no se recalcula solo (ver pagos.py).
# ─────────────────────────────────────────────────────────────
_TERMS_1CRM = {"net 7": "Net 7", "net 15": "Net 15", "net 30": "Net 30", "net 45": "Net 45", "net 60": "Net 60",
               "net 90": "Net 90", "cod": "COD", "due on receipt": "Due on Receipt"}


def crear_espejo_1crm(draft: dict, res: dict) -> dict:
    """Crea en 1CRM la Invoice ligada a la SO con la referencia de la factura de Alegra."""
    so_id = draft.get("so_id")
    if not so_id:
        return {"ok": False, "error": "sin so_id"}
    so = sales_order._crm_get(f"data/SalesOrder/{so_id}").get("record", {})
    if not so.get("id"):
        return {"ok": False, "error": "no encontré la Sales Order"}
    terms_so = (so.get("terms") or "").replace("_", " ").replace(" Days", "").strip().lower()
    terms = _TERMS_1CRM.get(terms_so, "Net 30" if _dias_credito(terms_so) else "Due on Receipt")
    desc = (f"Alegra ID: {res.get('invoice_id')}\nAlegra folio: {res.get('numero') or '(borrador)'}\n"
            f"Alegra: {res.get('url')}\nEstado en Alegra: {res.get('estado')}")
    payload = {"name": so.get("name"), "billing_account_id": so.get("billing_account_id"),
               "currency_id": so.get("currency_id"), "from_so_id": so_id,
               "invoice_date": draft.get("fecha") or datetime.date.today().isoformat(),
               "due_date": draft.get("vence") or datetime.date.today().isoformat(),
               "terms": terms, "purchase_order_num": so.get("purchase_order_num") or "", "description": desc}
    r = sales_order._crm_post("Invoice", payload)
    iid = r.get("id")
    if not iid:
        return {"ok": False, "error": f"no se pudo crear la Invoice en 1CRM: {str(r)[:200]}"}
    g = sales_order._crm_get(f"data/Invoice/{iid}").get("record", {})
    return {"ok": True, "id": iid, "numero": g.get("invoice_number"), "total": sales_order._num(g.get("amount")),
            "lineas": len(g.get("line_items") or []),
            "url": f"{sales_order.CRM_BASE}/index.php?module=Invoice&action=DetailView&record={iid}"}


def cancelar_espejo_1crm(invoice_id: str) -> dict:
    """Deshacer del espejo: 1CRM no deja borrar Invoices por API, se marca cancelada."""
    r = sales_order._crm_patch("Invoice", invoice_id, {"cancelled": True})
    return {"ok": "error" not in r and r.get("result", True) is not False}


def anotar_espejo_1crm(invoice_id: str, linea: str) -> None:
    """Agrega una línea al historial (descripción) de la Invoice espejo."""
    try:
        d = sales_order._crm_get(f"data/Invoice/{invoice_id}").get("record", {})
        sales_order._crm_patch("Invoice", invoice_id, {"description": ((d.get("description") or "").rstrip() + "\n" + linea).strip()})
    except Exception as e:
        log.warning(f"anotar_espejo_1crm: {e}")
