"""Seguridad transaccional de resúmenes y de sus consumidores (SQLite ficticio temporal)."""

import sqlite3
import tempfile
import threading
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import services.cierre_mensual_service as cierre_mod
import services.resumen_service as resumen_mod
import views.cierre_mensual as vista_cierre_mod
import views.renovaciones as vista_renov_mod
from services.cierre_mensual_service import (
    ESTADO_RESUMENES_REQUIERE_VERIFICACION,
    CierreMensualService,
)
from services.resumen_service import (
    ErrorTransaccionalResumen,
    ResumenConcurrenteError,
    ResumenConfirmadoNoEntregadoError,
    ResumenConfirmadoRecursosError,
    ResumenesBloqueadosError,
    ResumenInciertoError,
    ResumenService,
)
from services.servicio_service import EstadoConfirmacion, EstadoRecursos, EstadoRollback
from tests.test_cierre_mensual_solo_lectura_3d4c5d7b3c2 import (
    _cliente,
    _crear_db,
    _servicio,
)

REFERENCIA = date(2025, 3, 15)
DML = {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE}


class Conexion(sqlite3.Connection):
    """Conexión ficticia con contadores y fallos controlados por el entorno."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.entorno = None
        self.indice = -1
        self.commits = 0
        self.rollbacks = 0
        self.cierres_intentados = 0
        self.cerrada = False
        self.dml = 0

    def _modo(self, clave):
        especificacion = self.entorno.plan.get(clave)
        if especificacion and self.indice in especificacion[1]:
            return especificacion[0]
        return None

    def autorizar(self, accion, arg1, arg2, base, origen):
        if accion in DML:
            self.dml += 1
            if (accion, arg1) in self.entorno.denegados:
                return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def cursor(self, *args, **kwargs):
        if self._modo("cursor") == "falla":
            raise sqlite3.OperationalError("cursor ficticio")
        return super().cursor(*args, **kwargs)

    def commit(self):
        self.commits += 1
        modo = self._modo("commit")
        if modo == "antes":
            raise sqlite3.OperationalError("commit ficticio sin efecto")
        if modo == "efectivo":
            super().commit()
            raise sqlite3.OperationalError("excepcion posterior al commit")
        if modo == "base":
            raise KeyboardInterrupt
        return super().commit()

    def rollback(self):
        self.rollbacks += 1
        if self._modo("rollback") == "falla":
            raise sqlite3.OperationalError("rollback ficticio")
        return super().rollback()

    def close(self):
        self.cierres_intentados += 1
        modo = self._modo("close")
        if modo == "falla":
            raise sqlite3.OperationalError("cierre ficticio")
        if modo == "base_una_vez" and self.cierres_intentados == 1:
            raise KeyboardInterrupt
        self.cerrada = True
        return super().close()

    def forzar_cierre(self):
        try:
            super().close()
        except Exception:
            pass


class Entorno:
    def __init__(self, caso):
        self.ruta = caso.directorio / "ficticia.db"
        _crear_db(self.ruta)
        conn = sqlite3.connect(self.ruta)
        try:
            _cliente(conn, 1, "Zulu")
            _cliente(conn, 2, "Alfa")
            _cliente(conn, 3, "Sin servicios")
            for numero, cliente, importe in ((1, 1, 10), (2, 1, 20), (3, 2, 30)):
                _servicio(
                    conn, numero, cliente_id=cliente, importe=importe,
                    inicio="2025-01-01", fin="2025-01-31",
                )
                conn.execute(
                    """
                    INSERT INTO servicio_renovaciones(
                        servicio_id, cliente_id, fecha_renovacion,
                        fecha_inicio_anterior, fecha_fin_anterior,
                        fecha_inicio_nueva, fecha_fin_nueva,
                        concepto, descripcion, cantidad, importe, descuento
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        numero, cliente, "2025-02-01", "2025-01-01", "2025-01-31",
                        "2025-02-01", "2025-02-28", f"Servicio {numero}", "d",
                        1, importe, 0,
                    ),
                )
            conn.commit()
        finally:
            conn.close()
        self.conexiones = []
        self.plan = {}
        self.denegados = set()
        self.fallo_conexion = False
        parche = patch.object(resumen_mod, "conectar", self.conectar)
        parche.start()
        caso.addCleanup(parche.stop)
        caso.addCleanup(self.cerrar_todo)

    def conectar(self):
        if self.fallo_conexion:
            raise sqlite3.OperationalError("conexion ficticia")
        conn = sqlite3.connect(self.ruta, factory=Conexion)
        conn.entorno = self
        conn.indice = len(self.conexiones)
        conn.set_authorizer(conn.autorizar)
        self.conexiones.append(conn)
        return conn

    def fallar(self, clave, modo, offset=0):
        indice = len(self.conexiones) + offset
        _, indices = self.plan.get(clave, (modo, set()))
        self.plan[clave] = (modo, indices | {indice})

    def cerrar_todo(self):
        for conn in self.conexiones:
            conn.forzar_cierre()

    @property
    def totales(self):
        return (
            len(self.conexiones),
            sum(c.dml for c in self.conexiones),
            sum(c.commits for c in self.conexiones),
        )

    def contar(self, tabla):
        conn = sqlite3.connect(self.ruta)
        try:
            return conn.execute(f'SELECT COUNT(*) FROM "{tabla}"').fetchone()[0]
        finally:
            conn.close()

    def consultar(self, sql):
        conn = sqlite3.connect(self.ruta)
        try:
            return conn.execute(sql).fetchall()
        finally:
            conn.close()


def _estado(error=None, **extra):
    return dict(
        operacion="generar_desde_renovaciones", fase="commit",
        confirmacion=EstadoConfirmacion.INCIERTA,
        rollback=EstadoRollback.NO_REALIZADO, recursos=EstadoRecursos.LIBERADOS,
        **extra,
    )


class Boton:
    def __init__(self):
        self.estado = "normal"
        self.texto = ""

    def configure(self, **opciones):
        self.estado = opciones.get("state", self.estado)
        self.texto = opciones.get("text", self.texto)


class BaseTest(unittest.TestCase):
    def setUp(self):
        directorio = tempfile.TemporaryDirectory(prefix="resumenes_transaccional_")
        self.addCleanup(directorio.cleanup)
        self.directorio = Path(directorio.name)
        resumen_mod._bloqueo_resumenes = None
        self.addCleanup(setattr, resumen_mod, "_bloqueo_resumenes", None)
        self.entorno = Entorno(self)

    def bloqueo(self):
        return resumen_mod._obtener_bloqueo_resumenes()

    def operaciones(self):
        return {
            "generar_pendiente_cliente": lambda: ResumenService.generar_pendiente_cliente(
                1, fecha=REFERENCIA
            ),
            "generar_desde_renovaciones": lambda: ResumenService.generar_desde_renovaciones(
                [1, 2, 3], fecha=REFERENCIA
            ),
            "eliminar_generacion": lambda: ResumenService.eliminar_generacion(1),
        }

    def sembrar_resumen(self):
        resumen = ResumenService.generar_pendiente_cliente(1, fecha=REFERENCIA)
        self.assertIsNotNone(resumen)
        return resumen

    def tablas(self):
        return (
            self.entorno.contar("resumenes"),
            self.entorno.contar("resumen_conceptos"),
        )


