"""
EVENTOS DE NEGOCIO — registro estructurado (libro de eventos, solo se agrega)
==============================================================================
Por qué existe: los saldos de pagos, los POs vigentes y las recepciones se reconstruían leyendo los MENSAJES del chat
(`[PAGO_REGISTRADO]`, `[PO_CREADO]`, `[RECEIVING_CONFIRMADO]`…). `stream_logs` no sirve para eso (solo guarda texto libre de
500 caracteres para el dashboard) y `joy_memoria` es el contexto de Joy, best-effort. Esta tabla (`eventos_negocio`, ver
mrojinni-app/sql/2026-11-26_eventos_negocio.sql) guarda cada hecho con campos propios: po_id, payment_id, monto, moneda…

Reglas:
  · El backend ESCRIBE aquí y en el chat a la vez (doble escritura) y LEE de ambos, sin duplicar (se deduplica por llave).
  · Si la tabla no existe todavía, o falla, NADA se rompe: se registra el aviso una vez y todo sigue con los mensajes.
  · Cada evento tiene una `clave` única cuando es idempotente (mismo pago/PO no se registra dos veces).
"""
import logging
import time

log = logging.getLogger("eventos")

TABLA = "eventos_negocio"
TIPOS = {"po_creado", "po_deshecho", "pago_registrado", "pago_deshecho",
         "recepcion_confirmada", "recepcion_deshecha", "receiving_estado",
         # Facturación con Alegra: factura creada/deshecha, cobro traído de Alegra (acumulado) y cambios de estatus.
         "alegra_factura_creada", "alegra_factura_deshecha", "alegra_cobro", "alegra_estatus"}

_sb = None
_disponible = None          # None = aún no sabemos; True/False según el último intento
_reintentar_a = 0.0         # si la tabla no existía, se vuelve a probar pasado este instante (se pudo crear mientras corre)
_AVISADO = False


def configurar(supabase_client) -> None:
    """Se llama una vez desde agente_chat con su cliente de Supabase (así este módulo no importa agente_chat)."""
    global _sb
    _sb = supabase_client


def _tabla_ausente(e: Exception) -> bool:
    s = str(e).lower()
    return TABLA in s and any(t in s for t in ("does not exist", "pgrst205", "schema cache", "could not find"))


def _marcar_no_disponible(e: Exception) -> None:
    global _disponible, _reintentar_a, _AVISADO
    _disponible = False
    _reintentar_a = time.time() + 600
    if not _AVISADO:
        _AVISADO = True
        log.warning("Tabla eventos_negocio no disponible: se sigue solo con los mensajes del chat "
                    f"(corre sql/2026-11-26_eventos_negocio.sql en Supabase). Detalle: {str(e)[:120]}")


def disponible() -> bool:
    if _sb is None:
        return False
    if _disponible is False and time.time() < _reintentar_a:
        return False
    return True


def registrar(tipo: str, stream_id: str = "", clave: str | None = None, po_id: str | None = None, bill_id: str | None = None,
              so_id: str | None = None, registro_id: str | None = None, payment_id: str | None = None,
              recepcion_id: str | None = None, monto: float | None = None, moneda: str | None = None,
              datos: dict | None = None) -> bool:
    """Agrega un evento. True si quedó (o ya estaba, por su clave); False si no se pudo (nunca lanza)."""
    global _disponible
    if tipo not in TIPOS or not disponible():
        return False
    fila = {"tipo": tipo, "stream_id": str(stream_id) if stream_id else None, "clave": clave, "po_id": po_id, "bill_id": bill_id,
            "so_id": so_id, "registro_id": registro_id, "payment_id": payment_id, "recepcion_id": recepcion_id,
            "monto": monto, "moneda": moneda or None, "datos": datos or {}}
    try:
        _sb.table(TABLA).insert({k: v for k, v in fila.items() if v is not None}).execute()
        _disponible = True
        return True
    except Exception as e:
        if _tabla_ausente(e):
            _marcar_no_disponible(e)
            return False
        if "duplicate key" in str(e).lower() or "23505" in str(e):
            _disponible = True
            return True          # ya estaba registrado
        log.warning(f"No se pudo registrar el evento {tipo}: {str(e)[:160]}")
        return False


def leer(tipos: list[str], **filtros) -> list[dict]:
    """Eventos de esos tipos, del más viejo al más nuevo ([] si la tabla no existe o falla). filtros: igualdad por columna."""
    global _disponible
    if not disponible():
        return []
    try:
        q = _sb.table(TABLA).select("*").in_("tipo", list(tipos))
        for k, v in filtros.items():
            if v:
                q = q.eq(k, v)
        filas = q.order("created_at").execute().data or []
        _disponible = True
        return filas
    except Exception as e:
        if _tabla_ausente(e):
            _marcar_no_disponible(e)
        else:
            log.warning(f"No se pudieron leer eventos {tipos}: {str(e)[:160]}")
        return []
