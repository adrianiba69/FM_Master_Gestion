import json
import threading
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from database import conectar
from models.resumen import Resumen, ResumenConcepto
from services import operaciones_comerciales as _oc
from services.emisor_service import EmisorService
from services.servicio_service import (
    EstadoConfirmacion,
    EstadoRecursos,
    EstadoRollback,
    _limpiar_transaccion_renovacion,
)


class ErrorTransaccionalResumen(RuntimeError):
    """Resultado transaccional no ordinario de una operación de resúmenes."""

    def __init__(
        self, mensaje, *, operacion, fase, confirmacion, rollback, recursos,
        causa_original=None, resumen_ids_confirmados=(),
        resumen_ids_candidatos=(), resultado_legado=None, operacion_id=None,
    ):
        super().__init__(mensaje)
        self.operacion = operacion
        self.operacion_id = operacion_id
        self.fase = fase
        self.estado_confirmacion = confirmacion
        self.estado_rollback = rollback
        self.estado_recursos = recursos
        self.causa_original = causa_original
        self.resumen_ids_confirmados = tuple(resumen_ids_confirmados)
        self.resumen_ids_candidatos = tuple(resumen_ids_candidatos)
        self.resultado_legado = resultado_legado


class ResumenInciertoError(ErrorTransaccionalResumen):
    """No puede afirmarse que la operación se haya confirmado ni revertido."""


class ResumenConfirmadoRecursosError(ErrorTransaccionalResumen):
    """La operación se confirmó, pero no se verificó la liberación de recursos."""


class ResumenConfirmadoNoEntregadoError(ErrorTransaccionalResumen):
    """La operación se confirmó, pero su resultado no pudo entregarse completo."""


class ResumenesBloqueadosError(ErrorTransaccionalResumen):
    """No se inicia otra operación de resúmenes mientras exista una sin resolver."""

    def __init__(self, operacion, bloqueo):
        self.operacion_bloqueante = bloqueo.operacion
        self.motivo_bloqueo = bloqueo.motivo
        super().__init__(
            "Las operaciones de resúmenes están bloqueadas por una operación que "
            "requiere verificación.",
            operacion=operacion,
            fase="preconexion",
            confirmacion=bloqueo.confirmacion,
            rollback=bloqueo.rollback,
            recursos=bloqueo.recursos,
        )


class ResumenConcurrenteError(RuntimeError):
    """Hay otra operación de resúmenes en curso; no se inició una nueva."""


class PersistenciaNoDisponibleError(RuntimeError):
    """Se pidió el protocolo persistente y no puede utilizarse; no se escribió nada."""


class IntencionRecuperadaError(RuntimeError):
    """El operacion_id ya existe: una intención recuperada nunca se ejecuta de nuevo."""

    def __init__(self, operacion):
        super().__init__(
            f"La operación {operacion.operacion_id} ya existe ({operacion.estado}); no se ejecutó."
        )
        self.operacion = operacion
        self.estado = operacion.estado


class OrigenCompensacionError(ValueError):
    """El origen de una compensación no es una generación confirmada que contenga el resumen."""


@dataclass(frozen=True)
class PersistenciaOperacion:
    """Solicitud explícita del protocolo persistente (T0/T1) de operaciones comerciales.

    El consumidor genera y conserva ``operacion_id`` antes de invocar el servicio. Sin este
    objeto las operaciones conservan su ruta histórica. ``origen_operacion_id`` solo se admite en
    ``eliminar_generacion`` (compensación) y ``contexto`` es el contexto canónico del llamador
    (por ejemplo, el cierre mensual).
    """

    operacion_id: str
    contexto: object = None
    origen_operacion_id: object = None

    def __post_init__(self):
        _oc.validar_operacion_id(self.operacion_id)
        if self.origen_operacion_id is not None:
            _oc.validar_operacion_id(self.origen_operacion_id)
        _oc.representacion_canonica(self.contexto)


@dataclass(frozen=True)
class _Protocolo:
    operacion_id: str
    tipo: str
    parametros: dict
    contexto: object
    origen_operacion_id: object
    compensacion: bool

    def validar(self):
        _oc.validar_tipo(self.tipo)
        _oc.representacion_canonica(self.parametros)
        if self.origen_operacion_id is not None and not self.compensacion:
            raise ValueError("origen_operacion_id solo corresponde a eliminar_generacion.")
        if self.compensacion and self.origen_operacion_id is None:
            raise OrigenCompensacionError(
                "La compensación persistente exige el origen_operacion_id de su generación."
            )

    @property
    def identidad(self):
        return dict(
            tipo=self.tipo, parametros=self.parametros,
            origen_operacion_id=self.origen_operacion_id, contexto=self.contexto,
        )


def _protocolo(persistencia, tipo, parametros, compensacion=False):
    """``parametros`` es un callable: la ruta histórica no construye nada del protocolo."""
    if persistencia is None:
        return None
    if not isinstance(persistencia, PersistenciaOperacion):
        raise TypeError("persistencia debe ser una PersistenciaOperacion.")
    return _Protocolo(
        persistencia.operacion_id, tipo, parametros(), persistencia.contexto,
        persistencia.origen_operacion_id, compensacion,
    )


def _fecha_efectiva(fecha):
    fecha_emision = fecha or date.today()
    if isinstance(fecha_emision, str):
        fecha_emision = datetime.strptime(fecha_emision, "%Y-%m-%d").date()
    return fecha_emision


@dataclass(frozen=True)
class _BloqueoResumenes:
    operacion: str
    fase: str
    confirmacion: EstadoConfirmacion
    rollback: EstadoRollback
    recursos: EstadoRecursos
    motivo: str


_ejecucion_resumenes_lock = threading.Lock()
_bloqueo_resumenes_lock = threading.Lock()
_bloqueo_resumenes = None
_SIN_COMMIT = object()


def _obtener_bloqueo_resumenes():
    with _bloqueo_resumenes_lock:
        return _bloqueo_resumenes


def _establecer_bloqueo_resumenes(
    operacion, fase, confirmacion, rollback, recursos, motivo,
):
    """Conserva el primer motivo definitivo; ninguna operación posterior lo reemplaza."""
    global _bloqueo_resumenes
    with _bloqueo_resumenes_lock:
        if _bloqueo_resumenes is None:
            _bloqueo_resumenes = _BloqueoResumenes(
                operacion, fase, confirmacion, rollback, recursos, motivo
            )
        return _bloqueo_resumenes


def _anotar_ids(excepcion, confirmados, candidatos):
    try:
        excepcion.resumen_ids_confirmados = tuple(confirmados)
        excepcion.resumen_ids_candidatos = tuple(candidatos)
    except Exception:
        pass
    return excepcion


