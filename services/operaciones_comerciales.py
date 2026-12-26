"""Infraestructura persistente común de identidad de operaciones comerciales.

Módulo aislado (etapa 3C.3C.3B): todavía no está integrado con ``database.py``,
``crear_base``, los servicios comerciales ni las vistas.

Reglas de uso para los futuros integradores:

* Todas las funciones reciben una conexión suministrada por el llamador. Este
  módulo nunca abre, confirma (commit), revierte (rollback) ni cierra conexiones.
* Registrar la intención (``registrar_intencion``) y confirmar la operación
  (``confirmar_operacion``) pertenecen a transacciones distintas. La intención
  se confirma con su propio commit antes de la escritura comercial; la
  confirmación se registra dentro de la MISMA transacción que la escritura
  comercial y se publica con un único commit.
* La adquisición de la reserva y la comprobación de bloqueos son
  responsabilidad del integrador, y deben hacerse antes de registrar la intención.
* Una intención existente no autoriza una nueva ejecución. Una intención
  recuperada solo es elegible con autorización explícita del llamador.
* No existe un estado persistido "incierto". Una excepción durante el commit no
  permite deducir el resultado: solo una lectura posterior desde otra conexión
  lo demuestra. El estado persistido únicamente puede ser INTENCION,
  CONFIRMADA o REVERTIDA, y la entrega del resultado es una columna separada.
* Este módulo no implementa recuperación, desbloqueo ni reintentos.

Garantías reales y obligaciones del integrador:

* Los CHECK del esquema garantizan únicamente la coherencia de CADA fila. No
  impiden transiciones entre estados: un UPDATE directo que reconstruya una fila
  coherente (por ejemplo, devolver una CONFIRMADA a INTENCION anulando todos sus
  campos) sería aceptado por SQLite. La tabla NO es inmutable frente a SQL
  directo. Las transiciones solo están protegidas por las funciones públicas
  (UPDATE condicionado al estado y ``rowcount == 1``).
* ``confirmar_operacion`` exige una transacción activa, pero una transacción
  activa NO demuestra que exista una escritura comercial asociada. El integrador
  debe ejecutar la escritura comercial y la confirmación en la misma
  transacción, y revertirla si la confirmación falla. El módulo no puede evitar
  que un llamador incorrecto capture la excepción y confirme igualmente.
* Habilitación de ejecución (``HabilitacionEjecucion``): solo la emite
  ``registrar_intencion`` al insertar una intención NUEVA. Es un objeto en
  memoria, de un solo uso y sin registro global: se pierde al reiniciar, de modo
  que una intención recuperada (después de reabrir o de reiniciar) no puede
  habilitarse en esta etapa. Es una protección contractual contra usos
  accidentales, no una barrera frente a código Python deliberadamente manipulado.
  Ciclo de vida: VIGENTE -> CONSUMIDA (se inicia una confirmación; si esta falla
  antes de quedar registrada pasa a FALLIDA) -> INVALIDADA (el integrador la cierra
  con ``invalidar_habilitacion`` en un ``finally`` cuando termina la ejecución,
  incluido commit/rollback y liberación de recursos). Nunca vuelve a VIGENTE.
* ``registrar_rollback_verificado`` solo registra una conclusión ya establecida:
  el integrador debe haber observado, durante la ejecución original, que el
  rollback de la transacción comercial se completó (o que nunca hubo commit), con
  la reserva vigente. Un commit incierto o una confirmación ya registrada en la
  transacción (habilitación CONSUMIDA) no se interpretan como rollback; esa
  verificación posterior pertenece a la recuperación controlada (3C.3C.4), no
  habilitada aquí. La etiqueta ``ROLLBACK_CONFIRMADO`` no es prueba por sí sola.
* Los datos leídos se validan de forma centralizada. Verificar el hash contra el
  JSON detecta incoherencias accidentales, pero no demuestra autenticidad frente
  a una modificación coordinada de ambos valores.
* ``CREATE TABLE IF NOT EXISTS`` no valida la compatibilidad de una tabla
  preexistente con el mismo nombre. La validación estructural queda pendiente
  (3C.3C.3D) y crear el esquema aquí no autoriza su uso sobre una base real.
"""

import hashlib
import json
import math
import re
import sqlite3
import threading
import uuid
from dataclasses import dataclass, field as dataclasses_field
from datetime import datetime, timezone

TABLA_OPERACIONES = "operaciones_comerciales"
VERSION_FORMATO = 1
VERSIONES_SOPORTADAS = frozenset({VERSION_FORMATO})

