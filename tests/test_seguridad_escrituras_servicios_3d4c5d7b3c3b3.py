"""Seguridad transaccional de guardar, actualizar y eliminar de ServicioService.

Dobles de prueba y SQLite exclusivamente ficticio y temporal. Sin Producción, respaldos,
Tk real, ARCA, PDF ni builds.
"""

import re
import sqlite3
import tempfile
import threading
import unittest
from contextlib import ExitStack, contextmanager
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import database
import services.servicio_service as servicio_mod
import views.servicios as servicios_mod
from services.servicio_service import (
    ErrorTransaccionalServicio,
    EstadoConfirmacion,
    EstadoRecursos,
    EstadoRollback,
    ServicioConfirmacionIncierta,
    ServicioConfirmadoNoEntregadoError,
    ServicioConfirmadoRecursosError,
    ServicioEscrituraConcurrenteError,
    ServicioEscriturasBloqueadasError,
    ServicioRecursosNoVerificadosError,
    ServicioService,
)

REAL_CONNECT = sqlite3.connect
C = EstadoConfirmacion
R = EstadoRecursos
RB = EstadoRollback
OPERACIONES = ("guardar", "actualizar", "eliminar")
RESULTADO = {"guardar": 77, "actualizar": None, "eliminar": None}
DETALLE_TECNICO = "SELECT * FROM servicios C:\\datos\\fm.db"
COLUMNAS = (
    "concepto, descripcion, cantidad, importe, descuento, activo, "
    "fecha_inicio, fecha_fin, renovable, estado_periodo"
)


def crear_servicio(**cambios):
    datos = dict(
        id=5, cliente_id=1, concepto="Radio", descripcion="Spot", cantidad=2,
        importe=100.0, descuento=10.0, activo=1, renovable=1,
        fecha_inicio="2030-01-01", fecha_fin="2030-02-01",
    )
    datos.update(cambios)
    return SimpleNamespace(**datos)


def invocar(operacion, **cambios):
    servicio = crear_servicio(**cambios)
    if operacion == "guardar":
        return ServicioService.guardar(servicio)
    if operacion == "actualizar":
        return ServicioService.actualizar(servicio)
    return ServicioService.eliminar(servicio.id)


class Siempre:
    def __init__(self, error):
        self.error = error


class CursorFalso:
    def __init__(self, conn):
        self.conn = conn
        self.cerrado = False
        self.lastrowid = 77

    def execute(self, sql, parametros=()):
        self.conn.eventos.append("execute")
        self.conn.sentencias.append((sql, parametros))
        self.conn.accion("execute")

    def fetchone(self):
        if self.cerrado:
            raise sqlite3.ProgrammingError("cursor cerrado")
        return None

    def close(self):
        self.conn.eventos.append("cursor_close")
        self.conn.accion("cursor_close")
        self.cerrado = True


class ConexionFalsa:
    """Cada fallo se consume una vez; Siempre(error) lo repite en cada ronda."""

    def __init__(self, **fallos):
        self.fallos = dict(fallos)
        self.eventos = []
        self.sentencias = []
        self.cerrada = False
        self.confirmado = False
        self.cursores = []

    def accion(self, fase):
        fallo = self.fallos.get(fase)
        if fallo is None:
            return
        if isinstance(fallo, Siempre):
            raise fallo.error
        del self.fallos[fase]
        raise fallo

    @property
    def in_transaction(self):
        if self.cerrada:
            raise sqlite3.ProgrammingError("conexion cerrada")
        return False

    def cursor(self):
        self.eventos.append("cursor")
        self.accion("cursor")
        cursor = CursorFalso(self)
        self.cursores.append(cursor)
        return cursor

    def commit(self):
        self.eventos.append("commit")
        if "commit_efectivo" in self.fallos:
            self.confirmado = True
            self.accion("commit_efectivo")
        self.accion("commit")
        self.confirmado = True

    def rollback(self):
        self.eventos.append("rollback")
        self.accion("rollback")

    def close(self):
        self.eventos.append("close")
        self.accion("close")
        self.cerrada = True

    def contar(self, evento):
        return self.eventos.count(evento)


class ProxyCursor:
    def __init__(self, cursor, conn):
        self.cursor = cursor
        self.conn = conn

    def execute(self, sql, parametros=()):
        self.conn.contar("dml")
        self.cursor.execute(sql, parametros)
        if self.conn.fallo_posterior_al_dml:
            raise RuntimeError("falla posterior al DML")

    @property
    def lastrowid(self):
        return self.cursor.lastrowid

    def fetchone(self):
        return self.cursor.fetchone()

    def close(self):
        self.cursor.close()


class ProxyConexion:
    def __init__(self, conn, fallo_posterior_al_dml=False, commit_efectivo_y_falla=False):
        self.conn = conn
        self.fallo_posterior_al_dml = fallo_posterior_al_dml
        self.commit_efectivo_y_falla = commit_efectivo_y_falla
        self.commits = 0
        self.contador = None

    def contar(self, clave):
        if self.contador is not None:
            self.contador[clave] += 1

    def cursor(self):
        return ProxyCursor(self.conn.cursor(), self)

    def commit(self):
        self.commits += 1
        self.contar("commits")
        self.conn.commit()
        if self.commit_efectivo_y_falla:
            raise RuntimeError("falla posterior al commit efectivo")

    def rollback(self):
        self.conn.rollback()

    def close(self):
        self.conn.close()

    @property
    def in_transaction(self):
        return self.conn.in_transaction


class BaseEscrituras(unittest.TestCase):
    """Barrera: solo se admite SQLite dentro del directorio temporal ficticio."""

    def setUp(self):
        self.directorio = tempfile.TemporaryDirectory()
        self.addCleanup(self.directorio.cleanup)
        self.raiz = Path(self.directorio.name).resolve()
        self.ilegales = []
        self.secuencia = 0
        pila = ExitStack()
        self.addCleanup(pila.close)

        def guardia(ruta, *args, **kwargs):
            if str(Path(str(ruta)).resolve()).startswith(str(self.raiz)):
                return REAL_CONNECT(ruta, *args, **kwargs)
            self.ilegales.append(str(ruta))
            raise AssertionError("acceso a SQLite no ficticio")

        pila.enter_context(patch.object(sqlite3, "connect", guardia))
        self.barrera_database = pila.enter_context(
            patch.object(database, "conectar", Mock(side_effect=AssertionError))
        )
        pila.enter_context(patch.object(servicio_mod, "conectar", Mock(side_effect=AssertionError)))
        pila.enter_context(patch.object(servicios_mod, "conectar", Mock(side_effect=AssertionError)))
        pila.enter_context(patch.object(servicio_mod, "_bloqueo_escrituras", None))
        pila.enter_context(patch.object(servicio_mod, "_bloqueo_renovaciones", None))

    def tearDown(self):
        self.assertEqual(self.ilegales, [])
        self.barrera_database.assert_not_called()
        self.assertTrue(servicio_mod._ejecucion_escrituras_lock.acquire(blocking=False))
        servicio_mod._ejecucion_escrituras_lock.release()

    def usar_conexion(self, conexion):
        doble = Mock(side_effect=lambda: conexion)
        patcher = patch.object(servicio_mod, "conectar", doble)
        patcher.start()
        self.addCleanup(patcher.stop)
        return doble

    def bloqueo_existente(self, motivo="previo"):
        return servicio_mod._establecer_bloqueo_escrituras_servicios(
            "guardar", "commit", C.INCIERTA, RB.NO_REALIZADO, R.LIBERADOS, motivo,
        )


