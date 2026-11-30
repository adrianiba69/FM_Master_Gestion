import sqlite3
import calendar
import datetime as _datetime_modulo
import itertools
import re
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from runtime_paths import DATABASE_PATH
from services.arca.ambiente_arca import AmbienteArcaInvalidoError, normalizar_ambiente_arca
from services.arca.fiscal_normalization import (
    normalizar_identidad_factura,
    normalizar_punto_venta,
    normalizar_tipo_comprobante,
    separar_numero_factura,
)
from services.arca.snapshot_fiscal_service import CODIGO_VALIDO, validar_integridad_snapshot

DB_NAME = str(DATABASE_PATH)


def conectar():
    """Abre una base existente sin crearla si falta el archivo."""
    return sqlite3.connect(Path(DB_NAME).resolve().as_uri() + "?mode=rw", uri=True)


def agregar_columna_si_falta(cur, tabla, columna, definicion):
    cur.execute(f"PRAGMA table_info({tabla})")
    columnas = {fila[1] for fila in cur.fetchall()}

    if columna not in columnas:
        cur.execute(f"ALTER TABLE {tabla} ADD COLUMN {columna} {definicion}")


@dataclass(frozen=True)
class ResultadoInspeccionBaseSQLite:
    estado: str
    version_registrada: object = None
    motivos: tuple = ()
    estructuras_pendientes: tuple = ()
    condiciones_pendientes: tuple = ()
    advertencias: tuple = ()


@dataclass(frozen=True)
class DecisionAutorizacionArranqueSQLite:
    autorizado: bool
    estado: str
    motivos: tuple
    estructuras_pendientes: tuple
    condiciones_pendientes: tuple
    advertencias: tuple
    version_registrada: object
    motivo_denegacion: str


def evaluar_autorizacion_arranque_sqlite(
    inspeccion: ResultadoInspeccionBaseSQLite,
) -> DecisionAutorizacionArranqueSQLite:
    """Decide sin efectos secundarios; no está conectada al arranque real.

    La política provisional no reconoce ningún estado que autorice migraciones
    o escrituras, ni siquiera NUEVA. Conserva la inspección sin reclasificarla.
    Entradas ajenas al contrato producen TypeError, nunca una autorización.
    """
    if not isinstance(inspeccion, ResultadoInspeccionBaseSQLite):
        raise TypeError("Se requiere un ResultadoInspeccionBaseSQLite.")
    return DecisionAutorizacionArranqueSQLite(
        autorizado=False,
        estado=inspeccion.estado,
        motivos=inspeccion.motivos,
        estructuras_pendientes=inspeccion.estructuras_pendientes,
        condiciones_pendientes=inspeccion.condiciones_pendientes,
        advertencias=inspeccion.advertencias,
        version_registrada=inspeccion.version_registrada,
        motivo_denegacion=(
            "La política provisional no reconoce estados que autoricen "
            "migraciones ni escrituras durante el arranque."
        ),
    )


_ESTRUCTURAS_INSPECCION_ESPERADAS = {
    "clientes": ("id", "emisor_id", "emisor_recomendado_id", "modalidad_comprobante", "emisor_habitual"),
    "servicios": ("id", "fecha_inicio", "fecha_fin", "renovable", "estado_periodo"),
    "catalogo_servicios": ("id", "nombre", "descripcion", "precio", "activo"),
    "emisores_facturacion": ("id", "alias", "cuit", "activo", "emisor_fiscal_id"),
    "emisores_fiscales": (
        "id", "cuit", "condicion_iva", "tipo_factura", "ambiente_arca", "punto_venta",
        "ruta_certificado", "ruta_clave_privada", "carpeta_facturas",
    ),
    "emisor_fiscal_arca_config": (
        "id", "emisor_fiscal_id", "ambiente_arca", "punto_venta", "ruta_certificado",
        "ruta_clave_privada", "carpeta_facturas",
    ),
    "arca_config": ("id", "modo_trabajo"),
    "servicio_renovaciones": ("id", "servicio_id", "cliente_id", "fecha_renovacion", "resumen_id"),
    "resumenes": (
        "id", "numero", "cliente_id", "emisor_fiscal_id", "fecha", "fecha_vencimiento",
        "estado_facturacion", "fecha_facturacion", "cae", "vencimiento_cae", "numero_factura",
    ),
    "resumen_conceptos": ("id", "resumen_id", "servicio_id", "concepto", "fecha_inicio", "fecha_fin"),
    "cobros": ("id", "cliente_id", "fecha", "importe", "factura_arca_id"),
    "tareas": ("id", "cliente_id", "fecha", "hora", "tipo", "estado"),
    "contactos": ("id", "cliente_id", "fecha", "hora", "tipo", "resultado"),
    "factura_arca": (
        "id", "cliente_id", "emisor_id", "resumen_id", "fecha", "punto_venta", "tipo_comprobante",
        "importe_total", "estado", "numero_factura", "cae", "vencimiento_cae", "punto_venta_num",
        "tipo_comprobante_num", "numero_comprobante_num", "tipo_documento_receptor", "documento_receptor",
        "snapshot_fiscal_json", "snapshot_version", "snapshot_hash", "ambiente_arca",
        "ruta_pdf_relativa", "ruta_pdf_absoluta",
    ),
    "intentos_emision_arca": (
        "id", "resumen_id", "cliente_id", "emisor_fiscal_id", "emisor_id", "cuit_emisor",
        "punto_venta", "tipo_comprobante", "numero_planificado", "concepto", "estado", "cae",
        "ambiente_arca", "contexto_fiscal_json", "contexto_fiscal_version", "contexto_fiscal_hash",
    ),
    "oportunidades": ("id", "cliente_id", "nombre_potencial", "fecha", "estado"),
    "notificaciones": ("id", "tipo", "titulo", "estado", "fecha", "clave"),
    "usuarios": ("id", "usuario", "clave", "rol", "activo"),
}

# Lista cerrada: tablas incorporadas en versiones posteriores cuya ausencia puede
# ser histórica. Toda otra tabla esperada es esencial y su ausencia bloquea.
# Clasificarlas como INCOMPLETA no autoriza recrearlas ni migrar.
_TABLAS_EXTENSION_HISTORICA = frozenset({"intentos_emision_arca", "emisor_fiscal_arca_config"})

_INDICES_UNICOS_INSPECCION_ESPERADOS = (
    (
        "idx_factura_arca_identidad_unica", "factura_arca",
        "ambiente_arca, emisor_id, punto_venta_num, tipo_comprobante_num, numero_comprobante_num",
        "ambiente_arca IS NOT NULL AND numero_comprobante_num IS NOT NULL AND emisor_id > 0 "
        "AND punto_venta_num > 0 AND tipo_comprobante_num > 0 AND numero_comprobante_num > 0",
    ),
    (
        "idx_factura_arca_identidad_historica_unica", "factura_arca",
        "emisor_id, punto_venta_num, tipo_comprobante_num, numero_comprobante_num",
        "ambiente_arca IS NULL AND numero_comprobante_num IS NOT NULL AND emisor_id > 0 "
        "AND punto_venta_num > 0 AND tipo_comprobante_num > 0 AND numero_comprobante_num > 0",
    ),
    (
        "idx_factura_arca_cae_unico", "factura_arca", "ambiente_arca, TRIM(cae)",
        "ambiente_arca IS NOT NULL AND TRIM(COALESCE(cae, '')) <> ''",
    ),
    (
        "idx_factura_arca_cae_historico_unico", "factura_arca", "TRIM(cae)",
        "ambiente_arca IS NULL AND TRIM(COALESCE(cae, '')) <> ''",
    ),
    (
        "idx_intentos_emision_arca_clave_activa_ambiente", "intentos_emision_arca",
        "ambiente_arca, cuit_emisor, punto_venta, tipo_comprobante, numero_planificado",
        "ambiente_arca IS NOT NULL AND TRIM(COALESCE(cuit_emisor, '')) <> '' AND punto_venta > 0 "
        "AND tipo_comprobante > 0 AND numero_planificado > 0 AND estado IN "
        "('PENDIENTE_RECONCILIAR', 'ENVIANDO', 'CONFLICTO_MANUAL')",
    ),
    (
        "idx_intentos_emision_arca_clave_activa_historica", "intentos_emision_arca",
        "cuit_emisor, punto_venta, tipo_comprobante, numero_planificado",
        "ambiente_arca IS NULL AND TRIM(COALESCE(cuit_emisor, '')) <> '' AND punto_venta > 0 "
        "AND tipo_comprobante > 0 AND numero_planificado > 0 AND estado IN "
        "('PENDIENTE_RECONCILIAR', 'ENVIANDO', 'CONFLICTO_MANUAL')",
    ),
)


_DEFINICIONES_INDICES_FISCALES_ACTUALES = tuple(
    (
        nombre, tabla,
        f"CREATE UNIQUE INDEX IF NOT EXISTS {nombre} ON {tabla}({clave}) WHERE {condicion}",
    )
    for nombre, tabla, clave, condicion in _INDICES_UNICOS_INSPECCION_ESPERADOS
)

# SQL acreditado en 0fe8ac7 (facturas) y af3e31e (intentos), sin variantes adicionales.
_DEFINICIONES_INDICES_FISCALES_HISTORICAS = (
    (
        "idx_factura_arca_identidad_unica", "factura_arca",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_factura_arca_identidad_unica "
        "ON factura_arca(emisor_id, punto_venta_num, tipo_comprobante_num, numero_comprobante_num) "
        "WHERE numero_comprobante_num IS NOT NULL",
    ),
    (
        "idx_factura_arca_cae_unico", "factura_arca",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_factura_arca_cae_unico "
        "ON factura_arca(cae) WHERE TRIM(COALESCE(cae, '')) <> ''",
    ),
    (
        "idx_intentos_emision_arca_clave_activa", "intentos_emision_arca",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_intentos_emision_arca_clave_activa "
        "ON intentos_emision_arca(cuit_emisor, punto_venta, tipo_comprobante, numero_planificado) "
        "WHERE estado IN ('PENDIENTE_RECONCILIAR', 'ENVIANDO', 'CONFLICTO_MANUAL')",
    ),
)


def _normalizar_sql_indice(sql):
    # No modificar textos, identificadores delimitados ni comentarios.
    segmentos = re.split(
        r"""('(?:''|[^'])*'|"(?:\"\"|[^"])*"|`(?:``|[^`])*`|\[[^\]]*\]"""
        r"|--[^\r\n]*(?:\r\n|\r|\n|$)|/\*[\s\S]*?\*/)",
        sql,
    )
    minusculas_ascii = str.maketrans(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz"
    )
    normalizado = "".join(
        segmento if posicion % 2 else re.sub(
            r"[ \t\r\n\f]+", " ", segmento.translate(minusculas_ascii)
        )
        for posicion, segmento in enumerate(segmentos)
    ).strip(" \t\r\n\f")
    return re.sub(
        r"^create unique index if not exists ", "create unique index ", normalizado
    )


def _coincide_definicion_indice_fiscal(
    nombre: str, tabla: str, sql: str, definicion: tuple[str, str, str],
) -> bool:
    nombre_esperado, tabla_esperada, sql_esperado = definicion
    return (
        nombre == nombre_esperado
        and tabla == tabla_esperada
        and _normalizar_sql_indice(sql) == _normalizar_sql_indice(sql_esperado)
    )


def _reconocer_definicion_indice_fiscal(nombre: str, tabla: str, sql: str | None) -> str:
    """Clasifica solo la definicion suministrada; no certifica ni modifica SQLite.

    Devuelve ACTUAL, HISTORICA o DESCONOCIDA. SQL ausente o entradas no textuales
    no se reconocen. Nombre y tabla deben coincidir exactamente con el catalogo.
    No autoriza escrituras por si sola; las migraciones verifican tambien SQLite.
    """
    if not isinstance(nombre, str) or not isinstance(tabla, str) or not isinstance(sql, str):
        return "DESCONOCIDA"
    for estado, definiciones in (
        ("ACTUAL", _DEFINICIONES_INDICES_FISCALES_ACTUALES),
        ("HISTORICA", _DEFINICIONES_INDICES_FISCALES_HISTORICAS),
    ):
        for definicion in definiciones:
            if _coincide_definicion_indice_fiscal(nombre, tabla, sql, definicion):
                return estado
    return "DESCONOCIDA"


def _validar_solicitud_indice_fiscal(
    nombre: str, clave: str, condicion: str, tabla: str = "factura_arca",
) -> tuple[str, str, str]:
    """Valida un destino actual y devuelve su definicion, sin ejecutar SQL."""
    if not all(isinstance(valor, str) for valor in (nombre, clave, condicion, tabla)):
        raise TypeError("La solicitud de indice fiscal requiere valores de texto.")
    sql = f"CREATE UNIQUE INDEX IF NOT EXISTS {nombre} ON {tabla}({clave}) WHERE {condicion}"
    for definicion in _DEFINICIONES_INDICES_FISCALES_ACTUALES:
        if _coincide_definicion_indice_fiscal(nombre, tabla, sql, definicion):
            return definicion
    raise ValueError(f"Destino de indice fiscal no catalogado: {tabla}.{nombre}.")