def _ejecutar_operacion_resumenes(operacion, trabajo, entregar, protocolo=None):
    """Ejecuta una operación comercial con reserva común no bloqueante.

    `trabajo(cursor, candidatos, contexto)` escribe sin confirmar y devuelve
    `_SIN_COMMIT` si no hay nada que confirmar. `entregar(ids)` lee el resultado
    únicamente después del commit y con los recursos ya liberados.

    Con `protocolo` (solicitud explícita) se agregan T0 (intención, commit propio) y la
    confirmación persistente dentro de la transacción comercial T1.
    """
    if not _ejecucion_resumenes_lock.acquire(blocking=False):
        raise ResumenConcurrenteError(
            "Existe otra operación de resúmenes en curso; la nueva solicitud no se ejecutó."
        )
    estado = _EstadoEjecucion()
    try:
        bloqueo = _obtener_bloqueo_resumenes()
        if bloqueo is not None:
            raise ResumenesBloqueadosError(operacion, bloqueo)
        if protocolo is not None:
            protocolo.validar()
        return _ejecutar_reservado(operacion, trabajo, entregar, estado, protocolo)
    except BaseException as propagada:
        _bloquear_por_interrupcion(operacion, estado, propagada)
        raise
    finally:
        _ejecucion_resumenes_lock.release()


class _EstadoEjecucion:
    """Estado mínimo visible desde la protección exterior; no retiene conexiones ni excepciones.

    Limitación: una interrupción asincrónica entre el retorno de `acquire`/`conectar()` y la
    asignación siguiente, o dentro de la propia protección exterior, no puede controlarse
    desde Python; no se promete atomicidad frente a interrupciones arbitrarias.
    """

    __slots__ = (
        "candidatos", "conexion_abierta", "commit_intentado", "confirmados",
        "limpieza_terminada", "rollback", "recursos", "habilitacion",
    )

    def __init__(self):
        self.candidatos = []
        self.conexion_abierta = False
        self.commit_intentado = False
        self.confirmados = None
        self.limpieza_terminada = False
        self.rollback = EstadoRollback.NO_REALIZADO
        self.recursos = EstadoRecursos.NO_APLICA
        self.habilitacion = None


def _bloquear_por_interrupcion(operacion, estado, propagada):
    """Bloquea ante una propagación que deja la operación sin resolver; no altera la excepción."""
    if estado.confirmados is not None:
        confirmacion = EstadoConfirmacion.CONFIRMADA
        fase, motivo = "interrupcion", "interrupción posterior a la confirmación"
    elif estado.commit_intentado:
        confirmacion = EstadoConfirmacion.INCIERTA
        fase, motivo = "commit", "interrupción durante o después del commit"
    elif estado.conexion_abierta and not estado.limpieza_terminada:
        confirmacion = EstadoConfirmacion.INCIERTA
        fase, motivo = "liberacion", "interrupción antes de verificar la limpieza"
    else:
        return
    _establecer_bloqueo_resumenes(
        operacion, fase, confirmacion, estado.rollback, estado.recursos, motivo
    )
    if not isinstance(propagada, Exception) and not hasattr(
        propagada, "resumen_ids_confirmados"
    ):
        _anotar_ids(propagada, estado.confirmados or (), estado.candidatos)


def _tabla_operaciones_existe(conn):
    cursor = conn.cursor()
    try:
        cursor.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (_oc.TABLA_OPERACIONES,),
        )
        return cursor.fetchone() is not None
    finally:
        cursor.close()


def _validar_origen_compensacion(conn, protocolo):
    """La compensación solo se vincula con una generación confirmada que contenga el resumen."""
    origen = (
        None if protocolo.origen_operacion_id is None
        else _oc.consultar_operacion(conn, protocolo.origen_operacion_id)
    )
    resumen_id = protocolo.parametros["resumen_id"]
    if (
        origen is None
        or not origen.confirmada
        or origen.tipo not in (_oc.TIPO_RESUMEN_PENDIENTE, _oc.TIPO_RESUMEN_RENOVACIONES)
        or resumen_id not in origen.confirmados
    ):
        raise OrigenCompensacionError(
            "El origen no es una generación confirmada que contenga el resumen a compensar."
        )
    return origen


def _validar_compensacion_t1(conn, protocolo):
    """Verificación dentro de T1, antes de toda escritura comercial.

    Repite la validación del origen, descarta compensaciones previas o pendientes del mismo
    resumen y contrasta el resumen actual con la evidencia persistida de su generación.
    """
    origen = _validar_origen_compensacion(conn, protocolo)
    resumen_id = protocolo.parametros["resumen_id"]
    # _listar es de solo lectura; el módulo común no ofrece un listado público de confirmadas.
    for previa in _oc._listar(
        conn, "estado IN ('INTENCION', 'CONFIRMADA')", _oc.TIPO_RESUMEN_COMPENSACION
    ):
        if previa.operacion_id == protocolo.operacion_id:
            continue
        if json.loads(previa.parametros_json).get("resumen_id") != resumen_id:
            continue
        if previa.estado == _oc.ESTADO_INTENCION:
            raise OrigenCompensacionError(
                "Existe una compensación pendiente del mismo resumen; no se inicia otra."
            )
        if previa.origen_operacion_id == origen.operacion_id:
            raise OrigenCompensacionError(
                "El resumen ya fue compensado para este origen."
            )
    evidencia = next(
        (r for r in (origen.resultado or {}).get("resumenes", ()) if r.get("id") == resumen_id),
        None,
    )
    cursor = conn.cursor()
    try:
        cursor.execute(
            "SELECT numero, cliente_id, fecha, total FROM resumenes WHERE id=?", (resumen_id,)
        )
        actual = cursor.fetchone()
    finally:
        cursor.close()
    if evidencia is None:
        raise OrigenCompensacionError("El origen no conserva la evidencia del resumen.")
    if actual is None:
        raise OrigenCompensacionError("El resumen a compensar no existe.")
    fecha = evidencia.get("fecha_emision") or json.loads(origen.parametros_json).get("fecha_emision")
    esperado = (evidencia.get("numero"), evidencia.get("cliente_id"), fecha, evidencia.get("total"))
    if tuple(actual) != esperado:
        raise OrigenCompensacionError(
            "El resumen actual contradice la evidencia persistida de su generación."
        )


def _registrar_intencion_t0(conn, protocolo):
    if not _tabla_operaciones_existe(conn):
        raise PersistenciaNoDisponibleError(
            "El protocolo persistente fue solicitado, pero la tabla de operaciones comerciales "
            "no existe; no se realizó ninguna escritura."
        )
    if protocolo.compensacion:
        _validar_origen_compensacion(conn, protocolo)
    intencion = _oc.registrar_intencion(
        conn, operacion_id=protocolo.operacion_id, **protocolo.identidad
    )
    if not intencion.creada:
        raise IntencionRecuperadaError(intencion.operacion)
    return intencion


