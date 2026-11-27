"""Sincronización Alegra → 1CRM (cobros y estatus de las facturas que se crearon desde un stream).

Corre como agente en el servicio de chat (AGENTS incluye "alegra" automáticamente junto al chat) y
revisa Alegra cada ALEGRA_SYNC_SEGUNDOS (default 300). Sin URL pública ni webhooks.

La FUENTE DE VERDAD de qué facturas vigilar es el registro de eventos (eventos_negocio: alegra_factura_creada /
alegra_factura_deshecha / alegra_cobro / alegra_estatus) JUNTO con el historial de mensajes ([ALEGRA_CREADA], [ALEGRA_COBRO],
[ALEGRA_ESTATUS], [ACCION_DESHECHA]); se leen ambos y se deduplican, así que un reinicio no duplica nada y borrar el chat no
hace perder lo ya sincronizado. Si la tabla de eventos no existe, todo sigue solo con los mensajes.

Por cada factura vigilada:
  • cobro nuevo en Alegra (totalPaid sube)  → Payment en 1CRM ligado a la Invoice espejo
    (pagos.registrar_pago, direction=incoming) + evento pago_registrado (RESTA del saldo del conciliador de Pagos) +
    alegra_cobro (acumulado, para no repetirlo) + aviso [ALEGRA_COBRO] en el stream.
  • factura timbrada/abierta (ya no es borrador) → se anota folio/UUID en la Invoice de 1CRM y se
    marca la SO como facturada.
  • factura anulada en Alegra (void) → se cancela la Invoice espejo y se avisa.
Una factura DESHECHA (borrador eliminado) deja de vigilarse, y las ya terminadas (anulada, o cobrada por completo y ya
reportada como timbrada) no se vuelven a consultar a Alegra en cada pasada.
"""
import json
import logging
import os
import time

import alegra
import eventos
import pagos
from agente_chat import supabase, _confirmar_cierre_venta, _facturado_so

log = logging.getLogger("alegra_sync")

INTERVALO = int(os.environ.get("ALEGRA_SYNC_SEGUNDOS", "300"))

_terminadas: set = set()   # facturas que ya no hace falta consultar (en memoria; tras un reinicio se re-evalúan una vez)


def _mensajes(marker: str) -> list[dict]:
    """Payloads JSON (con stream_id) de los mensajes del historial que empiezan con `marker`."""
    out = []
    try:
        rows = (supabase.table("mensajes").select("stream_id,content,created_at")
                .ilike("content", f"%{marker}%").order("created_at").execute().data or [])
    except Exception as e:
        log.warning(f"historial {marker}: {e}")
        return out
    for r in rows:
        c = r.get("content") or ""
        if not c.startswith(marker):
            continue
        try:
            p = json.loads(c[len(marker):])
        except Exception:
            continue
        p["_stream_id"] = r["stream_id"]
        out.append(p)
    return out


def _deshechas() -> set:
    """ids de Alegra de las facturas en borrador que se eliminaron (mensajes [ACCION_DESHECHA] + eventos)."""
    out = set()
    for p in _mensajes("[ACCION_DESHECHA]"):
        if p.get("invoice_id") and p.get("ok", True) and "factura" in str(p.get("que", "")):
            out.add(str(p["invoice_id"]))
    for ev in eventos.leer(["alegra_factura_deshecha"]):
        d = ev.get("datos") or {}
        if d.get("alegra_id"):
            out.add(str(d["alegra_id"]))
    return out