# ---------------------------------------------------------------------------
# Servicio con dobles
# ---------------------------------------------------------------------------
class ServicioDoblesTest(BaseEscrituras):
    def test_01_exito_y_contratos_historicos(self):
        for operacion in OPERACIONES:
            with self.subTest(operacion):
                conn = ConexionFalsa()
                doble = self.usar_conexion(conn)
                self.assertEqual(invocar(operacion), RESULTADO[operacion])
                doble.assert_called_once_with()
                self.assertEqual(
                    conn.eventos, ["cursor", "execute", "commit", "cursor_close", "close"]
                )
                sql, parametros = conn.sentencias[0]
                if operacion == "guardar":
                    self.assertIn("INSERT INTO servicios", sql)
                    self.assertEqual(
                        parametros,
                        (1, "Radio", "Spot", 2, 100.0, 10.0, 1,
                         "2030-01-01", "2030-02-01", 1, "Activo"),
                    )
                elif operacion == "actualizar":
                    self.assertIn("UPDATE servicios", sql)
                    self.assertEqual(
                        parametros,
                        ("Radio", "Spot", 2, 100.0, 10.0, 1,
                         "2030-01-01", "2030-02-01", 1, "Activo", 5),
                    )
                else:
                    self.assertEqual(sql, "DELETE FROM servicios WHERE id=?")
                    self.assertEqual(parametros, (5,))
                self.assertIsNone(servicio_mod._obtener_bloqueo_escrituras_servicios())

    def test_02_fecha_unica_y_estados_temporales(self):
        llamadas = []

        class FechaFija(date):
            @classmethod
            def today(cls):
                llamadas.append(1)
                return cls(2030, 6, 15)

        for operacion in ("guardar", "actualizar"):
            for renovable, esperado in ((1, "Vencido"), (0, "Finalizado")):
                with self.subTest(operacion=operacion, renovable=renovable):
                    llamadas.clear()
                    conn = ConexionFalsa()
                    self.usar_conexion(conn)
                    with patch.object(servicio_mod, "date", FechaFija):
                        invocar(operacion, fecha_fin="2030-06-01", renovable=renovable)
                    self.assertEqual(len(llamadas), 1)
                    self.assertEqual(conn.sentencias[0][1][-1 if operacion == "guardar" else -2], esperado)

    def test_03_validacion_previa_sin_conexion_ni_bloqueo(self):
        for operacion in ("guardar", "actualizar"):
            with self.subTest(operacion):
                doble = self.usar_conexion(ConexionFalsa())
                with self.assertRaises(ValueError):
                    invocar(operacion, fecha_inicio="no-es-fecha")
                doble.assert_not_called()
                self.assertIsNone(servicio_mod._obtener_bloqueo_escrituras_servicios())

    def test_04_fallo_al_conectar_preserva_excepcion(self):
        for operacion in OPERACIONES:
            with self.subTest(operacion):
                original = RuntimeError("no conecta")
                with patch.object(servicio_mod, "conectar", Mock(side_effect=original)):
                    with self.assertRaises(RuntimeError) as contexto:
                        invocar(operacion)
                self.assertIs(contexto.exception, original)
                self.assertIsNone(servicio_mod._obtener_bloqueo_escrituras_servicios())

    def test_05_fallo_al_crear_cursor(self):
        for operacion in OPERACIONES:
            with self.subTest(operacion):
                original = RuntimeError("sin cursor")
                conn = ConexionFalsa(cursor=original)
                self.usar_conexion(conn)
                with self.assertRaises(RuntimeError) as contexto:
                    invocar(operacion)
                self.assertIs(contexto.exception, original)
                self.assertEqual(conn.eventos, ["cursor", "close"])
                self.assertTrue(conn.cerrada)
                self.assertIsNone(servicio_mod._obtener_bloqueo_escrituras_servicios())

    def test_06_fallo_dml_rollback_confirmado_preserva_excepcion_ordinaria(self):
        for operacion in OPERACIONES:
            with self.subTest(operacion):
                original = sqlite3.OperationalError("tabla bloqueada")
                conn = ConexionFalsa(execute=original)
                self.usar_conexion(conn)
                with self.assertRaises(sqlite3.OperationalError) as contexto:
                    invocar(operacion)
                self.assertIs(contexto.exception, original)
                self.assertEqual(conn.contar("rollback"), 1)
                self.assertEqual(conn.contar("commit"), 0)
                self.assertTrue(conn.cerrada)
                self.assertIsNone(servicio_mod._obtener_bloqueo_escrituras_servicios())

    def test_07_rollback_no_verificado_no_afirma_reversion_y_bloquea(self):
        for operacion in OPERACIONES:
            with self.subTest(operacion):
                with patch.object(servicio_mod, "_bloqueo_escrituras", None):
                    causa = RuntimeError("dml")
                    conn = ConexionFalsa(execute=causa, rollback=Siempre(RuntimeError("rb")))
                    self.usar_conexion(conn)
                    with self.assertRaises(ServicioConfirmacionIncierta) as contexto:
                        invocar(operacion)
                    error = contexto.exception
                    self.assertIs(error.causa_original, causa)
                    self.assertIs(error.estado_rollback, RB.NO_VERIFICADO)
                    self.assertIs(error.estado_confirmacion, C.INCIERTA)
                    self.assertFalse(error.resultado_disponible)
                    self.assertIsNone(error.resultado_legado)
                    self.assertEqual(error.operacion, operacion)
                    self.assertIsNotNone(servicio_mod._obtener_bloqueo_escrituras_servicios())

    def test_08_commit_que_falla_es_incierto_sin_segundo_commit_ni_rollback(self):
        for operacion in OPERACIONES:
            with self.subTest(operacion):
                with patch.object(servicio_mod, "_bloqueo_escrituras", None):
                    causa = sqlite3.OperationalError("disk I/O")
                    conn = ConexionFalsa(commit=causa)
                    self.usar_conexion(conn)
                    with self.assertRaises(ServicioConfirmacionIncierta) as contexto:
                        invocar(operacion)
                    error = contexto.exception
                    self.assertIs(error.causa_original, causa)
                    self.assertIs(error.estado_confirmacion, C.INCIERTA)
                    self.assertIs(error.estado_recursos, R.LIBERADOS)
                    self.assertEqual(error.fase, "commit")
                    self.assertEqual(conn.contar("commit"), 1)
                    self.assertEqual(conn.contar("rollback"), 0)
                    self.assertIsNone(error.resultado_legado)
                    self.assertFalse(error.resultado_disponible)
                    self.assertIsNotNone(servicio_mod._obtener_bloqueo_escrituras_servicios())

    def test_09_commit_efectivo_seguido_de_excepcion_sigue_siendo_incierto(self):
        for operacion in OPERACIONES:
            with self.subTest(operacion):
                with patch.object(servicio_mod, "_bloqueo_escrituras", None):
                    conn = ConexionFalsa(commit_efectivo=RuntimeError("tras confirmar"))
                    self.usar_conexion(conn)
                    with self.assertRaises(ServicioConfirmacionIncierta) as contexto:
                        invocar(operacion)
                    self.assertTrue(conn.confirmado)
                    self.assertTrue(conn.cerrada)
                    self.assertEqual(conn.contar("commit"), 1)
                    self.assertEqual(conn.contar("rollback"), 0)
                    self.assertIsNone(contexto.exception.resultado_legado)
                    self.assertIsNotNone(servicio_mod._obtener_bloqueo_escrituras_servicios())

    def test_10_confirmado_con_recursos_no_verificados_conserva_resultado(self):
        for operacion in OPERACIONES:
            with self.subTest(operacion):
                with patch.object(servicio_mod, "_bloqueo_escrituras", None):
                    conn = ConexionFalsa(close=Siempre(RuntimeError("cierre")))
                    self.usar_conexion(conn)
                    with self.assertRaises(ServicioConfirmadoRecursosError) as contexto:
                        invocar(operacion)
                    error = contexto.exception
                    self.assertIs(error.estado_confirmacion, C.CONFIRMADA)
                    self.assertIs(error.estado_recursos, R.NO_VERIFICADOS)
                    self.assertTrue(error.resultado_disponible)
                    self.assertEqual(error.resultado_legado, RESULTADO[operacion])
                    self.assertEqual(conn.contar("commit"), 1)
                    self.assertEqual(
                        servicio_mod._obtener_bloqueo_escrituras_servicios().motivo,
                        "recursos_no_verificados",
                    )

    def test_11_fallo_antes_de_escribir_con_recursos_no_verificados(self):
        for operacion in OPERACIONES:
            with self.subTest(operacion):
                with patch.object(servicio_mod, "_bloqueo_escrituras", None):
                    causa = RuntimeError("cursor")
                    conn = ConexionFalsa(cursor=causa, close=Siempre(RuntimeError("cierre")))
                    self.usar_conexion(conn)
                    with self.assertRaises(ServicioRecursosNoVerificadosError) as contexto:
                        invocar(operacion)
                    self.assertIs(contexto.exception.causa_original, causa)
                    self.assertIs(contexto.exception.estado_confirmacion, C.NO_INICIADA)
                    self.assertIsNotNone(servicio_mod._obtener_bloqueo_escrituras_servicios())

    def test_12_interrupcion_posterior_a_la_confirmacion_bloquea_y_se_propaga(self):
        for operacion in OPERACIONES:
            with self.subTest(operacion):
                with patch.object(servicio_mod, "_bloqueo_escrituras", None):
                    interrupcion = KeyboardInterrupt()
                    conn = ConexionFalsa(cursor_close=interrupcion)
                    self.usar_conexion(conn)
                    with self.assertRaises(KeyboardInterrupt) as contexto:
                        invocar(operacion)
                    self.assertIs(contexto.exception, interrupcion)
                    self.assertEqual(conn.contar("commit"), 1)
                    self.assertTrue(conn.confirmado)
                    self.assertEqual(
                        servicio_mod._obtener_bloqueo_escrituras_servicios().motivo,
                        "interrupcion_tras_confirmacion",
                    )

    def test_13_base_exception_antes_del_commit_revierte_y_no_bloquea(self):
        for operacion in OPERACIONES:
            with self.subTest(operacion):
                interrupcion = KeyboardInterrupt()
                conn = ConexionFalsa(execute=interrupcion)
                self.usar_conexion(conn)
                with self.assertRaises(KeyboardInterrupt) as contexto:
                    invocar(operacion)
                self.assertIs(contexto.exception, interrupcion)
                self.assertEqual(conn.contar("rollback"), 1)
                self.assertEqual(conn.contar("commit"), 0)
                self.assertTrue(conn.cerrada)
                self.assertIsNone(servicio_mod._obtener_bloqueo_escrituras_servicios())

    def test_14_base_exception_durante_el_commit_es_incierta_y_se_propaga_intacta(self):
        for operacion in OPERACIONES:
            with self.subTest(operacion):
                with patch.object(servicio_mod, "_bloqueo_escrituras", None):
                    interrupcion = SystemExit(3)
                    conn = ConexionFalsa(commit=interrupcion)
                    self.usar_conexion(conn)
                    with self.assertRaises(SystemExit) as contexto:
                        invocar(operacion)
                    self.assertIs(contexto.exception, interrupcion)
                    self.assertEqual(conn.contar("rollback"), 0)
                    self.assertEqual(conn.contar("commit"), 1)
                    self.assertIsNotNone(servicio_mod._obtener_bloqueo_escrituras_servicios())

    def test_15_interrupcion_durante_rollback_se_propaga(self):
        for operacion in OPERACIONES:
            with self.subTest(operacion):
                with patch.object(servicio_mod, "_bloqueo_escrituras", None):
                    interrupcion = KeyboardInterrupt()
                    conn = ConexionFalsa(execute=RuntimeError("dml"), rollback=interrupcion)
                    self.usar_conexion(conn)
                    with self.assertRaises(KeyboardInterrupt) as contexto:
                        invocar(operacion)
                    self.assertIs(contexto.exception, interrupcion)
                    # El rollback interrumpido no se verifica: se declara incertidumbre.
                    self.assertEqual(conn.contar("rollback"), 1)
                    self.assertIsNotNone(servicio_mod._obtener_bloqueo_escrituras_servicios())
                with patch.object(servicio_mod, "_bloqueo_escrituras", None):
                    persistente = KeyboardInterrupt()
                    conn = ConexionFalsa(
                        execute=RuntimeError("dml"), rollback=Siempre(persistente)
                    )
                    self.usar_conexion(conn)
                    with self.assertRaises(KeyboardInterrupt) as contexto:
                        invocar(operacion)
                    self.assertIs(contexto.exception, persistente)
                    self.assertIsNotNone(servicio_mod._obtener_bloqueo_escrituras_servicios())

    def test_16_la_causa_original_prevalece_ante_fallos_secundarios(self):
        for operacion in OPERACIONES:
            with self.subTest(operacion):
                with patch.object(servicio_mod, "_bloqueo_escrituras", None):
                    causa = RuntimeError("causa")
                    conn = ConexionFalsa(
                        execute=causa, rollback=Siempre(RuntimeError("rb")),
                        close=Siempre(RuntimeError("cierre")),
                        cursor_close=Siempre(RuntimeError("cur")),
                    )
                    self.usar_conexion(conn)
                    with self.assertRaises(ErrorTransaccionalServicio) as contexto:
                        invocar(operacion)
                    self.assertIs(contexto.exception.causa_original, causa)
                    self.assertIs(contexto.exception.__cause__, causa)

    def test_17_bloqueo_cruzado_entre_las_tres_escrituras_sin_conectar(self):
        for origen in OPERACIONES:
            for destino in OPERACIONES:
                with self.subTest(origen=origen, destino=destino):
                    with patch.object(servicio_mod, "_bloqueo_escrituras", None):
                        conn = ConexionFalsa(commit=RuntimeError("commit"))
                        self.usar_conexion(conn)
                        with self.assertRaises(ServicioConfirmacionIncierta):
                            invocar(origen)
                        doble = self.usar_conexion(ConexionFalsa())
                        with self.assertRaises(ServicioEscriturasBloqueadasError) as contexto:
                            invocar(destino, id=999)
                        doble.assert_not_called()
                        self.assertEqual(contexto.exception.operacion_bloqueante, origen)
                        self.assertEqual(contexto.exception.origen_bloqueo, "servicios")
                        self.assertIs(contexto.exception.estado_confirmacion, C.INCIERTA)

    def test_18_se_conserva_el_primer_bloqueo_definitivo(self):
        primero = self.bloqueo_existente("primero")
        segundo = servicio_mod._establecer_bloqueo_escrituras_servicios(
            "eliminar", "cierre", C.CONFIRMADA, RB.NO_REALIZADO, R.NO_VERIFICADOS,
            "segundo", causa=RuntimeError("otra"),
        )
        self.assertIs(segundo, primero)
        self.assertEqual(servicio_mod._obtener_bloqueo_escrituras_servicios().motivo, "primero")

    def test_19_el_bloqueo_solo_guarda_texto_sin_trazas_ni_conexiones(self):
        causa = RuntimeError("detalle")
        conn = ConexionFalsa(commit=causa)
        self.usar_conexion(conn)
        with self.assertRaises(ServicioConfirmacionIncierta):
            invocar("guardar")
        bloqueo = servicio_mod._obtener_bloqueo_escrituras_servicios()
        for valor in vars(bloqueo).values():
            self.assertIsInstance(valor, (str, EstadoConfirmacion, EstadoRollback, EstadoRecursos))
        self.assertEqual(bloqueo.tipo_causa, "RuntimeError")

    def test_20_bloqueo_existente_de_renovaciones_impide_conectar(self):
        servicio_mod._establecer_bloqueo_renovaciones(
            "renovar_periodos", "commit", C.INCIERTA, RB.NO_REALIZADO, R.NO_VERIFICADOS,
            "resultado_requiere_verificacion",
        )
        for operacion in OPERACIONES:
            with self.subTest(operacion):
                doble = self.usar_conexion(ConexionFalsa())
                with self.assertRaises(ServicioEscriturasBloqueadasError) as contexto:
                    invocar(operacion)
                doble.assert_not_called()
                self.assertEqual(contexto.exception.origen_bloqueo, "renovaciones")
                self.assertEqual(contexto.exception.operacion_bloqueante, "renovar_periodos")
                self.assertIsNone(servicio_mod._obtener_bloqueo_escrituras_servicios())

    def test_21_concurrencia_rechazada_sin_conexion_dml_ni_commit(self):
        for operacion in OPERACIONES:
            with self.subTest(operacion):
                doble = self.usar_conexion(ConexionFalsa())
                servicio_mod._ejecucion_escrituras_lock.acquire()
                try:
                    with self.assertRaises(ServicioEscrituraConcurrenteError) as contexto:
                        invocar(operacion)
                finally:
                    servicio_mod._ejecucion_escrituras_lock.release()
                doble.assert_not_called()
                self.assertIs(contexto.exception.estado_confirmacion, C.NO_INICIADA)
                self.assertIs(contexto.exception.estado_recursos, R.NO_APLICA)
                self.assertIsNone(servicio_mod._obtener_bloqueo_escrituras_servicios())

    def test_22_exclusion_entre_operaciones_distintas_durante_la_escritura(self):
        for externa in OPERACIONES:
            for interna in OPERACIONES:
                with self.subTest(externa=externa, interna=interna):
                    conn = ConexionFalsa()
                    rechazos = []
                    aperturas = []

                    def conectar_y_reentrar():
                        aperturas.append(1)
                        try:
                            invocar(interna)
                        except ServicioEscrituraConcurrenteError as error:
                            rechazos.append(error)
                        return conn

                    with patch.object(servicio_mod, "conectar", conectar_y_reentrar):
                        self.assertEqual(invocar(externa), RESULTADO[externa])
                    self.assertEqual(len(rechazos), 1)
                    self.assertEqual(len(aperturas), 1)
                    self.assertEqual(conn.contar("execute"), 1)
                    self.assertEqual(conn.contar("commit"), 1)

    def test_23_exclusion_entre_hilos_rechaza_sin_bloquear(self):
        entro, seguir = threading.Event(), threading.Event()
        conn = ConexionFalsa()

        def conectar_lento():
            entro.set()
            seguir.wait(5)
            return conn

        resultado = {}

        def externa():
            with patch.object(servicio_mod, "conectar", conectar_lento):
                resultado["id"] = invocar("guardar")

        hilo = threading.Thread(target=externa)
        hilo.start()
        self.assertTrue(entro.wait(5))
        try:
            with self.assertRaises(ServicioEscrituraConcurrenteError):
                invocar("eliminar")
        finally:
            seguir.set()
            hilo.join(5)
        self.assertEqual(resultado["id"], 77)
        self.assertEqual(conn.contar("commit"), 1)

    def test_24_la_reserva_se_libera_tras_exito_y_tras_fallo(self):
        escenarios = (
            ConexionFalsa(),
            ConexionFalsa(execute=RuntimeError("dml")),
            ConexionFalsa(cursor=RuntimeError("cursor")),
        )
        for conn in escenarios:
            for operacion in OPERACIONES:
                with self.subTest(operacion=operacion, eventos=len(conn.fallos)):
                    conn_i = ConexionFalsa(**conn.fallos)
                    self.usar_conexion(conn_i)
                    try:
                        invocar(operacion)
                    except RuntimeError:
                        pass
                    self.assertTrue(servicio_mod._ejecucion_escrituras_lock.acquire(blocking=False))
                    servicio_mod._ejecucion_escrituras_lock.release()

    def test_25_la_reserva_se_libera_aun_con_bloqueo_y_base_exception(self):
        self.bloqueo_existente()
        with self.assertRaises(ServicioEscriturasBloqueadasError):
            invocar("guardar")
        self.assertTrue(servicio_mod._ejecucion_escrituras_lock.acquire(blocking=False))
        servicio_mod._ejecucion_escrituras_lock.release()

    def test_26_identificador_publicado_solo_con_confirmacion_segura(self):
        conn = ConexionFalsa(commit=RuntimeError("commit"))
        self.usar_conexion(conn)
        with self.assertRaises(ServicioConfirmacionIncierta) as contexto:
            invocar("guardar")
        self.assertNotIn("77", str(contexto.exception))
        self.assertIsNone(contexto.exception.resultado_legado)
        self.assertFalse(contexto.exception.resultado_disponible)
        conn = ConexionFalsa(close=Siempre(RuntimeError("cierre")))
        with patch.object(servicio_mod, "_bloqueo_escrituras", None):
            self.usar_conexion(conn)
            with self.assertRaises(ServicioConfirmadoRecursosError) as contexto:
                invocar("guardar")
        self.assertEqual(contexto.exception.resultado_legado, 77)

    def test_27_resultado_confirmado_none_se_distingue_de_ausencia(self):
        for operacion in ("actualizar", "eliminar"):
            with self.subTest(operacion):
                with patch.object(servicio_mod, "_bloqueo_escrituras", None):
                    self.usar_conexion(ConexionFalsa(close=Siempre(RuntimeError("cierre"))))
                    with self.assertRaises(ServicioConfirmadoRecursosError) as confirmado:
                        invocar(operacion)
                    self.assertTrue(confirmado.exception.resultado_disponible)
                    self.assertIsNone(confirmado.exception.resultado_legado)
                with patch.object(servicio_mod, "_bloqueo_escrituras", None):
                    self.usar_conexion(ConexionFalsa(commit=RuntimeError("commit")))
                    with self.assertRaises(ServicioConfirmacionIncierta) as incierto:
                        invocar(operacion)
                    self.assertFalse(incierto.exception.resultado_disponible)

    def test_28_familia_de_excepciones_diferenciada_y_atributos(self):
        for clase in (
            ServicioConfirmacionIncierta, ServicioRecursosNoVerificadosError,
            ServicioConfirmadoRecursosError, ServicioConfirmadoNoEntregadoError,
            ServicioEscriturasBloqueadasError, ServicioEscrituraConcurrenteError,
        ):
            self.assertTrue(issubclass(clase, ErrorTransaccionalServicio))
        causa = RuntimeError("x")
        error = ServicioConfirmadoNoEntregadoError(
            "m", operacion="guardar", fase="cierre", confirmacion=C.CONFIRMADA,
            rollback=RB.NO_REALIZADO, recursos=R.LIBERADOS, causa_original=causa,
            resultado_legado=9, resultado_disponible=True,
        )
        self.assertEqual(
            (error.operacion, error.fase, error.estado_confirmacion, error.estado_rollback,
             error.estado_recursos, error.causa_original, error.resultado_legado),
            ("guardar", "cierre", C.CONFIRMADA, RB.NO_REALIZADO, R.LIBERADOS, causa, 9),
        )

    def test_29_el_bloqueo_no_se_levanta_con_exito_posterior_ni_con_ids_distintos(self):
        self.bloqueo_existente()
        for operacion in OPERACIONES:
            for identificador in (5, 999):
                with self.subTest(operacion=operacion, id=identificador):
                    doble = self.usar_conexion(ConexionFalsa())
                    with self.assertRaises(ServicioEscriturasBloqueadasError):
                        invocar(operacion, id=identificador)
                    doble.assert_not_called()

    def test_30_la_consulta_de_renovaciones_es_solo_lectura(self):
        antes = servicio_mod._obtener_bloqueo_renovaciones()
        self.usar_conexion(ConexionFalsa())
        invocar("guardar")
        self.assertIs(servicio_mod._obtener_bloqueo_renovaciones(), antes)
        self.assertTrue(servicio_mod._ejecucion_renovaciones_lock.acquire(blocking=False))
        servicio_mod._ejecucion_renovaciones_lock.release()