TIPO_SERVICIO_ALTA = "SERVICIO_ALTA"
TIPO_SERVICIO_MODIFICACION = "SERVICIO_MODIFICACION"
TIPO_SERVICIO_ELIMINACION = "SERVICIO_ELIMINACION"
TIPO_RENOVACION = "RENOVACION"
TIPO_RENOVACION_LOTE = "RENOVACION_LOTE"
TIPO_RESUMEN_PENDIENTE = "RESUMEN_PENDIENTE"
TIPO_RESUMEN_RENOVACIONES = "RESUMEN_RENOVACIONES"
TIPO_RESUMEN_COMPENSACION = "RESUMEN_COMPENSACION"
TIPOS_OPERACION = (
    TIPO_SERVICIO_ALTA,
    TIPO_SERVICIO_MODIFICACION,
    TIPO_SERVICIO_ELIMINACION,
    TIPO_RENOVACION,
    TIPO_RENOVACION_LOTE,
    TIPO_RESUMEN_PENDIENTE,
    TIPO_RESUMEN_RENOVACIONES,
    TIPO_RESUMEN_COMPENSACION,
)

ESTADO_INTENCION = "INTENCION"
ESTADO_CONFIRMADA = "CONFIRMADA"
ESTADO_REVERTIDA = "REVERTIDA"
ESTADOS_OPERACION = (ESTADO_INTENCION, ESTADO_CONFIRMADA, ESTADO_REVERTIDA)

ENTREGA_NO_APLICA = "NO_APLICA"
ENTREGA_PENDIENTE = "PENDIENTE"
ENTREGA_ENTREGADA = "ENTREGADA"
ESTADOS_ENTREGA = (ENTREGA_NO_APLICA, ENTREGA_PENDIENTE, ENTREGA_ENTREGADA)

EVIDENCIA_ROLLBACK_CONFIRMADO = "ROLLBACK_CONFIRMADO"
EVIDENCIA_VERIFICACION_OPERADOR = "VERIFICACION_OPERADOR"
EVIDENCIAS_ROLLBACK = (EVIDENCIA_ROLLBACK_CONFIRMADO, EVIDENCIA_VERIFICACION_OPERADOR)
# El esquema admite ambas etiquetas; solo la primera es utilizable en esta etapa.
EVIDENCIAS_ROLLBACK_EFECTIVAS = (EVIDENCIA_ROLLBACK_CONFIRMADO,)

HABILITACION_VIGENTE = "VIGENTE"
HABILITACION_CONSUMIDA = "CONSUMIDA"
HABILITACION_FALLIDA = "FALLIDA"
HABILITACION_INVALIDADA = "INVALIDADA"

# Transiciones persistidas permitidas: (estado, entrega) -> destinos. El resto se rechaza.
TRANSICIONES_PERMITIDAS = {
    (ESTADO_INTENCION, ENTREGA_NO_APLICA): ((ESTADO_CONFIRMADA, ENTREGA_PENDIENTE), (ESTADO_REVERTIDA, ENTREGA_NO_APLICA)),
    (ESTADO_CONFIRMADA, ENTREGA_PENDIENTE): ((ESTADO_CONFIRMADA, ENTREGA_ENTREGADA),),
    (ESTADO_CONFIRMADA, ENTREGA_ENTREGADA): (),
    (ESTADO_REVERTIDA, ENTREGA_NO_APLICA): (),
}

_PATRON_ID = re.compile(r"[0-9a-f]{32}")
_PROFUNDIDAD_MAXIMA = 64


def _lista_sql(valores):
    return ", ".join(f"'{valor}'" for valor in valores)


_CHECK_ID = "length({c}) = 32 AND {c} NOT GLOB '*[^0-9a-f]*'"

SQL_CREAR_TABLA = f"""
CREATE TABLE IF NOT EXISTS {TABLA_OPERACIONES}(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    operacion_id TEXT NOT NULL UNIQUE
        CHECK({_CHECK_ID.format(c="operacion_id")}),
    tipo TEXT NOT NULL CHECK(tipo IN ({_lista_sql(TIPOS_OPERACION)})),
    version_formato INTEGER NOT NULL CHECK(version_formato >= 1),
    parametros_json TEXT NOT NULL,
    parametros_hash TEXT NOT NULL CHECK(length(parametros_hash) = 64),
    estado TEXT NOT NULL DEFAULT 'INTENCION' CHECK(estado IN ({_lista_sql(ESTADOS_OPERACION)})),
    estado_entrega TEXT NOT NULL DEFAULT 'NO_APLICA' CHECK(estado_entrega IN ({_lista_sql(ESTADOS_ENTREGA)})),
    creado_en TEXT NOT NULL,
    confirmado_en TEXT,
    revertido_en TEXT,
    entregado_en TEXT,
    candidatos_json TEXT,
    resultado_json TEXT,
    confirmados_json TEXT,
    evidencia_rollback TEXT CHECK(evidencia_rollback IS NULL OR evidencia_rollback IN ({_lista_sql(EVIDENCIAS_ROLLBACK)})),
    origen_operacion_id TEXT
        CHECK(origen_operacion_id IS NULL OR ({_CHECK_ID.format(c="origen_operacion_id")})),
    contexto_json TEXT,
    CHECK(
        (estado = 'INTENCION' AND estado_entrega = 'NO_APLICA'
            AND confirmado_en IS NULL AND revertido_en IS NULL AND entregado_en IS NULL
            AND resultado_json IS NULL AND confirmados_json IS NULL AND evidencia_rollback IS NULL)
        OR
        (estado = 'CONFIRMADA' AND estado_entrega IN ('PENDIENTE', 'ENTREGADA')
            AND confirmado_en IS NOT NULL AND revertido_en IS NULL
            AND resultado_json IS NOT NULL AND confirmados_json IS NOT NULL AND evidencia_rollback IS NULL
            AND ((estado_entrega = 'ENTREGADA') = (entregado_en IS NOT NULL)))
        OR
        (estado = 'REVERTIDA' AND estado_entrega = 'NO_APLICA'
            AND revertido_en IS NOT NULL AND evidencia_rollback IS NOT NULL
            AND confirmado_en IS NULL AND entregado_en IS NULL
            AND resultado_json IS NULL AND confirmados_json IS NULL)
    )
)
"""

