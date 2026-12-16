import calendar
import logging
import re
import sqlite3
import threading
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import Enum

from database import conectar


class ConfirmacionIncierta(RuntimeError):
    """El commit fallo: no se puede afirmar si los cambios quedaron o no persistidos."""


class EstadoConfirmacion(str, Enum):
    NO_INICIADA = "NO_INICIADA"
    REVERTIDA = "REVERTIDA"
    CONFIRMADA = "CONFIRMADA"
    INCIERTA = "INCIERTA"


class EstadoRecursos(str, Enum):
    NO_APLICA = "NO_APLICA"
    LIBERADOS = "LIBERADOS"
    NO_VERIFICADOS = "NO_VERIFICADOS"


class EstadoRollback(str, Enum):
    NO_REALIZADO = "No realizado"
    CONFIRMADO = "Confirmado"
    NO_VERIFICADO = "No verificado"


@dataclass(frozen=True)
class _BloqueoRenovaciones:
    operacion: str
    fase: str
    confirmacion: EstadoConfirmacion
    rollback: EstadoRollback
    recursos: EstadoRecursos
    motivo: str
    tipo_causa: str = ""
    mensaje_causa: str = ""
    token: int = 0


class ErrorTransaccionalRenovacion(RuntimeError):
    def __init__(
        self, mensaje, *, operacion, fase, confirmacion, rollback, recursos,
        causa_original=None, resultado_legado=None,
    ):
        super().__init__(mensaje)
        self.operacion = operacion
        self.fase = fase
        self.estado_confirmacion = confirmacion
        self.estado_rollback = rollback
        self.estado_recursos = recursos
        self.causa_original = causa_original
        self.resultado_legado = resultado_legado


class RenovacionInciertaError(ErrorTransaccionalRenovacion):
    """La renovación no puede declararse confirmada ni revertida."""


class RenovacionConfirmadaRecursosError(ErrorTransaccionalRenovacion):
    """La renovación se confirmó, pero no se verificó la liberación de recursos."""


class RenovacionConfirmadaNoEntregadaError(ErrorTransaccionalRenovacion):
    """La renovación se confirmó, pero su resultado no pudo entregarse al consumidor."""


class RenovacionesBloqueadasError(ErrorTransaccionalRenovacion):
    """No se inicia otra renovación mientras exista una operación sin resolver."""

    def __init__(self, operacion, bloqueo):
        self.operacion_bloqueante = bloqueo.operacion
        self.motivo_bloqueo = bloqueo.motivo
        super().__init__(
            "Las renovaciones están bloqueadas por una operación que requiere "
            "verificación; no vuelva a ejecutarla.",
            operacion=operacion,
            fase="preconexion",
            confirmacion=bloqueo.confirmacion,
            rollback=bloqueo.rollback,
            recursos=bloqueo.recursos,
        )


_bloqueo_renovaciones_lock = threading.Lock()
_bloqueo_renovaciones = None
_secuencia_bloqueo_renovaciones = 0
_reservas_renovaciones_lock = threading.Lock()
_reservas_renovaciones = {}
_ejecucion_renovaciones_lock = threading.Lock()


class RenovacionConcurrenteError(RuntimeError):
    """Existe otra renovación ejecutándose; no se inició una operación nueva."""


def _adquirir_exclusion_renovaciones():
    return _ejecucion_renovaciones_lock.acquire(blocking=False)


def _liberar_exclusion_renovaciones():
    _ejecucion_renovaciones_lock.release()


def _obtener_bloqueo_renovaciones():
    with _bloqueo_renovaciones_lock:
        return _bloqueo_renovaciones


def _establecer_bloqueo_renovaciones(
    operacion, fase, confirmacion, rollback, recursos, motivo,
    causa=None, token=0,
):
    global _bloqueo_renovaciones
    bloqueo = _BloqueoRenovaciones(
        operacion=operacion,
        fase=fase,
        confirmacion=confirmacion,
        rollback=rollback,
        recursos=recursos,
        motivo=motivo,
        tipo_causa=type(causa).__name__ if causa is not None else "",
        mensaje_causa=str(causa)[:240] if causa is not None else "",
        token=token,
    )
    with _bloqueo_renovaciones_lock:
        if _bloqueo_renovaciones is None:
            _bloqueo_renovaciones = bloqueo
        else:
            bloqueo = _bloqueo_renovaciones
    return bloqueo


def _limpiar_reserva_renovaciones(token):
    with _reservas_renovaciones_lock:
        _reservas_renovaciones.pop(token, None)


def _establecer_reserva_renovaciones(
    token, fase, confirmacion, rollback, recursos, motivo,
):
    reserva = _BloqueoRenovaciones(
        operacion="renovar_periodos",
        fase=fase,
        confirmacion=confirmacion,
        rollback=rollback,
        recursos=recursos,
        motivo=motivo,
        token=token,
    )
    with _reservas_renovaciones_lock:
        _reservas_renovaciones.setdefault(token, reserva)


def _nueva_reserva_renovaciones():
    global _secuencia_bloqueo_renovaciones
    with _bloqueo_renovaciones_lock:
        _secuencia_bloqueo_renovaciones += 1
        return _secuencia_bloqueo_renovaciones


@dataclass(frozen=True)
class _ResultadoLimpiezaRenovacion:
    rollback: EstadoRollback
    recursos: EstadoRecursos
    interrupcion: object = None
    error: object = None