_COLUMNAS_CLAVE_INDICES_FISCALES = {
    ("ACTUAL", "idx_factura_arca_identidad_unica"): (
        "ambiente_arca", "emisor_id", "punto_venta_num", "tipo_comprobante_num", "numero_comprobante_num",
    ),
    ("ACTUAL", "idx_factura_arca_identidad_historica_unica"): (
        "emisor_id", "punto_venta_num", "tipo_comprobante_num", "numero_comprobante_num",
    ),
    ("ACTUAL", "idx_factura_arca_cae_unico"): ("ambiente_arca", None),
    ("ACTUAL", "idx_factura_arca_cae_historico_unico"): (None,),
    ("ACTUAL", "idx_intentos_emision_arca_clave_activa_ambiente"): (
        "ambiente_arca", "cuit_emisor", "punto_venta", "tipo_comprobante", "numero_planificado",
    ),
    ("ACTUAL", "idx_intentos_emision_arca_clave_activa_historica"): (
        "cuit_emisor", "punto_venta", "tipo_comprobante", "numero_planificado",
    ),
    ("HISTORICA", "idx_factura_arca_identidad_unica"): (
        "emisor_id", "punto_venta_num", "tipo_comprobante_num", "numero_comprobante_num",
    ),
    ("HISTORICA", "idx_factura_arca_cae_unico"): ("cae",),
    ("HISTORICA", "idx_intentos_emision_arca_clave_activa"): (
        "cuit_emisor", "punto_venta", "tipo_comprobante", "numero_planificado",
    ),
}


def _validar_indice_fiscal_sqlite(cur: sqlite3.Cursor, nombre: str, tabla: str) -> str:
    """Lee exclusivamente main: ACTUAL, HISTORICA o AUSENTE; incompatibles fallan.

    AUSENTE solo informa ausencia del indice en una tabla existente, no valida
    sus datos ni autoriza crearlo. Se admiten claves ASC/BINARY y tablas rowid;
    None en el mapa de claves representa una expresion, verificada tambien por SQL.
    No certifica tipos ni colaciones de columnas ajenas a las claves del indice.
    No modifica objetos ni controla transacciones.
    """
    catalogo = _DEFINICIONES_INDICES_FISCALES_ACTUALES + _DEFINICIONES_INDICES_FISCALES_HISTORICAS
    if not any(nombre == n and tabla == t for n, t, _sql in catalogo):
        raise ValueError(f"Indice fiscal no catalogado: {tabla}.{nombre}.")
    cur.execute(
        "SELECT name FROM main.sqlite_master WHERE type='table' AND name=? COLLATE NOCASE",
        (tabla,),
    )
    tablas = cur.fetchall()
    if len(tablas) != 1 or tablas[0][0] != tabla:
        raise ValueError(f"Tabla fiscal ausente o incompatible en main: {tabla}.")
    cur.execute(
        "SELECT type, name, tbl_name, sql FROM main.sqlite_master WHERE name=? COLLATE NOCASE",
        (nombre,),
    )
    objetos = cur.fetchall()
    if not objetos:
        return "AUSENTE"
    if len(objetos) != 1 or tuple(objetos[0][:3]) != ("index", nombre, tabla):
        raise ValueError(f"Objeto homonimo o propietario incompatible: {nombre}.")
    estado = _reconocer_definicion_indice_fiscal(nombre, tabla, objetos[0][3])
    if estado == "DESCONOCIDA":
        raise ValueError(f"Definicion de indice fiscal desconocida: {nombre}.")

    cur.execute(f"PRAGMA main.index_list({tabla})")
    indices = [fila for fila in cur.fetchall() if fila[1] == nombre]
    if len(indices) != 1 or tuple(indices[0][2:]) != (1, "c", 1):
        raise ValueError(f"Unicidad, origen o predicado parcial incompatible: {nombre}.")

    cur.execute(f"PRAGMA main.table_info({tabla})")
    columnas = {fila[1]: fila[0] for fila in cur.fetchall()}
    claves = _COLUMNAS_CLAVE_INDICES_FISCALES[(estado, nombre)]
    esperadas = []
    for posicion, columna in enumerate(claves):
        if columna is not None and columna not in columnas:
            raise ValueError(f"Columna de indice fiscal ausente: {tabla}.{columna}.")
        cid = -2 if columna is None else columnas[columna]
        esperadas.append((posicion, cid, columna, 0, "BINARY", 1))
    esperadas.append((len(claves), -1, None, 0, "BINARY", 0))
    cur.execute(f"PRAGMA main.index_xinfo({nombre})")
    if [tuple(fila) for fila in cur.fetchall()] != esperadas:
        raise ValueError(f"Claves, orden, colaciones o referencia rowid incompatibles: {nombre}.")
    return estado


@dataclass(frozen=True)
class _ContextoTransaccionalSQLite:
    en_transaccion: bool
    autocommit: bool | int | None
    isolation_level: str | None
    journal_mode: str
    query_only: bool


def _inspeccionar_contexto_transaccional_sqlite(
    conexion: sqlite3.Connection,
) -> _ContextoTransaccionalSQLite:
    """Fotografia de lectura, no una autorizacion ni una garantia de durabilidad.

    Antes de operar habra que validar LEGACY_TRANSACTION_CONTROL y autocommit=False;
    autocommit=True requiere contrato explicito y no se habilita aqui. None indica
    una API sin atributo autocommit, no un modo aceptado por defecto.
    DELETE/TRUNCATE/PERSIST/WAL son candidatos con respaldo y pruebas posteriores;
    MEMORY permite pruebas atomicas, no recuperacion durable. OFF y query_only=1
    no deben habilitar escrituras fiscales. No cambia ninguna de estas opciones.
    Sin BEGIN exterior, RELEASE del ultimo SAVEPOINT confirma: el futuro llamador
    debe definir quien abre y finaliza la transaccion; este auxiliar no lo hace.
    """
    cur = conexion.cursor()
    try:
        cur.execute("PRAGMA main.journal_mode")
        journal = cur.fetchone()
        cur.execute("PRAGMA query_only")
        query_only = cur.fetchone()
        if journal is None or query_only is None:
            raise ValueError("No se pudo inspeccionar el contexto transaccional SQLite.")
        return _ContextoTransaccionalSQLite(
            en_transaccion=conexion.in_transaction,
            autocommit=getattr(conexion, "autocommit", None),
            isolation_level=conexion.isolation_level,
            journal_mode=journal[0],
            query_only=bool(query_only[0]),
        )
    finally:
        cur.close()


# (nombre, tabla, clave, condicion) de los seis destinos; derivado sin reescribir reglas.
_DESTINOS_INDICES_FISCALES = tuple(
    (nombre, tabla, clave, condicion)
    for nombre, tabla, clave, condicion in _INDICES_UNICOS_INSPECCION_ESPERADOS
)


def _prevalidar_destinos_indices_fiscales(destinos=None):
    """Valida sin SQL que los destinos sean exactamente los seis actuales, en orden.

    Cada destino pasa por _validar_solicitud_indice_fiscal y, ademas, su SQL debe
    ser textualmente el del catalogo, para que no se propaguen variantes de formato.
    Devuelve las definiciones (nombre, tabla, sql) del catalogo para su planificacion.
    """
    if destinos is None:
        destinos = _DESTINOS_INDICES_FISCALES
    if isinstance(destinos, (str, bytes)) or not isinstance(destinos, (tuple, list)):
        raise TypeError("Los destinos de indices fiscales deben ser una secuencia de tuplas.")
    validadas = []
    for destino in destinos:
        if not isinstance(destino, tuple) or len(destino) != 4:
            raise TypeError("Cada destino de indice fiscal requiere (nombre, tabla, clave, condicion).")
        nombre, tabla, clave, condicion = destino
        definicion = _validar_solicitud_indice_fiscal(nombre, clave, condicion, tabla)
        sql = f"CREATE UNIQUE INDEX IF NOT EXISTS {nombre} ON {tabla}({clave}) WHERE {condicion}"
        if sql != definicion[2]:
            raise ValueError(f"Destino de indice fiscal con formato no canonico: {tabla}.{nombre}.")
        validadas.append(definicion)
    nombres = [definicion[0] for definicion in validadas]
    repetidos = sorted({nombre for nombre in nombres if nombres.count(nombre) > 1})
    if repetidos:
        raise ValueError(f"Destinos de indices fiscales repetidos: {', '.join(repetidos)}.")
    esperados = [definicion[0] for definicion in _DEFINICIONES_INDICES_FISCALES_ACTUALES]
    faltantes = [nombre for nombre in esperados if nombre not in nombres]
    if faltantes:
        raise ValueError(f"Destinos de indices fiscales faltantes: {', '.join(faltantes)}.")
    if len(validadas) != len(esperados):
        raise ValueError("Destinos de indices fiscales adicionales.")
    if tuple(validadas) != _DEFINICIONES_INDICES_FISCALES_ACTUALES:
        raise ValueError("Los destinos de indices fiscales no respetan el orden del catalogo.")
    return tuple(validadas)


class _ContextoTransaccionalNoAdmitido(ValueError):
    """La conexion no ofrece garantias para escrituras fiscales atomicas."""


class _TransaccionIndicesFiscalesPerdida(RuntimeError):
    """SQLite o el bloque protegido finalizaron la transaccion fuera del contrato."""


class _RestauracionTransaccionalFallida(RuntimeError):
    """No se pudo revertir el bloque protegido; el estado debe tratarse como incierto."""

    def __init__(self, mensaje, error_original, error_restauracion):
        super().__init__(mensaje)
        self.error_original = error_original
        self.error_restauracion = error_restauracion


_JOURNAL_ADMITIDOS_INDICES_FISCALES = frozenset({"delete", "truncate", "persist", "wal"})
_SECUENCIA_SAVEPOINT_INDICES_FISCALES = itertools.count(1)


def _verificar_contexto_indices_fiscales(cur, contexto):
    if contexto.autocommit is True:
        raise _ContextoTransaccionalNoAdmitido("autocommit=True no admite escrituras fiscales atomicas.")
    if contexto.autocommit not in (False, sqlite3.LEGACY_TRANSACTION_CONTROL):
        raise _ContextoTransaccionalNoAdmitido("Modo autocommit desconocido.")
    if contexto.query_only:
        raise _ContextoTransaccionalNoAdmitido("La conexion esta en query_only.")
    journal = str(contexto.journal_mode).lower()
    if journal == "memory":
        # MEMORY solo es aceptable sin archivo: no ofrece recuperacion durable.
        cur.execute("PRAGMA database_list")
        archivos = [fila[2] for fila in cur.fetchall() if fila[1] == "main"]
        if archivos != [""]:
            raise _ContextoTransaccionalNoAdmitido("journal_mode=MEMORY no se admite sobre archivo.")
    elif journal not in _JOURNAL_ADMITIDOS_INDICES_FISCALES:
        raise _ContextoTransaccionalNoAdmitido(f"journal_mode={journal} no se admite.")


def _restaurar_bloque_indices_fiscales(cur, nombre, propia, original):
    """Revierte solo lo propio y vuelve a lanzar; nunca ejecuta COMMIT ni RELEASE exitoso."""
    conexion = cur.connection
    if not conexion.in_transaction:
        if propia:
            raise original
        raise _TransaccionIndicesFiscalesPerdida(
            "SQLite revirtio la transaccion exterior del llamador."
        ) from original
    try:
        cur.execute(f"ROLLBACK TO {nombre}")
        cur.execute(f"RELEASE {nombre}")
    except BaseException as secundario:
        if not propia:
            raise _RestauracionTransaccionalFallida(
                "No se pudo revertir el SAVEPOINT fiscal; revertir la transaccion exterior.",
                original, secundario,
            ) from original
        original.add_note(f"Restauracion parcial fallida: {secundario!r}")
    if propia:
        try:
            if conexion.in_transaction:
                cur.execute("ROLLBACK")
        except BaseException as secundario:
            raise _RestauracionTransaccionalFallida(
                "No se pudo revertir la transaccion propia de indices fiscales.",
                original, secundario,
            ) from original
    raise original


@contextmanager
def _transaccion_indices_fiscales(cur):
    """Protege un bloque con SAVEPOINT; nunca ejecuta COMMIT.

    Si no hay transaccion abre BEGIN IMMEDIATE y, en exito, la deja abierta: el
    llamador confirma o revierte. Una transaccion o SAVEPOINT del llamador se
    conserva. Ante fallo revierte solo el bloque (y su BEGIN propio) y relanza el
    mismo error. Todas las sentencias de control se ejecutan con ``cur``.
    Las migraciones fiscales lo usan tanto por grupo como individualmente.
    """
    conexion = cur.connection
    contexto = _inspeccionar_contexto_transaccional_sqlite(conexion)
    _verificar_contexto_indices_fiscales(cur, contexto)
    nombre = f"fm_indices_fiscales_{next(_SECUENCIA_SAVEPOINT_INDICES_FISCALES)}"
    propia = not contexto.en_transaccion
    if propia:
        cur.execute("BEGIN IMMEDIATE")
    try:
        cur.execute(f"SAVEPOINT {nombre}")
    except BaseException as error:
        if not conexion.in_transaction:
            if propia:
                raise
            raise _TransaccionIndicesFiscalesPerdida(
                "SQLite revirtio la transaccion exterior del llamador."
            ) from error
        if propia:
            try:
                cur.execute("ROLLBACK")
            except BaseException as secundario:
                raise _RestauracionTransaccionalFallida(
                    "No se pudo revertir la transaccion propia de indices fiscales.",
                    error, secundario,
                ) from error
        raise
    try:
        yield
        if not conexion.in_transaction:
            raise _TransaccionIndicesFiscalesPerdida(
                "La transaccion finalizo dentro del bloque fiscal protegido."
            )
        cur.execute(f"RELEASE {nombre}")
        if not conexion.in_transaction:
            raise _TransaccionIndicesFiscalesPerdida(
                "RELEASE del SAVEPOINT fiscal finalizo la transaccion."
            )
    except _TransaccionIndicesFiscalesPerdida:
        raise
    except BaseException as error:
        _restaurar_bloque_indices_fiscales(cur, nombre, propia, error)