SQL_CREAR_INDICES = (
    f"CREATE INDEX IF NOT EXISTS idx_operaciones_comerciales_estado "
    f"ON {TABLA_OPERACIONES}(estado, estado_entrega, creado_en)",
    f"CREATE INDEX IF NOT EXISTS idx_operaciones_comerciales_origen "
    f"ON {TABLA_OPERACIONES}(origen_operacion_id)",
)


class OperacionesComercialesError(Exception):
    """Base de los errores de este módulo."""


class IdentidadInvalidaError(OperacionesComercialesError):
    """Identificador, tipo o versión inválidos."""


class ParametrosNoRepresentablesError(OperacionesComercialesError):
    """Valor que no puede representarse de forma canónica y verificable."""


class OperacionConflictoError(OperacionesComercialesError):
    """El mismo identificador se reutiliza con tipo, versión o parámetros distintos."""


class OperacionNoEncontradaError(OperacionesComercialesError):
    """No existe la operación solicitada."""


class TransicionInvalidaError(OperacionesComercialesError):
    """Transición de estado no permitida."""


class OperacionNoElegibleError(OperacionesComercialesError):
    """La operación no puede ejecutarse en su estado actual."""


class TransaccionRequeridaError(OperacionesComercialesError):
    """La confirmación debe registrarse dentro de la transacción comercial abierta."""


class OperacionPersistidaInvalidaError(OperacionesComercialesError):
    """Los datos persistidos de una operación son inválidos, incoherentes o incompatibles."""


class RecuperacionNoHabilitadaError(OperacionesComercialesError):
    """La recuperación y verificación posterior de operaciones no está habilitada en esta etapa."""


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


_LLAVE_INTERNA = object()


class HabilitacionEjecucion:
    """Habilitación de un solo uso para ejecutar una intención recién registrada.

    Solo la emite ``registrar_intencion``; no puede construirse con la interfaz
    pública, copiarse ni serializarse. No guarda conexiones, cursores ni excepciones
    y no existe un registro global: su estado vive únicamente en este objeto.
    """

    __slots__ = ("_operacion_id", "_tipo", "_version", "_parametros_json", "_origen",
                 "_contexto_json", "_estado", "_lock", "__weakref__")

    def __init__(self, llave, operacion_id, tipo, version, parametros_json, origen, contexto_json):
        if llave is not _LLAVE_INTERNA:
            raise TypeError("HabilitacionEjecucion solo la emite el protocolo de registro de intenciones.")
        self._operacion_id = operacion_id
        self._tipo = tipo
        self._version = version
        self._parametros_json = parametros_json
        self._origen = origen
        self._contexto_json = contexto_json
        self._estado = HABILITACION_VIGENTE
        self._lock = threading.Lock()

    @property
    def operacion_id(self):
        return self._operacion_id

    @property
    def estado(self):
        return self._estado

    def _pasar(self, desde, hacia):
        with self._lock:
            if self._estado not in desde:
                raise OperacionNoElegibleError(f"Habilitación {self._estado}: no puede utilizarse.")
            self._estado = hacia

    def _forzar(self, hacia):
        with self._lock:
            self._estado = hacia

    def __copy__(self):
        raise TypeError("La habilitación no puede copiarse.")

    def __deepcopy__(self, memo):
        raise TypeError("La habilitación no puede copiarse.")

    def __reduce_ex__(self, protocolo):
        raise TypeError("La habilitación no puede serializarse.")

    def __repr__(self):
        return f"<HabilitacionEjecucion {self._operacion_id} {self._estado}>"


def invalidar_habilitacion(habilitacion):
    """Cierra la habilitación. El integrador debe invocarla en un ``finally`` al terminar la ejecución."""
    if not isinstance(habilitacion, HabilitacionEjecucion):
        raise TypeError("Se requiere una HabilitacionEjecucion.")
    habilitacion._forzar(HABILITACION_INVALIDADA)


@dataclass(frozen=True)
class OperacionComercial:
    operacion_id: str
    tipo: str
    version_formato: int
    parametros_json: str
    parametros_hash: str
    estado: str
    estado_entrega: str
    creado_en: str
    confirmado_en: object
    revertido_en: object
    entregado_en: object
    candidatos: object
    tiene_resultado: bool
    resultado: object
    confirmados: object
    evidencia_rollback: object
    origen_operacion_id: object
    contexto: object

    @property
    def confirmada(self):
        return self.estado == ESTADO_CONFIRMADA

    @property
    def entrega_pendiente(self):
        return self.estado == ESTADO_CONFIRMADA and self.estado_entrega == ENTREGA_PENDIENTE