class ExitoYContratosTest(BaseTest):
    def test_01_pendiente_exitoso_conserva_contrato_y_numeracion(self):
        resumen = ResumenService.generar_pendiente_cliente(1, fecha=REFERENCIA)
        self.assertEqual((resumen.id, resumen.numero, resumen.cliente_id), (1, 1, 1))
        self.assertEqual(resumen.total, 30)
        self.assertEqual(
            [(c.servicio_id, c.concepto, c.importe, c.total) for c in resumen.conceptos],
            [(1, "Servicio 1", 10, 10), (2, "Servicio 2", 20, 20)],
        )
        escritura, lectura = self.entorno.conexiones
        self.assertEqual((escritura.commits, escritura.rollbacks), (1, 0))
        self.assertTrue(escritura.cerrada and lectura.cerrada)
        self.assertIsNone(self.bloqueo())

    def test_02_pendiente_sin_conceptos_devuelve_none_con_rollback(self):
        self.assertIsNone(ResumenService.generar_pendiente_cliente(3, fecha=REFERENCIA))
        (conn,) = self.entorno.conexiones
        self.assertEqual((conn.commits, conn.rollbacks, conn.cerrada), (0, 1, True))
        self.assertEqual(self.tablas(), (0, 0))
        self.assertIsNone(self.bloqueo())

    def test_03_cliente_inexistente_conserva_valueerror(self):
        with self.assertRaises(ValueError):
            ResumenService.generar_pendiente_cliente(99, fecha=REFERENCIA)
        (conn,) = self.entorno.conexiones
        self.assertEqual((conn.commits, conn.rollbacks, conn.cerrada), (0, 1, True))
        self.assertIsNone(self.bloqueo())

    def test_04_lote_exitoso_vincula_renovaciones_y_numera(self):
        resultado = ResumenService.generar_desde_renovaciones([3, 1, 2], fecha=REFERENCIA)
        self.assertEqual(set(resultado), {"generados", "omitidos", "errores"})
        self.assertEqual(resultado["omitidos"], 0)
        self.assertEqual(resultado["errores"], [])
        self.assertEqual([r.numero for r in resultado["generados"]], [1, 2])
        self.assertEqual([r.cliente_id for r in resultado["generados"]], [1, 2])
        self.assertEqual([r.total for r in resultado["generados"]], [30, 30])
        self.assertEqual(
            self.entorno.consultar(
                "SELECT id, resumen_id FROM servicio_renovaciones ORDER BY id"
            ),
            [(1, 1), (2, 1), (3, 2)],
        )
        self.assertEqual(self.entorno.contar("resumen_conceptos"), 3)
        self.assertEqual(self.entorno.conexiones[0].commits, 1)

    def test_05_lista_vacia_no_abre_conexiones(self):
        self.assertEqual(
            ResumenService.generar_desde_renovaciones([]),
            {"generados": [], "omitidos": 0, "errores": []},
        )
        self.assertEqual(self.entorno.conexiones, [])

    def test_06_dedupe_historico_entre_ambos_flujos(self):
        self.sembrar_resumen()
        resultado = ResumenService.generar_desde_renovaciones([1, 2, 3], fecha=REFERENCIA)
        self.assertEqual(resultado["omitidos"], 2)
        self.assertEqual([r.cliente_id for r in resultado["generados"]], [2])
        self.assertIsNone(ResumenService.generar_pendiente_cliente(2, fecha=REFERENCIA))
        self.assertEqual(self.entorno.contar("resumenes"), 2)

    def test_07_eliminar_exitoso_desvincula_y_conserva_contrato(self):
        ResumenService.generar_desde_renovaciones([1, 2, 3], fecha=REFERENCIA)
        self.assertIsNone(ResumenService.eliminar_generacion(1))
        self.assertEqual(self.tablas(), (1, 1))
        self.assertEqual(
            self.entorno.consultar(
                "SELECT id, resumen_id FROM servicio_renovaciones ORDER BY id"
            ),
            [(1, None), (2, None), (3, 2)],
        )
        self.assertIsNone(self.bloqueo())


class FallosAnterioresAlCommitTest(BaseTest):
    def test_08_fallo_previo_revierte_con_conexion_independiente(self):
        self.sembrar_resumen()
        base = self.tablas()
        self.entorno.denegados = {
            (sqlite3.SQLITE_INSERT, "resumen_conceptos"),
            (sqlite3.SQLITE_DELETE, "resumenes"),
        }
        casos = {
            "generar_desde_renovaciones": lambda: ResumenService.generar_desde_renovaciones(
                [3], fecha=REFERENCIA
            ),
            "generar_pendiente_cliente": lambda: ResumenService.generar_pendiente_cliente(
                2, fecha=REFERENCIA
            ),
            "eliminar_generacion": lambda: ResumenService.eliminar_generacion(1),
        }
        for nombre, operacion in casos.items():
            with self.subTest(nombre):
                antes = len(self.entorno.conexiones)
                with self.assertRaises(sqlite3.DatabaseError) as cm:
                    operacion()
                self.assertNotIsInstance(cm.exception, ErrorTransaccionalResumen)
                (conn,) = self.entorno.conexiones[antes:]
                self.assertEqual((conn.commits, conn.rollbacks, conn.cerrada), (0, 1, True))
                self.assertEqual(self.tablas(), base)
                self.assertIsNone(self.bloqueo())

    def test_09_fallo_de_conexion_y_de_cursor_no_bloquean(self):
        self.entorno.fallo_conexion = True
        for nombre, operacion in self.operaciones().items():
            with self.subTest(nombre), self.assertRaises(sqlite3.OperationalError):
                operacion()
        self.assertEqual(self.entorno.conexiones, [])
        self.entorno.fallo_conexion = False
        self.entorno.fallar("cursor", "falla")
        with self.assertRaises(sqlite3.OperationalError):
            ResumenService.generar_pendiente_cliente(1, fecha=REFERENCIA)
        (conn,) = self.entorno.conexiones
        self.assertEqual((conn.rollbacks, conn.cerrada, conn.commits), (1, True, 0))
        self.assertIsNone(self.bloqueo())

    def test_10_base_exception_antes_del_commit_revierte_sin_bloquear(self):
        with patch.object(
            ResumenService, "_insertar_resumen", side_effect=KeyboardInterrupt
        ):
            with self.assertRaises(KeyboardInterrupt):
                ResumenService.generar_pendiente_cliente(1, fecha=REFERENCIA)
        (conn,) = self.entorno.conexiones
        self.assertEqual((conn.commits, conn.rollbacks, conn.cerrada), (0, 1, True))
        self.assertEqual(self.tablas(), (0, 0))
        self.assertIsNone(self.bloqueo())

    def test_11_rollback_no_verificado_es_incierto_y_bloquea(self):
        self.entorno.denegados = {(sqlite3.SQLITE_INSERT, "resumen_conceptos")}
        self.entorno.fallar("rollback", "falla")
        with self.assertRaises(ResumenInciertoError) as cm:
            ResumenService.generar_pendiente_cliente(1, fecha=REFERENCIA)
        error = cm.exception
        self.assertIsInstance(error.__cause__, sqlite3.DatabaseError)
        self.assertEqual(error.estado_confirmacion, EstadoConfirmacion.INCIERTA)
        self.assertEqual(error.estado_rollback, EstadoRollback.NO_VERIFICADO)
        self.assertEqual(error.resumen_ids_confirmados, ())
        self.assertEqual(len(error.resumen_ids_candidatos), 1)
        self.assertEqual(self.bloqueo().confirmacion, EstadoConfirmacion.INCIERTA)
        self.assertEqual(self.tablas(), (0, 0))

    def test_12_recursos_no_verificados_tras_rollback_confirmado(self):
        self.entorno.denegados = {(sqlite3.SQLITE_INSERT, "resumen_conceptos")}
        self.entorno.fallar("close", "falla")
        with self.assertRaises(ErrorTransaccionalResumen) as cm:
            ResumenService.generar_pendiente_cliente(1, fecha=REFERENCIA)
        error = cm.exception
        self.assertIs(type(error), ErrorTransaccionalResumen)
        self.assertEqual(error.estado_confirmacion, EstadoConfirmacion.REVERTIDA)
        self.assertEqual(error.estado_rollback, EstadoRollback.CONFIRMADO)
        self.assertEqual(error.estado_recursos, EstadoRecursos.NO_VERIFICADOS)
        self.assertEqual(self.bloqueo().recursos, EstadoRecursos.NO_VERIFICADOS)
        self.assertEqual(self.entorno.conexiones[0].rollbacks, 1)
        self.assertEqual(len(self.entorno.conexiones), 1)