# Tablas de versionado ajenas a FM Master Gestión (comparación sin distinguir mayúsculas).
_MARCADORES_VERSION_NO_RECONOCIDOS = frozenset({
    "schema_migrations", "database_migrations", "migraciones_esquema", "alembic_version",
    "django_migrations", "flyway_schema_history", "schema_version", "versiones_esquema",
    "version_esquema", "migrations", "_migrations", "knex_migrations", "__efmigrationshistory",
})

# Tipos declarados idénticos en todos los esquemas históricos y en el actual.
_TIPOS_COLUMNAS_ESPERADOS = {
    "clientes": {"emisor_id": "INTEGER", "emisor_recomendado_id": "INTEGER",
                 "modalidad_comprobante": "TEXT", "emisor_habitual": "TEXT"},
    "servicios": {"cliente_id": "INTEGER", "fecha_inicio": "TEXT", "fecha_fin": "TEXT",
                  "renovable": "INTEGER", "estado_periodo": "TEXT"},
    "catalogo_servicios": {"nombre": "TEXT", "descripcion": "TEXT", "precio": "REAL", "activo": "INTEGER"},
    "emisores_facturacion": {"alias": "TEXT", "cuit": "TEXT", "activo": "INTEGER", "emisor_fiscal_id": "INTEGER"},
    "emisores_fiscales": {"cuit": "TEXT", "condicion_iva": "TEXT", "tipo_factura": "TEXT",
                          "ambiente_arca": "TEXT", "punto_venta": "TEXT", "ruta_certificado": "TEXT",
                          "ruta_clave_privada": "TEXT", "carpeta_facturas": "TEXT"},
    "emisor_fiscal_arca_config": {"emisor_fiscal_id": "INTEGER", "ambiente_arca": "TEXT", "punto_venta": "TEXT",
                                  "ruta_certificado": "TEXT", "ruta_clave_privada": "TEXT",
                                  "carpeta_facturas": "TEXT"},
    "arca_config": {"modo_trabajo": "TEXT"},
    "servicio_renovaciones": {"servicio_id": "INTEGER", "cliente_id": "INTEGER",
                              "fecha_renovacion": "TEXT", "resumen_id": "INTEGER"},
    "resumenes": {"numero": "INTEGER", "cliente_id": "INTEGER", "emisor_fiscal_id": "INTEGER", "fecha": "TEXT",
                  "fecha_vencimiento": "TEXT", "estado_facturacion": "TEXT", "fecha_facturacion": "TEXT",
                  "cae": "TEXT", "vencimiento_cae": "TEXT", "numero_factura": "TEXT"},
    "resumen_conceptos": {"resumen_id": "INTEGER", "servicio_id": "INTEGER", "concepto": "TEXT",
                          "fecha_inicio": "TEXT", "fecha_fin": "TEXT"},
    "cobros": {"cliente_id": "INTEGER", "fecha": "TEXT", "importe": "REAL", "factura_arca_id": "INTEGER"},
    "tareas": {"cliente_id": "INTEGER", "fecha": "TEXT", "hora": "TEXT", "tipo": "TEXT", "estado": "TEXT"},
    "contactos": {"cliente_id": "INTEGER", "fecha": "TEXT", "hora": "TEXT", "tipo": "TEXT", "resultado": "TEXT"},
    "factura_arca": {
        "cliente_id": "INTEGER", "emisor_id": "INTEGER", "resumen_id": "INTEGER", "fecha": "TEXT",
        "punto_venta": "TEXT", "tipo_comprobante": "TEXT", "importe_total": "REAL", "estado": "TEXT",
        "numero_factura": "TEXT", "cae": "TEXT", "vencimiento_cae": "TEXT", "punto_venta_num": "INTEGER",
        "tipo_comprobante_num": "INTEGER", "numero_comprobante_num": "INTEGER",
        "tipo_documento_receptor": "INTEGER", "documento_receptor": "INTEGER",
        "snapshot_fiscal_json": "TEXT", "snapshot_version": "INTEGER", "snapshot_hash": "TEXT",
        "ambiente_arca": "TEXT", "ruta_pdf_relativa": "TEXT", "ruta_pdf_absoluta": "TEXT",
    },
    "intentos_emision_arca": {
        "resumen_id": "INTEGER", "cliente_id": "INTEGER", "emisor_fiscal_id": "INTEGER", "emisor_id": "INTEGER",
        "cuit_emisor": "TEXT", "punto_venta": "INTEGER", "tipo_comprobante": "INTEGER",
        "numero_planificado": "INTEGER", "concepto": "INTEGER", "estado": "TEXT", "cae": "TEXT",
        "ambiente_arca": "TEXT", "contexto_fiscal_json": "TEXT", "contexto_fiscal_version": "INTEGER",
        "contexto_fiscal_hash": "TEXT",
    },
    "oportunidades": {"cliente_id": "INTEGER", "nombre_potencial": "TEXT", "fecha": "TEXT", "estado": "TEXT"},
    "notificaciones": {"tipo": "TEXT", "titulo": "TEXT", "estado": "TEXT", "fecha": "TEXT", "clave": "TEXT"},
    "usuarios": {"usuario": "TEXT", "clave": "TEXT", "rol": "TEXT", "activo": "INTEGER"},
}

_COLUMNAS_NOT_NULL_ESPERADAS = {
    "resumenes": ("numero", "cliente_id"),
    "usuarios": ("usuario", "clave"),
    "factura_arca": ("cliente_id", "resumen_id"),
    "emisor_fiscal_arca_config": ("emisor_fiscal_id", "ambiente_arca"),
    "intentos_emision_arca": ("cuit_emisor", "punto_venta", "tipo_comprobante", "numero_planificado", "estado"),
}

_RESTRICCIONES_UNICAS_ESPERADAS = (
    ("resumenes", ("numero",)),
    ("usuarios", ("usuario",)),
    ("notificaciones", ("clave",)),
    ("emisor_fiscal_arca_config", ("emisor_fiscal_id", "ambiente_arca")),
)

_CLAVES_FORANEAS_ESPERADAS = (
    ("servicios", "cliente_id", "clientes"),
    ("servicio_renovaciones", "servicio_id", "servicios"),
    ("servicio_renovaciones", "cliente_id", "clientes"),
    ("resumenes", "cliente_id", "clientes"),
    ("resumenes", "emisor_fiscal_id", "emisores_fiscales"),
    ("servicio_renovaciones", "resumen_id", "resumenes"),
    ("resumen_conceptos", "resumen_id", "resumenes"),
    ("resumen_conceptos", "servicio_id", "servicios"),
    ("cobros", "cliente_id", "clientes"),
    ("tareas", "cliente_id", "clientes"),
    ("contactos", "cliente_id", "clientes"),
    ("oportunidades", "cliente_id", "clientes"),
    ("emisor_fiscal_arca_config", "emisor_fiscal_id", "emisores_fiscales"),
    ("factura_arca", "cliente_id", "clientes"),
    ("factura_arca", "emisor_id", "emisores_facturacion"),
    ("factura_arca", "resumen_id", "resumenes"),
    ("intentos_emision_arca", "resumen_id", "resumenes"),
    ("intentos_emision_arca", "cliente_id", "clientes"),
    ("intentos_emision_arca", "emisor_fiscal_id", "emisores_fiscales"),
    ("intentos_emision_arca", "emisor_id", "emisores_facturacion"),
    ("intentos_emision_arca", "factura_arca_id", "factura_arca"),
)


def _incompatibilidades_estructurales_sqlite(cursor, tablas):
    """Solo lectura (PRAGMA/SELECT). Devuelve identificadores fijos, sin datos de la base.

    Valida únicamente lo presente: las ausencias siguen informándose como
    estructuras pendientes (diferencias históricas legítimas), mientras que
    lo presente pero contradictorio con el esquema conocido bloquea.
    """
    hallazgos = []
    informacion = {}
    for tabla in _TIPOS_COLUMNAS_ESPERADOS:
        if tabla not in tablas:
            continue
        cursor.execute(f"PRAGMA table_info({tabla})")
        columnas = {fila[1]: fila for fila in cursor.fetchall()}
        informacion[tabla] = columnas
        for columna, tipo in _TIPOS_COLUMNAS_ESPERADOS[tabla].items():
            if columna in columnas and str(columnas[columna][2] or "").strip().upper() != tipo:
                hallazgos.append(f"columna_tipo_incompatible:{tabla}.{columna}")
        for columna in _COLUMNAS_NOT_NULL_ESPERADAS.get(tabla, ()):
            if columna in columnas and not columnas[columna][3]:
                hallazgos.append(f"columna_not_null_ausente:{tabla}.{columna}")

    for tabla, clave in _RESTRICCIONES_UNICAS_ESPERADAS:
        if tabla not in informacion or not set(clave).issubset(informacion[tabla]):
            continue
        cursor.execute(f"PRAGMA index_list({tabla})")
        unicos = [fila[1] for fila in cursor.fetchall() if fila[2] == 1 and fila[4] == 0]
        encontrada = False
        for indice in unicos:
            cursor.execute('PRAGMA index_info("' + indice.replace('"', '""') + '")')
            if tuple(fila[2] for fila in cursor.fetchall()) == clave:
                encontrada = True
        if not encontrada:
            hallazgos.append(f"restriccion_unica_ausente:{tabla}({','.join(clave)})")

    for tabla, columna, padre in _CLAVES_FORANEAS_ESPERADAS:
        if tabla not in informacion or columna not in informacion[tabla]:
            continue
        cursor.execute(f"PRAGMA foreign_key_list({tabla})")
        if not any(
            fila[3] == columna and str(fila[2]).lower() == padre and fila[4] in ("id", None)
            for fila in cursor.fetchall()
        ):
            hallazgos.append(f"clave_foranea_incompatible:{tabla}.{columna}")

    if "emisor_fiscal_arca_config" in informacion:
        cursor.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='emisor_fiscal_arca_config'"
        )
        sql_tabla = re.sub(r"\s+", "", str(cursor.fetchone()[0] or "")).lower()
        if "check(ambiente_arcain('homologacion','produccion'))" not in sql_tabla:
            hallazgos.append("restriccion_check_ausente:emisor_fiscal_arca_config.ambiente_arca")

    catalogo = {
        (nombre, tabla)
        for nombre, tabla, _sql in _DEFINICIONES_INDICES_FISCALES_ACTUALES + _DEFINICIONES_INDICES_FISCALES_HISTORICAS
    }
    for nombre, tabla in sorted(catalogo):
        if tabla not in tablas:
            continue
        try:
            _validar_indice_fiscal_sqlite(cursor, nombre, tabla)
        except ValueError:
            hallazgos.append(f"indice_fiscal_incompatible:{nombre}")
    return hallazgos