@dataclass(frozen=True)
class ResultadoIntencion:
    """Resultado de registrar una intención.

    ``creada`` es informativo y no autoriza nada: solo la ``habilitacion`` emitida al
    insertar una intención nueva permite ejecutarla. Las intenciones recuperadas no
    tienen habilitación.
    """

    operacion: OperacionComercial
    creada: bool
    habilitacion: object = dataclasses_field(default=None, repr=False, compare=False)

    def __post_init__(self):
        if self.habilitacion is not None:
            if not isinstance(self.habilitacion, HabilitacionEjecucion):
                raise TypeError("habilitacion inválida.")
            if not self.creada:
                raise OperacionNoElegibleError("Una intención recuperada no puede tener habilitación.")

    @property
    def recuperada(self):
        return not self.creada


_COLUMNAS = (
    "operacion_id", "tipo", "version_formato", "parametros_json", "parametros_hash", "estado",
    "estado_entrega", "creado_en", "confirmado_en", "revertido_en", "entregado_en",
    "candidatos_json", "resultado_json", "confirmados_json", "evidencia_rollback",
    "origen_operacion_id", "contexto_json",
)
_SELECT = f"SELECT {', '.join(_COLUMNAS)} FROM {TABLA_OPERACIONES}"


# --- Esquema -----------------------------------------------------------------

def crear_esquema_operaciones_comerciales(conexion):
    """Crea la tabla y sus índices con la conexión del llamador, sin commit ni rollback."""
    cursor = conexion.cursor()
    try:
        cursor.execute(SQL_CREAR_TABLA)
        for sentencia in SQL_CREAR_INDICES:
            cursor.execute(sentencia)
    finally:
        cursor.close()


# --- Identidad y parámetros --------------------------------------------------

def generar_operacion_id():
    return uuid.uuid4().hex


def validar_operacion_id(operacion_id):
    if type(operacion_id) is not str or not _PATRON_ID.fullmatch(operacion_id):
        raise IdentidadInvalidaError("operacion_id debe ser un UUID de 32 caracteres hexadecimales en minúscula.")
    return operacion_id


def validar_tipo(tipo):
    if type(tipo) is not str or tipo not in TIPOS_OPERACION:
        raise IdentidadInvalidaError("Tipo de operación no reconocido.")
    return tipo


def validar_version_formato(version_formato):
    if type(version_formato) is not int or version_formato not in VERSIONES_SOPORTADAS:
        raise IdentidadInvalidaError("Versión de formato no soportada.")
    return version_formato


def _normalizar(valor, profundidad=0):
    if profundidad > _PROFUNDIDAD_MAXIMA:
        raise ParametrosNoRepresentablesError("Estructura demasiado profunda.")
    if valor is None or type(valor) is bool or type(valor) is int:
        return valor
    if type(valor) is float:
        if not math.isfinite(valor):
            raise ParametrosNoRepresentablesError("NaN e infinitos no son representables.")
        return valor
    if type(valor) is str:
        try:
            valor.encode("utf-8")
        except UnicodeEncodeError:
            raise ParametrosNoRepresentablesError("Texto no representable en UTF-8.") from None
        return valor
    if type(valor) in (list, tuple):
        return [_normalizar(elemento, profundidad + 1) for elemento in valor]
    if type(valor) is dict:
        normalizado = {}
        for clave, elemento in valor.items():
            if type(clave) is not str:
                raise ParametrosNoRepresentablesError("Las claves deben ser texto.")
            normalizado[_normalizar(clave, profundidad + 1)] = _normalizar(elemento, profundidad + 1)
        return normalizado
    raise ParametrosNoRepresentablesError(f"Tipo no representable: {type(valor).__name__}.")


def representacion_canonica(valor):
    """JSON determinista: claves ordenadas, orden de listas preservado, sin conversiones implícitas.

    Las tuplas se representan como listas. Fechas, importes decimales y demás tipos
    deben ser fijados por el consumidor como texto o números antes de llamar.
    """
    return json.dumps(
        _normalizar(valor), sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )


def hash_parametros(parametros):
    return hashlib.sha256(representacion_canonica(parametros).encode("utf-8")).hexdigest()


def _ahora(ahora):
    if ahora is None:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    if type(ahora) is not str or not ahora:
        raise IdentidadInvalidaError("La marca de tiempo debe ser un texto no vacío.")
    return ahora


# --- Acceso a datos ----------------------------------------------------------

def _leer(conexion, sql, parametros=()):
    cursor = conexion.cursor()
    try:
        cursor.execute(sql, parametros)
        return cursor.fetchall()
    finally:
        cursor.close()


def _escribir(conexion, sql, parametros):
    cursor = conexion.cursor()
    try:
        cursor.execute(sql, parametros)
        return cursor.rowcount
    finally:
        cursor.close()


def _rechazar_constante(nombre):
    raise ValueError(f"Constante JSON no permitida: {nombre}")