# ---------------------------------------------------------------------------
# Persistencia con SQLite ficticio y temporal
# ---------------------------------------------------------------------------
class LimpiezaFalsa:
    """Doble de la limpieza: una propiedad lanza la interrupción en un punto controlable."""

    def __init__(self, interrupcion, donde):
        self._interrupcion = interrupcion
        self._donde = donde
        self.error = None

    def _propiedad(self, nombre, valor):
        if self._donde == nombre:
            raise self._interrupcion
        return valor

    @property
    def rollback(self):
        return RB.NO_REALIZADO

    @property
    def recursos(self):
        return self._propiedad("recursos", R.LIBERADOS)

    @property
    def interrupcion(self):
        return self._propiedad("interrupcion", None)


class InterrupcionPosteriorTest(BaseEscrituras):
    def provocar(self, operacion, donde):
        interrupcion = KeyboardInterrupt()
        conn = ConexionFalsa()
        conectar = self.usar_conexion(conn)
        parche = patch.object(
            servicio_mod, "_limpiar_transaccion_renovacion",
            Mock(return_value=LimpiezaFalsa(interrupcion, donde)),
        )
        parche.start()
        self.addCleanup(parche.stop)
        with self.assertRaises(KeyboardInterrupt) as contexto:
            invocar(operacion)
        self.assertIs(contexto.exception, interrupcion)
        return conn, conectar

    def test_65_interrupcion_posterior_a_la_limpieza_conserva_la_confirmacion(self):
        for operacion in OPERACIONES:
            with self.subTest(operacion):
                with patch.object(servicio_mod, "_bloqueo_escrituras", None):
                    conn, conectar = self.provocar(operacion, "interrupcion")
                    self.assertEqual(conn.contar("commit"), 1)
                    self.assertEqual(conn.contar("rollback"), 0)
                    self.assertEqual(conn.contar("execute"), 1)
                    bloqueo = servicio_mod._obtener_bloqueo_escrituras_servicios()
                    self.assertEqual(bloqueo.motivo, "interrupcion_posterior_a_la_confirmacion")
                    self.assertIs(bloqueo.confirmacion, C.CONFIRMADA)
                    self.assertIs(bloqueo.recursos, R.LIBERADOS)
                    self.assertEqual(bloqueo.resultado_confirmado, repr(RESULTADO[operacion]))
                    with self.assertRaises(ServicioEscriturasBloqueadasError):
                        invocar(operacion)
                    conectar.assert_called_once()
                    self.assertEqual(conn.contar("commit"), 1)

    def test_66_interrupcion_dentro_de_la_limpieza_bloquea_con_recursos_no_verificados(self):
        for operacion in OPERACIONES:
            with self.subTest(operacion):
                with patch.object(servicio_mod, "_bloqueo_escrituras", None):
                    conn, _ = self.provocar(operacion, "recursos")
                    self.assertEqual(conn.contar("commit"), 1)
                    self.assertEqual(conn.contar("rollback"), 0)
                    bloqueo = servicio_mod._obtener_bloqueo_escrituras_servicios()
                    self.assertIs(bloqueo.confirmacion, C.CONFIRMADA)
                    self.assertIs(bloqueo.recursos, R.NO_VERIFICADOS)
                    self.assertEqual(bloqueo.resultado_confirmado, repr(RESULTADO[operacion]))

    def test_67_el_primer_bloqueo_definitivo_se_conserva_tras_la_interrupcion(self):
        with patch.object(servicio_mod, "_bloqueo_escrituras", None):
            self.provocar("guardar", "interrupcion")
            segundo = servicio_mod._establecer_bloqueo_escrituras_servicios(
                "eliminar", "commit", C.INCIERTA, RB.NO_REALIZADO, R.LIBERADOS, "otro",
            )
            self.assertEqual(segundo.motivo, "interrupcion_posterior_a_la_confirmacion")
            self.assertEqual(segundo.operacion, "guardar")
            self.assertEqual(segundo.resultado_confirmado, "77")

    def test_68_la_interrupcion_previa_al_commit_con_rollback_no_bloquea(self):
        conn = ConexionFalsa(execute=KeyboardInterrupt())
        self.usar_conexion(conn)
        with self.assertRaises(KeyboardInterrupt):
            invocar("actualizar")
        self.assertEqual(conn.contar("rollback"), 1)
        self.assertEqual(conn.contar("commit"), 0)
        self.assertIsNone(servicio_mod._obtener_bloqueo_escrituras_servicios())

    def test_69_la_reserva_se_libera_y_no_se_repite_la_escritura(self):
        for operacion in OPERACIONES:
            with self.subTest(operacion):
                with patch.object(servicio_mod, "_bloqueo_escrituras", None):
                    conn, conectar = self.provocar(operacion, "interrupcion")
                    self.assertTrue(servicio_mod._ejecucion_escrituras_lock.acquire(blocking=False))
                    servicio_mod._ejecucion_escrituras_lock.release()
                    for destino in OPERACIONES:
                        with self.assertRaises(ServicioEscriturasBloqueadasError):
                            invocar(destino)
                    conectar.assert_called_once()
                    self.assertEqual(conn.contar("execute"), 1)
                    self.assertEqual(conn.contar("commit"), 1)