def inspeccionar_estado_base_sqlite(conexion, *, instalacion_nueva_confirmada=False):
    """Inspecciona una conexión SQLite existente usando solo metadatos y SELECT.

    No abre rutas, no ejecuta crear_base ni altera el esquema. Como todavía no
    hay una versión oficial del esquema, ninguna base histórica puede resultar
    ACTUAL en esta fase. Verifica integridad (quick_check, foreign_key_check),
    application_id, tablas de versionado y la estructura fiscal presente; ante
    cualquier duda clasifica de forma conservadora. Ninguna clasificación autoriza.
    """
    try:
        cursor = conexion.cursor()
        cursor.execute("PRAGMA user_version")
        fila_version = cursor.fetchone()
        if not fila_version or isinstance(fila_version[0], bool) or not isinstance(fila_version[0], int):
            return ResultadoInspeccionBaseSQLite(
                "BLOQUEADA", motivos=("No se pudo leer PRAGMA user_version de forma confiable.",)
            )
        version_sqlite = int(fila_version[0])
        version_registrada = version_sqlite if version_sqlite != 0 else None

        cursor.execute("PRAGMA quick_check")
        if [tuple(fila) for fila in cursor.fetchall()] != [("ok",)]:
            return ResultadoInspeccionBaseSQLite(
                "BLOQUEADA",
                version_registrada=version_registrada,
                motivos=("integridad_sqlite_fallida: PRAGMA quick_check no devolvió 'ok'.",),
            )

        cursor.execute("PRAGMA application_id")
        fila_aplicacion = cursor.fetchone()
        if (
            not fila_aplicacion or isinstance(fila_aplicacion[0], bool)
            or not isinstance(fila_aplicacion[0], int)
        ):
            return ResultadoInspeccionBaseSQLite(
                "BLOQUEADA", version_registrada=version_registrada,
                motivos=("No se pudo leer PRAGMA application_id de forma confiable.",),
            )
        application_id = fila_aplicacion[0]

        fk_no_concluyente = False
        try:
            cursor.execute("PRAGMA foreign_key_check")
            tablas_con_huerfanos = sorted({str(fila[0]) for fila in cursor.fetchall()})
        except sqlite3.Error:
            # Padre ausente o sin clave compatible: no se puede afirmar que no haya huérfanos.
            tablas_con_huerfanos = []
            fk_no_concluyente = True

        cursor.execute(
            "SELECT type, name FROM sqlite_master "
            "WHERE type IN ('table', 'view', 'trigger') AND name NOT LIKE 'sqlite_%' ORDER BY type, name"
        )
        objetos = cursor.fetchall()
        tablas = {nombre for tipo, nombre in objetos if tipo == "table"}
        marcadores_no_reconocidos = {
            nombre for nombre in tablas if nombre.casefold() in _MARCADORES_VERSION_NO_RECONOCIDOS
        }

        # FM Master Gestión no define triggers legítimos: solo se leen sus metadatos, sin ejecutar su SQL.
        triggers_no_reconocidos = []
        for esquema, prefijo in (
            ("sqlite_master", "trigger_no_reconocido"),
            ("sqlite_temp_master", "trigger_temporal_no_reconocido"),
        ):
            cursor.execute(f"SELECT name, tbl_name FROM {esquema} WHERE type='trigger' ORDER BY name, tbl_name")
            triggers_no_reconocidos.extend(
                f"{prefijo}:{nombre}({tabla_trigger})" for nombre, tabla_trigger in cursor.fetchall()
            )

        if not objetos and version_sqlite == 0 and application_id == 0:
            if triggers_no_reconocidos:
                return ResultadoInspeccionBaseSQLite(
                    "BLOQUEADA",
                    motivos=(
                        "Base vacía bloqueada: la conexión tiene triggers no reconocidos.",
                        *triggers_no_reconocidos,
                    ),
                )
            if instalacion_nueva_confirmada is True:
                return ResultadoInspeccionBaseSQLite(
                    "NUEVA", motivos=("Base vacía; instalación nueva confirmada explícitamente por el llamador.",)
                )
            return ResultadoInspeccionBaseSQLite(
                "BLOQUEADA",
                motivos=("Base vacía bloqueada: falta confirmación explícita de instalación nueva.",),
            )

        motivos = []
        estructuras_pendientes = []
        condiciones_pendientes = []
        advertencias = []
        columnas_por_tabla = {}
        tablas_esenciales_ausentes = []
        claves_primarias_incompatibles = []

        for tabla, columnas_esperadas in _ESTRUCTURAS_INSPECCION_ESPERADAS.items():
            if tabla not in tablas:
                estructuras_pendientes.append(f"tabla:{tabla}")
                if tabla not in _TABLAS_EXTENSION_HISTORICA:
                    tablas_esenciales_ausentes.append(tabla)
                continue
            cursor.execute(f"PRAGMA table_info({tabla})")
            informacion_columnas = cursor.fetchall()
            columnas = {columna[1] for columna in informacion_columnas}
            if tabla not in _TABLAS_EXTENSION_HISTORICA:
                clave_primaria = [columna for columna in informacion_columnas if columna[5] != 0]
                if not (
                    len(clave_primaria) == 1
                    and clave_primaria[0][1] == "id"
                    and clave_primaria[0][2].strip().upper() == "INTEGER"
                    and clave_primaria[0][5] == 1
                ):
                    claves_primarias_incompatibles.append(tabla)
            columnas_por_tabla[tabla] = columnas
            estructuras_pendientes.extend(
                f"columna:{tabla}.{columna}"
                for columna in columnas_esperadas
                if columna not in columnas
            )

        for nombre, tabla, clave, condicion in _INDICES_UNICOS_INSPECCION_ESPERADOS:
            cursor.execute(
                "SELECT tbl_name, sql FROM sqlite_master WHERE type='index' AND name=?", (nombre,)
            )
            indice = cursor.fetchone()
            esperado_sql = _normalizar_sql_indice(
                f"CREATE UNIQUE INDEX IF NOT EXISTS {nombre} ON {tabla}({clave}) WHERE {condicion}"
            )
            if indice is None:
                estructuras_pendientes.append(f"indice:{nombre}")
            else:
                sql_actual = _normalizar_sql_indice(str(indice[1] or ""))
                if indice[0] != tabla or sql_actual != esperado_sql:
                    estructuras_pendientes.append(f"indice_incompatible:{nombre}")

        duplicados = []

        def contar_grupo_duplicado(tabla, clave, condicion):
            cursor.execute(
                f"SELECT 1 FROM {tabla} WHERE {condicion} GROUP BY {clave} HAVING COUNT(*) > 1 LIMIT 1"
            )
            return cursor.fetchone() is not None

        consultas_duplicados = (
            ("emisor_fiscal_arca_config", "emisor_fiscal_id, ambiente_arca", "1=1"),
            ("resumenes", "numero", "numero IS NOT NULL"),
            ("notificaciones", "clave", "clave IS NOT NULL"),
            ("usuarios", "usuario", "usuario IS NOT NULL"),
        )
        for tabla, clave, condicion in consultas_duplicados:
            columnas_clave = {parte.strip() for parte in clave.split(",")}
            if tabla in columnas_por_tabla and columnas_clave.issubset(columnas_por_tabla[tabla]):
                if contar_grupo_duplicado(tabla, clave, condicion):
                    duplicados.append(f"duplicados:{tabla}({clave})")

        columnas_factura = columnas_por_tabla.get("factura_arca", set())
        identidad_factura = {
            "ambiente_arca", "emisor_id", "punto_venta_num", "tipo_comprobante_num", "numero_comprobante_num",
        }
        if identidad_factura.issubset(columnas_factura):
            utilizables = (
                "numero_comprobante_num IS NOT NULL AND emisor_id > 0 AND punto_venta_num > 0 "
                "AND tipo_comprobante_num > 0 AND numero_comprobante_num > 0"
            )
            if contar_grupo_duplicado(
                "factura_arca", "ambiente_arca, emisor_id, punto_venta_num, tipo_comprobante_num, numero_comprobante_num",
                f"ambiente_arca IS NOT NULL AND {utilizables}",
            ) or contar_grupo_duplicado(
                "factura_arca", "emisor_id, punto_venta_num, tipo_comprobante_num, numero_comprobante_num",
                f"ambiente_arca IS NULL AND {utilizables}",
            ):
                duplicados.append("duplicados:factura_arca.identidad_fiscal")

        if {"emisor_id", "punto_venta", "tipo_comprobante", "numero_factura"}.issubset(columnas_factura):
            columnas_proyeccion = (
                "ambiente_arca", "emisor_id", "punto_venta", "tipo_comprobante", "numero_factura",
                "punto_venta_num", "tipo_comprobante_num", "numero_comprobante_num",
            )
            seleccion_proyeccion = ", ".join(
                columna if columna in columnas_factura else f"NULL AS {columna}"
                for columna in columnas_proyeccion
            )
            # La selección y la validez conservan las comparaciones de SQLite de la migración y los índices.
            cursor.execute(
                f"SELECT {', '.join(columnas_proyeccion)}, emisor_id > 0, "
                "punto_venta_num IS NULL OR tipo_comprobante_num IS NULL OR "
                "(TRIM(COALESCE(numero_factura, '')) <> '' AND numero_comprobante_num IS NULL), "
                "punto_venta_num > 0 AND tipo_comprobante_num > 0 AND numero_comprobante_num > 0 "
                f"FROM (SELECT {seleccion_proyeccion} FROM factura_arca)"
            )
            identidades_proyectadas = set()
            colision_proyectada = False
            for (ambiente, emisor, punto_venta, tipo, numero, punto_num, tipo_num, numero_num,
                 emisor_utilizable, requiere_normalizacion, identidad_utilizable) in cursor:
                if requiere_normalizacion:
                    proyectada = normalizar_identidad_factura(punto_venta, tipo, numero)
                    if not (
                        (str(numero or "").strip() and proyectada[0] is None)
                        or proyectada[0] is None or proyectada[1] is None
                    ):
                        punto_num, tipo_num, numero_num = proyectada
                        identidad_utilizable = all(valor is not None and valor > 0 for valor in proyectada)
                if emisor_utilizable and identidad_utilizable:
                    clave_proyectada = (ambiente, emisor, punto_num, tipo_num, numero_num)
                    if clave_proyectada in identidades_proyectadas:
                        colision_proyectada = True
                    identidades_proyectadas.add(clave_proyectada)
            if colision_proyectada:
                duplicados.append("duplicados:factura_arca.identidad_fiscal_proyectada")

        contradicciones_fiscales = []
        columnas_normalizadas = {"punto_venta_num", "tipo_comprobante_num", "numero_comprobante_num"}
        textos_fiscales = {"punto_venta", "tipo_comprobante", "numero_factura"}
        if columnas_normalizadas.issubset(columnas_factura) and textos_fiscales.intersection(columnas_factura):
            columnas_comparacion = (
                "punto_venta", "tipo_comprobante", "numero_factura",
                "punto_venta_num", "tipo_comprobante_num", "numero_comprobante_num",
            )
            seleccion_comparacion = ", ".join(
                columna if columna in columnas_factura else f"NULL AS {columna}"
                for columna in columnas_comparacion
            )
            cursor.execute(f"SELECT {seleccion_comparacion} FROM factura_arca")
            for punto_venta, tipo, numero, punto_num, tipo_num, numero_num in cursor:
                try:
                    punto_textual = normalizar_punto_venta(punto_venta)
                except ValueError:
                    # Un texto no interpretable no demuestra una contradicción.
                    punto_textual = None
                tipo_textual = normalizar_tipo_comprobante(tipo)
                separado = separar_numero_factura(numero)
                comparaciones = (
                    (punto_num, punto_textual),
                    (punto_num, separado[0] if separado is not None else None),
                    (numero_num, separado[1] if separado is not None else None),
                    (tipo_num, tipo_textual),
                )
                if any(
                    isinstance(guardado, int) and not isinstance(guardado, bool) and guardado > 0
                    and textual is not None and guardado != textual
                    for guardado, textual in comparaciones
                ):
                    contradicciones_fiscales.append("contradiccion:factura_arca.identidad_fiscal")
                    break

        # Reproduce idx_factura_arca_cae_unico / _historico_unico: TRIM de SQLite, separado por ambiente.
        if "cae" in columnas_factura:
            cae_utilizable = "TRIM(COALESCE(cae, '')) <> ''"
            if "ambiente_arca" in columnas_factura:
                cae_duplicado = contar_grupo_duplicado(
                    "factura_arca", "ambiente_arca, TRIM(cae)", f"ambiente_arca IS NOT NULL AND {cae_utilizable}"
                ) or contar_grupo_duplicado(
                    "factura_arca", "TRIM(cae)", f"ambiente_arca IS NULL AND {cae_utilizable}"
                )
            else:
                cae_duplicado = contar_grupo_duplicado("factura_arca", "TRIM(cae)", cae_utilizable)
            if cae_duplicado:
                duplicados.append("duplicados:factura_arca.cae")

        columnas_intento = columnas_por_tabla.get("intentos_emision_arca", set())
        identidad_intento = {
            "ambiente_arca", "cuit_emisor", "punto_venta", "tipo_comprobante", "numero_planificado", "estado",
        }
        if identidad_intento.issubset(columnas_intento):
            clave_intento = "cuit_emisor, punto_venta, tipo_comprobante, numero_planificado"
            activos = (
                "TRIM(COALESCE(cuit_emisor, '')) <> '' AND punto_venta > 0 AND tipo_comprobante > 0 "
                "AND numero_planificado > 0 AND estado IN ('PENDIENTE_RECONCILIAR', 'ENVIANDO', 'CONFLICTO_MANUAL')"
            )
            if contar_grupo_duplicado(
                "intentos_emision_arca", f"ambiente_arca, {clave_intento}",
                f"ambiente_arca IS NOT NULL AND {activos}",
            ) or contar_grupo_duplicado(
                "intentos_emision_arca", clave_intento, f"ambiente_arca IS NULL AND {activos}",
            ):
                duplicados.append("duplicados:intentos_emision_arca.clave_activa")

        def contar_filas(tabla, condicion):
            cursor.execute(f"SELECT COUNT(*) FROM {tabla} WHERE {condicion}")
            return int(cursor.fetchone()[0] or 0)

        columnas_resumenes = columnas_por_tabla.get("resumenes", set())
        if {"estado_facturacion"}.issubset(columnas_resumenes):
            cantidad = contar_filas(
                "resumenes", "estado_facturacion IS NULL OR TRIM(estado_facturacion)=''"
            )
            if cantidad:
                condiciones_pendientes.append(f"resumenes.estado_facturacion_sin_valor:{cantidad}")

        columnas_conceptos = columnas_por_tabla.get("resumen_conceptos", set())
        columnas_servicios = columnas_por_tabla.get("servicios", set())
        if (
            {"servicio_id", "fecha_inicio"}.issubset(columnas_conceptos)
            and {"id", "fecha_inicio"}.issubset(columnas_servicios)
        ):
            cantidad = contar_filas(
                "resumen_conceptos rc JOIN servicios s ON s.id=rc.servicio_id",
                "rc.fecha_inicio IS NULL AND s.fecha_inicio IS NOT NULL",
            )
            if cantidad:
                condiciones_pendientes.append(f"resumen_conceptos.fecha_inicio_backfill:{cantidad}")
        if (
            {"servicio_id", "fecha_fin"}.issubset(columnas_conceptos)
            and {"id", "fecha_fin"}.issubset(columnas_servicios)
        ):
            cantidad = contar_filas(
                "resumen_conceptos rc JOIN servicios s ON s.id=rc.servicio_id",
                "rc.fecha_fin IS NULL AND s.fecha_fin IS NOT NULL",
            )
            if cantidad:
                condiciones_pendientes.append(f"resumen_conceptos.fecha_fin_backfill:{cantidad}")

        if identidad_factura.issubset(columnas_factura) and {
            "numero_factura", "punto_venta", "tipo_comprobante",
        }.issubset(columnas_factura):
            cantidad = contar_filas(
                "factura_arca",
                "TRIM(COALESCE(numero_factura,''))<>'' AND "
                "(punto_venta_num IS NULL OR tipo_comprobante_num IS NULL OR numero_comprobante_num IS NULL)",
            )
            if cantidad:
                condiciones_pendientes.append(f"factura_arca.identidad_normalizada_backfill:{cantidad}")

        for tabla in ("factura_arca", "intentos_emision_arca"):
            columnas = columnas_por_tabla.get(tabla, set())
            if "ambiente_arca" in columnas:
                cantidad = contar_filas(tabla, "ambiente_arca IS NULL")
                if cantidad:
                    advertencias.append(
                        f"{tabla}.ambiente_historico_desconocido:{cantidad}; "
                        "requiere revisión manual y no se inferirá"
                    )

        incompatibilidades_estructurales = _incompatibilidades_estructurales_sqlite(cursor, tablas)

        if marcadores_no_reconocidos or version_registrada is not None or application_id != 0:
            if version_registrada is not None:
                motivos.append(
                    f"PRAGMA user_version={version_registrada} no pertenece a una versión reconocida por este detector."
                )
            if application_id != 0:
                motivos.append(
                    f"PRAGMA application_id={application_id} no pertenece a una aplicación reconocida por este detector."
                )
            if marcadores_no_reconocidos:
                motivos.append(
                    "Se encontraron tablas de versión no reconocidas: "
                    + ", ".join(sorted(marcadores_no_reconocidos))
                    + "."
                )
            estado = "VERSION_INCOMPATIBLE"
        elif (
            duplicados or tablas_esenciales_ausentes or claves_primarias_incompatibles
            or triggers_no_reconocidos or contradicciones_fiscales
            or incompatibilidades_estructurales or tablas_con_huerfanos or fk_no_concluyente
        ):
            motivos.extend(
                f"tabla_esencial_ausente:{tabla}; no se recreará automáticamente"
                for tabla in tablas_esenciales_ausentes
            )
            if duplicados:
                motivos.append("Hay duplicados que impedirían crear restricciones únicas con seguridad.")
            estado = "BLOQUEADA"
        elif estructuras_pendientes or condiciones_pendientes:
            motivos.append("Faltan estructuras o backfills conocidos del esquema inspeccionado.")
            estado = "INCOMPLETA"
        else:
            motivos.append(
                "No hay marcador de versión reconocido; la base no se considera ACTUAL aunque su estructura coincida."
            )
            estado = "HISTORICA_SIN_VERSION"

        if not objetos and version_sqlite == 0 and instalacion_nueva_confirmada is not True:
            motivos.append("Base vacía sin confirmación explícita de instalación nueva.")

        motivos.extend(f"clave_primaria_incompatible:{tabla}" for tabla in claves_primarias_incompatibles)
        motivos.extend(triggers_no_reconocidos)
        motivos.extend(duplicados)
        motivos.extend(contradicciones_fiscales)
        motivos.extend(f"estructura_incompatible:{hallazgo}" for hallazgo in incompatibilidades_estructurales)
        motivos.extend(f"clave_foranea_huerfana:{tabla}" for tabla in tablas_con_huerfanos)
        if fk_no_concluyente:
            motivos.append("clave_foranea_no_verificable: PRAGMA foreign_key_check no fue concluyente.")
        return ResultadoInspeccionBaseSQLite(
            estado=estado,
            version_registrada=version_registrada,
            motivos=tuple(motivos),
            estructuras_pendientes=tuple(estructuras_pendientes),
            condiciones_pendientes=tuple(condiciones_pendientes),
            advertencias=tuple(advertencias),
        )
    except Exception as error:
        return ResultadoInspeccionBaseSQLite(
            "BLOQUEADA",
            motivos=(f"No se pudo inspeccionar la conexión SQLite de forma confiable ({type(error).__name__}).",),
        )