def _float_finito(texto):
    valor = float(texto)
    if not math.isfinite(valor):
        raise ValueError("Valor no finito.")
    return valor


def _pares_sin_duplicados(pares):
    resultado = {}
    for clave, valor in pares:
        if clave in resultado:
            raise ValueError("Clave JSON duplicada.")
        resultado[clave] = valor
    return resultado


def _invalida(campo, motivo):
    return OperacionPersistidaInvalidaError(f"Dato persistido inválido en {campo}: {motivo}.")


def _cargar_canonico(texto, campo):
    """Decodifica JSON estricto y exige que el texto almacenado sea exactamente su forma canónica."""
    if type(texto) is not str:
        raise _invalida(campo, "no es texto")
    try:
        valor = json.loads(
            texto, object_pairs_hook=_pares_sin_duplicados, parse_constant=_rechazar_constante,
            parse_float=_float_finito,
        )
        canonico = representacion_canonica(valor)
    except (ValueError, RecursionError, OperacionesComercialesError):
        raise _invalida(campo, "JSON inválido, no finito, duplicado o no representable") from None
    if canonico != texto:
        raise _invalida(campo, "no está en representación canónica")
    return valor


def _texto_opcional(valor, campo, presente):
    if presente:
        if type(valor) is not str or not valor:
            raise _invalida(campo, "debe ser una marca de tiempo no vacía")
    elif valor is not None:
        raise _invalida(campo, "no corresponde al estado")


def _operacion_desde_fila(fila):
    """Valida de forma centralizada una fila leída de SQLite; no repara ni omite datos."""
    (operacion_id, tipo, version, parametros_json, parametros_hash, estado, entrega, creado_en,
     confirmado_en, revertido_en, entregado_en, candidatos, resultado, confirmados, evidencia,
     origen, contexto) = fila
    if type(operacion_id) is not str or not _PATRON_ID.fullmatch(operacion_id):
        raise _invalida("operacion_id", "formato incorrecto")
    if tipo not in TIPOS_OPERACION or type(tipo) is not str:
        raise _invalida("tipo", f"no reconocido en {operacion_id}")
    if type(version) is not int or version not in VERSIONES_SOPORTADAS:
        raise _invalida("version_formato", f"no soportada en {operacion_id}")
    if (estado, entrega) not in TRANSICIONES_PERMITIDAS:
        raise _invalida("estado", f"estado/entrega incoherentes en {operacion_id}")
    _cargar_canonico(parametros_json, "parametros_json")
    if parametros_hash != hashlib.sha256(parametros_json.encode("utf-8")).hexdigest():
        raise _invalida("parametros_hash", f"no corresponde a parametros_json en {operacion_id}")
    if type(creado_en) is not str or not creado_en:
        raise _invalida("creado_en", f"ausente en {operacion_id}")

    confirmada = estado == ESTADO_CONFIRMADA
    revertida = estado == ESTADO_REVERTIDA
    _texto_opcional(confirmado_en, "confirmado_en", confirmada)
    _texto_opcional(revertido_en, "revertido_en", revertida)
    _texto_opcional(entregado_en, "entregado_en", entrega == ENTREGA_ENTREGADA)
    if (resultado is not None) != confirmada or (confirmados is not None) != confirmada:
        raise _invalida("resultado_json", f"presencia incoherente con el estado en {operacion_id}")
    if revertida != (evidencia is not None) or (revertida and evidencia not in EVIDENCIAS_ROLLBACK):
        raise _invalida("evidencia_rollback", f"incoherente con el estado en {operacion_id}")

    if origen is not None and (type(origen) is not str or not _PATRON_ID.fullmatch(origen)):
        raise _invalida("origen_operacion_id", "formato incorrecto")
    valor_candidatos = None if candidatos is None else _cargar_canonico(candidatos, "candidatos_json")
    valor_resultado = None if resultado is None else _cargar_canonico(resultado, "resultado_json")
    valor_confirmados = None if confirmados is None else _cargar_canonico(confirmados, "confirmados_json")
    valor_contexto = None if contexto is None else _cargar_canonico(contexto, "contexto_json")
    for campo, bruto, valor in (("candidatos_json", candidatos, valor_candidatos),
                                ("confirmados_json", confirmados, valor_confirmados)):
        if bruto is not None and type(valor) not in (list, dict):
            raise _invalida(campo, "debe ser lista u objeto")
    return OperacionComercial(
        operacion_id=operacion_id, tipo=tipo, version_formato=version, parametros_json=parametros_json,
        parametros_hash=parametros_hash, estado=estado, estado_entrega=entrega, creado_en=creado_en,
        confirmado_en=confirmado_en, revertido_en=revertido_en, entregado_en=entregado_en,
        candidatos=valor_candidatos, tiene_resultado=resultado is not None,
        resultado=valor_resultado, confirmados=valor_confirmados,
        evidencia_rollback=evidencia, origen_operacion_id=origen, contexto=valor_contexto,
    )