def _limpiar_transaccion_renovacion(conn, cursor, revertir):
    """Limpia en rondas acotadas sin usar rollback después de iniciar el commit."""
    rollback = EstadoRollback.NO_REALIZADO
    interrupcion = None
    error_limpieza = None
    cerrada = None
    cursor_cerrado = cursor is None
    registro = logging.getLogger(__name__)

    for _ in range(_INTENTOS_LIBERACION):
        if cursor is not None and cursor_cerrado is not True:
            try:
                cursor.close()
            except BaseException as error:
                error_limpieza = error_limpieza or error
                if isinstance(error, Exception):
                    registro.warning(
                        "Fallo al cerrar el cursor comercial: %s", type(error).__name__
                    )
                else:
                    interrupcion = interrupcion or error
            cursor_cerrado = _cursor_cerrado(cursor)

        if revertir and rollback is not EstadoRollback.CONFIRMADO:
            rollback = EstadoRollback.NO_VERIFICADO
            try:
                conn.rollback()
            except BaseException as error:
                error_limpieza = error_limpieza or error
                if isinstance(error, Exception):
                    registro.warning(
                        "Rollback comercial no verificado: %s", type(error).__name__
                    )
                else:
                    interrupcion = interrupcion or error
            else:
                rollback = EstadoRollback.CONFIRMADO

        try:
            conn.close()
        except BaseException as error:
            error_limpieza = error_limpieza or error
            if isinstance(error, Exception):
                registro.warning(
                    "Fallo al cerrar la conexión comercial: %s", type(error).__name__
                )
            else:
                interrupcion = interrupcion or error

        cerrada = _conexion_cerrada(conn)
        if cerrada is True and cursor_cerrado is True:
            break

    recursos = (
        EstadoRecursos.LIBERADOS
        if cerrada is True and cursor_cerrado is True
        else EstadoRecursos.NO_VERIFICADOS
    )
    cursor = None
    conn = None
    return _ResultadoLimpiezaRenovacion(
        rollback=rollback,
        recursos=recursos,
        interrupcion=interrupcion,
        error=error_limpieza,
    )


@dataclass(frozen=True)
class _BloqueoEscrituras:
    operacion: str
    fase: str
    confirmacion: EstadoConfirmacion
    rollback: EstadoRollback
    recursos: EstadoRecursos
    motivo: str
    tipo_causa: str = ""
    mensaje_causa: str = ""
    resultado_confirmado: str = ""


class ErrorTransaccionalServicio(RuntimeError):
    def __init__(
        self, mensaje, *, operacion, fase, confirmacion, rollback, recursos,
        causa_original=None, resultado_legado=None, resultado_disponible=False,
    ):
        super().__init__(mensaje)
        self.operacion = operacion
        self.fase = fase
        self.estado_confirmacion = confirmacion
        self.estado_rollback = rollback
        self.estado_recursos = recursos
        self.causa_original = causa_original
        self.resultado_legado = resultado_legado
        self.resultado_disponible = resultado_disponible


class ServicioConfirmacionIncierta(ErrorTransaccionalServicio):
    """No se puede afirmar si la escritura quedó confirmada o revertida."""


class ServicioRecursosNoVerificadosError(ErrorTransaccionalServicio):
    """La escritura falló y no se verificó la liberación de recursos."""


class ServicioConfirmadoRecursosError(ErrorTransaccionalServicio):
    """La escritura se confirmó, pero no se verificó la liberación de recursos."""


class ServicioConfirmadoNoEntregadoError(ErrorTransaccionalServicio):
    """La escritura se confirmó, pero su resultado no pudo entregarse."""


class ServicioEscriturasBloqueadasError(ErrorTransaccionalServicio):
    """No se inicia otra escritura mientras exista una operación sin resolver."""

    def __init__(self, operacion, bloqueo, origen="servicios"):
        self.operacion_bloqueante = bloqueo.operacion
        self.motivo_bloqueo = bloqueo.motivo
        self.origen_bloqueo = origen
        super().__init__(
            "Las escrituras de servicios están bloqueadas por una operación que "
            "requiere verificación; no la vuelva a ejecutar.",
            operacion=operacion,
            fase="preconexion",
            confirmacion=bloqueo.confirmacion,
            rollback=bloqueo.rollback,
            recursos=bloqueo.recursos,
        )


class ServicioEscrituraConcurrenteError(ErrorTransaccionalServicio):
    """Existe otra escritura de servicios en ejecución; no se inició una operación."""

    def __init__(self, operacion):
        super().__init__(
            "Existe otra escritura de servicios en ejecución; no se inició una operación nueva.",
            operacion=operacion,
            fase="preconexion",
            confirmacion=EstadoConfirmacion.NO_INICIADA,
            rollback=EstadoRollback.NO_REALIZADO,
            recursos=EstadoRecursos.NO_APLICA,
        )


_bloqueo_escrituras_lock = threading.Lock()
_bloqueo_escrituras = None
_ejecucion_escrituras_lock = threading.Lock()
_SIN_RESULTADO = object()


def _obtener_bloqueo_escrituras_servicios():
    with _bloqueo_escrituras_lock:
        return _bloqueo_escrituras


def _establecer_bloqueo_escrituras_servicios(
    operacion, fase, confirmacion, rollback, recursos, motivo, causa=None,
    resultado_disponible=False, resultado=None,
):
    """Conserva el primer motivo; solo guarda texto, nunca conexiones ni trazas."""
    global _bloqueo_escrituras
    bloqueo = _BloqueoEscrituras(
        operacion=operacion,
        fase=fase,
        confirmacion=confirmacion,
        rollback=rollback,
        recursos=recursos,
        motivo=motivo,
        tipo_causa=type(causa).__name__ if causa is not None else "",
        mensaje_causa=str(causa)[:240] if causa is not None else "",
        resultado_confirmado=repr(resultado) if resultado_disponible else "",
    )
    with _bloqueo_escrituras_lock:
        if _bloqueo_escrituras is None:
            _bloqueo_escrituras = bloqueo
        else:
            bloqueo = _bloqueo_escrituras
    return bloqueo