@dataclass(frozen=True)
class _ResultadoReversion:
    """Registro persistente de REVERTIDA, separado del rollback comercial ya verificado.

    ``registrada``: el commit del registro terminó sin excepción (B). ``incierta``: el commit
    lanzó una excepción, de modo que la fila puede estar en INTENCION o en REVERTIDA (C).
    ``recursos``: estado de la conexión propia del registro (D si no están liberados).
    ``error``: excepción que impidió un registro limpio, si la hubo.
    """

    intentado: bool
    commit_lanzo: bool
    error: object
    recursos: EstadoRecursos

    @property
    def registrada(self):
        return self.intentado and not self.commit_lanzo

    @property
    def incierta(self):
        return self.commit_lanzo

    @property
    def limpia(self):
        return self.registrada and self.error is None


def _registrar_reversion(protocolo, habilitacion):
    """Registra REVERTIDA (conexión y commit propios, sin reintentos) tras un rollback verificado.

    Si el commit lanza una excepción no se ejecuta rollback ni se repite: el estado de la fila
    queda incierto. El cierre defectuoso tras un commit sin excepción deja la reversión
    registrada, con recursos no verificados.
    """
    conn = None
    intentado = False
    fallo = None
    commit_lanzo = False
    try:
        conn = conectar()
        _oc.registrar_rollback_verificado(
            conn, protocolo.operacion_id, habilitacion=habilitacion, **protocolo.identidad
        )
        intentado = True
        try:
            conn.commit()
        except BaseException:
            commit_lanzo = True
            raise
    except BaseException as excepcion:
        fallo = excepcion
    recursos = EstadoRecursos.NO_APLICA
    if conn is not None:
        limpieza = _limpiar_transaccion_renovacion(conn, None, not intentado)
        recursos = limpieza.recursos
        if fallo is None and limpieza.interrupcion is not None:
            fallo = limpieza.interrupcion
        elif fallo is None and recursos is not EstadoRecursos.LIBERADOS:
            fallo = RuntimeError("Recursos de la reversión no verificados.")
    return _ResultadoReversion(intentado, commit_lanzo, fallo, recursos)


def _ejecutar_reservado(operacion, trabajo, entregar, estado, protocolo=None):
    try:
        return _ejecutar_reservado_interno(operacion, trabajo, entregar, estado, protocolo)
    finally:
        if estado.habilitacion is not None:
            _oc.invalidar_habilitacion(estado.habilitacion)