def consultar_operacion(conexion, operacion_id):
    """B. Devuelve la operación o None. Solo lectura."""
    validar_operacion_id(operacion_id)
    filas = _leer(conexion, f"{_SELECT} WHERE operacion_id = ?", (operacion_id,))
    return _operacion_desde_fila(filas[0]) if filas else None


def _contexto_canonico(contexto):
    return None if contexto is None else representacion_canonica(contexto)


def verificar_coincidencia(operacion, *, tipo, parametros, version_formato=VERSION_FORMATO,
                           origen_operacion_id=None, contexto=None):
    """C. Rechaza la reutilización del identificador con tipo, versión, parámetros u origen distintos."""
    validar_tipo(tipo)
    validar_version_formato(version_formato)
    if (
        operacion.tipo != tipo
        or operacion.version_formato != version_formato
        or operacion.parametros_hash != hash_parametros(parametros)
        or operacion.parametros_json != representacion_canonica(parametros)
        or operacion.origen_operacion_id != origen_operacion_id
        or _contexto_canonico(operacion.contexto) != _contexto_canonico(contexto)
    ):
        raise OperacionConflictoError(
            "El identificador de operación ya existe con tipo, versión, parámetros u origen diferentes."
        )
    return True


# --- Protocolo ---------------------------------------------------------------

def registrar_intencion(conexion, *, operacion_id, tipo, parametros, version_formato=VERSION_FORMATO,
                        candidatos=None, origen_operacion_id=None, contexto=None, ahora=None):
    """A. Registra la intención en la transacción del llamador (que debe confirmarla por separado).

    Si el identificador ya existe con la misma identidad se devuelve la operación
    existente como recuperada (``creada=False``, sin habilitación) sin modificarla.
    Solo una intención insertada por esta llamada recibe una ``HabilitacionEjecucion``.
    Si la transacción de registro se revierte, la habilitación no tiene respaldo
    persistido y la confirmación posterior fallará por operación inexistente.
    """
    validar_operacion_id(operacion_id)
    validar_tipo(tipo)
    validar_version_formato(version_formato)
    if origen_operacion_id is not None:
        validar_operacion_id(origen_operacion_id)
    parametros_json = representacion_canonica(parametros)
    candidatos_json = None if candidatos is None else representacion_canonica(candidatos)
    contexto_json = _contexto_canonico(contexto)
    marca = _ahora(ahora)

    existente = consultar_operacion(conexion, operacion_id)
    if existente is None:
        try:
            _escribir(
                conexion,
                f"INSERT INTO {TABLA_OPERACIONES}(operacion_id, tipo, version_formato, parametros_json, "
                "parametros_hash, estado, estado_entrega, creado_en, candidatos_json, origen_operacion_id, "
                "contexto_json) VALUES (?, ?, ?, ?, ?, 'INTENCION', 'NO_APLICA', ?, ?, ?, ?)",
                (operacion_id, tipo, version_formato, parametros_json,
                 hashlib.sha256(parametros_json.encode("utf-8")).hexdigest(), marca, candidatos_json,
                 origen_operacion_id, contexto_json),
            )
        except sqlite3.IntegrityError:
            existente = consultar_operacion(conexion, operacion_id)
            if existente is None:
                raise
        else:
            return ResultadoIntencion(
                consultar_operacion(conexion, operacion_id), True,
                _emitir_habilitacion(operacion_id, tipo, version_formato, parametros_json,
                                     origen_operacion_id, contexto_json),
            )
    verificar_coincidencia(
        existente, tipo=tipo, parametros=parametros, version_formato=version_formato,
        origen_operacion_id=origen_operacion_id, contexto=contexto,
    )
    return ResultadoIntencion(existente, False)


def _emitir_habilitacion(operacion_id, tipo, version, parametros_json, origen, contexto_json):
    return HabilitacionEjecucion(
        _LLAVE_INTERNA, operacion_id, tipo, version, parametros_json, origen, contexto_json
    )


def _exigir_habilitacion(habilitacion, operacion_id, tipo, version_formato, parametros,
                         origen_operacion_id, contexto):
    if not isinstance(habilitacion, HabilitacionEjecucion):
        raise OperacionNoElegibleError(
            "Falta la habilitación de ejecución; las intenciones recuperadas no pueden habilitarse en esta etapa."
        )
    if habilitacion._operacion_id != operacion_id:
        raise OperacionNoElegibleError("La habilitación pertenece a otra operación.")
    if (
        habilitacion._tipo != tipo
        or habilitacion._version != version_formato
        or habilitacion._parametros_json != representacion_canonica(parametros)
        or habilitacion._origen != origen_operacion_id
        or habilitacion._contexto_json != _contexto_canonico(contexto)
    ):
        raise OperacionConflictoError("La habilitación no corresponde a tipo, versión, parámetros u origen indicados.")