class CommitYResultadoConfirmadoTest(BaseTest):
    def test_13_commit_fallido_es_incierto_sin_rollback_ni_nuevo_commit(self):
        for nombre, operacion in self.operaciones().items():
            with self.subTest(nombre):
                resumen_mod._bloqueo_resumenes = None
                if nombre == "eliminar_generacion":
                    self.sembrar_resumen()
                self.entorno.fallar("commit", "antes")
                antes = len(self.entorno.conexiones)
                with self.assertRaises(ResumenInciertoError) as cm:
                    operacion()
                error = cm.exception
                self.assertIsInstance(error.__cause__, sqlite3.OperationalError)
                self.assertEqual(error.estado_confirmacion, EstadoConfirmacion.INCIERTA)
                self.assertEqual(error.estado_rollback, EstadoRollback.NO_REALIZADO)
                (conn,) = self.entorno.conexiones[antes:]
                self.assertEqual((conn.commits, conn.rollbacks, conn.cerrada), (1, 0, True))
                self.assertEqual(self.bloqueo().operacion, nombre)

    def test_14_commit_efectivo_seguido_de_excepcion_no_se_informa_revertido(self):
        self.entorno.fallar("commit", "efectivo")
        with self.assertRaises(ResumenInciertoError) as cm:
            ResumenService.generar_desde_renovaciones([1, 2, 3], fecha=REFERENCIA)
        self.assertNotEqual(cm.exception.estado_confirmacion, EstadoConfirmacion.REVERTIDA)
        self.assertEqual(cm.exception.resumen_ids_confirmados, ())
        self.assertEqual(cm.exception.resumen_ids_candidatos, (1, 2))
        self.assertEqual(self.tablas(), (2, 3))
        (conn,) = self.entorno.conexiones
        self.assertEqual((conn.commits, conn.rollbacks), (1, 0))

    def test_15_base_exception_durante_commit_bloquea_y_se_propaga(self):
        self.entorno.fallar("commit", "base")
        with self.assertRaises(KeyboardInterrupt) as cm:
            ResumenService.generar_pendiente_cliente(1, fecha=REFERENCIA)
        self.assertEqual(cm.exception.resumen_ids_candidatos, (1,))
        (conn,) = self.entorno.conexiones
        self.assertEqual((conn.commits, conn.rollbacks), (1, 0))
        self.assertEqual(self.bloqueo().confirmacion, EstadoConfirmacion.INCIERTA)

    def test_16_cierre_fallido_tras_commit_conserva_ids_sin_leer(self):
        self.entorno.fallar("close", "falla")
        with self.assertRaises(ResumenConfirmadoRecursosError) as cm:
            ResumenService.generar_desde_renovaciones([1, 2, 3], fecha=REFERENCIA)
        error = cm.exception
        self.assertEqual(error.resumen_ids_confirmados, (1, 2))
        self.assertEqual(error.estado_confirmacion, EstadoConfirmacion.CONFIRMADA)
        self.assertEqual(error.estado_recursos, EstadoRecursos.NO_VERIFICADOS)
        self.assertEqual(error.estado_rollback, EstadoRollback.NO_REALIZADO)
        self.assertEqual(len(self.entorno.conexiones), 1)
        self.assertEqual(self.tablas(), (2, 3))
        self.assertEqual(self.entorno.conexiones[0].rollbacks, 0)
        self.assertEqual(self.bloqueo().recursos, EstadoRecursos.NO_VERIFICADOS)

    def test_17_base_exception_al_cerrar_tras_commit(self):
        self.entorno.fallar("close", "base_una_vez")
        with self.assertRaises(KeyboardInterrupt) as cm:
            ResumenService.generar_pendiente_cliente(1, fecha=REFERENCIA)
        self.assertEqual(cm.exception.resumen_ids_confirmados, (1,))
        self.assertEqual(len(self.entorno.conexiones), 1)
        self.assertEqual(self.bloqueo().confirmacion, EstadoConfirmacion.CONFIRMADA)

    def test_18_fallo_de_lectura_posterior_conserva_confirmados(self):
        with patch.object(ResumenService, "obtener", side_effect=sqlite3.OperationalError("lectura")):
            with self.assertRaises(ResumenConfirmadoNoEntregadoError) as cm:
                ResumenService.generar_pendiente_cliente(1, fecha=REFERENCIA)
        error = cm.exception
        self.assertEqual(error.resumen_ids_confirmados, (1,))
        self.assertIsInstance(error.__cause__, sqlite3.OperationalError)
        self.assertEqual(self.tablas(), (1, 2))
        self.assertEqual(self.entorno.conexiones[0].rollbacks, 0)
        self.assertEqual(self.bloqueo().confirmacion, EstadoConfirmacion.CONFIRMADA)
        self.assertEqual(self.bloqueo().recursos, EstadoRecursos.LIBERADOS)

    def test_19_lectura_parcial_del_lote_conserva_lo_entregado(self):
        original = ResumenService.obtener
        llamadas = []

        def obtener(resumen_id):
            llamadas.append(resumen_id)
            if len(llamadas) == 2:
                raise sqlite3.OperationalError("segunda lectura")
            return original(resumen_id)

        with patch.object(ResumenService, "obtener", side_effect=obtener):
            with self.assertRaises(ResumenConfirmadoNoEntregadoError) as cm:
                ResumenService.generar_desde_renovaciones([1, 2, 3], fecha=REFERENCIA)
        error = cm.exception
        self.assertEqual(error.resumen_ids_confirmados, (1, 2))
        self.assertEqual([r.id for r in error.resultado_legado["generados"]], [1])
        self.assertEqual(self.tablas(), (2, 3))

    def test_20_base_exception_en_lectura_posterior(self):
        with patch.object(ResumenService, "obtener", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt) as cm:
                ResumenService.generar_pendiente_cliente(1, fecha=REFERENCIA)
        self.assertEqual(cm.exception.resumen_ids_confirmados, (1,))
        self.assertEqual(self.bloqueo().confirmacion, EstadoConfirmacion.CONFIRMADA)
        self.assertEqual(self.tablas(), (1, 2))

    def test_21_eliminar_incierto_no_se_informa_revertido(self):
        self.sembrar_resumen()
        self.entorno.fallar("commit", "efectivo")
        with self.assertRaises(ResumenInciertoError) as cm:
            ResumenService.eliminar_generacion(1)
        self.assertEqual(cm.exception.estado_confirmacion, EstadoConfirmacion.INCIERTA)
        self.assertEqual(self.tablas(), (0, 0))
        self.assertEqual(self.bloqueo().operacion, "eliminar_generacion")