def migrar_factura_arca_columnas_normalizadas(cur):
    for columna in ("punto_venta_num", "tipo_comprobante_num", "numero_comprobante_num"):
        agregar_columna_si_falta(cur, "factura_arca", columna, "INTEGER")

    cur.execute(
        "SELECT id, punto_venta, tipo_comprobante, numero_factura "
        "FROM factura_arca WHERE punto_venta_num IS NULL OR tipo_comprobante_num IS NULL "
        "OR (TRIM(COALESCE(numero_factura, '')) <> '' AND numero_comprobante_num IS NULL)"
    )
    for factura_id, punto_venta, tipo_comprobante, numero_factura in cur.fetchall():
        punto_num, tipo_num, numero_num = normalizar_identidad_factura(
            punto_venta, tipo_comprobante, numero_factura
        )
        if str(numero_factura or "").strip() and punto_num is None:
            print(f"MIGRACION factura_arca {factura_id}: identidad fiscal contradictoria; sin cambios.")
            continue
        if punto_num is None or tipo_num is None:
            continue
        cur.execute(
            "UPDATE factura_arca SET punto_venta_num=?, tipo_comprobante_num=?, numero_comprobante_num=? WHERE id=?",
            (punto_num, tipo_num, numero_num, factura_id),
        )


def migrar_factura_arca_identidad_receptor(cur):
    """Agrega columnas nullable para DocTipo/DocNro del receptor. Sin backfill: los
    historicos no tienen evidencia persistida del valor exactamente enviado a ARCA."""
    for columna in ("tipo_documento_receptor", "documento_receptor"):
        agregar_columna_si_falta(cur, "factura_arca", columna, "INTEGER")


def migrar_factura_arca_snapshot_fiscal(cur):
    for columna, definicion in (
        ("snapshot_fiscal_json", "TEXT"),
        ("snapshot_version", "INTEGER"),
        ("snapshot_hash", "TEXT"),
    ):
        agregar_columna_si_falta(cur, "factura_arca", columna, definicion)


def migrar_factura_arca_ambiente(cur):
    agregar_columna_si_falta(cur, "factura_arca", "ambiente_arca", "TEXT")


def completar_ambiente_factura_arca_desde_snapshot(cur):
    """Backfill controlado: nunca se ejecuta durante la apertura de la base."""
    cur.execute("PRAGMA table_info(factura_arca)")
    columnas = {fila[1] for fila in cur.fetchall()}
    requeridas = {
        "ambiente_arca", "snapshot_fiscal_json", "snapshot_version", "snapshot_hash",
        "punto_venta_num", "tipo_comprobante_num", "numero_comprobante_num",
    }
    if not requeridas.issubset(columnas):
        raise ValueError("Faltan columnas de factura_arca para completar ambiente.")
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='emisores_facturacion'")
    if not cur.fetchone():
        raise ValueError("Falta emisores_facturacion para verificar CUIT histórico.")

    cur.execute(
        "SELECT f.id, f.cliente_id, f.emisor_id, f.punto_venta, f.tipo_comprobante, "
        "f.numero_factura, f.cae, f.punto_venta_num, f.tipo_comprobante_num, "
        "f.numero_comprobante_num, f.snapshot_fiscal_json, f.snapshot_version, f.snapshot_hash, "
        "e.cuit FROM factura_arca f LEFT JOIN emisores_facturacion e ON e.id=f.emisor_id "
        "WHERE f.ambiente_arca IS NULL AND f.snapshot_fiscal_json IS NOT NULL"
    )
    actualizadas = 0
    for (factura_id, cliente_id, emisor_id, punto_venta, tipo, numero, cae, pv_num,
         tipo_num, numero_num, json_texto, version, hash_texto, cuit_emisor) in cur.fetchall():
        validacion = validar_integridad_snapshot(json_texto, version, hash_texto)
        if validacion.codigo != CODIGO_VALIDO:
            continue
        snapshot = validacion.snapshot
        emisor = snapshot["emisor"]
        comprobante = snapshot["comprobante"]
        clave_textual = normalizar_identidad_factura(punto_venta, tipo, numero)
        clave_snapshot = (
            comprobante["punto_venta_num"], comprobante["tipo_comprobante_num"],
            comprobante["numero_comprobante_num"],
        )
        if (
            None in clave_textual or clave_textual != clave_snapshot
            or any(actual is not None and actual != esperado for actual, esperado in zip(
                (pv_num, tipo_num, numero_num), clave_snapshot
            ))
            or int(emisor_id) != emisor["emisor_id"]
            or int(cliente_id) != snapshot["receptor"]["cliente_id"]
            or not cuit_emisor
            or "".join(caracter for caracter in cuit_emisor if caracter.isdigit()) != emisor["cuit"]
            or str(numero or "").strip() != comprobante["numero_textual"]
            or not str(cae or "").strip()
            or str(cae).strip() != snapshot["autorizacion"]["cae"]
        ):
            continue
        cur.execute(
            "UPDATE factura_arca SET ambiente_arca=? WHERE id=? AND ambiente_arca IS NULL",
            (snapshot["ambiente"], factura_id),
        )
        actualizadas += cur.rowcount
    return actualizadas


def migrar_factura_arca_ruta_pdf(cur):
    """Agrega columnas nullable para la ubicacion operativa del PDF fiscal.
    Sin backfill: los historicos quedan con ambos valores NULL."""
    for columna in ("ruta_pdf_relativa", "ruta_pdf_absoluta"):
        agregar_columna_si_falta(cur, "factura_arca", columna, "TEXT")


def _columnas_tabla(cur, nombre_tabla):
    cur.execute(f"PRAGMA table_info({nombre_tabla})")
    return {fila[1] for fila in cur.fetchall()}


def _planificar_indices_fiscales(cur, destinos):
    """Solo lectura: certifica destinos, estructuras, indices y ausencia de duplicados.

    Se llama dentro del bloque protegido, antes de cualquier ALTER/DROP/CREATE.
    Si falta ambiente_arca, una proyeccion NULL modela su incorporacion sin backfill.
    Devuelve el plan y las tablas que requieren esa columna; no autoriza SQL ajeno.
    """
    definiciones = _prevalidar_destinos_indices_fiscales()
    plan = []
    sin_ambiente = set()
    for nombre, tabla, clave, condicion in destinos:
        definicion = _validar_solicitud_indice_fiscal(nombre, clave, condicion, tabla)
        if definicion not in definiciones:
            raise ValueError(f"Destino de indice fiscal incompatible: {nombre}.")
        estado = _validar_indice_fiscal_sqlite(cur, nombre, tabla)
        cur.execute(f"PRAGMA main.table_info({tabla})")
        columnas = {fila[1] for fila in cur.fetchall()}
        necesarias = {
            columna for columna in _COLUMNAS_CLAVE_INDICES_FISCALES[("ACTUAL", nombre)]
            if columna is not None
        }
        if tabla == "factura_arca":
            necesarias.add("cae" if "cae" in clave else "numero_comprobante_num")
        else:
            necesarias.add("estado")
        faltantes = necesarias - columnas - {"ambiente_arca"}
        if faltantes:
            raise ValueError(f"Columnas fiscales ausentes en main.{tabla}: {sorted(faltantes)}.")
        cur.execute(f"PRAGMA main.table_list({tabla})")
        tablas = [fila for fila in cur.fetchall() if fila[0] == "main" and fila[1] == tabla]
        if len(tablas) != 1 or tablas[0][2] != "table" or tablas[0][4]:
            raise ValueError(f"Se requiere una tabla fiscal rowid ordinaria en main: {tabla}.")
        fuente = f"main.{tabla}"
        if "ambiente_arca" not in columnas:
            sin_ambiente.add(tabla)
            fuente = f"(SELECT *, NULL AS ambiente_arca FROM main.{tabla})"
        cur.execute(
            f"SELECT {clave}, COUNT(*) FROM {fuente} "
            f"WHERE {condicion} GROUP BY {clave} HAVING COUNT(*) > 1 LIMIT 1"
        )
        if cur.fetchone() is not None:
            raise sqlite3.IntegrityError(f"Duplicados incompatibles con el indice fiscal {nombre}.")
        plan.append((*definicion, estado))
    return tuple(plan), sin_ambiente


def _aplicar_plan_indices_fiscales(cur, plan, sin_ambiente):
    """Aplica un plan cerrado dentro del SAVEPOINT del llamador y verifica cada destino."""
    for tabla in sorted(sin_ambiente):
        cur.execute(f"ALTER TABLE main.{tabla} ADD COLUMN ambiente_arca TEXT")
    for nombre, tabla, sql, estado in plan:
        if estado == "HISTORICA":
            cur.execute(f"DROP INDEX main.{nombre}")
        if estado != "ACTUAL":
            cur.execute(sql.replace("INDEX IF NOT EXISTS ", "INDEX IF NOT EXISTS main.", 1))
        if _validar_indice_fiscal_sqlite(cur, nombre, tabla) != "ACTUAL":
            raise ValueError(f"El indice fiscal no quedo ACTUAL: {nombre}.")


def _migrar_indice_factura_arca(cur, nombre_indice, clave, condicion, tabla="factura_arca"):
    """Migra un destino catalogado bajo proteccion propia, sin confirmar al llamador."""
    _prevalidar_destinos_indices_fiscales()
    _validar_solicitud_indice_fiscal(nombre_indice, clave, condicion, tabla)
    with _transaccion_indices_fiscales(cur):
        plan, sin_ambiente = _planificar_indices_fiscales(
            cur, ((nombre_indice, tabla, clave, condicion),)
        )
        _aplicar_plan_indices_fiscales(cur, plan, sin_ambiente)