def verificar_elegibilidad_ejecucion(conexion, intencion, *, tipo, parametros,
                                     version_formato=VERSION_FORMATO, origen_operacion_id=None,
                                     contexto=None):
    """D. Relee el estado persistido y verifica que la intención pueda ejecutarse.

    Exige una habilitación VIGENTE emitida al registrar una intención nueva. Una
    intención recuperada nunca es elegible. No consume la habilitación. Debe
    invocarse de nuevo dentro de la transacción comercial, antes de la escritura.
    """
    if not isinstance(intencion, ResultadoIntencion):
        raise TypeError("Se requiere un ResultadoIntencion.")
    validar_tipo(tipo)
    validar_version_formato(version_formato)
    actual = consultar_operacion(conexion, intencion.operacion.operacion_id)
    if actual is None:
        raise OperacionNoEncontradaError("La operación no existe.")
    verificar_coincidencia(
        actual, tipo=tipo, parametros=parametros, version_formato=version_formato,
        origen_operacion_id=origen_operacion_id, contexto=contexto,
    )
    if actual.estado != ESTADO_INTENCION:
        raise OperacionNoElegibleError(f"La operación está {actual.estado}; no puede ejecutarse.")
    habilitacion = intencion.habilitacion
    _exigir_habilitacion(habilitacion, actual.operacion_id, tipo, version_formato, parametros,
                         origen_operacion_id, contexto)
    if habilitacion._estado != HABILITACION_VIGENTE:
        raise OperacionNoElegibleError(f"Habilitación {habilitacion._estado}: no puede utilizarse.")
    return actual


def _transicionar(conexion, operacion_id, destino, sql, parametros):
    validar_operacion_id(operacion_id)
    if _escribir(conexion, sql, parametros) == 1:
        return consultar_operacion(conexion, operacion_id)
    actual = consultar_operacion(conexion, operacion_id)
    if actual is None:
        raise OperacionNoEncontradaError("La operación no existe.")
    raise TransicionInvalidaError(
        f"Transición no permitida: {actual.estado}/{actual.estado_entrega} -> {destino}."
    )


def confirmar_operacion(conexion, operacion_id, *, habilitacion, tipo, parametros, resultado, confirmados,
                        version_formato=VERSION_FORMATO, origen_operacion_id=None, contexto=None, ahora=None):
    """E. Registra la confirmación dentro de la transacción comercial abierta del llamador.

    Exige la identidad completa y una habilitación VIGENTE de esta operación. La
    habilitación se consume en cuanto se inicia la confirmación y no vuelve a usarse,
    aunque la confirmación falle: el integrador debe revertir su transacción. Una
    transacción activa no demuestra que exista una escritura comercial asociada.
    ``resultado`` puede ser None (resultado legítimo); se guarda como JSON ``null``.
    No ejecuta commit, rollback ni close.
    """
    validar_operacion_id(operacion_id)
    validar_tipo(tipo)
    validar_version_formato(version_formato)
    resultado_json = representacion_canonica(resultado)
    if type(confirmados) not in (list, tuple, dict):
        raise ParametrosNoRepresentablesError("Los identificadores confirmados deben ser lista o diccionario.")
    confirmados_json = representacion_canonica(confirmados)
    marca = _ahora(ahora)
    _exigir_habilitacion(habilitacion, operacion_id, tipo, version_formato, parametros,
                         origen_operacion_id, contexto)
    if not conexion.in_transaction:
        raise TransaccionRequeridaError("La confirmación debe registrarse dentro de la transacción comercial.")
    habilitacion._pasar((HABILITACION_VIGENTE,), HABILITACION_CONSUMIDA)
    try:
        actual = consultar_operacion(conexion, operacion_id)
        if actual is None:
            raise OperacionNoEncontradaError("La operación no existe.")
        verificar_coincidencia(
            actual, tipo=tipo, parametros=parametros, version_formato=version_formato,
            origen_operacion_id=origen_operacion_id, contexto=contexto,
        )
        return _transicionar(
            conexion, operacion_id, f"{ESTADO_CONFIRMADA}/{ENTREGA_PENDIENTE}",
            f"UPDATE {TABLA_OPERACIONES} SET estado = 'CONFIRMADA', estado_entrega = 'PENDIENTE', "
            "confirmado_en = ?, resultado_json = ?, confirmados_json = ? "
            "WHERE operacion_id = ? AND estado = 'INTENCION'",
            (marca, resultado_json, confirmados_json, operacion_id),
        )
    except Exception:
        # Nada quedó registrado por esta confirmación; una interrupción (BaseException) deja CONSUMIDA.
        habilitacion._forzar(HABILITACION_FALLIDA)
        raise