class BloqueoYExclusionTest(BaseTest):
    def test_22_bloqueo_impide_conexiones_dml_y_commits(self):
        self.entorno.fallar("commit", "antes")
        with self.assertRaises(ResumenInciertoError):
            ResumenService.generar_pendiente_cliente(1, fecha=REFERENCIA)
        primero = self.bloqueo()
        totales = self.entorno.totales
        for nombre, operacion in self.operaciones().items():
            with self.subTest(nombre), self.assertRaises(ResumenesBloqueadosError) as cm:
                operacion()
            self.assertEqual(cm.exception.operacion_bloqueante, "generar_pendiente_cliente")
            self.assertEqual(cm.exception.operacion, nombre)
        self.assertEqual(self.entorno.totales, totales)
        self.assertIs(self.bloqueo(), primero)

    def test_23_primer_motivo_se_conserva(self):
        self.entorno.fallar("commit", "antes")
        with self.assertRaises(ResumenInciertoError):
            ResumenService.generar_pendiente_cliente(1, fecha=REFERENCIA)
        primero = self.bloqueo()
        devuelto = resumen_mod._establecer_bloqueo_resumenes(
            "otra", "otra", EstadoConfirmacion.CONFIRMADA, EstadoRollback.NO_REALIZADO,
            EstadoRecursos.LIBERADOS, "otro motivo",
        )
        self.assertIs(devuelto, primero)
        self.assertIs(self.bloqueo(), primero)
        self.assertEqual(primero.confirmacion, EstadoConfirmacion.INCIERTA)

    def test_24_reserva_comun_mantenida_hasta_procesar_el_resultado(self):
        entro, soltar = threading.Event(), threading.Event()
        original = ResumenService.obtener
        salida = {}

        def obtener(resumen_id):
            entro.set()
            soltar.wait(10)
            return original(resumen_id)

        def correr():
            try:
                salida["resultado"] = ResumenService.generar_pendiente_cliente(
                    1, fecha=REFERENCIA
                )
            except BaseException as error:
                salida["error"] = error

        with patch.object(ResumenService, "obtener", side_effect=obtener):
            hilo = threading.Thread(target=correr)
            hilo.start()
            try:
                self.assertTrue(entro.wait(10))
                totales = self.entorno.totales
                for nombre, operacion in self.operaciones().items():
                    with self.subTest(nombre), self.assertRaises(ResumenConcurrenteError):
                        operacion()
                self.assertEqual(self.entorno.totales, totales)
            finally:
                soltar.set()
                hilo.join(10)
        self.assertNotIn("error", salida)
        self.assertEqual(salida["resultado"].id, 1)
        self.assertIsNone(self.bloqueo())
        self.assertIsNone(ResumenService.generar_pendiente_cliente(1, fecha=REFERENCIA))

    def test_25_la_reserva_se_libera_ante_cualquier_excepcion(self):
        with patch.object(ResumenService, "_insertar_resumen", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                ResumenService.generar_pendiente_cliente(1, fecha=REFERENCIA)
        self.assertIsNone(ResumenService.generar_pendiente_cliente(3, fecha=REFERENCIA))


def _servicio_cierre():
    servicio = object.__new__(CierreMensualService)
    servicio.fecha = REFERENCIA
    servicio.periodo = "2025-03"
    servicio.errores = []
    servicio.resumenes_generados = []
    servicio.renovaciones = []
    return servicio


class CierreMensualResumenesTest(BaseTest):
    def setUp(self):
        super().setUp()
        self.pdf = Mock(side_effect=lambda resumen_id: str(self.directorio / f"r{resumen_id}.pdf"))
        parche = patch.object(cierre_mod.ResumenPDF, "generar", self.pdf)
        parche.start()
        self.addCleanup(parche.stop)

    def test_26_camino_normal_conserva_historico(self):
        servicio = _servicio_cierre()
        resultado = servicio.generar_resumenes([1, 2, 3])
        self.assertEqual(
            resultado,
            {"generados": 2, "omitidos": 1, "importe_total": 60.0, "errores": []},
        )
        self.assertEqual([r["id"] for r in servicio.resumenes_generados], [1, 2])
        self.assertEqual(servicio.estado_resumenes, "normal")

    def test_27_compensacion_confirmada_ante_fallo_ordinario_de_pdf(self):
        self.pdf.side_effect = RuntimeError("fallo PDF ficticio")
        servicio = _servicio_cierre()
        resultado = servicio.generar_resumenes([1])
        self.assertEqual(resultado["generados"], 0)
        self.assertEqual(len(resultado["errores"]), 1)
        self.assertEqual(self.tablas(), (0, 0))
        self.assertEqual(sum(c.commits for c in self.entorno.conexiones), 2)
        self.assertIsNone(self.bloqueo())
        self.assertEqual(servicio.estado_resumenes, "normal")

    def test_28_compensacion_revertida_conserva_el_resumen(self):
        self.pdf.side_effect = RuntimeError("fallo PDF ficticio")
        self.entorno.denegados = {(sqlite3.SQLITE_DELETE, "resumenes")}
        servicio = _servicio_cierre()
        resultado = servicio.generar_resumenes([1])
        self.assertEqual(self.tablas(), (1, 2))
        self.assertEqual(len(resultado["errores"]), 1)
        self.assertTrue(any("Limpieza de resumen 1" in e for e in servicio.errores))
        self.assertIsNone(self.bloqueo())
        self.assertNotIn("requiere_verificacion", resultado)

    def test_29_compensacion_incierta_detiene_y_bloquea(self):
        self.pdf.side_effect = RuntimeError("fallo PDF ficticio")
        self.entorno.fallar("commit", "efectivo", offset=2)
        servicio = _servicio_cierre()
        resultado = servicio.generar_resumenes([1, 2])
        self.assertTrue(resultado["requiere_verificacion"])
        self.assertEqual(servicio.estado_resumenes, ESTADO_RESUMENES_REQUIERE_VERIFICACION)
        self.assertIsInstance(resultado["error_transaccional"], ResumenInciertoError)
        self.assertEqual(self.bloqueo().operacion, "eliminar_generacion")
        self.assertEqual(servicio.resumenes_confirmados_no_entregados if "resumenes_confirmados_no_entregados" in servicio.__dict__ else [], [])
        self.assertEqual(self.pdf.call_count, 1)
        self.assertEqual(self.entorno.contar("resumenes"), 0)

    def test_30_generacion_incierta_no_compensa_ni_avanza(self):
        self.entorno.fallar("commit", "efectivo")
        servicio = _servicio_cierre()
        with patch.object(
            ResumenService, "eliminar_generacion", wraps=ResumenService.eliminar_generacion
        ) as eliminar:
            resultado = servicio.generar_resumenes([1, 2])
        eliminar.assert_not_called()
        self.pdf.assert_not_called()
        self.assertTrue(resultado["requiere_verificacion"])
        self.assertEqual(len(self.entorno.conexiones), 1)
        self.assertEqual(self.entorno.contar("resumenes"), 1)
        antes = self.entorno.totales
        repetido = servicio.generar_resumenes([2])
        self.assertTrue(repetido["requiere_verificacion"])
        self.assertEqual(self.entorno.totales, antes)

    def test_31_confirmado_no_entregado_no_se_elimina(self):
        servicio = _servicio_cierre()
        with patch.object(ResumenService, "obtener", side_effect=sqlite3.OperationalError("x")):
            with patch.object(ResumenService, "eliminar_generacion") as eliminar:
                resultado = servicio.generar_resumenes([1, 2])
        eliminar.assert_not_called()
        self.assertEqual(servicio.resumenes_confirmados_no_entregados, [1])
        self.assertTrue(resultado["requiere_verificacion"])
        self.assertEqual(self.entorno.contar("resumenes"), 1)
        self.assertTrue(any("confirmado" in e for e in servicio.errores))

    def test_32_resultados_anteriores_se_conservan_si_falla_uno_posterior(self):
        self.entorno.fallar("commit", "antes", offset=2)
        servicio = _servicio_cierre()
        resultado = servicio.generar_resumenes([1, 2])
        self.assertEqual(resultado["generados"], 1)
        self.assertEqual([r["id"] for r in servicio.resumenes_generados], [1])
        self.assertEqual(resultado["importe_total"], 30.0)
        self.assertTrue(resultado["requiere_verificacion"])
        self.assertEqual(self.entorno.contar("resumenes"), 1)

    def test_33_base_exception_en_pdf_bloquea_el_cierre_y_se_propaga(self):
        self.pdf.side_effect = KeyboardInterrupt
        servicio = _servicio_cierre()
        with self.assertRaises(KeyboardInterrupt):
            servicio.generar_resumenes([1])
        self.assertEqual(servicio.estado_resumenes, ESTADO_RESUMENES_REQUIERE_VERIFICACION)
        self.assertEqual(self.entorno.contar("resumenes"), 1)

    def test_34_reentrada_y_concurrencia_se_rechazan_sin_consultas(self):
        servicio = _servicio_cierre()
        servicio._generacion_en_curso = True
        resultado = servicio.generar_resumenes([1])
        self.assertTrue(resultado["rechazada_concurrencia"])
        self.assertEqual(self.entorno.conexiones, [])

    def test_35_concurrencia_externa_no_bloquea_el_estado(self):
        servicio = _servicio_cierre()
        with patch.object(
            ResumenService, "generar_pendiente_cliente",
            side_effect=ResumenConcurrenteError("otra"),
        ):
            resultado = servicio.generar_resumenes([1])
        self.assertTrue(resultado["rechazada_concurrencia"])
        self.assertEqual(servicio.estado_resumenes, "normal")


class VistaCierreTest(unittest.TestCase):
    def crear(self, generar):
        frame = object.__new__(vista_cierre_mod.CierreMensualFrame)
        frame.servicio = SimpleNamespace(
            generar_resumenes=generar, errores=[], renovaciones=[],
            resumenes_generados=[], crear_backup=Mock(),
        )
        frame.seleccionados = {2, 1}
        frame.boton_generar = Boton()
        frame.update_idletasks = Mock()
        frame.mostrar_paso_4 = Mock()
        frame.mostrar_cierre_incompleto = Mock()
        frame.resultado_generacion = None
        patcher = patch.object(vista_cierre_mod.messagebox, "showwarning")
        self.aviso = patcher.start()
        self.addCleanup(patcher.stop)
        return frame

    def test_36_camino_normal(self):
        resultado = {"generados": 1, "omitidos": 0, "importe_total": 1.0, "errores": []}
        generar = Mock(return_value=resultado)
        frame = self.crear(generar)
        frame.generar_resumenes()
        generar.assert_called_once_with([1, 2])
        self.assertIs(frame.resultado_generacion, resultado)
        frame.mostrar_paso_4.assert_called_once()
        self.aviso.assert_not_called()
        self.assertFalse(frame._generacion_en_curso)

    def test_37_incertidumbre_bloquea_y_no_avanza(self):
        error = ResumenInciertoError("x", **_estado())
        resultado = {
            "generados": 1, "omitidos": 0, "importe_total": 1.0, "errores": [],
            "requiere_verificacion": True, "error_transaccional": error,
        }
        generar = Mock(return_value=resultado)
        frame = self.crear(generar)
        frame.generar_resumenes()
        self.assertIs(frame.resultado_generacion, resultado)
        self.assertTrue(frame._resumenes_bloqueados and frame._cierre_incompleto)
        self.assertIn("No se pudo determinar", self.aviso.call_args.args[1])
        frame.generar_resumenes()
        generar.assert_called_once()
        vista_cierre_mod.CierreMensualFrame.mostrar_paso_5(frame)
        frame.mostrar_cierre_incompleto.assert_called_once()
        vista_cierre_mod.CierreMensualFrame.mostrar_paso_6(frame)
        frame.servicio.crear_backup.assert_not_called()

    def test_38_mensajes_diferenciados(self):
        clases = {
            ResumenConfirmadoRecursosError: "recursos",
            ResumenConfirmadoNoEntregadoError: "entregarse",
            ResumenInciertoError: "determinar",
        }
        textos = set()
        for clase, fragmento in clases.items():
            texto = vista_cierre_mod._mensaje_error_resumenes(clase("x", **_estado()))
            self.assertIn(fragmento, texto)
            textos.add(texto)
        self.assertEqual(len(textos), 3)

    def test_39_reentrada_rechazada_y_concurrencia_no_bloquea(self):
        generar = Mock(return_value={"rechazada_concurrencia": True,
                                     "error_transaccional": ResumenConcurrenteError("x")})
        frame = self.crear(generar)
        frame._generacion_en_curso = True
        frame.generar_resumenes()
        generar.assert_not_called()
        frame._generacion_en_curso = False
        frame.generar_resumenes()
        self.assertFalse(frame._resumenes_bloqueados)
        self.assertEqual(frame.boton_generar.estado, "normal")
        frame.mostrar_paso_4.assert_not_called()

    def test_40_base_exception_bloquea_y_se_propaga(self):
        frame = self.crear(Mock(side_effect=KeyboardInterrupt))
        with self.assertRaises(KeyboardInterrupt):
            frame.generar_resumenes()
        self.assertTrue(frame._resumenes_bloqueados)
        self.assertFalse(frame._generacion_en_curso)

    def test_41_fallo_del_mensaje_no_impide_el_bloqueo(self):
        error = ResumenInciertoError("x", **_estado())
        frame = self.crear(Mock(return_value={
            "generados": 0, "omitidos": 0, "importe_total": 0, "errores": [],
            "requiere_verificacion": True, "error_transaccional": error,
        }))
        self.aviso.side_effect = RuntimeError("modal")
        frame.generar_resumenes()
        self.assertTrue(frame._resumenes_bloqueados)
        frame.mostrar_paso_4.assert_called_once()


class VistaRenovacionesTest(unittest.TestCase):
    def crear(self, generados=(1, 2), generar=None):
        frame = object.__new__(vista_renov_mod.RenovacionesFrame)
        frame.renovaciones_ids = {2, 1}
        resultado = {
            "generados": [SimpleNamespace(id=i) for i in generados],
            "omitidos": 1, "errores": [],
        }
        self.servicio = patch.object(
            vista_renov_mod.ResumenService, "generar_desde_renovaciones",
            generar or Mock(return_value=resultado),
        ).start()
        self.eliminar = patch.object(
            vista_renov_mod.ResumenService, "eliminar_generacion", Mock()
        ).start()
        self.pdf = patch.object(vista_renov_mod.ResumenPDF, "generar", Mock()).start()
        self.info = patch.object(vista_renov_mod.messagebox, "showinfo").start()
        self.aviso = patch.object(vista_renov_mod.messagebox, "showwarning").start()
        self.addCleanup(patch.stopall)
        return frame

    def test_42_camino_normal(self):
        frame = self.crear()
        frame.generar_resumenes_renovados()
        self.servicio.assert_called_once_with([1, 2])
        self.assertEqual(self.pdf.call_count, 2)
        self.eliminar.assert_not_called()
        self.assertEqual(
            self.info.call_args.args[1], "Generados: 2\nOmitidos: 1\nErrores: 0"
        )
        self.assertFalse(frame._resumenes_en_curso)

    def test_43_compensacion_historica_ante_pdf_ordinario(self):
        frame = self.crear()
        self.pdf.side_effect = [RuntimeError("pdf"), None]
        frame.generar_resumenes_renovados()
        self.eliminar.assert_called_once_with(1)
        self.assertIn("Generados: 1", self.info.call_args.args[1])
        self.assertIn("Errores: 1", self.info.call_args.args[1])
        self.assertFalse(getattr(frame, "_resumenes_bloqueados", False))

    def test_44_compensacion_incierta_bloquea_y_detiene(self):
        frame = self.crear()
        self.pdf.side_effect = RuntimeError("pdf")
        self.eliminar.side_effect = ResumenInciertoError("x", **_estado())
        frame.generar_resumenes_renovados()
        self.eliminar.assert_called_once_with(1)
        self.assertEqual(self.pdf.call_count, 1)
        self.assertTrue(frame._resumenes_bloqueados)

    def test_45_error_transaccional_del_servicio_bloquea_localmente(self):
        error = ResumenConfirmadoNoEntregadoError("x", **_estado())
        frame = self.crear(generar=Mock(side_effect=error))
        frame.generar_resumenes_renovados()
        self.pdf.assert_not_called()
        self.eliminar.assert_not_called()
        self.assertIn("confirmado", self.aviso.call_args.args[1])
        self.assertTrue(frame._resumenes_bloqueados)
        self.assertEqual(frame.renovaciones_ids, {1, 2})
        self.aviso.reset_mock()
        frame.generar_resumenes_renovados()
        self.servicio.assert_called_once()
        self.assertIn("inhabilitada", self.aviso.call_args.args[1])

    def test_46_concurrencia_no_bloquea_y_reentrada_se_rechaza(self):
        frame = self.crear(generar=Mock(side_effect=ResumenConcurrenteError("x")))
        frame.generar_resumenes_renovados()
        self.assertFalse(getattr(frame, "_resumenes_bloqueados", False))
        frame._resumenes_en_curso = True
        frame.generar_resumenes_renovados()
        self.servicio.assert_called_once()

    def test_47_base_exception_bloquea_y_se_propaga(self):
        frame = self.crear(generar=Mock(side_effect=KeyboardInterrupt))
        with self.assertRaises(KeyboardInterrupt):
            frame.generar_resumenes_renovados()
        self.assertTrue(frame._resumenes_bloqueados)
        self.assertFalse(frame._resumenes_en_curso)

    def test_48_base_exception_en_pdf_bloquea(self):
        frame = self.crear()
        self.pdf.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            frame.generar_resumenes_renovados()
        self.assertTrue(frame._resumenes_bloqueados)
        self.eliminar.assert_not_called()

    def test_49_fallo_del_mensaje_final_no_propaga(self):
        frame = self.crear()
        self.info.side_effect = RuntimeError("modal")
        frame.generar_resumenes_renovados()
        self.assertFalse(frame._resumenes_en_curso)


class _LimpiezaInterrumpida:
    """Resultado de limpieza cuya lectura es interrumpida tras ejecutar la limpieza real."""

    def __init__(self, real):
        self.real = real

    @property
    def rollback(self):
        raise KeyboardInterrupt

    @property
    def recursos(self):
        return self.real.recursos

    @property
    def interrupcion(self):
        return self.real.interrupcion


class RefuerzoEjecutorTest(BaseTest):
    def afirmar_confirmada_bloqueada(self, ids):
        self.assertFalse(resumen_mod._ejecucion_resumenes_lock.locked())
        bloqueo = self.bloqueo()
        self.assertEqual(bloqueo.confirmacion, EstadoConfirmacion.CONFIRMADA)
        (conn,) = self.entorno.conexiones
        self.assertEqual((conn.commits, conn.rollbacks), (1, 0))
        self.assertEqual(self.entorno.contar("resumenes"), len(ids))
        totales = self.entorno.totales
        for nombre, operacion in self.operaciones().items():
            with self.subTest(nombre), self.assertRaises(ResumenesBloqueadosError):
                operacion()
        self.assertEqual(self.entorno.totales, totales)
        self.assertIs(self.bloqueo(), bloqueo)

    def test_50_base_exception_durante_la_limpieza_posterior_al_commit(self):
        self.entorno.fallar("close", "base_una_vez")
        with self.assertRaises(KeyboardInterrupt) as cm:
            ResumenService.generar_desde_renovaciones([1, 2, 3], fecha=REFERENCIA)
        self.assertEqual(cm.exception.resumen_ids_confirmados, (1, 2))
        self.afirmar_confirmada_bloqueada((1, 2))

    def test_51_base_exception_al_leer_el_resultado_de_la_limpieza(self):
        real = resumen_mod._limpiar_transaccion_renovacion
        with patch.object(
            resumen_mod, "_limpiar_transaccion_renovacion",
            side_effect=lambda *args: _LimpiezaInterrumpida(real(*args)),
        ):
            with self.assertRaises(KeyboardInterrupt) as cm:
                ResumenService.generar_desde_renovaciones([1, 2, 3], fecha=REFERENCIA)
        self.assertEqual(cm.exception.resumen_ids_confirmados, (1, 2))
        self.afirmar_confirmada_bloqueada((1, 2))

    def test_52_base_exception_despues_de_la_limpieza_y_antes_de_entregar(self):
        original = resumen_mod._EstadoEjecucion

        class EstadoInterrumpido(original):
            _pendiente = True

            @property
            def confirmados(self):
                if self.limpieza_terminada and EstadoInterrumpido._pendiente:
                    EstadoInterrumpido._pendiente = False
                    raise KeyboardInterrupt
                return self.__dict__.get("_c")

            @confirmados.setter
            def confirmados(self, valor):
                self.__dict__["_c"] = valor

        entregar = Mock()
        with patch.object(resumen_mod, "_EstadoEjecucion", EstadoInterrumpido):
            with self.assertRaises(KeyboardInterrupt) as cm:
                resumen_mod._ejecutar_operacion_resumenes(
                    "generar_pendiente_cliente",
                    lambda cur, candidatos, contexto: (
                        candidatos.append(
                            ResumenService._insertar_resumen(
                                cur, 1, 1, REFERENCIA, REFERENCIA, 10.0
                            )
                        )
                        or 1
                    ),
                    entregar,
                )
        entregar.assert_not_called()
        self.assertEqual(cm.exception.resumen_ids_confirmados, (1,))
        self.assertEqual(self.bloqueo().recursos, EstadoRecursos.LIBERADOS)
        self.afirmar_confirmada_bloqueada((1,))

    def test_53_interrupcion_previa_al_commit_y_limpia_no_bloquea(self):
        with patch.object(ResumenService, "_insertar_resumen", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                ResumenService.generar_desde_renovaciones([1, 2, 3], fecha=REFERENCIA)
        self.assertIsNone(self.bloqueo())
        self.assertFalse(resumen_mod._ejecucion_resumenes_lock.locked())
        self.assertEqual(self.entorno.contar("resumenes"), 0)

    def test_54_candidatos_no_se_convierten_en_confirmados_si_el_commit_es_incierto(self):
        self.entorno.fallar("commit", "base")
        with self.assertRaises(KeyboardInterrupt) as cm:
            ResumenService.generar_desde_renovaciones([1, 2, 3], fecha=REFERENCIA)
        self.assertEqual(cm.exception.resumen_ids_confirmados, ())
        self.assertEqual(cm.exception.resumen_ids_candidatos, (1, 2))
        self.assertEqual(self.bloqueo().confirmacion, EstadoConfirmacion.INCIERTA)
        self.assertFalse(resumen_mod._ejecucion_resumenes_lock.locked())

    def test_55_el_bloqueo_global_solo_guarda_estados_y_textos(self):
        self.entorno.fallar("close", "falla")
        with self.assertRaises(ResumenConfirmadoRecursosError):
            ResumenService.generar_pendiente_cliente(1, fecha=REFERENCIA)
        bloqueo = self.bloqueo()
        for valor in vars(bloqueo).values():
            self.assertIsInstance(valor, (str, EstadoConfirmacion, EstadoRollback, EstadoRecursos))


class RefuerzoCierreServicioTest(BaseTest):
    def test_56_compensacion_rechazada_por_concurrencia_conserva_el_resumen(self):
        pdf = Mock(side_effect=RuntimeError("fallo PDF ficticio"))
        servicio = _servicio_cierre()
        with patch.object(cierre_mod.ResumenPDF, "generar", pdf), patch.object(
            ResumenService, "eliminar_generacion",
            side_effect=ResumenConcurrenteError("otra"),
        ):
            resultado = servicio.generar_resumenes([1, 2])
        self.assertTrue(resultado["compensacion_rechazada"])
        self.assertNotIn("rechazada_concurrencia", resultado)
        self.assertNotIn("requiere_verificacion", resultado)
        self.assertEqual(resultado["resumen_id_compensacion_pendiente"], 1)
        self.assertEqual(servicio.resumenes_compensacion_pendiente, [1])
        self.assertEqual(pdf.call_count, 1)
        self.assertEqual(self.entorno.contar("resumenes"), 1)
        self.assertEqual(servicio.estado_resumenes, "normal")
        self.assertIsNone(self.bloqueo())


class RefuerzoRenovacionesTest(unittest.TestCase):
    def crear(self, generados=(1, 2)):
        frame = object.__new__(vista_renov_mod.RenovacionesFrame)
        frame.renovaciones_ids = {2, 1}
        frame.cargar_servicios = Mock()
        self.resultado = {
            "generados": [SimpleNamespace(id=i) for i in generados],
            "omitidos": 0, "errores": [],
        }
        self.servicio = patch.object(
            vista_renov_mod.ResumenService, "generar_desde_renovaciones",
            Mock(side_effect=lambda ids: dict(self.resultado)),
        ).start()
        self.eliminar = patch.object(
            vista_renov_mod.ResumenService, "eliminar_generacion", Mock()
        ).start()
        self.pdf = patch.object(vista_renov_mod.ResumenPDF, "generar", Mock()).start()
        self.info = patch.object(vista_renov_mod.messagebox, "showinfo").start()
        self.aviso = patch.object(vista_renov_mod.messagebox, "showwarning").start()
        self.addCleanup(patch.stopall)
        return frame

    def test_57_fallo_de_showinfo_conserva_el_resultado_y_rechaza_otro_callback(self):
        frame = self.crear()
        self.info.side_effect = RuntimeError("modal")
        frame.generar_resumenes_renovados()
        self.assertEqual(frame._resumenes_resultado["confirmados"], [1, 2])
        self.assertEqual(frame._resumenes_resultado["compensados"], [])
        self.assertFalse(getattr(frame, "_resumenes_bloqueados", False))
        frame.generar_resumenes_renovados()
        self.servicio.assert_called_once()
        self.assertIn("ya se generaron", self.aviso.call_args.args[1])
        self.eliminar.assert_not_called()
        self.assertEqual(self.pdf.call_count, 2)
        self.assertEqual(frame._resumenes_resultado["confirmados"], [1, 2])

    def test_58_base_exception_en_showinfo_conserva_y_rechaza_repeticion(self):
        frame = self.crear()
        self.info.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            frame.generar_resumenes_renovados()
        self.assertFalse(frame._resumenes_en_curso)
        self.assertEqual(frame._resumenes_resultado["confirmados"], [1, 2])
        frame.generar_resumenes_renovados()
        self.servicio.assert_called_once()
        self.eliminar.assert_not_called()

    def test_59_nuevas_renovaciones_independientes_se_generan(self):
        frame = self.crear()
        frame.generar_resumenes_renovados()
        frame.renovaciones_ids.add(3)
        self.resultado = {"generados": [SimpleNamespace(id=3)], "omitidos": 0, "errores": []}
        frame.generar_resumenes_renovados()
        self.assertEqual(self.servicio.call_count, 2)
        self.assertEqual(self.servicio.call_args.args[0], [3])
        self.assertEqual(self.pdf.call_count, 3)
        self.assertEqual(self.info.call_args.args[1], "Generados: 1\nOmitidos: 0\nErrores: 0")

    def test_60_compensacion_confirmada_permite_reintentar_las_renovaciones(self):
        frame = self.crear()
        self.pdf.side_effect = [RuntimeError("a"), RuntimeError("b"), None, None]
        frame.generar_resumenes_renovados()
        self.assertEqual(frame._resumenes_resultado["compensados"], [1, 2])
        self.assertEqual(frame._resumenes_resultado["confirmados"], [])
        frame.generar_resumenes_renovados()
        self.assertEqual(self.servicio.call_count, 2)

    def test_61_compensacion_rechazada_por_concurrencia_detiene_sin_bloquear(self):
        frame = self.crear()
        self.pdf.side_effect = RuntimeError("pdf")
        self.eliminar.side_effect = ResumenConcurrenteError("otra")
        frame.generar_resumenes_renovados()
        self.eliminar.assert_called_once_with(1)
        self.assertEqual(self.pdf.call_count, 1)
        self.assertFalse(getattr(frame, "_resumenes_bloqueados", False))
        estado = frame._resumenes_resultado
        self.assertEqual((estado["confirmados"], estado["compensados"]), ([1, 2], []))
        self.assertEqual(estado["pendientes"], [1, 2])
        self.assertIn("Errores: 2", self.info.call_args.args[1])
        frame.generar_resumenes_renovados()
        self.servicio.assert_called_once()
        self.eliminar.assert_called_once()

    def test_62_compensacion_incierta_no_consulta_ni_compensa_mas(self):
        frame = self.crear()
        self.pdf.side_effect = RuntimeError("pdf")
        self.eliminar.side_effect = ResumenInciertoError("x", **_estado())
        frame.generar_resumenes_renovados()
        self.eliminar.assert_called_once_with(1)
        self.assertEqual(self.pdf.call_count, 1)
        self.assertTrue(frame._resumenes_bloqueados)
        self.assertEqual(frame._resumenes_resultado["inciertos"], [1])
        frame.cargar_servicios.assert_not_called()
        frame.generar_resumenes_renovados()
        self.servicio.assert_called_once()
        self.eliminar.assert_called_once()

    def test_63_error_confirmado_del_servicio_conserva_ids_y_rechaza_repeticion(self):
        frame = self.crear()
        error = ResumenConfirmadoNoEntregadoError(
            "x", resumen_ids_confirmados=(1, 2), **_estado()
        )
        self.servicio.side_effect = error
        frame.generar_resumenes_renovados()
        self.assertEqual(frame._resumenes_resultado["confirmados"], [1, 2])
        self.assertTrue(frame._resumenes_bloqueados)
        frame.generar_resumenes_renovados()
        self.servicio.assert_called_once()


class _BotonConPack(Boton):
    def pack(self, *args, **kwargs):
        pass


class RefuerzoCierreVistaTest(unittest.TestCase):
    RESULTADO = {"generados": 1, "omitidos": 0, "importe_total": 1.0, "errores": []}

    def crear(self, resultado=None):
        frame = object.__new__(vista_cierre_mod.CierreMensualFrame)
        self.generar = Mock(return_value=resultado or dict(self.RESULTADO))
        frame.servicio = SimpleNamespace(
            generar_resumenes=self.generar, errores=[], renovaciones=[],
            resumenes_generados=[],
        )
        frame.seleccionados = {2, 1}
        frame.boton_generar = Boton()
        frame.update_idletasks = Mock()
        frame.mostrar_paso_4 = Mock()
        frame.mostrar_paso_5 = Mock()
        frame.resultado_generacion = None
        patcher = patch.object(vista_cierre_mod.messagebox, "showwarning")
        self.aviso = patcher.start()
        self.addCleanup(patcher.stop)
        return frame

    def recrear_paso_3(self, frame):
        with patch.object(vista_cierre_mod.ctk, "CTkButton", return_value=_BotonConPack()):
            frame._preparar_paso = Mock()
            frame._panel_centrado = Mock(return_value=object())
            vista_cierre_mod.CierreMensualFrame.mostrar_paso_3(frame)

    def test_64_fallo_de_mostrar_paso_4_conserva_el_resultado_y_rechaza_repeticion(self):
        frame = self.crear()
        frame.mostrar_paso_4.side_effect = RuntimeError("presentacion")
        frame.generar_resumenes()
        self.assertEqual(frame.resultado_generacion["generados"], 1)
        self.assertTrue(frame._generacion_resuelta)
        self.assertTrue(frame._presentacion_pendiente)
        self.assertFalse(frame._resumenes_bloqueados)
        self.assertIn("confirmada", self.aviso.call_args.args[1])
        self.assertNotIn("revert", self.aviso.call_args.args[1])
        frame.generar_resumenes()
        self.generar.assert_called_once()
        frame.mostrar_paso_4.assert_called_once()
        frame.mostrar_paso_5.assert_not_called()
        self.assertFalse(frame._generacion_en_curso)

    def test_65_base_exception_en_mostrar_paso_4_se_propaga_y_no_repite(self):
        frame = self.crear()
        frame.mostrar_paso_4.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            frame.generar_resumenes()
        self.assertTrue(frame._presentacion_pendiente)
        frame.generar_resumenes()
        self.generar.assert_called_once()

    def test_66_recrear_el_paso_3_no_permite_repetir(self):
        frame = self.crear()
        self.recrear_paso_3(frame)
        self.assertEqual(frame.boton_generar.estado, "normal")
        frame.generar_resumenes()
        self.assertTrue(frame._generacion_resuelta)
        self.recrear_paso_3(frame)
        self.assertEqual(frame.boton_generar.estado, "disabled")
        frame.generar_resumenes()
        self.generar.assert_called_once()

    def test_67_recrear_el_paso_3_tras_bloqueo_o_durante_ejecucion(self):
        frame = self.crear()
        frame._resumenes_bloqueados = True
        self.recrear_paso_3(frame)
        self.assertEqual(frame.boton_generar.estado, "disabled")
        frame.generar_resumenes()
        self.generar.assert_not_called()
        otro = self.crear()
        otro._generacion_en_curso = True
        self.recrear_paso_3(otro)
        self.assertEqual(otro.boton_generar.estado, "disabled")
        otro.generar_resumenes()
        self.generar.assert_not_called()

    def test_68_continuidad_normal_sin_errores(self):
        frame = self.crear()
        frame.generar_resumenes()
        frame.mostrar_paso_4.assert_called_once()
        self.assertFalse(frame._presentacion_pendiente)
        self.assertFalse(frame._resumenes_bloqueados)
        self.assertFalse(frame._cierre_incompleto)
        self.aviso.assert_not_called()

    def test_69_compensacion_rechazada_resuelve_sin_bloquear_ni_repetir(self):
        frame = self.crear({
            "generados": 0, "omitidos": 0, "importe_total": 0.0, "errores": ["x"],
            "compensacion_rechazada": True, "resumen_id_compensacion_pendiente": 1,
        })
        frame.generar_resumenes()
        self.assertIn("sigue confirmado", self.aviso.call_args.args[1])
        self.assertTrue(frame._generacion_resuelta)
        self.assertFalse(frame._resumenes_bloqueados)
        frame.mostrar_paso_4.assert_called_once()
        frame.generar_resumenes()
        self.generar.assert_called_once()


if __name__ == "__main__":
    unittest.main()