class PersistenciaTest(BaseEscrituras):
    def crear_base(self):
        self.secuencia += 1
        ruta = self.raiz / f"ficticia_{self.secuencia}.db"
        con = REAL_CONNECT(ruta)
        con.executescript("""
            CREATE TABLE servicios(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cliente_id INTEGER NOT NULL, concepto TEXT NOT NULL, descripcion TEXT,
                cantidad INTEGER DEFAULT 1, importe REAL NOT NULL, descuento REAL DEFAULT 0,
                activo INTEGER DEFAULT 1, fecha_inicio TEXT, fecha_fin TEXT,
                renovable INTEGER DEFAULT 1, estado_periodo TEXT DEFAULT 'Activo');
            CREATE TABLE servicio_renovaciones(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                servicio_id INTEGER NOT NULL, cliente_id INTEGER, concepto TEXT);
            INSERT INTO servicios(cliente_id, concepto, descripcion, cantidad, importe,
                descuento, activo, fecha_inicio, fecha_fin, renovable, estado_periodo)
                VALUES(1, 'Original', 'Base', 1, 50.0, 0, 1, '2030-03-01', '2030-04-01', 1, 'Activo');
        """)
        con.execute("UPDATE servicios SET id=5")
        con.execute("INSERT INTO servicio_renovaciones(servicio_id, cliente_id, concepto) VALUES(5, 1, 'Original')")
        con.commit()
        con.close()
        return ruta

    def leer(self, ruta, sql, parametros=()):
        con = REAL_CONNECT(ruta)
        try:
            return con.execute(sql, parametros).fetchall()
        finally:
            con.close()

    def fila(self, ruta, identificador):
        return self.leer(ruta, f"SELECT {COLUMNAS} FROM servicios WHERE id=?", (identificador,))

    def instantanea(self, ruta):
        return (
            self.leer(ruta, "SELECT * FROM servicios ORDER BY id"),
            self.leer(ruta, "SELECT * FROM servicio_renovaciones ORDER BY id"),
        )

    def conectar_en(self, ruta, envoltorio=None):
        self.contador = {"conexiones": 0, "dml": 0, "commits": 0}

        def abrir():
            self.contador["conexiones"] += 1
            conn = REAL_CONNECT(ruta)
            proxy = envoltorio(conn) if envoltorio else ProxyConexion(conn)
            proxy.contador = self.contador
            return proxy

        patcher = patch.object(servicio_mod, "conectar", abrir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_31_persistencia_tras_exito(self):
        ruta = self.crear_base()
        self.conectar_en(ruta)
        nuevo = invocar("guardar", id=None, concepto="Nuevo")
        self.assertEqual(nuevo, 6)
        self.assertEqual(
            self.fila(ruta, 6),
            [("Nuevo", "Spot", 2, 100.0, 10.0, 1, "2030-01-01", "2030-02-01", 1, "Activo")],
        )
        self.assertIsNone(invocar("actualizar", concepto="Modificado", importe=75.0, renovable=0))
        self.assertEqual(
            self.fila(ruta, 5),
            [("Modificado", "Spot", 2, 75.0, 10.0, 1, "2030-01-01", "2030-02-01", 0, "Activo")],
        )
        self.assertEqual(len(self.leer(ruta, "SELECT id FROM servicio_renovaciones")), 1)
        self.assertIsNone(invocar("eliminar"))
        self.assertEqual(self.fila(ruta, 5), [])
        self.assertEqual(len(self.fila(ruta, 6)), 1)

    def test_32_identificadores_inexistentes_conservan_el_comportamiento_historico(self):
        ruta = self.crear_base()
        self.conectar_en(ruta)
        antes = self.instantanea(ruta)
        self.assertIsNone(invocar("actualizar", id=999))
        self.assertIsNone(invocar("eliminar", id=999))
        self.assertEqual(self.instantanea(ruta), antes)

    def test_33_eliminar_no_aplica_cascadas_ni_validaciones_de_historial(self):
        ruta = self.crear_base()
        self.conectar_en(ruta)
        invocar("eliminar")
        self.assertEqual(self.fila(ruta, 5), [])
        # Riesgo documentado: el historial queda sin servicio (registro huérfano).
        self.assertEqual(
            self.leer(ruta, "SELECT servicio_id FROM servicio_renovaciones"), [(5,)]
        )

    def test_34_reversion_efectiva_ante_fallo_previo_al_commit(self):
        for operacion in OPERACIONES:
            with self.subTest(operacion):
                ruta = self.crear_base()
                self.conectar_en(
                    ruta, lambda conn: ProxyConexion(conn, fallo_posterior_al_dml=True)
                )
                antes = self.instantanea(ruta)
                with self.assertRaises(RuntimeError) as contexto:
                    invocar(operacion, concepto="No debe persistir")
                self.assertEqual(str(contexto.exception), "falla posterior al DML")
                self.assertEqual(self.instantanea(ruta), antes)
                self.assertIsNone(servicio_mod._obtener_bloqueo_escrituras_servicios())
                con = REAL_CONNECT(ruta, timeout=0.5)
                con.execute("UPDATE servicios SET concepto='libre' WHERE id=5")
                con.commit()
                con.close()

    def test_35_commit_efectivo_seguido_de_excepcion_deja_el_cambio_y_bloquea(self):
        for operacion in OPERACIONES:
            with self.subTest(operacion):
                with patch.object(servicio_mod, "_bloqueo_escrituras", None):
                    ruta = self.crear_base()
                    proxies = []

                    def envolver(conn):
                        proxy = ProxyConexion(conn, commit_efectivo_y_falla=True)
                        proxies.append(proxy)
                        return proxy

                    self.conectar_en(ruta, envolver)
                    with self.assertRaises(ServicioConfirmacionIncierta) as contexto:
                        invocar(operacion, concepto="Persistido")
                    self.assertEqual(proxies[0].commits, 1)
                    self.assertFalse(contexto.exception.resultado_disponible)
                    if operacion == "guardar":
                        self.assertEqual(self.fila(ruta, 6)[0][0], "Persistido")
                    elif operacion == "actualizar":
                        self.assertEqual(self.fila(ruta, 5)[0][0], "Persistido")
                    else:
                        self.assertEqual(self.fila(ruta, 5), [])
                    self.assertIsNotNone(servicio_mod._obtener_bloqueo_escrituras_servicios())

    def test_36_sin_escrituras_adicionales_tras_el_bloqueo(self):
        for origen in OPERACIONES:
            with self.subTest(origen):
                with patch.object(servicio_mod, "_bloqueo_escrituras", None):
                    ruta = self.crear_base()
                    self.conectar_en(
                        ruta, lambda conn: ProxyConexion(conn, commit_efectivo_y_falla=True)
                    )
                    with self.assertRaises(ServicioConfirmacionIncierta):
                        invocar(origen, concepto="Primera")
                    self.assertEqual(
                        self.contador, {"conexiones": 1, "dml": 1, "commits": 1}
                    )
                    despues_del_incierto = self.instantanea(ruta)
                    for destino in OPERACIONES:
                        with self.assertRaises(ServicioEscriturasBloqueadasError):
                            invocar(destino, concepto="Segunda", id=5)
                    self.assertEqual(self.instantanea(ruta), despues_del_incierto)
                    self.assertEqual(
                        self.contador, {"conexiones": 1, "dml": 1, "commits": 1}
                    )

    def test_37_bloqueo_de_renovaciones_no_modifica_filas(self):
        ruta = self.crear_base()
        self.conectar_en(ruta)
        servicio_mod._establecer_bloqueo_renovaciones(
            "renovar_periodos", "commit", C.INCIERTA, RB.NO_REALIZADO, R.LIBERADOS, "x",
        )
        antes = self.instantanea(ruta)
        for operacion in OPERACIONES:
            with self.assertRaises(ServicioEscriturasBloqueadasError):
                invocar(operacion)
        self.assertEqual(self.instantanea(ruta), antes)
        self.assertEqual(self.contador, {"conexiones": 0, "dml": 0, "commits": 0})


# ---------------------------------------------------------------------------
# Consumidores de views/servicios.py
# ---------------------------------------------------------------------------
class Boton:
    def __init__(self, estado="normal"):
        self.estado = estado

    def configure(self, **opciones):
        self.estado = opciones.get("state", self.estado)

    def cget(self, _opcion):
        return self.estado


CONSUMIDORES = {
    "guardar": ("guardar_servicio", "guardar", 77),
    "actualizar": ("modificar_servicio", "actualizar", None),
    "eliminar": ("eliminar_servicio_seleccionado", "eliminar", None),
}
BOTONES_ESCRITURA = ("boton_guardar", "boton_modificar", "boton_eliminar")


def _textos(mock):
    return " ".join(str(a) for llamada in mock.call_args_list for a in llamada.args)


def _seguro(caso, texto):
    caso.assertNotIn("SELECT", texto)
    caso.assertNotIn("C:\\", texto)
    caso.assertIsNone(re.search(r"reinici", texto, re.IGNORECASE))


def _error(clase, confirmacion, recursos, legado=None, disponible=False, operacion="guardar"):
    return clase(
        DETALLE_TECNICO, operacion=operacion, fase="commit", confirmacion=confirmacion,
        rollback=RB.NO_REALIZADO, recursos=recursos, resultado_legado=legado,
        resultado_disponible=disponible,
    )


def _bloqueada(operacion):
    bloqueo = SimpleNamespace(
        operacion="guardar", motivo="resultado_requiere_verificacion",
        confirmacion=C.INCIERTA, rollback=RB.NO_REALIZADO, recursos=R.NO_VERIFICADOS,
    )
    return ServicioEscriturasBloqueadasError(operacion, bloqueo)


def escenarios(operacion):
    legado = RESULTADO[operacion]
    # nombre -> (error, confirmada, bloquea, recarga)
    return {
        "incierta_liberados": (_error(ServicioConfirmacionIncierta, C.INCIERTA, R.LIBERADOS, operacion=operacion), False, True, False),
        "incierta_no_verificados": (_error(ServicioConfirmacionIncierta, C.INCIERTA, R.NO_VERIFICADOS, operacion=operacion), False, True, False),
        "confirmada_recursos": (_error(ServicioConfirmadoRecursosError, C.CONFIRMADA, R.NO_VERIFICADOS, legado, True, operacion), True, True, False),
        "confirmada_no_entregada": (_error(ServicioConfirmadoNoEntregadoError, C.CONFIRMADA, R.LIBERADOS, legado, True, operacion), True, True, True),
        "recursos_no_verificados": (_error(ServicioRecursosNoVerificadosError, C.REVERTIDA, R.NO_VERIFICADOS, operacion=operacion), False, True, False),
        "bloqueada": (_bloqueada(operacion), False, True, False),
        "concurrente": (ServicioEscrituraConcurrenteError(operacion), False, False, False),
    }


class ConsumidoresTest(BaseEscrituras):
    def setUp(self):
        super().setUp()
        self.lecturas = [
            patch.object(servicios_mod.ServicioService, nombre, Mock())
            for nombre in ("listar_solo_lectura", "obtener_solo_lectura", "total_cliente")
        ]
        self.lecturas = [parche.start() for parche in self.lecturas]
        self.addCleanup(patch.stopall)

    def ventana(self):
        ventana = object.__new__(servicios_mod.ServiciosWindow)
        ventana.obtener_id_seleccionado = Mock(return_value=5)
        ventana.obtener_servicio_formulario = Mock(return_value=crear_servicio())
        ventana.cargar_servicios = Mock()
        ventana.limpiar_formulario = Mock()
        ventana.tabla = SimpleNamespace(
            selection=lambda: ("i1",), item=lambda *_args: ("5", "Radio"),
        )
        ventana.formatear_fecha = lambda valor: valor
        for nombre in BOTONES_ESCRITURA + ("boton_renovar",):
            setattr(ventana, nombre, Boton())
        return ventana

    @contextmanager
    def mensajes(self, askyesno=True):
        with patch.object(servicios_mod.messagebox, "showinfo") as info, \
                patch.object(servicios_mod.messagebox, "showwarning") as aviso, \
                patch.object(servicios_mod.messagebox, "showerror") as error, \
                patch.object(servicios_mod.messagebox, "askyesno", return_value=askyesno) as pregunta:
            yield SimpleNamespace(info=info, warning=aviso, error=error, ask=pregunta)

    def ejecutar(self, ventana, operacion, servicio, **kwargs):
        callback, metodo, _ = CONSUMIDORES[operacion]
        with patch.object(servicios_mod.ServicioService, metodo, servicio):
            getattr(ventana, callback)(**kwargs)

    def estados(self, ventana):
        return {nombre: getattr(ventana, nombre).estado for nombre in BOTONES_ESCRITURA + ("boton_renovar",)}

    def sin_lecturas(self):
        for lectura in self.lecturas:
            lectura.assert_not_called()

    def test_40_exito_historico_en_las_tres_operaciones(self):
        for operacion, (callback, metodo, resultado) in CONSUMIDORES.items():
            with self.subTest(operacion):
                ventana, servicio = self.ventana(), Mock(return_value=resultado)
                with self.mensajes() as m:
                    self.ejecutar(ventana, operacion, servicio)
                servicio.assert_called_once()
                if operacion == "guardar":
                    ventana.cargar_servicios.assert_called_once_with(seleccionar_id=77)
                    ventana.limpiar_formulario.assert_called_once_with(limpiar_seleccion=False)
                    self.assertEqual(m.info.call_args.args[:2], ("Servicios", "Servicio creado correctamente."))
                elif operacion == "actualizar":
                    ventana.cargar_servicios.assert_called_once_with(seleccionar_id=5)
                    self.assertEqual(m.info.call_args.args[:2], ("Servicios", "Servicio modificado correctamente."))
                else:
                    m.ask.assert_called_once()
                    ventana.cargar_servicios.assert_called_once_with()
                    ventana.limpiar_formulario.assert_called_once_with()
                    m.info.assert_not_called()
                m.warning.assert_not_called()
                m.error.assert_not_called()
                self.assertFalse(ventana._escritura_bloqueada)
                self.assertFalse(ventana._escritura_en_curso)
                self.assertEqual(set(self.estados(ventana).values()), {"normal"})

    def test_41_error_ordinario_no_bloquea_ni_recarga(self):
        for operacion in OPERACIONES:
            with self.subTest(operacion):
                ventana, servicio = self.ventana(), Mock(side_effect=RuntimeError(DETALLE_TECNICO))
                with self.mensajes() as m:
                    self.ejecutar(ventana, operacion, servicio)
                servicio.assert_called_once()
                self.assertTrue(m.error.called)
                _seguro(self, _textos(m.error))
                m.info.assert_not_called()
                ventana.cargar_servicios.assert_not_called()
                self.assertFalse(getattr(ventana, "_escritura_bloqueada", False))
                self.assertEqual(set(self.estados(ventana).values()), {"normal"})

    def test_42_value_error_historico_muestra_su_mensaje(self):
        ventana, servicio = self.ventana(), Mock(side_effect=ValueError("Fecha invalida."))
        with self.mensajes() as m:
            self.ejecutar(ventana, "guardar", servicio)
        self.assertEqual(m.error.call_args.args[:2], ("Servicios", "Fecha invalida."))
        self.assertFalse(getattr(ventana, "_escritura_bloqueada", False))

    def test_43_matriz_de_resultados_transaccionales_por_operacion(self):
        for operacion in OPERACIONES:
            for nombre, (error, confirmada, bloquea, recarga) in escenarios(operacion).items():
                with self.subTest(operacion=operacion, escenario=nombre):
                    ventana, servicio = self.ventana(), Mock(side_effect=error)
                    with self.mensajes() as m:
                        self.ejecutar(ventana, operacion, servicio)
                        servicio.assert_called_once()
                        m.info.assert_not_called()
                        m.error.assert_not_called()
                        self.assertEqual(m.warning.call_count, 1)
                        texto = _textos(m.warning)
                        _seguro(self, texto)
                        self.assertEqual(getattr(ventana, "_escritura_bloqueada", False), bloquea)
                        self.assertFalse(ventana._escritura_en_curso)
                        esperado = "disabled" if bloquea else "normal"
                        for boton in BOTONES_ESCRITURA:
                            self.assertEqual(getattr(ventana, boton).estado, esperado)
                        # Refuerzo: una escritura bloqueada también impide renovar desde la ventana.
                        self.assertEqual(ventana.boton_renovar.estado, esperado)
                        if recarga:
                            esperado_id = {"guardar": 77, "actualizar": 5, "eliminar": None}[operacion]
                            ventana.cargar_servicios.assert_called_once_with(seleccionar_id=esperado_id)
                            self.assertIn("confirmada", texto)
                        else:
                            ventana.cargar_servicios.assert_not_called()
                        if nombre.startswith("incierta"):
                            for palabra in ("creado", "modificado", "eliminado"):
                                self.assertNotIn(palabra, texto)
                        ventana.limpiar_formulario.assert_not_called()
                        self.sin_lecturas()
                        # Invocación posterior directa: sin repetir la operación.
                        callback = CONSUMIDORES[operacion][0]
                        with patch.object(servicios_mod.ServicioService, CONSUMIDORES[operacion][1], servicio):
                            getattr(ventana, callback)()
                        self.assertEqual(servicio.call_count, 1 if bloquea else 2)

    def test_44_guardar_confirmado_no_entregado_conserva_el_identificador(self):
        ventana = self.ventana()
        error = escenarios("guardar")["confirmada_no_entregada"][0]
        with self.mensajes() as m:
            self.ejecutar(ventana, "guardar", Mock(side_effect=error))
        self.assertIn("77", _textos(m.warning))
        ventana.cargar_servicios.assert_called_once_with(seleccionar_id=77)

    def test_45_incertidumbre_no_publica_identificador_hipotetico(self):
        ventana = self.ventana()
        error = escenarios("guardar")["incierta_liberados"][0]
        with self.mensajes() as m:
            self.ejecutar(ventana, "guardar", Mock(side_effect=error))
        self.assertNotIn("77", _textos(m.warning))
        ventana.cargar_servicios.assert_not_called()

    def test_46_confirmada_no_entregada_con_fallo_de_recarga_sigue_confirmada(self):
        for operacion in OPERACIONES:
            with self.subTest(operacion):
                ventana = self.ventana()
                ventana.cargar_servicios.side_effect = RuntimeError(DETALLE_TECNICO)
                error = escenarios(operacion)["confirmada_no_entregada"][0]
                servicio = Mock(side_effect=error)
                with self.mensajes() as m:
                    self.ejecutar(ventana, operacion, servicio)
                    texto = _textos(m.warning)
                self.assertIn("confirmada", texto)
                self.assertIn("No se pudo actualizar la lista", texto)
                _seguro(self, texto)
                m.error.assert_not_called()
                self.assertTrue(ventana._escritura_bloqueada)
                with self.mensajes():
                    self.ejecutar(ventana, operacion, servicio)
                servicio.assert_called_once()

    def test_47_exito_seguido_de_fallo_de_recarga_impide_repetir(self):
        for operacion, (callback, metodo, resultado) in CONSUMIDORES.items():
            with self.subTest(operacion):
                ventana, servicio = self.ventana(), Mock(return_value=resultado)
                ventana.cargar_servicios.side_effect = RuntimeError(DETALLE_TECNICO)
                with self.mensajes() as m:
                    self.ejecutar(ventana, operacion, servicio)
                    texto = _textos(m.warning)
                self.assertIn("No repita", texto)
                _seguro(self, texto)
                m.error.assert_not_called()
                m.info.assert_not_called()
                self.assertTrue(ventana._escritura_bloqueada)
                self.assertFalse(ventana._escritura_en_curso)
                for boton in BOTONES_ESCRITURA:
                    self.assertEqual(getattr(ventana, boton).estado, "disabled")
                with self.mensajes():
                    self.ejecutar(ventana, operacion, servicio)
                servicio.assert_called_once()

    def test_48_exito_seguido_de_fallo_del_mensaje_modal(self):
        for operacion in ("guardar", "actualizar"):
            with self.subTest(operacion):
                ventana, servicio = self.ventana(), Mock(return_value=RESULTADO[operacion])
                with self.mensajes() as m:
                    m.info.side_effect = RuntimeError(DETALLE_TECNICO)
                    self.ejecutar(ventana, operacion, servicio)
                self.assertTrue(ventana._escritura_bloqueada)
                self.assertFalse(ventana._escritura_en_curso)
                m.error.assert_not_called()
                ventana.cargar_servicios.assert_called_once()
                for boton in BOTONES_ESCRITURA:
                    self.assertEqual(getattr(ventana, boton).estado, "disabled")
                with self.mensajes():
                    self.ejecutar(ventana, operacion, servicio)
                servicio.assert_called_once()

    def test_49_fallo_del_modal_de_incertidumbre_mantiene_el_bloqueo(self):
        for operacion in OPERACIONES:
            for nombre in ("incierta_liberados", "confirmada_recursos", "bloqueada"):
                with self.subTest(operacion=operacion, escenario=nombre):
                    ventana = self.ventana()
                    servicio = Mock(side_effect=escenarios(operacion)[nombre][0])
                    with self.mensajes() as m:
                        m.warning.side_effect = RuntimeError(DETALLE_TECNICO)
                        self.ejecutar(ventana, operacion, servicio)
                        self.assertTrue(ventana._escritura_bloqueada)
                        self.assertFalse(ventana._escritura_en_curso)
                        m.warning.side_effect = None
                        self.ejecutar(ventana, operacion, servicio)
                    servicio.assert_called_once()
                    self.sin_lecturas()

    def test_50_reentrada_durante_el_servicio_no_repite_operaciones(self):
        for operacion in OPERACIONES:
            with self.subTest(operacion):
                ventana = self.ventana()
                reentradas = []

                def reentrar(*_args):
                    for callback in (
                        ventana.guardar_servicio, ventana.modificar_servicio,
                        ventana.eliminar_servicio_seleccionado, ventana.renovar_periodo,
                    ):
                        callback()
                    reentradas.append(dict(self.estados(ventana)))
                    return RESULTADO[operacion]

                servicio = Mock(side_effect=reentrar)
                renovar = Mock()
                with self.mensajes() as m, patch.object(servicios_mod.ServicioService, "renovar_periodo", renovar):
                    self.ejecutar(ventana, operacion, servicio)
                servicio.assert_called_once()
                renovar.assert_not_called()
                self.assertEqual(set(reentradas[0].values()), {"disabled"})
                self.assertEqual(m.ask.call_count, 1 if operacion == "eliminar" else 0)
                self.assertEqual(set(self.estados(ventana).values()), {"normal"})

    def test_51_reentrada_durante_los_modales_no_repite_operaciones(self):
        for operacion in ("guardar", "actualizar"):
            with self.subTest(operacion):
                ventana, servicio = self.ventana(), Mock(return_value=RESULTADO[operacion])
                with self.mensajes() as m:
                    def modal(*_args, **_kwargs):
                        ventana.guardar_servicio()
                        ventana.modificar_servicio()
                        ventana.eliminar_servicio_seleccionado()

                    m.info.side_effect = modal
                    self.ejecutar(ventana, operacion, servicio)
                servicio.assert_called_once()
                m.ask.assert_not_called()

    def test_52_reentrada_durante_la_confirmacion_de_eliminar(self):
        ventana, servicio = self.ventana(), Mock(return_value=None)
        with self.mensajes() as m:
            def pregunta(*_args, **_kwargs):
                ventana.eliminar_servicio_seleccionado()
                ventana.guardar_servicio()
                return True

            m.ask.side_effect = pregunta
            self.ejecutar(ventana, "eliminar", servicio)
        self.assertEqual(m.ask.call_count, 1)
        servicio.assert_called_once()

    def test_53_cancelar_eliminacion_no_bloquea_ni_ejecuta(self):
        ventana, servicio = self.ventana(), Mock(return_value=None)
        with self.mensajes(askyesno=False) as m:
            self.ejecutar(ventana, "eliminar", servicio)
            servicio.assert_not_called()
            ventana.cargar_servicios.assert_not_called()
            self.assertFalse(getattr(ventana, "_escritura_bloqueada", False))
            self.assertFalse(ventana._escritura_en_curso)
            self.assertEqual(set(self.estados(ventana).values()), {"normal"})
            m.ask.return_value = True
            self.ejecutar(ventana, "eliminar", servicio)
        servicio.assert_called_once()

    def test_54_sin_seleccion_o_formulario_invalido_libera_la_guardia(self):
        ventana, servicio = self.ventana(), Mock()
        ventana.obtener_id_seleccionado.return_value = None
        with self.mensajes() as m:
            self.ejecutar(ventana, "actualizar", servicio)
            self.ejecutar(ventana, "eliminar", servicio)
            self.assertEqual(m.warning.call_count, 2)
            ventana.obtener_servicio_formulario.return_value = None
            self.ejecutar(ventana, "guardar", servicio)
        servicio.assert_not_called()
        self.assertFalse(ventana._escritura_en_curso)
        self.assertEqual(set(self.estados(ventana).values()), {"normal"})

    def test_55_coordinacion_con_la_renovacion_en_curso(self):
        for operacion in OPERACIONES:
            with self.subTest(operacion):
                ventana, servicio = self.ventana(), Mock()
                ventana._renovacion_en_curso = True
                with self.mensajes() as m:
                    self.ejecutar(ventana, operacion, servicio)
                servicio.assert_not_called()
                m.ask.assert_not_called()
                m.warning.assert_not_called()

    def test_56_renovar_no_se_ejecuta_durante_una_escritura(self):
        ventana, renovar = self.ventana(), Mock()
        ventana._escritura_en_curso = True
        with self.mensajes() as m, patch.object(servicios_mod.ServicioService, "renovar_periodo", renovar):
            ventana.renovar_periodo()
        renovar.assert_not_called()
        m.warning.assert_not_called()

    def test_57_llamada_directa_con_escrituras_bloqueadas_no_ejecuta(self):
        for operacion in OPERACIONES:
            with self.subTest(operacion):
                ventana, servicio = self.ventana(), Mock()
                ventana._escritura_bloqueada = True
                with self.mensajes() as m:
                    self.ejecutar(ventana, operacion, servicio)
                servicio.assert_not_called()
                m.ask.assert_not_called()
                self.assertIn("inhabilitadas", _textos(m.warning))
                self.sin_lecturas()

    def test_58_seleccion_y_limpieza_no_habilitan_operaciones_bloqueadas(self):
        ventana = self.ventana()
        del ventana.limpiar_formulario
        ventana._escritura_bloqueada = True
        for nombre in BOTONES_ESCRITURA:
            getattr(ventana, nombre).estado = "disabled"
        ventana.establecer_campo = Mock()
        ventana.formatear_numero = lambda valor: valor
        ventana.activo_var = Mock()
        ventana.renovable_var = Mock()
        ventana._fecha_fin_editada_manual = False
        ventana.campos_formulario = {"concepto": Mock(), "descripcion": Mock()}
        ventana.actualizar_fecha_fin_formulario = Mock()
        ventana.tabla = SimpleNamespace(selection=lambda: ("i1",), selection_remove=Mock())
        fila = (5, 1, "Radio", "Spot", 2, 100.0, 10.0, 1, "2030-01-01", "2030-02-01", 1)
        with patch.object(servicios_mod.ServicioService, "obtener_solo_lectura", return_value=fila):
            ventana.cargar_seleccion_en_formulario()
        ventana.limpiar_formulario()
        for nombre in BOTONES_ESCRITURA:
            self.assertEqual(getattr(ventana, nombre).estado, "disabled")
        servicio = Mock()
        with self.mensajes():
            self.ejecutar(ventana, "actualizar", servicio)
        servicio.assert_not_called()

    def test_59_cambios_de_seleccion_durante_una_escritura_no_habilitan_renovar(self):
        ventana = self.ventana()
        ventana.establecer_campo = Mock()
        ventana.formatear_numero = lambda valor: valor
        ventana.activo_var = Mock()
        ventana.renovable_var = Mock()
        fila = (5, 1, "Radio", "Spot", 2, 100.0, 10.0, 1, "2030-01-01", "2030-02-01", 1)

        def servicio_con_cambio(*_args):
            with patch.object(servicios_mod.ServicioService, "obtener_solo_lectura", return_value=fila):
                ventana.cargar_seleccion_en_formulario()
            self.assertEqual(ventana.boton_renovar.estado, "disabled")
            return RESULTADO["actualizar"]

        with self.mensajes():
            self.ejecutar(ventana, "actualizar", Mock(side_effect=servicio_con_cambio))
        self.assertEqual(ventana.boton_renovar.estado, "normal")

    def test_60_base_exception_se_propaga_con_proteccion_local(self):
        for operacion in OPERACIONES:
            with self.subTest(operacion):
                ventana = self.ventana()
                interrupcion = KeyboardInterrupt()
                servicio = Mock(side_effect=interrupcion)
                with self.mensajes() as m:
                    with self.assertRaises(KeyboardInterrupt) as contexto:
                        self.ejecutar(ventana, operacion, servicio)
                    self.assertIs(contexto.exception, interrupcion)
                    m.error.assert_not_called()
                    m.warning.assert_not_called()
                    self.assertTrue(ventana._escritura_bloqueada)
                    self.assertFalse(ventana._escritura_en_curso)
                    for boton in BOTONES_ESCRITURA:
                        self.assertEqual(getattr(ventana, boton).estado, "disabled")
                    self.ejecutar(ventana, operacion, servicio)
                servicio.assert_called_once()

    def test_61_base_exception_posterior_a_la_confirmacion_mantiene_el_bloqueo(self):
        for operacion, (callback, metodo, resultado) in CONSUMIDORES.items():
            with self.subTest(operacion):
                ventana, servicio = self.ventana(), Mock(return_value=resultado)
                ventana.cargar_servicios.side_effect = KeyboardInterrupt()
                with self.mensajes():
                    with self.assertRaises(KeyboardInterrupt):
                        self.ejecutar(ventana, operacion, servicio)
                    self.assertTrue(ventana._escritura_bloqueada)
                    self.assertFalse(ventana._escritura_en_curso)
                    self.ejecutar(ventana, operacion, servicio)
                servicio.assert_called_once()

    def test_62_base_exception_en_el_modal_o_en_la_pregunta(self):
        ventana, servicio = self.ventana(), Mock(return_value=77)
        with self.mensajes() as m:
            m.info.side_effect = KeyboardInterrupt()
            with self.assertRaises(KeyboardInterrupt):
                self.ejecutar(ventana, "guardar", servicio)
            self.assertTrue(ventana._escritura_bloqueada)
            self.ejecutar(ventana, "guardar", servicio)
        servicio.assert_called_once()
        ventana, servicio = self.ventana(), Mock(return_value=None)
        with self.mensajes() as m:
            m.ask.side_effect = KeyboardInterrupt()
            with self.assertRaises(KeyboardInterrupt):
                self.ejecutar(ventana, "eliminar", servicio)
        servicio.assert_not_called()
        self.assertFalse(ventana._escritura_en_curso)

    def test_63_sin_consultas_con_recursos_no_verificados(self):
        for operacion in OPERACIONES:
            for nombre in ("incierta_no_verificados", "confirmada_recursos", "recursos_no_verificados"):
                with self.subTest(operacion=operacion, escenario=nombre):
                    ventana = self.ventana()
                    with self.mensajes():
                        self.ejecutar(ventana, operacion, Mock(side_effect=escenarios(operacion)[nombre][0]))
                        self.ejecutar(ventana, operacion, Mock())
                    ventana.cargar_servicios.assert_not_called()
                    ventana.limpiar_formulario.assert_not_called()
                    self.sin_lecturas()

    def test_64_mensajes_en_espanol_diferencian_los_resultados(self):
        textos = {
            "incierta": servicios_mod._MSG_ESCRITURA_INCIERTA,
            "confirmada_recursos": servicios_mod._MSG_ESCRITURA_CONFIRMADA_RECURSOS,
            "confirmada_no_entregada": servicios_mod._MSG_ESCRITURA_CONFIRMADA_NO_ENTREGADA,
            "recursos": servicios_mod._MSG_ESCRITURA_RECURSOS,
            "bloqueada": servicios_mod._MSG_ESCRITURA_BLOQUEADA,
            "concurrente": servicios_mod._MSG_ESCRITURA_CONCURRENTE,
        }
        self.assertEqual(len(set(textos.values())), len(textos))
        for texto in textos.values():
            _seguro(self, texto)
        self.assertIn("No la repita", textos["incierta"])
        self.assertNotIn("creado", textos["incierta"])

    def preparar_seleccion(self, ventana):
        ventana.establecer_campo = Mock()
        ventana.formatear_numero = lambda valor: valor
        ventana.activo_var = Mock()
        ventana.renovable_var = Mock()
        ventana._fecha_fin_editada_manual = False
        ventana.campos_formulario = {"concepto": Mock(), "descripcion": Mock()}
        ventana.actualizar_fecha_fin_formulario = Mock()
        ventana.tabla = SimpleNamespace(selection=lambda: ("i1",), selection_remove=Mock())

    def test_70_renovacion_bloqueada_impide_las_tres_escrituras_por_callback_directo(self):
        for operacion in OPERACIONES:
            with self.subTest(operacion):
                ventana, servicio = self.ventana(), Mock()
                ventana._renovacion_bloqueada = True
                with self.mensajes() as m:
                    self.ejecutar(ventana, operacion, servicio)
                    self.ejecutar(ventana, operacion, servicio)
                servicio.assert_not_called()
                m.ask.assert_not_called()
                self.assertEqual(m.warning.call_count, 2)
                self.assertIn("inhabilitadas", _textos(m.warning))
                ventana.obtener_id_seleccionado.assert_not_called()
                self.sin_lecturas()

    def test_71_escritura_incierta_impide_renovar_incluso_por_callback_directo(self):
        for operacion in OPERACIONES:
            with self.subTest(operacion):
                ventana, renovar = self.ventana(), Mock()
                with self.mensajes() as m:
                    self.ejecutar(
                        ventana, operacion,
                        Mock(side_effect=escenarios(operacion)["incierta_no_verificados"][0]),
                    )
                    ventana.obtener_id_seleccionado.reset_mock()
                    m.warning.reset_mock()
                    with patch.object(servicios_mod.ServicioService, "renovar_periodo", renovar):
                        ventana.renovar_periodo()
                        ventana.renovar_periodo()
                renovar.assert_not_called()
                self.assertEqual(m.warning.call_count, 2)
                self.assertIn("inhabilitada", _textos(m.warning))
                ventana.obtener_id_seleccionado.assert_not_called()
                self.assertEqual(ventana.boton_renovar.estado, "disabled")
                ventana.cargar_servicios.assert_not_called()
                self.sin_lecturas()

    def test_72_renovacion_interrumpida_bloquea_renovar_y_deshabilita_las_escrituras(self):
        ventana = self.ventana()
        interrupcion = KeyboardInterrupt()
        renovar = Mock(side_effect=interrupcion)
        with self.mensajes() as m, patch.object(servicios_mod.ServicioService, "renovar_periodo", renovar):
            with self.assertRaises(KeyboardInterrupt) as contexto:
                ventana.renovar_periodo()
            self.assertIs(contexto.exception, interrupcion)
            self.assertTrue(ventana._renovacion_bloqueada)
            self.assertFalse(ventana._renovacion_en_curso)
            for nombre in BOTONES_ESCRITURA + ("boton_renovar",):
                self.assertEqual(getattr(ventana, nombre).estado, "disabled")
            ventana.renovar_periodo()
        renovar.assert_called_once()
        self.assertEqual(m.warning.call_count, 1)

    def test_73_seleccion_y_limpieza_no_reactivan_controles_bloqueados(self):
        for bandera in ("_escritura_bloqueada", "_renovacion_bloqueada"):
            with self.subTest(bandera):
                ventana = self.ventana()
                del ventana.limpiar_formulario
                self.preparar_seleccion(ventana)
                setattr(ventana, bandera, True)
                for nombre in BOTONES_ESCRITURA + ("boton_renovar",):
                    getattr(ventana, nombre).estado = "disabled"
                fila = (5, 1, "Radio", "Spot", 2, 100.0, 10.0, 1, "2030-01-01", "2030-02-01", 1)
                with patch.object(servicios_mod.ServicioService, "obtener_solo_lectura", return_value=fila):
                    ventana.cargar_seleccion_en_formulario()
                ventana.limpiar_formulario()
                self.assertEqual(
                    set(self.estados(ventana).values()), {"disabled"},
                )
                renovar, servicio = Mock(), Mock()
                with self.mensajes(), patch.object(servicios_mod.ServicioService, "renovar_periodo", renovar):
                    ventana.renovar_periodo()
                    for operacion in OPERACIONES:
                        self.ejecutar(ventana, operacion, servicio)
                renovar.assert_not_called()
                servicio.assert_not_called()

    def test_74_comportamiento_normal_de_las_cuatro_operaciones_sin_bloqueos(self):
        for operacion, (callback, metodo, resultado) in CONSUMIDORES.items():
            with self.subTest(operacion):
                ventana, servicio = self.ventana(), Mock(return_value=resultado)
                with self.mensajes():
                    self.ejecutar(ventana, operacion, servicio)
                servicio.assert_called_once()
                self.assertEqual(set(self.estados(ventana).values()), {"normal"})
                self.assertFalse(getattr(ventana, "_renovacion_bloqueada", False))
                self.assertFalse(ventana._escritura_bloqueada)
        ventana = self.ventana()
        renovar = Mock(return_value=("2030-02-01", "2030-03-01"))
        with self.mensajes() as m, patch.object(servicios_mod.ServicioService, "renovar_periodo", renovar):
            ventana.renovar_periodo()
        renovar.assert_called_once_with(5)
        ventana.cargar_servicios.assert_called_once_with(seleccionar_id=5)
        self.assertEqual(m.info.call_args.args[0], "Periodo renovado")
        self.assertIn("2030-02-01", m.info.call_args.args[1])
        m.warning.assert_not_called()
        m.error.assert_not_called()
        self.assertFalse(ventana._renovacion_bloqueada)
        self.assertFalse(ventana._renovacion_en_curso)
        self.assertEqual(set(self.estados(ventana).values()), {"normal"})

    def test_75_la_renovacion_en_curso_o_bloqueada_no_consulta_con_recursos_no_verificados(self):
        ventana = self.ventana()
        ventana._renovacion_bloqueada = True
        with self.mensajes():
            for operacion in OPERACIONES:
                self.ejecutar(ventana, operacion, Mock())
        ventana.cargar_servicios.assert_not_called()
        ventana.limpiar_formulario.assert_not_called()
        self.sin_lecturas()


if __name__ == "__main__":
    unittest.main()