def _ejecutar_escritura_servicio(operacion, preparar, extraer=None):
    """Ejecuta una única escritura (guardar/actualizar/eliminar) con una transacción verificable.

    preparar() devuelve (sql, parametros) antes de conectar; extraer(cursor) se evalúa
    antes del commit y solo se publica si la confirmación es segura.

    Una BaseException posterior al intento de commit o con recursos aún sin verificar se
    registra como bloqueo (conservando el primer motivo) y se propaga intacta. Esto cubre los
    puntos controlables del código; no elimina toda ventana de interrupción asincrónica.
    ServicioConfirmadoNoEntregadoError solo se lanza si una Exception ordinaria llegara con la
    confirmación ya fijada; hoy, tras el commit solo se ejecutan asignaciones, por lo que existe
    por contrato y para los consumidores.
    """
    if not _ejecucion_escrituras_lock.acquire(blocking=False):
        raise ServicioEscrituraConcurrenteError(operacion)
    conn = None
    cur = None
    fase = "conexion"
    escritura_iniciada = False
    commit_intentado = False
    confirmacion = EstadoConfirmacion.NO_INICIADA
    estado_rollback = EstadoRollback.NO_REALIZADO
    estado_recursos = EstadoRecursos.NO_APLICA
    confirmado = _SIN_RESULTADO

    def bloquear(fase_bloqueo, motivo, causa):
        publicado = (
            confirmacion is EstadoConfirmacion.CONFIRMADA and confirmado is not _SIN_RESULTADO
        )
        _establecer_bloqueo_escrituras_servicios(
            operacion, fase_bloqueo, confirmacion, estado_rollback,
            estado_recursos, motivo, causa=causa,
            resultado_disponible=publicado,
            resultado=confirmado if publicado else None,
        )

    try:
        bloqueo = _obtener_bloqueo_escrituras_servicios()
        if bloqueo is not None:
            raise ServicioEscriturasBloqueadasError(operacion, bloqueo)
        bloqueo_renovaciones = _obtener_bloqueo_renovaciones()
        if bloqueo_renovaciones is not None:
            raise ServicioEscriturasBloqueadasError(
                operacion, bloqueo_renovaciones, origen="renovaciones"
            )

        sql, parametros = preparar()
        error_original = None
        traza_original = None
        candidato = _SIN_RESULTADO
        limpieza = None

        try:
            conn = conectar()
            estado_recursos = EstadoRecursos.NO_VERIFICADOS
            fase = "cursor"
            cur = conn.cursor()
            fase = "escritura"
            escritura_iniciada = True
            cur.execute(sql, parametros)
            fase = "resultado"
            candidato = extraer(cur) if extraer is not None else None
            fase = "commit"
            commit_intentado = True
            conn.commit()
            confirmacion = EstadoConfirmacion.CONFIRMADA
            confirmado = candidato
            fase = "cierre"
        except BaseException as error:
            error_original = error
            traza_original = error.__traceback__
        finally:
            if conn is not None:
                revertir = (
                    error_original is not None
                    and escritura_iniciada
                    and not commit_intentado
                )
                limpieza = _limpiar_transaccion_renovacion(conn, cur, revertir)
                estado_rollback = limpieza.rollback
                estado_recursos = limpieza.recursos
            cur = None
            conn = None
        candidato = _SIN_RESULTADO

        disponible = confirmado is not _SIN_RESULTADO
        legado = confirmado if disponible else None

        def construir(clase, mensaje, fase_error, causa, con_resultado=False):
            return clase(
                mensaje,
                operacion=operacion,
                fase=fase_error,
                confirmacion=confirmacion,
                rollback=estado_rollback,
                recursos=estado_recursos,
                causa_original=causa,
                resultado_legado=legado if con_resultado else None,
                resultado_disponible=disponible if con_resultado else False,
            )

        if error_original is not None:
            if commit_intentado:
                if confirmacion is not EstadoConfirmacion.CONFIRMADA:
                    confirmacion = EstadoConfirmacion.INCIERTA
            elif escritura_iniciada:
                confirmacion = (
                    EstadoConfirmacion.REVERTIDA
                    if estado_rollback is EstadoRollback.CONFIRMADO
                    else EstadoConfirmacion.INCIERTA
                )

            if (
                confirmacion is EstadoConfirmacion.INCIERTA
                or estado_recursos is EstadoRecursos.NO_VERIFICADOS
                or (
                    not isinstance(error_original, Exception)
                    and confirmacion is EstadoConfirmacion.CONFIRMADA
                )
            ):
                bloquear(fase, "resultado_requiere_verificacion", error_original)

            disponible = confirmacion is EstadoConfirmacion.CONFIRMADA and confirmado is not _SIN_RESULTADO
            legado = confirmado if disponible else None

            if not isinstance(error_original, Exception):
                raise error_original.with_traceback(traza_original)

            if limpieza is not None and limpieza.interrupcion is not None:
                if confirmacion is EstadoConfirmacion.CONFIRMADA:
                    bloquear(fase, "interrupcion_tras_confirmacion", limpieza.interrupcion)
                raise limpieza.interrupcion from error_original

            if confirmacion is EstadoConfirmacion.INCIERTA:
                raise construir(
                    ServicioConfirmacionIncierta,
                    "La escritura del servicio tiene confirmación incierta; "
                    "no la vuelva a ejecutar.",
                    fase, error_original,
                ) from error_original
            if confirmacion is EstadoConfirmacion.CONFIRMADA:
                raise construir(
                    ServicioConfirmadoNoEntregadoError,
                    "La escritura del servicio se confirmó, pero su resultado no pudo "
                    "entregarse; no la vuelva a ejecutar.",
                    fase, error_original, con_resultado=True,
                ) from error_original
            if estado_recursos is EstadoRecursos.NO_VERIFICADOS:
                raise construir(
                    ServicioRecursosNoVerificadosError,
                    "No se verificó la liberación de recursos de la escritura del servicio.",
                    fase, error_original,
                ) from error_original
            raise error_original.with_traceback(traza_original)

        if limpieza is not None and limpieza.interrupcion is not None:
            bloquear("cierre", "interrupcion_tras_confirmacion", limpieza.interrupcion)
            raise limpieza.interrupcion

        if estado_recursos is EstadoRecursos.NO_VERIFICADOS:
            causa = (
                limpieza.error
                if limpieza is not None and limpieza.error is not None
                else RuntimeError("No se pudo verificar el cierre de la conexión.")
            )
            bloquear("cierre", "recursos_no_verificados", causa)
            raise construir(
                ServicioConfirmadoRecursosError,
                "La escritura del servicio se confirmó, pero no se verificó el cierre "
                "de la conexión; no la vuelva a ejecutar.",
                "cierre", causa, con_resultado=True,
            ) from causa

        return confirmado
    except BaseException:
        if commit_intentado or conn is not None:
            if commit_intentado and confirmacion is not EstadoConfirmacion.CONFIRMADA:
                confirmacion = EstadoConfirmacion.INCIERTA
            if conn is not None:
                estado_recursos = EstadoRecursos.NO_VERIFICADOS
            bloquear(fase, "interrupcion_posterior_a_la_confirmacion", None)
        raise
    finally:
        _ejecucion_escrituras_lock.release()