def registrar_rollback_verificado(conexion, operacion_id, *, habilitacion, tipo, parametros,
                                  version_formato=VERSION_FORMATO, origen_operacion_id=None,
                                  contexto=None, evidencia=EVIDENCIA_ROLLBACK_CONFIRMADO, ahora=None):
    """F. Marca REVERTIDA una intención cuyo rollback fue observado en la ejecución original.

    Precondiciones del integrador: haber comprobado que la transacción comercial
    terminó en rollback (o nunca hubo commit), con la reserva vigente; no usar tras un
    commit incierto. Requiere la habilitación original (VIGENTE o FALLIDA); con una
    CONSUMIDA (confirmación registrada en la transacción) se rechaza. La verificación
    posterior de operaciones recuperadas (``VERIFICACION_OPERADOR``) no está habilitada.
    """
    if type(evidencia) is not str or evidencia not in EVIDENCIAS_ROLLBACK:
        raise IdentidadInvalidaError("Evidencia de rollback no reconocida.")
    if evidencia not in EVIDENCIAS_ROLLBACK_EFECTIVAS:
        raise RecuperacionNoHabilitadaError("La verificación posterior de operaciones recuperadas no está habilitada.")
    validar_operacion_id(operacion_id)
    validar_tipo(tipo)
    validar_version_formato(version_formato)
    marca = _ahora(ahora)
    _exigir_habilitacion(habilitacion, operacion_id, tipo, version_formato, parametros,
                         origen_operacion_id, contexto)
    if habilitacion._estado not in (HABILITACION_VIGENTE, HABILITACION_FALLIDA):
        raise OperacionNoElegibleError(
            f"Habilitación {habilitacion._estado}: el rollback no puede registrarse con esta evidencia."
        )
    actual = consultar_operacion(conexion, operacion_id)
    if actual is None:
        raise OperacionNoEncontradaError("La operación no existe.")
    verificar_coincidencia(
        actual, tipo=tipo, parametros=parametros, version_formato=version_formato,
        origen_operacion_id=origen_operacion_id, contexto=contexto,
    )
    resultado = _transicionar(
        conexion, operacion_id, ESTADO_REVERTIDA,
        f"UPDATE {TABLA_OPERACIONES} SET estado = 'REVERTIDA', revertido_en = ?, evidencia_rollback = ? "
        "WHERE operacion_id = ? AND estado = 'INTENCION'",
        (marca, evidencia, operacion_id),
    )
    habilitacion._forzar(HABILITACION_INVALIDADA)
    return resultado


def registrar_entrega(conexion, operacion_id, *, ahora=None):
    """G. Registra la entrega sin alterar la confirmación comercial."""
    marca = _ahora(ahora)
    return _transicionar(
        conexion, operacion_id, f"{ESTADO_CONFIRMADA}/{ENTREGA_ENTREGADA}",
        f"UPDATE {TABLA_OPERACIONES} SET estado_entrega = 'ENTREGADA', entregado_en = ? "
        "WHERE operacion_id = ? AND estado = 'CONFIRMADA' AND estado_entrega = 'PENDIENTE'",
        (marca, operacion_id),
    )


def _listar(conexion, condicion, tipo):
    sql = f"{_SELECT} WHERE {condicion}"
    parametros = ()
    if tipo is not None:
        sql += " AND tipo = ?"
        parametros = (validar_tipo(tipo),)
    return tuple(_operacion_desde_fila(f) for f in _leer(conexion, sql + " ORDER BY id", parametros))


def listar_pendientes_verificacion(conexion, *, tipo=None):
    """H. Intenciones sin confirmación ni rollback verificado. Solo lectura."""
    return _listar(conexion, "estado = 'INTENCION'", tipo)


def listar_pendientes_entrega(conexion, *, tipo=None):
    """H. Operaciones confirmadas cuyo resultado no fue entregado. Solo lectura."""
    return _listar(conexion, "estado = 'CONFIRMADA' AND estado_entrega = 'PENDIENTE'", tipo)


def listar_operaciones_por_estado(conexion, *, estados, tipo=None):
    """Operaciones en alguno de los ``estados`` indicados, con ``tipo`` opcional. Solo lectura.

    Cada fila pasa por la validación centralizada; una fila inválida produce
    OperacionPersistidaInvalidaError y nunca se omite ni se repara.
    """
    if isinstance(estados, str) or not estados:
        raise ValueError("estados debe ser una colección no vacía de estados válidos.")
    estados = tuple(estados)
    if any(e not in ESTADOS_OPERACION for e in estados):
        raise ValueError("estados contiene un estado de operación no válido.")
    marcas = ", ".join("?" for _ in estados)
    sql = f"{_SELECT} WHERE estado IN ({marcas})"
    parametros = estados
    if tipo is not None:
        sql += " AND tipo = ?"
        parametros += (validar_tipo(tipo),)
    return tuple(_operacion_desde_fila(f) for f in _leer(conexion, sql + " ORDER BY id", parametros))


@dataclass(frozen=True)
class PersistenciaOperacion:
    """Solicitud explícita del protocolo persistente (T0/T1) de operaciones comerciales.

    El consumidor genera y conserva ``operacion_id`` antes de invocar el servicio. Sin este
    objeto las operaciones conservan su ruta histórica. ``origen_operacion_id`` solo se admite en
    ``eliminar_generacion`` (compensación); cada servicio lo rechaza en el resto de operaciones.
    ``contexto`` es el contexto canónico del llamador (por ejemplo, el cierre mensual).
    """

    operacion_id: str
    contexto: object = None
    origen_operacion_id: object = None

    def __post_init__(self):
        validar_operacion_id(self.operacion_id)
        if self.origen_operacion_id is not None:
            validar_operacion_id(self.origen_operacion_id)
        representacion_canonica(self.contexto)