def migrar_indices_unicos_factura_arca(cur):
    """Migra los cuatro destinos como grupo atomico, sin atribuir ambiente ni confirmar."""
    _prevalidar_destinos_indices_fiscales()
    destinos = tuple(d for d in _DESTINOS_INDICES_FISCALES if d[1] == "factura_arca")
    with _transaccion_indices_fiscales(cur):
        plan, sin_ambiente = _planificar_indices_fiscales(cur, destinos)
        _aplicar_plan_indices_fiscales(cur, plan, sin_ambiente)


def sumar_un_mes(fecha):
    anio = fecha.year + (1 if fecha.month == 12 else 0)
    mes = 1 if fecha.month == 12 else fecha.month + 1
    dia = min(fecha.day, calendar.monthrange(anio, mes)[1])
    return date(anio, mes, dia)


def crear_tabla_intentos_emision_arca(cur):
    cur.execute("""
    CREATE TABLE IF NOT EXISTS intentos_emision_arca(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        resumen_id INTEGER NOT NULL,
        cliente_id INTEGER NOT NULL,
        emisor_fiscal_id INTEGER NOT NULL,
        emisor_id INTEGER NOT NULL,
        cuit_emisor TEXT NOT NULL,
        punto_venta INTEGER NOT NULL,
        tipo_comprobante INTEGER NOT NULL,
        numero_planificado INTEGER NOT NULL,
        fecha_comprobante TEXT NOT NULL,
        concepto INTEGER NOT NULL,
        tipo_documento INTEGER NOT NULL,
        documento_receptor INTEGER NOT NULL,
        condicion_iva_receptor_id INTEGER NOT NULL,
        importe_total TEXT NOT NULL,
        importe_neto TEXT NOT NULL,
        importe_iva TEXT NOT NULL,
        importe_exento TEXT NOT NULL,
        importe_no_gravado TEXT NOT NULL,
        importe_tributos TEXT NOT NULL,
        moneda TEXT NOT NULL,
        cotizacion TEXT NOT NULL,
        alicuotas_iva TEXT NOT NULL DEFAULT '[]',
        estado TEXT NOT NULL,
        cae TEXT,
        vencimiento_cae TEXT,
        error_codigo TEXT,
        error_mensaje TEXT,
        detalle_tecnico TEXT,
        factura_arca_id INTEGER,
        creado_en TEXT NOT NULL,
        actualizado_en TEXT NOT NULL,
        reconciliado_en TEXT,
        FOREIGN KEY(resumen_id) REFERENCES resumenes(id),
        FOREIGN KEY(cliente_id) REFERENCES clientes(id),
        FOREIGN KEY(emisor_fiscal_id) REFERENCES emisores_fiscales(id),
        FOREIGN KEY(emisor_id) REFERENCES emisores_facturacion(id),
        FOREIGN KEY(factura_arca_id) REFERENCES factura_arca(id)
    )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_intentos_emision_arca_estado ON intentos_emision_arca(estado, creado_en)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_intentos_emision_arca_resumen ON intentos_emision_arca(resumen_id)")
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_intentos_emision_arca_clave_fiscal "
        "ON intentos_emision_arca(cuit_emisor, punto_venta, tipo_comprobante, numero_planificado)"
    )
    migrar_intentos_emision_arca_contexto_fiscal(cur)
    migrar_indices_activos_intentos_emision_arca(cur)


def migrar_intentos_emision_arca_ambiente(cur):
    # Sin DEFAULT ni backfill: NULL significa ambiente historico/desconocido.
    agregar_columna_si_falta(cur, "intentos_emision_arca", "ambiente_arca", "TEXT")


def migrar_indices_activos_intentos_emision_arca(cur):
    """Verifica ambos reemplazos antes de retirar el global historico; nunca confirma."""
    _prevalidar_destinos_indices_fiscales()
    tabla = "intentos_emision_arca"
    global_historico = "idx_intentos_emision_arca_clave_activa"
    destinos = tuple(d for d in _DESTINOS_INDICES_FISCALES if d[1] == tabla)
    with _transaccion_indices_fiscales(cur):
        estado_global = _validar_indice_fiscal_sqlite(cur, global_historico, tabla)
        plan, sin_ambiente = _planificar_indices_fiscales(cur, destinos)
        _aplicar_plan_indices_fiscales(cur, plan, sin_ambiente)
        if estado_global == "HISTORICA":
            if _validar_indice_fiscal_sqlite(cur, global_historico, tabla) != "HISTORICA":
                raise ValueError("El indice global historico cambio durante la migracion.")
            cur.execute(f"DROP INDEX main.{global_historico}")
        if _validar_indice_fiscal_sqlite(cur, global_historico, tabla) != "AUSENTE":
            raise ValueError("El indice global historico no fue retirado.")


def migrar_intentos_emision_arca_contexto_fiscal(cur):
    for columna, definicion in (
        ("contexto_fiscal_json", "TEXT"),
        ("contexto_fiscal_version", "INTEGER"),
        ("contexto_fiscal_hash", "TEXT"),
    ):
        agregar_columna_si_falta(cur, "intentos_emision_arca", columna, definicion)


def crear_tabla_emisor_fiscal_arca_config(cur):
    cur.execute("""
    CREATE TABLE IF NOT EXISTS emisor_fiscal_arca_config(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        emisor_fiscal_id INTEGER NOT NULL,
        ambiente_arca TEXT NOT NULL CHECK(ambiente_arca IN ('HOMOLOGACION', 'PRODUCCION')),
        punto_venta TEXT,
        ruta_certificado TEXT,
        ruta_clave_privada TEXT,
        carpeta_facturas TEXT,
        UNIQUE(emisor_fiscal_id, ambiente_arca),
        FOREIGN KEY(emisor_fiscal_id) REFERENCES emisores_fiscales(id)
    )
    """)


def migrar_emisor_fiscal_arca_config(cur):
    resultado = {"creadas": 0, "identicas": 0, "invalidas": 0, "conflictos": 0}
    cur.execute("SAVEPOINT migracion_emisor_fiscal_arca_config")
    try:
        crear_tabla_emisor_fiscal_arca_config(cur)
        cur.execute(
            "SELECT id, ambiente_arca, punto_venta, ruta_certificado, ruta_clave_privada, "
            "carpeta_facturas FROM emisores_fiscales ORDER BY id"
        )
        for emisor_id, ambiente_legacy, *configuracion in cur.fetchall():
            try:
                ambiente = normalizar_ambiente_arca(ambiente_legacy)
            except AmbienteArcaInvalidoError:
                resultado["invalidas"] += 1
                print(f"ADVERTENCIA: emisor fiscal {emisor_id}: ambiente legacy no reconocido; configuracion conservada sin migrar.")
                continue
            cur.execute(
                "SELECT punto_venta, ruta_certificado, ruta_clave_privada, carpeta_facturas "
                "FROM emisor_fiscal_arca_config WHERE emisor_fiscal_id=? AND ambiente_arca=?",
                (emisor_id, ambiente),
            )
            existente = cur.fetchone()
            if existente is not None:
                if existente == tuple(configuracion):
                    resultado["identicas"] += 1
                else:
                    resultado["conflictos"] += 1
                    print(f"ADVERTENCIA: emisor fiscal {emisor_id}, {ambiente}: conflicto con configuracion hija; ambas configuraciones conservadas.")
                continue
            cur.execute(
                "INSERT INTO emisor_fiscal_arca_config(emisor_fiscal_id, ambiente_arca, "
                "punto_venta, ruta_certificado, ruta_clave_privada, carpeta_facturas) "
                "VALUES(?,?,?,?,?,?)",
                (emisor_id, ambiente, *configuracion),
            )
            resultado["creadas"] += 1
    except Exception:
        cur.execute("ROLLBACK TO SAVEPOINT migracion_emisor_fiscal_arca_config")
        cur.execute("RELEASE SAVEPOINT migracion_emisor_fiscal_arca_config")
        raise
    cur.execute("RELEASE SAVEPOINT migracion_emisor_fiscal_arca_config")
    return resultado


def crear_base(conexion=None, *, modo_migracion=False, fecha_referencia=None):
    """Inicializa el esquema dentro de una unica transaccion.

    ``modo_migracion=True`` (explicito, exige ``fecha_referencia``) omite el
    recalculo comercial de servicios y no consulta la fecha del sistema; ver
    _adaptar_columnas_nuevas_servicios. Sin el, el comportamiento historico no
    cambia y ``fecha_referencia`` se rechaza.

    Sin ``conexion``: abre con conectar(), ejecuta BEGIN IMMEDIATE, confirma con un
    unico commit, revierte ante cualquier fallo y cierra siempre la conexion.

    Con ``conexion`` (sqlite3.Connection con transaccion activa): el llamador es
    dueno de la conexion y de la transaccion. Aqui no se abre otra conexion ni se
    ejecuta BEGIN, commit, rollback ni close; los errores se propagan sin envolver y
    el llamador debe revertir y cerrar. ``in_transaction`` solo prueba que hay una
    transaccion abierta, no que se haya adquirido la reserva de escritura: el
    llamador debe haber ejecutado BEGIN IMMEDIATE antes de invocar esta funcion.
    """
    if not isinstance(modo_migracion, bool):
        raise TypeError("modo_migracion debe ser bool.")
    if modo_migracion:
        if fecha_referencia is None:
            raise ValueError("modo_migracion=True exige fecha_referencia explicita.")
        fecha_referencia = _validar_fecha_referencia_migracion(fecha_referencia)
        argumentos = {"modo_migracion": True, "fecha_referencia": fecha_referencia}
    else:
        if fecha_referencia is not None:
            raise ValueError("fecha_referencia solo es valida con modo_migracion=True.")
        argumentos = {}

    if conexion is not None:
        if not isinstance(conexion, sqlite3.Connection):
            raise TypeError("La conexion externa debe ser una sqlite3.Connection.")
        if getattr(conexion, "autocommit", None) is True:
            raise ValueError("La conexion externa no puede usar autocommit=True.")
        if not conexion.in_transaction:
            raise ValueError("La conexion externa debe tener una transaccion activa.")
        _inicializar_base(conexion.cursor(), **argumentos)
        if not conexion.in_transaction:
            raise RuntimeError(
                "La transaccion externa finalizo durante la inicializacion; "
                "el estado de la base debe verificarse."
            )
        return

    conn = conectar()
    error_original = None
    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        _inicializar_base(cur, **argumentos)
        conn.commit()
    except BaseException as error:
        error_original = error
        try:
            conn.rollback()
        except BaseException as error_rollback:
            error.add_note(f"No se pudo revertir la inicializacion: {error_rollback!r}")
        raise
    finally:
        try:
            conn.close()
        except BaseException as error_cierre:
            if error_original is None:
                raise
            error_original.add_note(f"No se pudo cerrar la conexion: {error_cierre!r}")


def _adaptar_columnas_nuevas_servicios(cur, columnas_nuevas, fecha_referencia):
    """Modalidad de migracion: unica escritura comercial permitida.

    Solo inicializa fecha_inicio/fecha_fin cuando AMBAS columnas acaban de ser
    creadas por este ALTER (todas las filas quedan NULL): inicio = fecha de
    referencia, fin = referencia + 1 mes. renovable y estado_periodo nuevos los
    cubre el DEFAULT del ALTER (1 y 'Activo'); no se recalculan. Las columnas
    preexistentes no se tocan. Si solo una de las fechas es nueva, la decision
    comercial es ambigua y se aborta sin escribir.
    """
    nuevas = {"fecha_inicio", "fecha_fin"} & set(columnas_nuevas)
    if not nuevas:
        return
    if len(nuevas) != 2:
        raise RuntimeError(
            "Esquema historico ambiguo: solo una de fecha_inicio/fecha_fin es nueva; "
            "requiere decision comercial."
        )
    cur.execute(
        "UPDATE servicios SET fecha_inicio=?, fecha_fin=?",
        (fecha_referencia.isoformat(), sumar_un_mes(fecha_referencia).isoformat()),
    )


def _validar_fecha_referencia_migracion(fecha):
    if isinstance(fecha, datetime):
        raise TypeError("fecha_referencia debe ser date o 'AAAA-MM-DD', no datetime.")
    if isinstance(fecha, _datetime_modulo.date):
        return fecha
    if isinstance(fecha, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", fecha):
        try:
            return datetime.strptime(fecha, "%Y-%m-%d").date()
        except ValueError:
            pass
    raise ValueError("fecha_referencia invalida; se esperaba date o 'AAAA-MM-DD'.")


def _inicializar_base(cur, *, modo_migracion=False, fecha_referencia=None):
    # ==========================
    # TABLA CLIENTES
    # ==========================

    cur.execute("""
    CREATE TABLE IF NOT EXISTS clientes(

        id INTEGER PRIMARY KEY AUTOINCREMENT,
        nombre TEXT NOT NULL DEFAULT '',
        codigo TEXT,
        razon_social TEXT,
        nombre_comercial TEXT,
        responsable TEXT,
        direccion TEXT,
        localidad TEXT,
        telefono TEXT,
        whatsapp TEXT,
        email TEXT,
        cuit TEXT,
        iva TEXT,
        tipo_factura TEXT DEFAULT 'No factura',
        monotributo_facturacion TEXT DEFAULT 'No aplica',
        emisor_id INTEGER,
        emisor_recomendado_id INTEGER,
        vencimiento INTEGER,
        estado TEXT,
        observaciones TEXT,
        fecha_alta TEXT,
        fecha_modificacion TEXT

    )
    """)

    columnas_clientes = {
        "nombre": "TEXT NOT NULL DEFAULT ''",
        "codigo": "TEXT",
        "razon_social": "TEXT",
        "nombre_comercial": "TEXT",
        "responsable": "TEXT",
        "direccion": "TEXT",
        "localidad": "TEXT",
        "telefono": "TEXT",
        "whatsapp": "TEXT",
        "email": "TEXT",
        "cuit": "TEXT",
        "iva": "TEXT",
        "tipo_factura": "TEXT DEFAULT 'No factura'",
        "monotributo_facturacion": "TEXT DEFAULT 'No aplica'",
        "modalidad_comprobante": "TEXT DEFAULT 'Solo Resumen'",
        "emisor_habitual": "TEXT DEFAULT 'FM Master 98.3'",
        "vencimiento": "INTEGER",
        "estado": "TEXT",
        "observaciones": "TEXT",
        "fecha_alta": "TEXT",
        "fecha_modificacion": "TEXT"
    }

    for columna, definicion in columnas_clientes.items():
        agregar_columna_si_falta(cur, "clientes", columna, definicion)
    # Añadir columnas para emisores en clientes si no existen
    agregar_columna_si_falta(cur, "clientes", "emisor_id", "INTEGER")
    agregar_columna_si_falta(cur, "clientes", "emisor_recomendado_id", "INTEGER")

    # ==========================
    # TABLA SERVICIOS
    # ==========================

    cur.execute("""
    CREATE TABLE IF NOT EXISTS servicios(

        id INTEGER PRIMARY KEY AUTOINCREMENT,
        cliente_id INTEGER NOT NULL,
        concepto TEXT NOT NULL,
        descripcion TEXT,
        cantidad INTEGER DEFAULT 1,
        importe REAL NOT NULL,
        descuento REAL DEFAULT 0,
        activo INTEGER DEFAULT 1,
        fecha_inicio TEXT,
        fecha_fin TEXT,
        renovable INTEGER DEFAULT 1,
        estado_periodo TEXT DEFAULT 'Activo',

        FOREIGN KEY(cliente_id)
        REFERENCES clientes(id)

    )
    """)

    columnas_servicios = {
        "cliente_id": "INTEGER",
        "concepto": "TEXT",
        "descripcion": "TEXT",
        "cantidad": "REAL DEFAULT 1",
        "importe": "REAL DEFAULT 0",
        "descuento": "REAL DEFAULT 0",
        "activo": "INTEGER DEFAULT 1",
        "fecha_inicio": "TEXT",
        "fecha_fin": "TEXT",
        "renovable": "INTEGER DEFAULT 1",
        "estado_periodo": "TEXT DEFAULT 'Activo'"
    }

    columnas_servicios_nuevas = {
        columna for columna in columnas_servicios
        if columna not in {fila[1] for fila in cur.execute("PRAGMA table_info(servicios)")}
    }
    for columna, definicion in columnas_servicios.items():
        agregar_columna_si_falta(cur, "servicios", columna, definicion)

    # ==========================
    # CATALOGO DE SERVICIOS
    # ==========================
    cur.execute("""
    CREATE TABLE IF NOT EXISTS catalogo_servicios(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        nombre TEXT NOT NULL,
        descripcion TEXT,
        precio REAL NOT NULL DEFAULT 0,
        activo INTEGER DEFAULT 1
    )
    """)

    columnas_catalogo = {
        "nombre": "TEXT",
        "descripcion": "TEXT",
        "precio": "REAL DEFAULT 0",
        "activo": "INTEGER DEFAULT 1",
    }
    for columna, definicion in columnas_catalogo.items():
        agregar_columna_si_falta(cur, "catalogo_servicios", columna, definicion)

    # ==========================
    # EMISORES DE FACTURACION
    # ==========================
    cur.execute("""
    CREATE TABLE IF NOT EXISTS emisores_facturacion(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        alias TEXT NOT NULL,
        titular TEXT,
        nombre TEXT,
        cuit TEXT,
        condicion_iva TEXT,
        punto_venta TEXT,
        tipo_comprobante_default TEXT,
        orden_prioridad INTEGER DEFAULT 0,
        direccion TEXT,
        localidad TEXT,
        telefono TEXT,
        email TEXT,
        activo INTEGER DEFAULT 1,
        observaciones TEXT,
        certificado_path TEXT,
        clave_privada_path TEXT,
        arca_modo TEXT DEFAULT 'Homologación',
        arca_estado TEXT DEFAULT 'Desconocido',
        emisor_fiscal_id INTEGER
    )
    """)

    columnas_emisores = {
        "alias": "TEXT",
        "titular": "TEXT",
        "nombre": "TEXT",
        "cuit": "TEXT",
        "condicion_iva": "TEXT",
        "punto_venta": "TEXT",
        "tipo_comprobante_default": "TEXT",
        "orden_prioridad": "INTEGER DEFAULT 0",
        "direccion": "TEXT",
        "localidad": "TEXT",
        "telefono": "TEXT",
        "email": "TEXT",
        "activo": "INTEGER DEFAULT 1",
        "observaciones": "TEXT",
        "certificado_path": "TEXT",
        "clave_privada_path": "TEXT",
        "arca_modo": "TEXT DEFAULT 'Homologación'",
        "arca_estado": "TEXT DEFAULT 'Desconocido'",
        "emisor_fiscal_id": "INTEGER",
    }
    for columna, definicion in columnas_emisores.items():
        agregar_columna_si_falta(cur, "emisores_facturacion", columna, definicion)

    # ==========================
    # EMISORES FISCALES (PRE-ARCA)
    # ==========================
    cur.execute("""
    CREATE TABLE IF NOT EXISTS emisores_fiscales(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        razon_social TEXT NOT NULL,
        nombre_fantasia TEXT,
        cuit TEXT,
        condicion_iva TEXT,
        tipo_factura TEXT,
        punto_venta TEXT,
        activo INTEGER DEFAULT 1,
        observaciones TEXT,
        ambiente_arca TEXT DEFAULT 'Homologación',
        ruta_certificado TEXT DEFAULT '',
        ruta_clave_privada TEXT DEFAULT '',
        carpeta_facturas TEXT DEFAULT '',
        configuracion_arca_completa INTEGER DEFAULT 0
    )
    """)

    columnas_emisores_fiscales = {
        "razon_social": "TEXT NOT NULL DEFAULT ''",
        "nombre_fantasia": "TEXT",
        "cuit": "TEXT",
        "condicion_iva": "TEXT",
        "tipo_factura": "TEXT",
        "punto_venta": "TEXT",
        "activo": "INTEGER DEFAULT 1",
        "observaciones": "TEXT",
        "ambiente_arca": "TEXT DEFAULT 'Homologación'",
        "domicilio": "TEXT DEFAULT ''",
        "ingresos_brutos": "TEXT DEFAULT ''",
        "fecha_inicio_actividades": "TEXT DEFAULT ''",
        "ruta_certificado": "TEXT DEFAULT ''",
        "ruta_clave_privada": "TEXT DEFAULT ''",
        "carpeta_facturas": "TEXT DEFAULT ''",
        "configuracion_arca_completa": "INTEGER DEFAULT 0",
    }
    for columna, definicion in columnas_emisores_fiscales.items():
        agregar_columna_si_falta(cur, "emisores_fiscales", columna, definicion)

    emisores_iniciales = [
        (
            "Ibarrondo Adrian Oscar",
            "F.M. Master 98.3",
            "20-20687162-9",
            "Monotributo",
            "Factura C",
            "00002",
            1,
            "",
            "",
        ),
        (
            "Ibarrondo Luis Angel",
            "Publicidad & Servicios",
            "20-26385888-4",
            "Monotributo",
            "Factura C",
            "00002",
            1,
            "",
            "",
        ),
        (
            "Ibarrondo Adrian Oscar e Ibarrondo Luis Angel S.H.",
            "Publicidad & Servicios S.H.",
            "30-71217861-9",
            "Responsable Inscripto",
            "Factura A",
            "00002",
            1,
            "",
            "",
        ),
    ]
    for emisor in emisores_iniciales:
        cur.execute("SELECT id FROM emisores_fiscales WHERE cuit=?", (emisor[2],))
        if cur.fetchone() is None:
            cur.execute(
                """
                INSERT INTO emisores_fiscales(
                    razon_social,
                    nombre_fantasia,
                    cuit,
                    condicion_iva,
                    tipo_factura,
                    punto_venta,
                    activo,
                    observaciones,
                    domicilio
                ) VALUES(?,?,?,?,?,?,?,?,?)
                """,
                emisor,
            )

    migrar_emisor_fiscal_arca_config(cur)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS arca_config(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        modo_trabajo TEXT NOT NULL DEFAULT 'Manual'
    )
    """)
    cur.execute("INSERT INTO arca_config(modo_trabajo) SELECT 'Manual' WHERE NOT EXISTS(SELECT 1 FROM arca_config)")

    if modo_migracion:
        _adaptar_columnas_nuevas_servicios(cur, columnas_servicios_nuevas, fecha_referencia)
    else:
        hoy = date.today()
        cur.execute("SELECT id, fecha_inicio, fecha_fin, renovable FROM servicios")
        for servicio_id, inicio_guardado, fin_guardado, renovable in cur.fetchall():
            try:
                inicio = datetime.strptime(inicio_guardado, "%Y-%m-%d").date()
            except (TypeError, ValueError):
                inicio = hoy
            try:
                fin = datetime.strptime(fin_guardado, "%Y-%m-%d").date()
            except (TypeError, ValueError):
                fin = sumar_un_mes(inicio)
            es_renovable = 1 if renovable is None else int(bool(renovable))
            if fin < hoy:
                estado = "Vencido" if es_renovable else "Finalizado"
            else:
                estado = "Activo"
            cur.execute("""
                UPDATE servicios
                SET fecha_inicio=?, fecha_fin=?, renovable=?, estado_periodo=?
                WHERE id=?
            """, (inicio.isoformat(), fin.isoformat(), es_renovable, estado, servicio_id))

    # ==========================
    # HISTORIAL DE RENOVACIONES
    # ==========================

    cur.execute("""
    CREATE TABLE IF NOT EXISTS servicio_renovaciones(

        id INTEGER PRIMARY KEY AUTOINCREMENT,
        servicio_id INTEGER NOT NULL,
        cliente_id INTEGER NOT NULL,
        fecha_renovacion TEXT NOT NULL,
        fecha_inicio_anterior TEXT NOT NULL,
        fecha_fin_anterior TEXT NOT NULL,
        fecha_inicio_nueva TEXT NOT NULL,
        fecha_fin_nueva TEXT NOT NULL,
        concepto TEXT,
        descripcion TEXT,
        cantidad REAL DEFAULT 1,
        importe REAL DEFAULT 0,
        descuento REAL DEFAULT 0,
        resumen_id INTEGER,

        FOREIGN KEY(servicio_id) REFERENCES servicios(id),
        FOREIGN KEY(cliente_id) REFERENCES clientes(id),
        FOREIGN KEY(resumen_id) REFERENCES resumenes(id)

    )
    """)
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_renovaciones_servicio "
        "ON servicio_renovaciones(servicio_id, fecha_renovacion)"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_renovaciones_resumen "
        "ON servicio_renovaciones(resumen_id)"
    )

    # ==========================
    # TABLAS RESUMENES
    # ==========================

    cur.execute("""
    CREATE TABLE IF NOT EXISTS resumenes(

        id INTEGER PRIMARY KEY AUTOINCREMENT,
        numero INTEGER NOT NULL UNIQUE,
        cliente_id INTEGER NOT NULL,
        emisor_fiscal_id INTEGER,
        fecha TEXT NOT NULL,
        fecha_vencimiento TEXT NOT NULL,
        tipo_factura TEXT,
        punto_venta TEXT,
        total REAL NOT NULL DEFAULT 0,
        saldo REAL NOT NULL DEFAULT 0,
        estado TEXT NOT NULL DEFAULT 'Pendiente',
        estado_facturacion TEXT NOT NULL DEFAULT 'Pendiente',
        fecha_facturacion TEXT,
        cae TEXT,
        vencimiento_cae TEXT,
        numero_factura TEXT,
        pdf_path TEXT,
        fecha_creacion TEXT,

        FOREIGN KEY(cliente_id)
        REFERENCES clientes(id),
        FOREIGN KEY(emisor_fiscal_id)
        REFERENCES emisores_fiscales(id)

    )
    """)

    columnas_resumenes = {
        "emisor_fiscal_id": "INTEGER",
        "tipo_factura": "TEXT",
        "punto_venta": "TEXT",
        "estado_facturacion": "TEXT NOT NULL DEFAULT 'Pendiente'",
        "fecha_facturacion": "TEXT",
        "cae": "TEXT",
        "vencimiento_cae": "TEXT",
        "numero_factura": "TEXT",
    }
    for columna, definicion in columnas_resumenes.items():
        agregar_columna_si_falta(cur, "resumenes", columna, definicion)
    cur.execute(
        "UPDATE resumenes SET estado_facturacion='Pendiente' WHERE estado_facturacion IS NULL OR TRIM(estado_facturacion)=''"
    )

    cur.execute("""
    CREATE TABLE IF NOT EXISTS resumen_conceptos(

        id INTEGER PRIMARY KEY AUTOINCREMENT,
        resumen_id INTEGER NOT NULL,
        servicio_id INTEGER,
        concepto TEXT NOT NULL,
        descripcion TEXT,
        cantidad REAL NOT NULL DEFAULT 1,
        importe REAL NOT NULL DEFAULT 0,
        descuento REAL NOT NULL DEFAULT 0,
        total REAL NOT NULL DEFAULT 0,
        fecha_inicio TEXT,
        fecha_fin TEXT,

        FOREIGN KEY(resumen_id)
        REFERENCES resumenes(id) ON DELETE CASCADE,
        FOREIGN KEY(servicio_id)
        REFERENCES servicios(id)

    )
    """)

    columnas_resumen_conceptos = {
        "fecha_inicio": "TEXT",
        "fecha_fin": "TEXT"
    }
    for columna, definicion in columnas_resumen_conceptos.items():
        agregar_columna_si_falta(
            cur,
            "resumen_conceptos",
            columna,
            definicion,
        )

    cur.execute("""
        UPDATE resumen_conceptos
        SET fecha_inicio = (
                SELECT s.fecha_inicio FROM servicios s
                WHERE s.id=resumen_conceptos.servicio_id
            )
        WHERE fecha_inicio IS NULL AND servicio_id IS NOT NULL
    """)
    cur.execute("""
        UPDATE resumen_conceptos
        SET fecha_fin = (
                SELECT s.fecha_fin FROM servicios s
                WHERE s.id=resumen_conceptos.servicio_id
            )
        WHERE fecha_fin IS NULL AND servicio_id IS NOT NULL
    """)

    cur.execute("CREATE INDEX IF NOT EXISTS idx_resumenes_cliente ON resumenes(cliente_id)")
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_resumen_conceptos_resumen "
        "ON resumen_conceptos(resumen_id)"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_resumen_conceptos_periodo "
        "ON resumen_conceptos(servicio_id, fecha_inicio, fecha_fin)"
    )

    # ==========================
    # TABLA COBROS
    # ==========================

    cur.execute("""
    CREATE TABLE IF NOT EXISTS cobros(

        id INTEGER PRIMARY KEY AUTOINCREMENT,
        cliente_id INTEGER NOT NULL,
        fecha TEXT NOT NULL,
        importe REAL NOT NULL DEFAULT 0,
        forma_pago TEXT,
        comprobante TEXT,
        factura_arca_id INTEGER,
        observaciones TEXT,

        FOREIGN KEY(cliente_id)
        REFERENCES clientes(id)

    )
    """)

    columnas_cobros = {
        "cliente_id": "INTEGER",
        "fecha": "TEXT",
        "importe": "REAL DEFAULT 0",
        "forma_pago": "TEXT",
        "comprobante": "TEXT",
        "factura_arca_id": "INTEGER",
        "observaciones": "TEXT"
    }

    for columna, definicion in columnas_cobros.items():
        agregar_columna_si_falta(cur, "cobros", columna, definicion)

    cur.execute("CREATE INDEX IF NOT EXISTS idx_cobros_cliente ON cobros(cliente_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_cobros_fecha ON cobros(fecha)")

    # ==========================
    # TABLA TAREAS
    # ==========================

    cur.execute("""
    CREATE TABLE IF NOT EXISTS tareas(

        id INTEGER PRIMARY KEY AUTOINCREMENT,
        cliente_id INTEGER,
        fecha TEXT NOT NULL,
        hora TEXT NOT NULL,
        tipo TEXT NOT NULL,
        titulo TEXT NOT NULL,
        descripcion TEXT,
        estado TEXT NOT NULL DEFAULT 'Pendiente',
        prioridad TEXT NOT NULL DEFAULT 'Media',
        fecha_creacion TEXT,

        FOREIGN KEY(cliente_id) REFERENCES clientes(id)

    )
    """)

    columnas_tareas = {
        "cliente_id": "INTEGER",
        "fecha": "TEXT",
        "hora": "TEXT",
        "tipo": "TEXT",
        "titulo": "TEXT",
        "descripcion": "TEXT",
        "estado": "TEXT DEFAULT 'Pendiente'",
        "prioridad": "TEXT DEFAULT 'Media'",
        "fecha_creacion": "TEXT"
    }
    for columna, definicion in columnas_tareas.items():
        agregar_columna_si_falta(cur, "tareas", columna, definicion)

    cur.execute("CREATE INDEX IF NOT EXISTS idx_tareas_fecha ON tareas(fecha, hora)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_tareas_cliente ON tareas(cliente_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_tareas_estado ON tareas(estado)")

    # ==========================
    # TABLA CONTACTOS CRM
    # ==========================

    cur.execute("""
    CREATE TABLE IF NOT EXISTS contactos(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        cliente_id INTEGER NOT NULL,
        fecha TEXT NOT NULL,
        hora TEXT NOT NULL,
        tipo TEXT NOT NULL,
        resultado TEXT NOT NULL DEFAULT 'Pendiente',
        observaciones TEXT,
        proximo_contacto TEXT,
        vendedor TEXT,
        creado TEXT,
        FOREIGN KEY(cliente_id) REFERENCES clientes(id)
    )
    """)
    columnas_contactos = {
        "cliente_id": "INTEGER", "fecha": "TEXT", "hora": "TEXT",
        "tipo": "TEXT", "resultado": "TEXT DEFAULT 'Pendiente'",
        "observaciones": "TEXT", "proximo_contacto": "TEXT",
        "vendedor": "TEXT", "creado": "TEXT",
    }
    for columna, definicion in columnas_contactos.items():
        agregar_columna_si_falta(cur, "contactos", columna, definicion)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_contactos_cliente ON contactos(cliente_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_contactos_fecha ON contactos(fecha)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_contactos_proximo ON contactos(proximo_contacto)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_contactos_tipo ON contactos(tipo)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_contactos_resultado ON contactos(resultado)")

    # ==========================
    # TABLA FACTURA ARCA
    # ==========================

    cur.execute("""
    CREATE TABLE IF NOT EXISTS factura_arca(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        cliente_id INTEGER NOT NULL,
        emisor_id INTEGER NOT NULL,
        resumen_id INTEGER NOT NULL,
        fecha TEXT NOT NULL,
        punto_venta TEXT,
        tipo_comprobante TEXT,
        importe_total REAL NOT NULL DEFAULT 0,
        estado TEXT NOT NULL DEFAULT 'Pendiente',
        numero_factura TEXT,
        cae TEXT,
        vencimiento_cae TEXT,
        observaciones TEXT,
        fecha_creacion TEXT,

        FOREIGN KEY(cliente_id) REFERENCES clientes(id),
        FOREIGN KEY(emisor_id) REFERENCES emisores_facturacion(id),
        FOREIGN KEY(resumen_id) REFERENCES resumenes(id)
    )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_factura_arca_cliente ON factura_arca(cliente_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_factura_arca_emisor ON factura_arca(emisor_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_factura_arca_resumen ON factura_arca(resumen_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_factura_arca_estado ON factura_arca(estado)")
    migrar_factura_arca_columnas_normalizadas(cur)
    migrar_factura_arca_identidad_receptor(cur)
    migrar_factura_arca_snapshot_fiscal(cur)
    migrar_factura_arca_ambiente(cur)
    migrar_factura_arca_ruta_pdf(cur)
    migrar_indices_unicos_factura_arca(cur)

    # ==========================
    # TABLA INTENTOS DE EMISION ARCA
    # ==========================
    crear_tabla_intentos_emision_arca(cur)

    # ==========================
    # MIGRACIÓN TABLA FACTURA ARCA
    # ==========================
    cur.execute("PRAGMA table_info(factura_arca)")
    if not cur.fetchall():
        cur.execute("CREATE TABLE IF NOT EXISTS factura_arca(\n"
                    "    id INTEGER PRIMARY KEY AUTOINCREMENT,\n"
                    "    cliente_id INTEGER NOT NULL,\n"
                    "    emisor_id INTEGER NOT NULL,\n"
                    "    resumen_id INTEGER NOT NULL,\n"
                    "    fecha TEXT NOT NULL,\n"
                    "    punto_venta TEXT,\n"
                    "    tipo_comprobante TEXT,\n"
                    "    importe_total REAL NOT NULL DEFAULT 0,\n"
                    "    estado TEXT NOT NULL DEFAULT 'Pendiente',\n"
                    "    numero_factura TEXT,\n"
                    "    cae TEXT,\n"
                    "    vencimiento_cae TEXT,\n"
                    "    observaciones TEXT,\n"
                    "    fecha_creacion TEXT,\n"
                    "    FOREIGN KEY(cliente_id) REFERENCES clientes(id),\n"
                    "    FOREIGN KEY(emisor_id) REFERENCES emisores_facturacion(id),\n"
                    "    FOREIGN KEY(resumen_id) REFERENCES resumenes(id)\n"
                    ")")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_factura_arca_cliente ON factura_arca(cliente_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_factura_arca_emisor ON factura_arca(emisor_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_factura_arca_resumen ON factura_arca(resumen_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_factura_arca_estado ON factura_arca(estado)")

    # ==========================
    # TABLA OPORTUNIDADES
    # ==========================

    cur.execute("""
    CREATE TABLE IF NOT EXISTS oportunidades(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        cliente_id INTEGER,
        nombre_potencial TEXT,
        telefono TEXT,
        whatsapp TEXT,
        email TEXT,
        fecha TEXT NOT NULL,
        origen TEXT,
        servicio_interes TEXT,
        importe_estimado REAL DEFAULT 0,
        probabilidad REAL DEFAULT 0,
        estado TEXT NOT NULL DEFAULT 'Nueva',
        proximo_contacto TEXT,
        observaciones TEXT,
        creado TEXT,
        FOREIGN KEY(cliente_id) REFERENCES clientes(id)
    )
    """)
    columnas_oportunidades = {
        "cliente_id": "INTEGER", "nombre_potencial": "TEXT",
        "telefono": "TEXT", "whatsapp": "TEXT", "email": "TEXT",
        "fecha": "TEXT", "origen": "TEXT", "servicio_interes": "TEXT",
        "importe_estimado": "REAL DEFAULT 0", "probabilidad": "REAL DEFAULT 0",
        "estado": "TEXT DEFAULT 'Nueva'", "proximo_contacto": "TEXT",
        "observaciones": "TEXT", "creado": "TEXT",
    }
    for columna, definicion in columnas_oportunidades.items():
        agregar_columna_si_falta(cur, "oportunidades", columna, definicion)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_oportunidades_cliente ON oportunidades(cliente_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_oportunidades_estado ON oportunidades(estado)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_oportunidades_fecha ON oportunidades(fecha)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_oportunidades_proximo ON oportunidades(proximo_contacto)")

    # ==========================
    # TABLA NOTIFICACIONES
    # ==========================

    cur.execute("""
    CREATE TABLE IF NOT EXISTS notificaciones(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tipo TEXT NOT NULL,
        titulo TEXT NOT NULL,
        mensaje TEXT,
        prioridad TEXT NOT NULL DEFAULT 'Media',
        estado TEXT NOT NULL DEFAULT 'Pendiente',
        fecha TEXT NOT NULL,
        vencimiento TEXT,
        referencia_tipo TEXT,
        referencia_id INTEGER,
        clave TEXT,
        automatica INTEGER DEFAULT 0,
        creado TEXT,
        actualizado TEXT
    )
    """)
    columnas_notificaciones = {
        "tipo": "TEXT", "titulo": "TEXT", "mensaje": "TEXT",
        "prioridad": "TEXT DEFAULT 'Media'", "estado": "TEXT DEFAULT 'Pendiente'",
        "fecha": "TEXT", "vencimiento": "TEXT", "referencia_tipo": "TEXT",
        "referencia_id": "INTEGER", "clave": "TEXT", "automatica": "INTEGER DEFAULT 0",
        "creado": "TEXT", "actualizado": "TEXT",
    }
    for columna, definicion in columnas_notificaciones.items():
        agregar_columna_si_falta(cur, "notificaciones", columna, definicion)
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_notificaciones_clave ON notificaciones(clave)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_notificaciones_estado ON notificaciones(estado)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_notificaciones_tipo ON notificaciones(tipo)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_notificaciones_prioridad ON notificaciones(prioridad)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_notificaciones_vencimiento ON notificaciones(vencimiento)")
    # ==========================
    # TABLA USUARIOS
    # ==========================

    cur.execute("""
    CREATE TABLE IF NOT EXISTS usuarios(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        nombre TEXT,
        usuario TEXT NOT NULL UNIQUE,
        clave TEXT NOT NULL,
        rol TEXT NOT NULL DEFAULT 'Consulta',
        activo INTEGER DEFAULT 1,
        fecha_creacion TEXT
    )
    """)
    columnas_usuarios = {
        "nombre": "TEXT", "usuario": "TEXT", "clave": "TEXT",
        "rol": "TEXT DEFAULT 'Consulta'", "activo": "INTEGER DEFAULT 1",
        "fecha_creacion": "TEXT",
    }
    for columna, definicion in columnas_usuarios.items():
        agregar_columna_si_falta(cur, "usuarios", columna, definicion)
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_usuarios_usuario ON usuarios(usuario)")


def obtener_clientes():

    conn = conectar()
    cur = conn.cursor()

    cur.execute("""
        SELECT
            id,
            codigo,
            razon_social,
            telefono,
            estado
        FROM clientes
        ORDER BY razon_social
    """)

    datos = cur.fetchall()

    conn.close()

    return datos