class SenalRecalculo:
    """Senal fuera de banda de la ultima operacion de recalcular_estados() en el hilo actual.

    No referencia conexiones ni excepciones (solo booleanos y un texto), por lo que no retiene recursos.
    * confirmacion_desconocida: el commit se inicio y no termino con exito (o no se sabe).
    * rollback: None (no se intento), "confirmado" (la llamada termino sin error) o "no_verificado".
    * recursos_sin_liberar: la conexion no pudo verificarse como cerrada tras la limpieza acotada.
    """

    __slots__ = ("confirmacion_desconocida", "rollback", "recursos_sin_liberar")

    def __init__(self):
        self.confirmacion_desconocida = False
        self.rollback = None
        self.recursos_sin_liberar = False


_local = threading.local()
_INTENTOS_LIBERACION = 2


def descartar_senal_recalculo():
    """Elimina cualquier senal residual del hilo actual (el llamador lo hace antes de recalcular)."""
    _local.senal = None


def consumir_senal_recalculo():
    """Devuelve y elimina la senal del hilo actual (None si no hay)."""
    senal = getattr(_local, "senal", None)
    _local.senal = None
    return senal


def _conexion_cerrada(conn):
    """True solo con evidencia: una conexion cerrada rechaza el acceso con ProgrammingError."""
    try:
        conn.in_transaction
    except sqlite3.ProgrammingError:
        return True
    except Exception:
        return None
    return False


def _cursor_cerrado(cursor):
    """True cuando un cursor cerrado rechaza fetchone; False si sigue operativo."""
    if cursor is None:
        return True
    try:
        cursor.fetchone()
    except sqlite3.ProgrammingError:
        return True
    except Exception:
        return None
    return False


def _liberar_conexion(conn, senal, revertir):
    """Limpieza acotada (maximo _INTENTOS_LIBERACION rondas). Nunca repite un commit.

    ``revertir`` solo es True cuando el commit jamas se intento; en las fases de commit y
    posterior solo se cierra: un rollback ahi no demostraria nada sobre el commit.
    Una interrupcion ocurrida durante la limpieza se completa y se propaga al final.
    """
    registro = logging.getLogger(__name__)
    interrupcion = None
    cerrada = None
    for _ in range(_INTENTOS_LIBERACION):
        if revertir and senal.rollback != "confirmado":
            senal.rollback = "no_verificado"
            try:
                conn.rollback()
                senal.rollback = "confirmado"
            except Exception as error:
                registro.warning("Rollback no verificado al recalcular estados: %s", type(error).__name__)
            except BaseException as interrumpido:
                interrupcion = interrupcion or interrumpido
        try:
            conn.close()
        except Exception as error:
            registro.warning("Fallo al cerrar la conexion tras recalcular estados: %s", type(error).__name__)
        except BaseException as interrumpido:
            interrupcion = interrupcion or interrumpido
        cerrada = _conexion_cerrada(conn)
        if cerrada is True or interrupcion is not None:
            break
    senal.recursos_sin_liberar = cerrada is not True
    if interrupcion is not None:
        raise interrupcion


# Unica definicion de la regla comercial de estado_periodo; requiere dos parametros (fecha ISO).
_ESTADO_PERIODO_SQL = """CASE
                WHEN fecha_fin < ? AND COALESCE(renovable, 1)=1 THEN 'Vencido'
                WHEN fecha_fin < ? AND COALESCE(renovable, 1)=0 THEN 'Finalizado'
                ELSE 'Activo'
            END"""