def facturas_vigiladas() -> dict:
    """{alegra_invoice_id: {stream_id, so_id, crm_invoice_id, numero, cliente}} de las facturas creadas y NO deshechas
    (mensajes [ALEGRA_CREADA] + eventos alegra_factura_creada)."""
    out = {}
    for p in _mensajes("[ALEGRA_CREADA]"):
        if p.get("ok") and p.get("invoice_id") and not p.get("prueba"):      # los borradores de PRUEBA no se vigilan
            out[str(p["invoice_id"])] = {
                "stream_id": p["_stream_id"], "so_id": p.get("so_id"),
                "crm_invoice_id": (p.get("crm_invoice") or {}).get("id", ""),
                "numero": p.get("numero", ""), "cliente": p.get("cliente", ""),
            }
    for ev in eventos.leer(["alegra_factura_creada"]):
        d = ev.get("datos") or {}
        aid = str(d.get("alegra_id") or "")
        if aid and aid not in out:
            out[aid] = {"stream_id": ev.get("stream_id") or "", "so_id": ev.get("so_id"), "crm_invoice_id": ev.get("registro_id") or "",
                        "numero": d.get("numero", ""), "cliente": d.get("cliente", "")}
    for aid in _deshechas():
        out.pop(aid, None)
    return out


def _cobrado_acumulado() -> dict:
    """{alegra_id: máximo cobrado ya reflejado en 1CRM} (mensajes [ALEGRA_COBRO] + eventos alegra_cobro)."""
    cobrado: dict = {}
    for p in _mensajes("[ALEGRA_COBRO]"):
        k = str(p.get("alegra_id"))
        cobrado[k] = max(cobrado.get(k, 0), float(p.get("pagado") or 0))
    for ev in eventos.leer(["alegra_cobro"]):
        d = ev.get("datos") or {}
        k = str(d.get("alegra_id"))
        cobrado[k] = max(cobrado.get(k, 0), float(d.get("pagado") or 0))
    return cobrado


def _estatus_emitidos() -> set:
    """{(alegra_id, evento)} ya reportados (mensajes [ALEGRA_ESTATUS] + eventos alegra_estatus)."""
    out = {(str(p.get("alegra_id")), p.get("evento")) for p in _mensajes("[ALEGRA_ESTATUS]")}
    for ev in eventos.leer(["alegra_estatus"]):
        d = ev.get("datos") or {}
        out.add((str(d.get("alegra_id")), d.get("evento")))
    return out


def _emitir(stream_id: str, marker: str, payload: dict) -> None:
    supabase.table("mensajes").insert({
        "stream_id": stream_id, "role": "assistant",
        "content": marker + json.dumps(payload, ensure_ascii=False),
        "procesado": True, "metadata": {"alegra_sync": True},
    }).execute()