def _ejecutar_reservado_interno(operacion, trabajo, entregar, estado, protocolo):
    conn = cursor = None
    candidatos = estado.candidatos
    contexto = {}
    commit_intentado = False
    fase_commit = "commit"
    t0_confirmada = False
    t1_iniciada = False
    error = None
    producto = _SIN_COMMIT
    try:
        conn = conectar()
        estado.conexion_abierta = True
        estado.recursos = EstadoRecursos.NO_VERIFICADOS
        if protocolo is not None:
            intencion = _registrar_intencion_t0(conn, protocolo)
            estado.habilitacion = intencion.habilitacion
            commit_intentado = estado.commit_intentado = True
            fase_commit = "intencion"
            conn.commit()
            commit_intentado = estado.commit_intentado = False
            fase_commit = "commit"
            t0_confirmada = True
        cursor = conn.cursor()
        if protocolo is not None:
            # T1 comienza aquí: elegibilidad, selección, numeración y escrituras ocurren con la
            # transacción ya activa. No sustituye la exclusión global entre servicios y procesos.
            cursor.execute("BEGIN IMMEDIATE")
            t1_iniciada = True
            _oc.verificar_elegibilidad_ejecucion(conn, intencion, **protocolo.identidad)
            if protocolo.compensacion:
                _validar_compensacion_t1(conn, protocolo)
        producto = trabajo(cursor, candidatos, contexto)
        if protocolo is not None:
            resultado = {"operacion": operacion, "vacio": not candidatos}
            resultado.update(contexto.get("resultado_persistente") or {})
            _oc.confirmar_operacion(
                conn, protocolo.operacion_id, habilitacion=intencion.habilitacion,
                resultado=resultado, confirmados=list(candidatos), **protocolo.identidad,
            )
        if producto is not _SIN_COMMIT or protocolo is not None:
            commit_intentado = True
            estado.commit_intentado = True
            conn.commit()
            estado.confirmados = tuple(candidatos)
    except BaseException as excepcion:
        error = excepcion

    limpieza = None
    if conn is not None:
        limpieza = _limpiar_transaccion_renovacion(conn, cursor, not commit_intentado)
    rollback = limpieza.rollback if limpieza else EstadoRollback.NO_REALIZADO
    recursos = limpieza.recursos if limpieza else EstadoRecursos.NO_APLICA
    interrupcion = limpieza.interrupcion if limpieza else None
    liberado = limpieza is None or recursos is EstadoRecursos.LIBERADOS
    estado.rollback = rollback
    estado.recursos = recursos
    estado.limpieza_terminada = True
    parcial = contexto.get("resultado_parcial")

    def bloquear(fase, confirmacion, motivo):
        _establecer_bloqueo_resumenes(
            operacion, fase, confirmacion, rollback, recursos, motivo
        )

    def prioritaria():
        if interrupcion is not None:
            return interrupcion
        if error is not None and not isinstance(error, Exception):
            return error
        return None

    def error_tipado(tipo, mensaje, fase, confirmacion, confirmados):
        return tipo(
            mensaje,
            operacion=operacion,
            fase=fase,
            confirmacion=confirmacion,
            rollback=rollback,
            recursos=recursos,
            causa_original=error,
            resumen_ids_confirmados=confirmados,
            resumen_ids_candidatos=candidatos,
            resultado_legado=parcial,
            operacion_id=None if protocolo is None else protocolo.operacion_id,
        )

    if not commit_intentado:
        limpio = liberado and (limpieza is None or rollback is EstadoRollback.CONFIRMADO)
        if protocolo is not None and t0_confirmada:
            # La intención quedó confirmada sin escritura comercial: solo un rollback verificado
            # permite registrarla como REVERTIDA; en cualquier otro caso queda pendiente y bloquea.
            if limpio and not t1_iniciada:
                # T1 no llegó a comenzar: no hubo transacción comercial que revertir, de modo que
                # no se presenta como rollback comercial verificado ni se registra REVERTIDA.
                bloquear(
                    "inicio_t1", EstadoConfirmacion.NO_INICIADA,
                    "intención confirmada; la transacción comercial T1 no pudo iniciarse",
                )
                if interrupcion is not None:
                    raise _anotar_ids(interrupcion, (), candidatos)
                if not isinstance(error, Exception):
                    raise _anotar_ids(error, (), candidatos)
                raise error_tipado(
                    ErrorTransaccionalResumen,
                    "La transacción comercial no pudo iniciarse; la intención quedó pendiente.",
                    "inicio_t1", EstadoConfirmacion.NO_INICIADA, (),
                ) from error
            if limpio and interrupcion is None and isinstance(error, Exception):
                reversion = _registrar_reversion(protocolo, estado.habilitacion)
                if reversion.limpia:
                    raise error
                fallo = reversion.error
                if reversion.registrada:
                    fase, motivo = (
                        "reversion_recursos",
                        "reversión registrada; recursos de su conexión no verificados",
                    )
                elif reversion.incierta:
                    fase, motivo = (
                        "reversion_incierta",
                        "rollback comercial verificado; el commit del registro de reversión "
                        "tuvo un resultado incierto",
                    )
                else:
                    fase, motivo = (
                        "intencion",
                        "rollback comercial verificado; la reversión persistente no quedó registrada",
                    )
                bloquear(fase, EstadoConfirmacion.REVERTIDA, motivo)
                if not isinstance(fallo, Exception):
                    raise _anotar_ids(fallo, (), candidatos)
                raise error_tipado(
                    ErrorTransaccionalResumen,
                    "El rollback comercial se verificó, pero el registro de la reversión "
                    "no quedó resuelto; la intención permanece bloqueada.",
                    fase, EstadoConfirmacion.REVERTIDA, (),
                ) from fallo
            if limpio:
                bloquear(
                    "intencion", EstadoConfirmacion.REVERTIDA,
                    "intención pendiente tras una interrupción",
                )
        if limpio and interrupcion is None:
            if error is not None:
                raise error
            return None
        if limpio:
            raise _anotar_ids(interrupcion, (), candidatos)
        confirmacion = (
            EstadoConfirmacion.REVERTIDA
            if rollback is EstadoRollback.CONFIRMADO
            else EstadoConfirmacion.INCIERTA
        )
        bloquear("rollback", confirmacion, "rollback o recursos no verificados")
        urgente = prioritaria()
        if urgente is not None:
            raise _anotar_ids(urgente, (), candidatos)
        tipo = (
            ResumenInciertoError
            if confirmacion is EstadoConfirmacion.INCIERTA
            else ErrorTransaccionalResumen
        )
        raise error_tipado(
            tipo,
            "No se pudo verificar la liberación de los recursos de la operación.",
            "liberacion", confirmacion, (),
        ) from error

    if error is not None:
        bloquear(fase_commit, EstadoConfirmacion.INCIERTA, "commit con resultado incierto")
        if not isinstance(error, Exception):
            raise _anotar_ids(error, (), candidatos)
        raise error_tipado(
            ResumenInciertoError,
            "No se pudo determinar si la operación quedó confirmada. No la repita.",
            fase_commit, EstadoConfirmacion.INCIERTA, (),
        ) from error

    confirmados = estado.confirmados
    if not liberado or interrupcion is not None:
        bloquear(
            "liberacion", EstadoConfirmacion.CONFIRMADA,
            "operación confirmada con recursos no verificados o interrumpidos",
        )
        if interrupcion is not None:
            raise _anotar_ids(interrupcion, confirmados, candidatos)
        raise error_tipado(
            ResumenConfirmadoRecursosError,
            "La operación quedó confirmada, pero no se pudo verificar la "
            "liberación de los recursos.",
            "liberacion", EstadoConfirmacion.CONFIRMADA, confirmados,
        )

    try:
        return entregar(confirmados, contexto)
    except BaseException as fallo:
        bloquear(
            "entrega", EstadoConfirmacion.CONFIRMADA,
            "operación confirmada cuyo resultado no pudo entregarse",
        )
        parcial = contexto.get("resultado_parcial")
        if not isinstance(fallo, Exception):
            raise _anotar_ids(fallo, confirmados, candidatos)
        error = fallo
        raise error_tipado(
            ResumenConfirmadoNoEntregadoError,
            "La operación quedó confirmada, pero no pudo entregarse completamente.",
            "entrega", EstadoConfirmacion.CONFIRMADA, confirmados,
        ) from fallo