class ServicioService:

    @staticmethod
    def sumar_un_mes(fecha):
        if isinstance(fecha, str):
            fecha = datetime.strptime(fecha, "%Y-%m-%d").date()
        anio = fecha.year + (1 if fecha.month == 12 else 0)
        mes = 1 if fecha.month == 12 else fecha.month + 1
        dia = min(fecha.day, calendar.monthrange(anio, mes)[1])
        return date(anio, mes, dia)

    @staticmethod
    def actualizar_estados_periodo(fecha_referencia=None):
        referencia = fecha_referencia or date.today()
        if isinstance(referencia, str):
            referencia = datetime.strptime(referencia, "%Y-%m-%d").date()
        conn = conectar()
        cur = conn.cursor()
        cur.execute(
            "UPDATE servicios SET estado_periodo = " + _ESTADO_PERIODO_SQL,
            (referencia.isoformat(), referencia.isoformat()),
        )
        conn.commit()
        conn.close()

    @staticmethod
    def _validar_fecha_referencia(fecha):
        """Acepta date, datetime (se usa su fecha) o texto estricto AAAA-MM-DD; nada mas."""
        if isinstance(fecha, datetime):
            return fecha.date()
        if isinstance(fecha, date):
            return fecha
        if isinstance(fecha, str):
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", fecha):
                raise ValueError(f"Fecha de referencia invalida (se esperaba AAAA-MM-DD): {fecha!r}")
            try:
                return datetime.strptime(fecha, "%Y-%m-%d").date()
            except ValueError as error:
                raise ValueError(f"Fecha de referencia invalida: {fecha!r}") from error
        raise TypeError(f"Fecha de referencia invalida (tipo {type(fecha).__name__}).")

    @staticmethod
    def recalcular_estados(fecha, conexion=None):
        """Recalcula estado_periodo con una fecha explicita y devuelve las filas modificadas.

        Aplica la misma regla que actualizar_estados_periodo pero solo escribe las filas cuyo
        estado calculado difiere del persistido (NULL incluido). No usa la fecha del sistema.

        * conexion=None: abre una conexion propia, confirma al terminar y la cierra. Ante un
          error previo al commit hace rollback y lo propaga; si el commit falla lanza
          ConfirmacionIncierta sin afirmar que se revirtio.
        * conexion=<sqlite3.Connection> con transaccion activa: usa esa conexion, no confirma,
          no revierte, no cierra ni cambia su configuracion. El llamador decide el commit o el
          rollback; el valor devuelto cuenta cambios pendientes, no confirmados.
        Solo se admiten sqlite3.Connection autenticas; ConexionRestringida no esta soportada.
        """
        referencia = ServicioService._validar_fecha_referencia(fecha).isoformat()
        sql = (
            "UPDATE servicios SET estado_periodo = " + _ESTADO_PERIODO_SQL
            + " WHERE estado_periodo IS NOT (" + _ESTADO_PERIODO_SQL + ")"
        )
        parametros = (referencia,) * 4

        if conexion is not None:
            if not isinstance(conexion, sqlite3.Connection):
                raise TypeError("conexion debe ser una sqlite3.Connection.")
            if not conexion.in_transaction:
                raise RuntimeError("La conexion externa debe tener una transaccion activa.")
            cursor = conexion.execute(sql, parametros)
            try:
                return cursor.rowcount
            finally:
                cursor.close()

        # Fases: previa al commit (rollback y limpieza; se propaga el error original), commit
        # (confirmacion desconocida: solo se cierra) y posterior (el commit ya se conoce).
        # La senal fuera de banda (hilo actual) comunica al llamador la incertidumbre, el estado del
        # rollback y los recursos sin liberar sin depender de mutar excepciones.
        senal = SenalRecalculo()
        _local.senal = senal
        conn = conectar()
        cursor = None
        fase = "previa"
        try:
            cursor = conn.execute(sql, parametros)
            modificadas = cursor.rowcount
            fase = "commit"
            senal.confirmacion_desconocida = True
            try:
                conn.commit()
            except Exception as error:
                raise ConfirmacionIncierta(
                    "El commit fallo; no se puede asegurar si el recalculo quedo persistido."
                ) from error
            senal.confirmacion_desconocida = False
            fase = "posterior"
            return modificadas
        finally:
            cursor = None  # no retener la conexion mediante trazas de excepciones
            try:
                _liberar_conexion(conn, senal, revertir=(fase == "previa"))
            finally:
                conn = None

    @staticmethod
    def listar(cliente_id):
        ServicioService.actualizar_estados_periodo()
        conn = conectar()
        cur = conn.cursor()
        cur.execute("""
            SELECT
                id, cliente_id, concepto, descripcion, cantidad, importe,
                descuento, activo, (cantidad * importe) - descuento AS total,
                fecha_inicio, fecha_fin, renovable, estado_periodo
            FROM servicios
            WHERE cliente_id=?
            ORDER BY concepto
        """, (cliente_id,))
        datos = cur.fetchall()
        conn.close()
        return datos

    @staticmethod
    def obtener(id_servicio):
        ServicioService.actualizar_estados_periodo()
        conn = conectar()
        cur = conn.cursor()
        cur.execute("""
            SELECT
                id, cliente_id, concepto, descripcion, cantidad, importe,
                descuento, activo, fecha_inicio, fecha_fin, renovable,
                estado_periodo
            FROM servicios
            WHERE id=?
        """, (id_servicio,))
        fila = cur.fetchone()
        conn.close()
        return fila

    @staticmethod
    def listar_solo_lectura(cliente_id, fecha_referencia):
        """Equivalente de solo lectura de listar(cliente_id): mismas 13 columnas, filtro y orden.

        estado_periodo (posicion 12) es la proyeccion de la regla comercial para fecha_referencia,
        no el valor persistido: no confirma persistencia ni vigencia del coordinador. No escribe,
        no confirma, no toca el coordinador y no normaliza nada. La fecha se valida antes de abrir
        SQLite con el mismo criterio que recalcular_estados (date, datetime o texto AAAA-MM-DD).
        Concurrencia: es una lectura SQLite ordinaria; puede fallar con "database is locked" si otro
        escritor retiene un bloqueo incompatible (p. ej. EXCLUSIVE durante su commit en DELETE).
        """
        referencia = ServicioService._validar_fecha_referencia(fecha_referencia).isoformat()
        conn = conectar()
        try:
            return conn.execute("""
                SELECT
                    id, cliente_id, concepto, descripcion, cantidad, importe,
                    descuento, activo, (cantidad * importe) - descuento AS total,
                    fecha_inicio, fecha_fin, renovable,
                    (""" + _ESTADO_PERIODO_SQL + """) AS estado_periodo
                FROM servicios
                WHERE cliente_id=?
                ORDER BY concepto
            """, (referencia, referencia, cliente_id)).fetchall()
        finally:
            conn.close()

    @staticmethod
    def obtener_solo_lectura(id_servicio, fecha_referencia):
        """Equivalente de solo lectura de obtener(id_servicio): mismas 12 columnas.

        Mismo contrato de fecha, proyeccion y concurrencia que listar_solo_lectura.
        """
        referencia = ServicioService._validar_fecha_referencia(fecha_referencia).isoformat()
        conn = conectar()
        try:
            return conn.execute("""
                SELECT
                    id, cliente_id, concepto, descripcion, cantidad, importe,
                    descuento, activo, fecha_inicio, fecha_fin, renovable,
                    (""" + _ESTADO_PERIODO_SQL + """) AS estado_periodo
                FROM servicios
                WHERE id=?
            """, (referencia, referencia, id_servicio)).fetchone()
        finally:
            conn.close()

    @staticmethod
    def guardar(servicio):
        def preparar():
            referencia = date.today()
            inicio = ServicioService._fecha(servicio.fecha_inicio or referencia)
            fin = ServicioService._fecha(servicio.fecha_fin) if str(servicio.fecha_fin or "").strip() else ServicioService.sumar_un_mes(inicio)
            renovable = 1 if servicio.renovable else 0
            if fin < referencia:
                estado = "Vencido" if renovable == 1 else "Finalizado"
            else:
                estado = "Activo"
            return ("""
            INSERT INTO servicios(
                cliente_id, concepto, descripcion, cantidad, importe,
                descuento, activo, fecha_inicio, fecha_fin, renovable,
                estado_periodo
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
        """, (
                servicio.cliente_id, servicio.concepto, servicio.descripcion,
                servicio.cantidad, servicio.importe, servicio.descuento,
                servicio.activo, inicio.isoformat(), fin.isoformat(),
                renovable, estado,
            ))

        return _ejecutar_escritura_servicio(
            "guardar", preparar, lambda cur: cur.lastrowid
        )

    @staticmethod
    def actualizar(servicio):
        def preparar():
            referencia = date.today()
            inicio = ServicioService._fecha(servicio.fecha_inicio or referencia)
            fin = ServicioService._fecha(servicio.fecha_fin) if str(servicio.fecha_fin or "").strip() else ServicioService.sumar_un_mes(inicio)
            if fin < referencia:
                estado = "Vencido" if servicio.renovable else "Finalizado"
            else:
                estado = "Activo"
            return ("""
            UPDATE servicios
            SET concepto=?, descripcion=?, cantidad=?, importe=?, descuento=?,
                activo=?, fecha_inicio=?, fecha_fin=?, renovable=?,
                estado_periodo=?
            WHERE id=?
        """, (
                servicio.concepto, servicio.descripcion, servicio.cantidad,
                servicio.importe, servicio.descuento, servicio.activo,
                inicio.isoformat(), fin.isoformat(), 1 if servicio.renovable else 0,
                estado, servicio.id,
            ))

        _ejecutar_escritura_servicio("actualizar", preparar)

    @staticmethod
    def renovar_periodo(id_servicio):
        resultado = ServicioService.renovar_periodos([id_servicio])
        if not resultado["renovados"]:
            detalle = resultado["errores"][0] if resultado["errores"] else "No se pudo renovar."
            raise ValueError(detalle)
        renovacion = resultado["renovados"][0]
        return renovacion["fecha_inicio_nueva"], renovacion["fecha_fin_nueva"]

    @staticmethod
    def listar_para_renovacion(fecha_referencia=None):
        referencia = ServicioService._fecha(fecha_referencia or date.today())
        fin_mes = ServicioService._fin_de_mes(referencia)
        conn = conectar()
        cur = conn.cursor()
        cur.execute("""
            SELECT
                s.id,
                s.cliente_id,
                COALESCE(NULLIF(c.razon_social, ''), c.nombre) AS cliente,
                s.concepto,
                s.fecha_inicio,
                s.fecha_fin,
                s.importe,
                s.descuento,
                s.estado_periodo,
                (
                    SELECT sr.fecha_renovacion
                    FROM servicio_renovaciones sr
                    WHERE sr.servicio_id=s.id
                    ORDER BY sr.id DESC LIMIT 1
                ) AS ultima_renovacion
            FROM servicios s
            JOIN clientes c ON c.id=s.cliente_id
            WHERE s.activo=1
              AND s.renovable=1
              AND (
                    s.fecha_fin<=?
                    OR (s.fecha_fin>? AND s.fecha_fin<=?)
                    OR EXISTS (
                        SELECT 1 FROM servicio_renovaciones sr_hoy
                        WHERE sr_hoy.servicio_id=s.id
                          AND DATE(sr_hoy.fecha_renovacion)=?
                    )
                  )
            ORDER BY s.fecha_fin, cliente, s.concepto
        """, (
            referencia.isoformat(),
            referencia.isoformat(),
            fin_mes.isoformat(),
            referencia.isoformat(),
        ))
        filas = cur.fetchall()
        conn.close()

        resultado = []
        limite_semana = referencia + timedelta(days=7)
        for fila in filas:
            fin = ServicioService._fecha(fila[5])
            renovado_hoy = bool(fila[9] and str(fila[9])[:10] == referencia.isoformat())
            if renovado_hoy:
                estado = "Renovado"
            elif fin < referencia:
                estado = "Vencido"
            elif fin == referencia:
                estado = "Vence hoy"
            elif fin <= limite_semana:
                estado = "Proximo"
            else:
                estado = "Este mes"
            resultado.append({
                "id": fila[0],
                "cliente_id": fila[1],
                "cliente": fila[2],
                "concepto": fila[3],
                "fecha_inicio": fila[4],
                "fecha_fin": fila[5],
                "importe": float(fila[6] or 0),
                "descuento": float(fila[7] or 0),
                "estado": estado,
            })
        return resultado

    @staticmethod
    def renovar_periodos(servicio_ids):
        if not _adquirir_exclusion_renovaciones():
            raise RenovacionConcurrenteError(
                "Existe otra renovación en ejecución; no se inició una operación nueva."
            )
        try:
            ids = list(dict.fromkeys(int(servicio_id) for servicio_id in servicio_ids))
            bloqueo = _obtener_bloqueo_renovaciones()
            if bloqueo is not None:
                raise RenovacionesBloqueadasError("renovar_periodos", bloqueo)

            resultado = {"renovados": [], "omitidos": 0, "errores": []}
            referencia = date.today()
            conn = None
            cur = None
            fase = "conexion"
            escritura_iniciada = False
            commit_intentado = False
            confirmacion = EstadoConfirmacion.NO_INICIADA
            estado_rollback = EstadoRollback.NO_REALIZADO
            estado_recursos = EstadoRecursos.NO_APLICA
            error_original = None
            traza_original = None
            token_reserva = None
            limpieza = None

            try:
                conn = conectar()
                estado_recursos = EstadoRecursos.NO_VERIFICADOS
                fase = "cursor"
                cur = conn.cursor()
                for servicio_id in ids:
                    fase = "consulta"
                    cur.execute("""
                        SELECT
                            id, cliente_id, concepto, descripcion, cantidad,
                            importe, descuento, activo, fecha_inicio, fecha_fin,
                            renovable
                        FROM servicios WHERE id=?
                    """, (servicio_id,))
                    fila = cur.fetchone()
                    if fila is None:
                        resultado["errores"].append(f"Servicio {servicio_id}: no encontrado.")
                        continue
                    if not fila[7] or not fila[10]:
                        resultado["omitidos"] += 1
                        continue

                    inicio_nuevo = ServicioService._fecha(fila[9])
                    fin_nuevo = ServicioService.sumar_un_mes(inicio_nuevo)
                    estado = "Activo" if fin_nuevo >= referencia else "Vencido"
                    fecha_renovacion = datetime.now().isoformat(timespec="seconds")
                    escritura_iniciada = True
                    fase = "insertar_historial"
                    cur.execute("""
                        INSERT INTO servicio_renovaciones(
                            servicio_id, cliente_id, fecha_renovacion,
                            fecha_inicio_anterior, fecha_fin_anterior,
                            fecha_inicio_nueva, fecha_fin_nueva,
                            concepto, descripcion, cantidad, importe, descuento
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                    """, (
                        fila[0], fila[1], fecha_renovacion, fila[8], fila[9],
                        inicio_nuevo.isoformat(), fin_nuevo.isoformat(), fila[2],
                        fila[3], fila[4], fila[5], fila[6],
                    ))
                    renovacion_id = cur.lastrowid
                    fase = "actualizar_servicio"
                    cur.execute("""
                        UPDATE servicios
                        SET fecha_inicio=?, fecha_fin=?, estado_periodo=?
                        WHERE id=?
                    """, (
                        inicio_nuevo.isoformat(), fin_nuevo.isoformat(),
                        estado, servicio_id,
                    ))
                    resultado["renovados"].append({
                        "renovacion_id": renovacion_id,
                        "servicio_id": servicio_id,
                        "cliente_id": fila[1],
                        "fecha_inicio_nueva": inicio_nuevo.isoformat(),
                        "fecha_fin_nueva": fin_nuevo.isoformat(),
                    })

                fase = "commit"
                commit_intentado = True
                token_reserva = _nueva_reserva_renovaciones()
                _establecer_reserva_renovaciones(
                    token_reserva,
                    fase,
                    EstadoConfirmacion.INCIERTA,
                    estado_rollback,
                    EstadoRecursos.NO_VERIFICADOS,
                    "commit_en_curso",
                )
                conn.commit()
                confirmacion = EstadoConfirmacion.CONFIRMADA
                fase = "cierre"
                _establecer_reserva_renovaciones(
                    token_reserva,
                    fase,
                    confirmacion,
                    estado_rollback,
                    EstadoRecursos.NO_VERIFICADOS,
                    "confirmada_pendiente_de_entrega",
                )
            except BaseException as error:
                error_original = error
                traza_original = error.__traceback__
            finally:
                if conn is not None:
                    revertir = (
                        error_original is not None
                        and escritura_iniciada
                        and not commit_intentado
                    )
                    limpieza = _limpiar_transaccion_renovacion(conn, cur, revertir)
                    estado_rollback = limpieza.rollback
                    estado_recursos = limpieza.recursos
                cur = None
                conn = None

            if error_original is not None:
                if commit_intentado:
                    if confirmacion is not EstadoConfirmacion.CONFIRMADA:
                        confirmacion = EstadoConfirmacion.INCIERTA
                elif escritura_iniciada:
                    confirmacion = (
                        EstadoConfirmacion.REVERTIDA
                        if estado_rollback is EstadoRollback.CONFIRMADO
                        else EstadoConfirmacion.INCIERTA
                    )
                else:
                    confirmacion = EstadoConfirmacion.NO_INICIADA

                necesita_bloqueo = (
                    confirmacion is EstadoConfirmacion.INCIERTA
                    or estado_recursos is EstadoRecursos.NO_VERIFICADOS
                    or (
                        not isinstance(error_original, Exception)
                        and confirmacion is EstadoConfirmacion.CONFIRMADA
                    )
                )
                if necesita_bloqueo:
                    _establecer_bloqueo_renovaciones(
                        "renovar_periodos",
                        fase,
                        confirmacion,
                        estado_rollback,
                        estado_recursos,
                        "resultado_requiere_verificacion",
                        causa=error_original,
                    )
                elif token_reserva is not None:
                    _limpiar_reserva_renovaciones(token_reserva)

                if not isinstance(error_original, Exception):
                    raise error_original.with_traceback(traza_original)

                causa = error_original
                if limpieza is not None and limpieza.interrupcion is not None:
                    causa = limpieza.interrupcion
                    if confirmacion is not EstadoConfirmacion.CONFIRMADA:
                        raise causa from error_original
                    _establecer_bloqueo_renovaciones(
                        "renovar_periodos",
                        fase,
                        confirmacion,
                        estado_rollback,
                        estado_recursos,
                        "interrupcion_tras_confirmacion",
                        causa=causa,
                    )
                    raise causa from error_original

                if confirmacion is EstadoConfirmacion.INCIERTA:
                    error = RenovacionInciertaError(
                        "La renovación tiene confirmación incierta; no vuelva a ejecutarla.",
                        operacion="renovar_periodos",
                        fase=fase,
                        confirmacion=confirmacion,
                        rollback=estado_rollback,
                        recursos=estado_recursos,
                        causa_original=error_original,
                    )
                    raise error from error_original

                if confirmacion is EstadoConfirmacion.CONFIRMADA:
                    error = RenovacionConfirmadaNoEntregadaError(
                        "La renovación se confirmó, pero su resultado no pudo entregarse; "
                        "no vuelva a ejecutarla.",
                        operacion="renovar_periodos",
                        fase=fase,
                        confirmacion=confirmacion,
                        rollback=estado_rollback,
                        recursos=estado_recursos,
                        causa_original=error_original,
                        resultado_legado=resultado,
                    )
                    raise error from error_original

                if estado_recursos is EstadoRecursos.NO_VERIFICADOS:
                    error = ErrorTransaccionalRenovacion(
                        "No se verificó la liberación de recursos de la renovación.",
                        operacion="renovar_periodos",
                        fase=fase,
                        confirmacion=confirmacion,
                        rollback=estado_rollback,
                        recursos=estado_recursos,
                        causa_original=error_original,
                    )
                    raise error from error_original

                if limpieza is not None and limpieza.interrupcion is not None:
                    raise limpieza.interrupcion from error_original
                raise error_original.with_traceback(traza_original)

            if limpieza is not None and limpieza.interrupcion is not None:
                _establecer_bloqueo_renovaciones(
                    "renovar_periodos",
                    "cierre",
                    confirmacion,
                    estado_rollback,
                    estado_recursos,
                    "interrupcion_tras_confirmacion",
                    causa=limpieza.interrupcion,
                )
                raise limpieza.interrupcion

            if estado_recursos is EstadoRecursos.NO_VERIFICADOS:
                causa = (
                    limpieza.error
                    if limpieza is not None and limpieza.error is not None
                    else RuntimeError("No se pudo verificar el cierre de la conexión.")
                )
                _establecer_bloqueo_renovaciones(
                    "renovar_periodos",
                    "cierre",
                    confirmacion,
                    estado_rollback,
                    estado_recursos,
                    "recursos_no_verificados",
                    causa=causa,
                )
                error = RenovacionConfirmadaRecursosError(
                    "La renovación se confirmó, pero no se verificó el cierre de la conexión; "
                    "no vuelva a ejecutarla.",
                    operacion="renovar_periodos",
                    fase="cierre",
                    confirmacion=confirmacion,
                    rollback=estado_rollback,
                    recursos=estado_recursos,
                    causa_original=causa,
                    resultado_legado=resultado,
                )
                raise error from causa

            if token_reserva is not None:
                _limpiar_reserva_renovaciones(token_reserva)
            return resultado
        finally:
            _liberar_exclusion_renovaciones()

    @staticmethod
    def _fin_de_mes(fecha):
        ultimo_dia = calendar.monthrange(fecha.year, fecha.month)[1]
        return fecha.replace(day=ultimo_dia)

    @staticmethod
    def eliminar(id_servicio):
        _ejecutar_escritura_servicio(
            "eliminar",
            lambda: ("DELETE FROM servicios WHERE id=?", (id_servicio,)),
        )

    @staticmethod
    def total_cliente(cliente_id, fecha_referencia=None):
        referencia = ServicioService._fecha(fecha_referencia or date.today()).isoformat()
        conn = conectar()
        cur = conn.cursor()
        cur.execute("""
            SELECT IFNULL(SUM((cantidad * importe) - descuento), 0)
            FROM servicios
            WHERE cliente_id=? AND activo=1
              AND fecha_inicio<=? AND fecha_fin>=?
        """, (cliente_id, referencia, referencia))
        total = cur.fetchone()[0]
        conn.close()
        return total

    @staticmethod
    def _fecha(valor):
        if isinstance(valor, datetime):
            return valor.date()
        if isinstance(valor, date):
            return valor
        return datetime.strptime(str(valor), "%Y-%m-%d").date()