def sincronizar() -> dict:
    """Una pasada de sincronización. Devuelve conteos (útil para logs/pruebas)."""
    res = {"revisadas": 0, "cobros": 0, "timbradas": 0, "anuladas": 0, "omitidas": 0}
    vigiladas = facturas_vigiladas()
    if not vigiladas:
        return res
    cobrado = _cobrado_acumulado()
    estatus = _estatus_emitidos()

    for aid, info in vigiladas.items():
        if aid in _terminadas or (aid, "anulada") in estatus:
            res["omitidas"] += 1
            continue
        est = alegra.estado_factura(aid)
        if not est.get("ok"):
            continue  # borrador eliminado o error transitorio
        res["revisadas"] += 1
        stream_id, crm_id = info["stream_id"], info["crm_invoice_id"]

        # Anulada en Alegra → cancelar espejo.
        if est["estado"] == "void" and (aid, "anulada") not in estatus:
            if crm_id:
                alegra.cancelar_espejo_1crm(crm_id)
            eventos.registrar("alegra_estatus", stream_id, clave=f"alegra_estatus:{aid}:anulada", datos={"alegra_id": aid, "evento": "anulada"})
            _emitir(stream_id, "[ALEGRA_ESTATUS]", {"alegra_id": aid, "evento": "anulada", "numero": info["numero"],
                                                    "cliente": info["cliente"], "url": est["url"]})
            estatus.add((aid, "anulada"))
            _terminadas.add(aid)
            res["anuladas"] += 1
            continue

        # Ya no es borrador (abierta / cobrada) → folio y UUID al espejo; SO facturada.
        if est["estado"] in ("open", "closed") and (aid, "timbrada") not in estatus:
            if crm_id:
                alegra.anotar_espejo_1crm(crm_id, f"Alegra: factura emitida ({est['estado']}) UUID {est.get('uuid') or '—'}")
            eventos.registrar("alegra_estatus", stream_id, clave=f"alegra_estatus:{aid}:timbrada",
                              datos={"alegra_id": aid, "evento": "timbrada", "uuid": est.get("uuid")})
            _emitir(stream_id, "[ALEGRA_ESTATUS]", {"alegra_id": aid, "evento": "timbrada", "numero": info["numero"],
                                                    "cliente": info["cliente"], "uuid": est.get("uuid"), "url": est["url"]})
            estatus.add((aid, "timbrada"))
            try:
                if info["so_id"] and not _facturado_so(stream_id, info["so_id"]):
                    _confirmar_cierre_venta(stream_id, info["so_id"], True, "")
            except Exception as e:
                log.warning(f"marcar facturada {info['so_id']}: {e}")
            res["timbradas"] += 1

        # Cobros nuevos → Payment en 1CRM (una sola vez por monto acumulado).
        previo = cobrado.get(aid, 0.0)
        delta = round(est["pagado"] - previo, 2)
        if delta > 0.005 and crm_id:
            pago = pagos.registrar_pago("invoice", crm_id, delta, {"referencia": f"Alegra {info['numero'] or aid}"})
            if pago.get("ok"):
                cobrado[aid] = est["pagado"]
                # 1) Registro de eventos PRIMERO (antes que el mensaje): si el mensaje falla, la siguiente pasada ya sabe que este
                #    cobro se reflejó y no crea el Payment otra vez. `pago_registrado` además RESTA del saldo del conciliador.
                eventos.registrar("pago_registrado", stream_id, clave=f"pago:{pago.get('payment_id')}", registro_id=crm_id,
                                  payment_id=pago.get("payment_id"), monto=delta, moneda=pago.get("moneda"),
                                  datos={"tipo": "invoice", "origen": "alegra", "alegra_id": aid})
                eventos.registrar("alegra_cobro", stream_id, clave=f"alegra_cobro:{aid}:{est['pagado']:.2f}", registro_id=crm_id, monto=delta,
                                  datos={"alegra_id": aid, "pagado": est["pagado"], "total": est["total"], "payment_id": pago.get("payment_id")})
                try:
                    # payment_id/registro_id viajan en el aviso: el conciliador también los lee de aquí (respaldo sin la tabla de eventos).
                    _emitir(stream_id, "[ALEGRA_COBRO]", {
                        "alegra_id": aid, "numero": info["numero"], "cliente": info["cliente"], "monto": delta,
                        "pagado": est["pagado"], "total": est["total"], "saldo": est["saldo"],
                        "payment_id": pago.get("payment_id"), "registro_id": crm_id,
                        "payment_url": pago.get("payment_url"), "invoice_url": pago.get("registro_url"), "url": est["url"]})
                except Exception as e:
                    log.error(f"cobro Alegra {aid}: Payment creado pero no se pudo avisar en el stream: {e}")
                res["cobros"] += 1
            else:
                log.warning(f"cobro Alegra {aid}: no se pudo registrar el Payment: {pago.get('error')}")

        # Terminada: cobrada por completo y ya reportada como timbrada → no se vuelve a consultar.
        if est["estado"] == "closed" and (aid, "timbrada") in estatus and est["saldo"] <= 0.005 and cobrado.get(aid, 0) >= est["total"] - 0.005:
            _terminadas.add(aid)
    return res


def main() -> None:
    log.info(f"Sincronización Alegra→1CRM activa, cada {INTERVALO}s")
    while True:
        try:
            if alegra.configurado():
                r = sincronizar()
                if r["cobros"] or r["timbradas"] or r["anuladas"]:
                    log.info(f"alegra_sync: {r}")
        except Exception as e:
            log.error(f"alegra_sync: {e}")
        time.sleep(INTERVALO)