class ResumenService:

    @staticmethod
    def proximo_numero():
        conn = conectar()
        cur = conn.cursor()
        cur.execute("SELECT COALESCE(MAX(numero), 0) + 1 FROM resumenes")
        numero = cur.fetchone()[0]
        conn.close()
        return numero

    @staticmethod
    def calcular_vencimiento(cliente, fecha_emision=None):
        emision = fecha_emision or date.today()
        valor_vencimiento = 1
        if isinstance(cliente, (tuple, list)):
            for indice in (16, 12):
                if indice < len(cliente) and cliente[indice] not in (None, ""):
                    valor_vencimiento = cliente[indice]
                    break
        elif isinstance(cliente, dict):
            valor_vencimiento = cliente.get("vencimiento", 1)
        else:
            valor_vencimiento = getattr(cliente, "vencimiento", 1)

        try:
            dia = int(valor_vencimiento or 1)
        except (TypeError, ValueError):
            dia = 1
        dia = max(1, min(dia, 28))

        if dia >= emision.day:
            return emision.replace(day=dia)

        if emision.month == 12:
            return emision.replace(year=emision.year + 1, month=1, day=dia)
        return emision.replace(month=emision.month + 1, day=dia)

    @staticmethod
    def _resolver_datos_fiscales_cliente(cur, cliente_id):
        cur.execute(
            "SELECT monotributo_facturacion, modalidad_comprobante, emisor_habitual FROM clientes WHERE id=?",
            (cliente_id,),
        )
        fila = cur.fetchone()
        referencia_emisor = (fila[0] or "").strip() if fila else ""
        modalidad = (fila[1] or "").strip() if fila else ""
        emisor_habitual = (fila[2] or "").strip() if fila else ""

        modalidad_normalizada = " ".join(modalidad.lower().split())
        if (not referencia_emisor or referencia_emisor == "No aplica") and modalidad_normalizada == "solo resumen":
            # Regla comercial explícita para Solo Resumen: usar emisor habitual del cliente;
            # si no está definido, usar FM Master 98.3.
            referencia_emisor = emisor_habitual or "FM Master 98.3"

        if not referencia_emisor or referencia_emisor == "No aplica":
            return None, None, None

        emisor = None
        if referencia_emisor.startswith("EMISOR:"):
            try:
                emisor_id = int(referencia_emisor.split(":", 1)[1])
            except (TypeError, ValueError):
                emisor_id = None
            if emisor_id is not None:
                cur.execute(
                    "SELECT id, tipo_factura, punto_venta FROM emisores_fiscales WHERE id=?",
                    (emisor_id,),
                )
                emisor = cur.fetchone()
        elif referencia_emisor in ("Monotributo 1", "Monotributo 2"):
            indice = 0 if referencia_emisor.endswith("1") else 1
            cur.execute(
                "SELECT id, tipo_factura, punto_venta FROM emisores_fiscales WHERE activo=1 ORDER BY id"
            )
            emisores = cur.fetchall()
            if len(emisores) > indice:
                emisor = emisores[indice]
        else:
            cur.execute(
                """
                SELECT id, tipo_factura, punto_venta
                FROM emisores_fiscales
                WHERE
                    REPLACE(REPLACE(LOWER(COALESCE(nombre_fantasia, '')), '.', ''), ' ', '')
                    = REPLACE(REPLACE(LOWER(?), '.', ''), ' ', '')
                    OR
                    REPLACE(REPLACE(LOWER(COALESCE(razon_social, '')), '.', ''), ' ', '')
                    = REPLACE(REPLACE(LOWER(?), '.', ''), ' ', '')
                ORDER BY activo DESC, id
                LIMIT 1
                """,
                (referencia_emisor, referencia_emisor),
            )
            emisor = cur.fetchone()

        if emisor is None:
            return None, None, None

        return emisor[0], emisor[1] or None, emisor[2] or None

    @staticmethod
    def _insertar_resumen(cur, numero, cliente_id, fecha_emision, vencimiento, total):
        emisor_fiscal_id, tipo_factura, punto_venta = ResumenService._resolver_datos_fiscales_cliente(
            cur,
            cliente_id,
        )
        cur.execute(
            """
            INSERT INTO resumenes(
                numero, cliente_id, emisor_fiscal_id, fecha, fecha_vencimiento,
                tipo_factura, punto_venta, total, saldo, estado,
                estado_facturacion, fecha_creacion
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                numero,
                cliente_id,
                emisor_fiscal_id,
                fecha_emision.isoformat(),
                vencimiento.isoformat(),
                tipo_factura,
                punto_venta,
                total,
                total,
                "Pendiente",
                "Pendiente",
                datetime.now().isoformat(timespec="seconds"),
            ),
        )
        return cur.lastrowid

    @staticmethod
    def generar_desde_servicios(cliente_id, fecha=None, fecha_vencimiento=None):
        fecha_emision = fecha or date.today()
        if isinstance(fecha_emision, str):
            fecha_emision = datetime.strptime(fecha_emision, "%Y-%m-%d").date()

        conn = conectar()
        cur = conn.cursor()

        try:
            cur.execute("""
                SELECT
                    id, codigo,
                    COALESCE(NULLIF(razon_social, ''), nombre),
                    nombre_comercial, responsable, direccion, localidad,
                    telefono, whatsapp, email, cuit, iva, vencimiento,
                    estado, observaciones, fecha_alta, fecha_modificacion
                FROM clientes
                WHERE id=?
            """, (cliente_id,))
            cliente = cur.fetchone()
            if cliente is None:
                raise ValueError("No se encontro el cliente seleccionado.")

            cur.execute("""
                SELECT
                    s.id, s.concepto, s.descripcion, s.cantidad, s.importe,
                    s.descuento, s.fecha_inicio, s.fecha_fin
                FROM servicios s
                WHERE s.cliente_id=? AND s.activo=1
                  AND s.fecha_inicio<=?
                  AND s.fecha_fin>=?
                ORDER BY s.concepto, s.id
            """, (
                cliente_id,
                fecha_emision.isoformat(),
                fecha_emision.isoformat(),
            ))
            servicios = cur.fetchall()
            if not servicios:
                raise ValueError(
                    "El cliente no tiene servicios activos vigentes para el periodo seleccionado."
                )

            vencimiento = fecha_vencimiento
            if vencimiento is None:
                vencimiento = ResumenService.calcular_vencimiento(cliente, fecha_emision)
            if isinstance(vencimiento, str):
                vencimiento = datetime.strptime(vencimiento, "%Y-%m-%d").date()

            cur.execute("SELECT COALESCE(MAX(numero), 0) + 1 FROM resumenes")
            numero = cur.fetchone()[0]
            total = sum(
                (float(servicio[3] or 0) * float(servicio[4] or 0))
                - float(servicio[5] or 0)
                for servicio in servicios
            )

            resumen_id = ResumenService._insertar_resumen(
                cur,
                numero,
                cliente_id,
                fecha_emision,
                vencimiento,
                total,
            )

            for servicio in servicios:
                cantidad = float(servicio[3] or 0)
                importe = float(servicio[4] or 0)
                descuento = float(servicio[5] or 0)
                subtotal = (cantidad * importe) - descuento
                cur.execute("""
                    INSERT INTO resumen_conceptos(
                        resumen_id, servicio_id, concepto, descripcion,
                        cantidad, importe, descuento, total,
                        fecha_inicio, fecha_fin
                    ) VALUES(?,?,?,?,?,?,?,?,?,?)
                """, (
                    resumen_id, servicio[0], servicio[1], servicio[2],
                    cantidad, importe, descuento, subtotal,
                    servicio[6], servicio[7],
                ))

            conn.commit()
            return ResumenService.obtener(resumen_id)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def listar_pendientes(fecha_referencia=None):
        referencia = fecha_referencia or date.today()
        if isinstance(referencia, str):
            referencia = datetime.strptime(referencia, "%Y-%m-%d").date()

        conn = conectar()
        cur = conn.cursor()
        cur.execute("""
            SELECT
                s.id,
                s.cliente_id,
                COALESCE(NULLIF(c.razon_social, ''), c.nombre),
                s.concepto,
                s.descripcion,
                s.cantidad,
                s.importe,
                s.descuento,
                s.fecha_inicio,
                s.fecha_fin
            FROM servicios s
            JOIN clientes c ON c.id=s.cliente_id
            WHERE s.activo=1
              AND s.fecha_fin<=?
              AND NOT EXISTS (
                  SELECT 1 FROM resumen_conceptos rc
                  WHERE rc.servicio_id=s.id
                    AND rc.fecha_inicio=s.fecha_inicio
                    AND rc.fecha_fin=s.fecha_fin
              )
            ORDER BY c.razon_social, s.fecha_fin, s.concepto
        """, (referencia.isoformat(),))
        filas = cur.fetchall()
        conn.close()

        agrupados = {}
        for fila in filas:
            cliente_id = fila[1]
            grupo = agrupados.setdefault(cliente_id, {
                "cliente_id": cliente_id,
                "cliente": fila[2],
                "servicios": [],
                "fecha_inicio": fila[8],
                "fecha_fin": fila[9],
                "total": 0.0,
            })
            subtotal = (
                float(fila[5] or 0) * float(fila[6] or 0)
                - float(fila[7] or 0)
            )
            grupo["servicios"].append({
                "id": fila[0],
                "concepto": fila[3],
                "fecha_inicio": fila[8],
                "fecha_fin": fila[9],
                "total": subtotal,
            })
            grupo["fecha_inicio"] = min(grupo["fecha_inicio"], fila[8])
            grupo["fecha_fin"] = max(grupo["fecha_fin"], fila[9])
            grupo["total"] += subtotal

        return list(agrupados.values())

    @staticmethod
    def contar_clientes_pendientes(fecha_referencia=None):
        return len(ResumenService.listar_pendientes(fecha_referencia))

    @staticmethod
    def generar_pendiente_cliente(cliente_id, fecha=None, *, persistencia=None):
        fecha_emision = _fecha_efectiva(fecha)
        protocolo = _protocolo(
            persistencia, _oc.TIPO_RESUMEN_PENDIENTE,
            lambda: {"cliente_id": cliente_id, "fecha_emision": fecha_emision.isoformat()},
        )
        def trabajo(cur, candidatos, contexto):
            cur.execute("""
                SELECT
                    id, codigo,
                    COALESCE(NULLIF(razon_social, ''), nombre),
                    nombre_comercial, responsable, direccion, localidad,
                    telefono, whatsapp, email, cuit, iva, vencimiento,
                    estado, observaciones, fecha_alta, fecha_modificacion
                FROM clientes
                WHERE id=?
            """, (cliente_id,))
            cliente = cur.fetchone()
            if cliente is None:
                raise ValueError("No se encontro el cliente seleccionado.")

            cur.execute("""
                SELECT
                    s.id, s.concepto, s.descripcion, s.cantidad, s.importe,
                    s.descuento, s.fecha_inicio, s.fecha_fin
                FROM servicios s
                WHERE s.cliente_id=? AND s.activo=1
                  AND s.fecha_fin<=?
                  AND NOT EXISTS (
                      SELECT 1 FROM resumen_conceptos rc
                      WHERE rc.servicio_id=s.id
                        AND rc.fecha_inicio=s.fecha_inicio
                        AND rc.fecha_fin=s.fecha_fin
                  )
                ORDER BY s.fecha_fin, s.concepto
            """, (cliente_id, fecha_emision.isoformat()))
            servicios = cur.fetchall()
            if not servicios:
                return _SIN_COMMIT

            vencimiento = ResumenService.calcular_vencimiento(cliente, fecha_emision)
            cur.execute("SELECT COALESCE(MAX(numero), 0) + 1 FROM resumenes")
            numero = cur.fetchone()[0]
            total = sum(
                float(servicio[3] or 0) * float(servicio[4] or 0)
                - float(servicio[5] or 0)
                for servicio in servicios
            )
            resumen_id = ResumenService._insertar_resumen(
                cur,
                numero,
                cliente_id,
                fecha_emision,
                vencimiento,
                total,
            )
            candidatos.append(resumen_id)
            contexto["resultado_persistente"] = {
                "resumenes": [{
                    "id": resumen_id, "numero": numero, "cliente_id": cliente_id,
                    "total": total, "fecha_emision": fecha_emision.isoformat(),
                }],
            }

            for servicio in servicios:
                cantidad = float(servicio[3] or 0)
                importe = float(servicio[4] or 0)
                descuento = float(servicio[5] or 0)
                subtotal = cantidad * importe - descuento
                cur.execute("""
                    INSERT INTO resumen_conceptos(
                        resumen_id, servicio_id, concepto, descripcion,
                        cantidad, importe, descuento, total,
                        fecha_inicio, fecha_fin
                    ) VALUES(?,?,?,?,?,?,?,?,?,?)
                """, (
                    resumen_id, servicio[0], servicio[1], servicio[2],
                    cantidad, importe, descuento, subtotal,
                    servicio[6], servicio[7],
                ))
            return resumen_id

        def entregar(ids, contexto):
            if not ids:
                return None
            resumen = ResumenService.obtener(ids[0])
            if resumen is None:
                raise LookupError("El resumen confirmado no pudo leerse.")
            return resumen

        return _ejecutar_operacion_resumenes(
            "generar_pendiente_cliente", trabajo, entregar, protocolo
        )

    @staticmethod
    def eliminar_generacion(resumen_id, *, persistencia=None):
        protocolo = _protocolo(
            persistencia, _oc.TIPO_RESUMEN_COMPENSACION, lambda: {"resumen_id": resumen_id},
            compensacion=True,
        )

        def trabajo(cur, candidatos, contexto):
            candidatos.append(resumen_id)
            cur.execute(
                "UPDATE servicio_renovaciones SET resumen_id=NULL WHERE resumen_id=?",
                (resumen_id,),
            )
            desvinculadas = cur.rowcount
            cur.execute("DELETE FROM resumen_conceptos WHERE resumen_id=?", (resumen_id,))
            conceptos = cur.rowcount
            cur.execute("DELETE FROM resumenes WHERE id=?", (resumen_id,))
            if protocolo is not None and cur.rowcount != 1:
                raise OrigenCompensacionError(
                    "La eliminación no afectó exactamente al resumen esperado; no se confirma."
                )
            contexto["resultado_persistente"] = {
                "resumen_eliminado": resumen_id,
                "resumenes_eliminados": cur.rowcount,
                "conceptos_eliminados": conceptos,
                "renovaciones_desvinculadas": desvinculadas,
                "origen_operacion_id": None if protocolo is None else protocolo.origen_operacion_id,
            }
            return resumen_id

        return _ejecutar_operacion_resumenes(
            "eliminar_generacion", trabajo, lambda ids, contexto: None, protocolo
        )

    @staticmethod
    def generar_desde_renovaciones(renovacion_ids, fecha=None, *, persistencia=None):
        ids = list(dict.fromkeys(int(valor) for valor in renovacion_ids))
        resultado = {"generados": [], "omitidos": 0, "errores": []}
        if not ids and persistencia is None:
            return resultado

        fecha_emision = _fecha_efectiva(fecha)
        protocolo = _protocolo(
            persistencia, _oc.TIPO_RESUMEN_RENOVACIONES,
            lambda: {"renovacion_ids": ids, "fecha_emision": fecha_emision.isoformat()},
        )
        marcadores = ",".join("?" for _ in ids)

        def trabajo(cur, candidatos, contexto):
            if not ids:
                contexto["resultado_persistente"] = {"resumenes": [], "omitidos": 0}
                return []
            cur.execute(f"""
                SELECT
                    sr.id, sr.servicio_id, sr.cliente_id,
                    COALESCE(NULLIF(c.razon_social, ''), c.nombre),
                    sr.concepto, sr.descripcion, sr.cantidad, sr.importe,
                    sr.descuento, sr.fecha_inicio_anterior,
                    sr.fecha_fin_anterior, c.vencimiento
                FROM servicio_renovaciones sr
                JOIN clientes c ON c.id=sr.cliente_id
                WHERE sr.id IN ({marcadores})
                  AND sr.resumen_id IS NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM resumen_conceptos rc
                      WHERE rc.servicio_id=sr.servicio_id
                        AND rc.fecha_inicio=sr.fecha_inicio_anterior
                        AND rc.fecha_fin=sr.fecha_fin_anterior
                  )
                ORDER BY sr.cliente_id, sr.id
            """, ids)
            filas = cur.fetchall()
            resultado["omitidos"] = len(ids) - len(filas)
            contexto["resultado_parcial"] = resultado
            grupos = {}
            for fila in filas:
                grupos.setdefault(fila[2], []).append(fila)

            resumen_ids = []
            resumenes_persistentes = []
            contexto["resultado_persistente"] = {
                "resumenes": resumenes_persistentes, "omitidos": resultado["omitidos"],
            }
            for cliente_id, renovaciones in grupos.items():
                cur.execute("SELECT COALESCE(MAX(numero), 0) + 1 FROM resumenes")
                numero = cur.fetchone()[0]
                total = sum(
                    float(fila[6] or 0) * float(fila[7] or 0)
                    - float(fila[8] or 0)
                    for fila in renovaciones
                )
                dia = max(1, min(int(renovaciones[0][11] or 1), 28))
                if dia >= fecha_emision.day:
                    vencimiento = fecha_emision.replace(day=dia)
                elif fecha_emision.month == 12:
                    vencimiento = fecha_emision.replace(
                        year=fecha_emision.year + 1, month=1, day=dia
                    )
                else:
                    vencimiento = fecha_emision.replace(
                        month=fecha_emision.month + 1, day=dia
                    )
                resumen_id = ResumenService._insertar_resumen(
                    cur,
                    numero,
                    cliente_id,
                    fecha_emision,
                    vencimiento,
                    total,
                )
                resumen_ids.append(resumen_id)
                candidatos.append(resumen_id)
                resumenes_persistentes.append({
                    "id": resumen_id, "numero": numero, "cliente_id": cliente_id,
                    "total": total, "renovacion_ids": [fila[0] for fila in renovaciones],
                })
                contexto["resultado_persistente"] = {
                    "resumenes": resumenes_persistentes, "omitidos": resultado["omitidos"],
                }

                for fila in renovaciones:
                    cantidad = float(fila[6] or 0)
                    importe = float(fila[7] or 0)
                    descuento = float(fila[8] or 0)
                    subtotal = cantidad * importe - descuento
                    cur.execute("""
                        INSERT INTO resumen_conceptos(
                            resumen_id, servicio_id, concepto, descripcion,
                            cantidad, importe, descuento, total,
                            fecha_inicio, fecha_fin
                        ) VALUES(?,?,?,?,?,?,?,?,?,?)
                    """, (
                        resumen_id, fila[1], fila[4], fila[5], cantidad,
                        importe, descuento, subtotal, fila[9], fila[10],
                    ))
                    cur.execute(
                        "UPDATE servicio_renovaciones SET resumen_id=? WHERE id=?",
                        (resumen_id, fila[0]),
                    )

            return resumen_ids

        def entregar(confirmados, contexto):
            generados = []
            for resumen_id in confirmados:
                resumen = ResumenService.obtener(resumen_id)
                if resumen is None:
                    raise LookupError("El resumen confirmado no pudo leerse.")
                generados.append(resumen)
                # Se conservan los resúmenes ya leídos si falla uno posterior.
                resultado["generados"] = list(generados)
            return resultado

        return _ejecutar_operacion_resumenes(
            "generar_desde_renovaciones", trabajo, entregar, protocolo
        )

    @staticmethod
    def listar(cliente_id=None):
        conn = conectar()
        cur = conn.cursor()
        consulta = """
            SELECT r.id, r.numero, r.fecha, r.fecha_vencimiento,
                   COALESCE(NULLIF(c.razon_social, ''), c.nombre),
                   r.total, r.saldo, r.estado, r.pdf_path,
                   COALESCE(r.estado_facturacion, 'Pendiente')
            FROM resumenes r
            JOIN clientes c ON c.id = r.cliente_id
        """
        parametros = ()
        if cliente_id is not None:
            consulta += " WHERE r.cliente_id=?"
            parametros = (cliente_id,)
        consulta += " ORDER BY r.numero DESC"
        cur.execute(consulta, parametros)
        datos = cur.fetchall()
        conn.close()
        return datos

    @staticmethod
    def obtener(resumen_id):
        conn = conectar()
        cur = conn.cursor()
        cur.execute("""
             SELECT id, numero, cliente_id, emisor_fiscal_id, fecha, fecha_vencimiento,
                 tipo_factura, punto_venta, total, saldo, estado, pdf_path, fecha_creacion,
                 COALESCE(estado_facturacion, 'Pendiente'),
                 COALESCE(fecha_facturacion, ''),
                 COALESCE(cae, ''),
                 COALESCE(vencimiento_cae, ''),
                 COALESCE(numero_factura, '')
            FROM resumenes WHERE id=?
        """, (resumen_id,))
        fila = cur.fetchone()
        if fila is None:
            conn.close()
            return None

        resumen = Resumen(*fila)
        cur.execute("""
            SELECT id, resumen_id, servicio_id, concepto, descripcion,
                   cantidad, importe, descuento, total, fecha_inicio, fecha_fin
            FROM resumen_conceptos
            WHERE resumen_id=? ORDER BY id
        """, (resumen_id,))
        resumen.conceptos = [ResumenConcepto(*concepto) for concepto in cur.fetchall()]
        conn.close()
        return resumen

    @staticmethod
    def obtener_datos_facturacion(resumen_id):
        conn = conectar()
        cur = conn.cursor()
        cur.execute(
            """
            SELECT
                emisor_fiscal_id,
                tipo_factura,
                punto_venta,
                COALESCE(estado_facturacion, 'Pendiente'),
                COALESCE(fecha_facturacion, ''),
                COALESCE(cae, ''),
                COALESCE(vencimiento_cae, ''),
                COALESCE(numero_factura, '')
            FROM resumenes WHERE id=?
            """,
            (resumen_id,),
        )
        fila = cur.fetchone()
        conn.close()
        if not fila:
            return None
        return {
            "emisor_fiscal_id": fila[0],
            "tipo_factura": fila[1] or "",
            "punto_venta": fila[2] or "",
            "estado_facturacion": fila[3] or "Pendiente",
            "fecha_facturacion": fila[4] or "",
            "cae": fila[5] or "",
            "vencimiento_cae": fila[6] or "",
            "numero_factura": fila[7] or "",
        }

    @staticmethod
    def marcar_facturado(
        resumen_id,
        numero_factura="",
        cae="",
        vencimiento_cae="",
        fecha_facturacion=None,
        estado_facturacion="Facturado",
    ):
        fecha_valor = fecha_facturacion
        if fecha_valor is None:
            fecha_valor = datetime.now().isoformat(timespec="seconds")
        elif isinstance(fecha_valor, (date, datetime)):
            fecha_valor = fecha_valor.isoformat()

        conn = conectar()
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE resumenes
            SET estado_facturacion=?,
                fecha_facturacion=?,
                cae=?,
                vencimiento_cae=?,
                numero_factura=?
            WHERE id=?
            """,
            (
                estado_facturacion or "Facturado",
                fecha_valor,
                cae or "",
                vencimiento_cae or "",
                numero_factura or "",
                resumen_id,
            ),
        )
        conn.commit()
        conn.close()

    @staticmethod
    def obtener_pendientes_facturacion():
        conn = conectar()
        cur = conn.cursor()
        cur.execute(
            """
            SELECT
                r.id,
                r.numero,
                r.cliente_id,
                COALESCE(NULLIF(c.razon_social, ''), c.nombre),
                r.fecha,
                r.total,
                COALESCE(r.estado_facturacion, 'Pendiente'),
                r.emisor_fiscal_id,
                COALESCE(r.tipo_factura, ''),
                COALESCE(r.punto_venta, '')
            FROM resumenes r
            JOIN clientes c ON c.id = r.cliente_id
            WHERE COALESCE(r.estado_facturacion, 'Pendiente') = 'Pendiente'
            ORDER BY r.numero DESC
            """
        )
        filas = cur.fetchall()
        conn.close()
        return filas

    @staticmethod
    def obtener_facturados():
        conn = conectar()
        cur = conn.cursor()
        cur.execute(
            """
            SELECT
                r.id,
                r.numero,
                r.cliente_id,
                COALESCE(NULLIF(c.razon_social, ''), c.nombre),
                r.fecha,
                r.total,
                COALESCE(r.estado_facturacion, 'Pendiente'),
                COALESCE(r.fecha_facturacion, ''),
                COALESCE(r.numero_factura, ''),
                COALESCE(r.cae, ''),
                COALESCE(r.vencimiento_cae, '')
            FROM resumenes r
            JOIN clientes c ON c.id = r.cliente_id
            WHERE COALESCE(r.estado_facturacion, 'Pendiente') <> 'Pendiente'
            ORDER BY COALESCE(r.fecha_facturacion, r.fecha_creacion, r.fecha) DESC, r.numero DESC
            """
        )
        filas = cur.fetchall()
        conn.close()
        return filas

    @staticmethod
    def obtener_cliente(resumen_id):
        conn = conectar()
        cur = conn.cursor()
        cur.execute("""
            SELECT c.id, c.codigo,
                   COALESCE(NULLIF(c.razon_social, ''), c.nombre),
                   c.nombre_comercial, c.responsable, c.direccion,
                   c.localidad, c.telefono, c.email, c.cuit, c.iva, c.emisor_id
            FROM resumenes r
            JOIN clientes c ON c.id=r.cliente_id
            WHERE r.id=?
        """, (resumen_id,))
        cliente = cur.fetchone()
        conn.close()
        return cliente

    @staticmethod
    def obtener_emisor_de_cliente(resumen_id):
        conn = conectar()
        cur = conn.cursor()
        cur.execute("SELECT cliente_id, emisor_fiscal_id FROM resumenes WHERE id=?", (resumen_id,))
        fila = cur.fetchone()
        if not fila:
            conn.close()
            return None

        cliente_id = int(fila[0]) if fila[0] else None
        emisor_fiscal_id = int(fila[1]) if fila[1] else None
        if emisor_fiscal_id is None and cliente_id is not None:
            emisor_fiscal_id, _, _ = ResumenService._resolver_datos_fiscales_cliente(cur, cliente_id)

        if not emisor_fiscal_id:
            conn.close()
            return None

        cur.execute(
            """
            SELECT
                id,
                razon_social,
                nombre_fantasia,
                cuit,
                condicion_iva,
                domicilio,
                carpeta_facturas
            FROM emisores_fiscales
            WHERE id=?
            """,
            (emisor_fiscal_id,),
        )
        emisor_fiscal = cur.fetchone()
        emisor_interno = EmisorService.obtener_por_emisor_fiscal_id(emisor_fiscal_id)
        conn.close()
        if not emisor_fiscal:
            return None

        domicilio = str(emisor_fiscal[5] or "").strip()
        if not domicilio and emisor_interno:
            domicilio = str(emisor_interno[9] or "").strip()

        telefono = ""
        email = ""
        if emisor_interno:
            telefono = str(emisor_interno[11] or "").strip()
            email = str(emisor_interno[12] or "").strip()

        carpeta_facturas = str(emisor_fiscal[6] or "").strip()
        return {
            "id": int(emisor_fiscal[0]),
            "razon_social": str(emisor_fiscal[1] or "").strip(),
            "nombre_fantasia": str(emisor_fiscal[2] or "").strip(),
            "cuit": str(emisor_fiscal[3] or "").strip(),
            "condicion_iva": str(emisor_fiscal[4] or "").strip(),
            "domicilio": domicilio,
            "telefono": telefono,
            "email": email,
            "carpeta_facturas": carpeta_facturas,
            "logo_path": ResumenService._resolver_logo_emisor(carpeta_facturas),
        }

    @staticmethod
    def _resolver_logo_emisor(carpeta_facturas):
        carpeta = str(carpeta_facturas or "").strip()
        if not carpeta:
            return ""

        base = Path(carpeta)
        candidatos = [
            base / "logo.png",
            base / "logo.jpg",
            base / "logo.jpeg",
            base / "logo.webp",
            base / "logo_emisor.png",
            base / "logo_emisor.jpg",
        ]
        for candidato in candidatos:
            if candidato.is_file():
                return str(candidato)
        return ""

    @staticmethod
    def actualizar_pdf_path(resumen_id, ruta):
        conn = conectar()
        cur = conn.cursor()
        cur.execute("UPDATE resumenes SET pdf_path=? WHERE id=?", (ruta, resumen_id))
        conn.commit()
        conn.close()
