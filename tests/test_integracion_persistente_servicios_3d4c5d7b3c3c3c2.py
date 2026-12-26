"""Integración persistente de ServicioService (SQLite ficticio temporal)."""

import inspect
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import services.operaciones_comerciales as oc
import services.servicio_service as sm
import tests.test_integracion_persistente_resumenes_3d4c5d7b3c3c3c1 as pr
from services.servicio_service import (
    ErrorTransaccionalRenovacion,
    ErrorTransaccionalServicio,
    PersistenciaNoDisponibleError,
    PersistenciaOperacion,
    RenovacionConcurrenteError,
    RenovacionesBloqueadasError,
    ServicioEscrituraConcurrenteError,
    ServicioEscriturasBloqueadasError,
    ServicioInexistenteError,
    ServicioService,
)

INS, UPD, DEL = pr.INS, pr.UPD, pr.DEL
AHORA = datetime(2025, 3, 15, 10, 30, 0)
_CONFIRMAR = oc.confirmar_operacion


def serv(**cambios):
    datos = dict(
        id=2, cliente_id=1, concepto="Radio", descripcion="Spot", cantidad=2,
        importe=100.0, descuento=10.0, activo=1, renovable=1,
        fecha_inicio="2030-01-01", fecha_fin="2030-02-01",
    )
    datos.update(cambios)
    return SimpleNamespace(**datos)


def reiniciar_bloqueos():
    sm._bloqueo_escrituras = None
    sm._bloqueo_renovaciones = None
    sm._reservas_renovaciones.clear()


class Base(unittest.TestCase):
    def setUp(self):
        directorio = tempfile.TemporaryDirectory(prefix="servicios_persistente_")
        self.addCleanup(directorio.cleanup)
        self.directorio = Path(directorio.name)
        reiniciar_bloqueos()
        self.addCleanup(reiniciar_bloqueos)
        self.entorno = pr.EntornoP(self)
        parche = patch.object(sm, "conectar", self.entorno.conectar)
        parche.start()
        self.addCleanup(parche.stop)
        self.oid = oc.generar_operacion_id()

    def pers(self, oid=None):
        return PersistenciaOperacion(oid or self.oid)

    def op(self, oid=None):
        return self.entorno.operacion(oid or self.oid)

    def sql(self, consulta, parametros=()):
        conn = sqlite3.connect(self.entorno.ruta)
        try:
            return conn.execute(consulta, parametros).fetchall()
        finally:
            conn.close()

    def externo(self, *sentencias):
        conn = sqlite3.connect(self.entorno.ruta)
        try:
            for s in sentencias:
                conn.execute(s)
            conn.commit()
        finally:
            conn.close()

    def snapshot(self):
        return (
            self.sql("SELECT * FROM servicios ORDER BY id"),
            self.sql("SELECT * FROM servicio_renovaciones ORDER BY id"),
        )

    def alta(self, **kw):
        return ServicioService.guardar_persistente(serv(**kw), self.pers())

    def modif(self, **kw):
        return ServicioService.actualizar_persistente(serv(**kw), self.pers())

    def baja(self, sid=2):
        return ServicioService.eliminar_persistente(sid, self.pers())

    def reno(self, sid=1):
        return ServicioService.renovar_periodo_persistente(sid, self.pers())

    def lote(self, ids=(1, 2, 3)):
        return ServicioService.renovar_periodos_persistente(list(ids), self.pers())

    def llamadas(self):
        return {
            "alta": self.alta, "modif": self.modif, "baja": self.baja,
            "reno": self.reno, "lote": self.lote,
        }


class HistoricoYActivacionTest(Base):
    def test_01_rutas_historicas_sin_tabla_ni_protocolo(self):
        nuevo = ServicioService.guardar(serv())
        self.assertIsInstance(nuevo, int)
        self.assertIsNone(ServicioService.actualizar(serv(id=nuevo, importe=5.0)))
        self.assertEqual(
            ServicioService.renovar_periodo(1), ("2025-01-31", "2025-02-28")
        )
        res = ServicioService.renovar_periodos([2, 2, 999])
        self.assertEqual(
            (len(res["renovados"]), res["omitidos"], len(res["errores"])), (1, 0, 1)
        )
        self.assertEqual(
            set(res["renovados"][0]),
            {"renovacion_id", "servicio_id", "cliente_id", "fecha_inicio_nueva", "fecha_fin_nueva"},
        )
        self.assertIsNone(ServicioService.eliminar(nuevo))
        self.assertEqual(self.entorno.contar("operaciones_comerciales"), 0)
        self.assertNotIn("begin", self.entorno.log)

    def test_02_historico_ignora_parametros_persistentes_y_fechas_invalidas(self):
        with self.assertRaises(Exception) as hist:
            ServicioService.guardar(serv(fecha_inicio="no-fecha"))
        n = self.entorno.contar("operaciones_comerciales")
        self.assertEqual(n, 0)
        with self.assertRaises(type(hist.exception)):
            ServicioService.guardar_persistente(serv(fecha_inicio="no-fecha"), self.pers())
        self.assertEqual(self.entorno.contar("operaciones_comerciales"), 0)
        self.assertEqual(self.entorno.contar("servicios"), 3)

    def test_03_activacion_explicita_y_tipos(self):
        esperado = {
            "alta": oc.TIPO_SERVICIO_ALTA, "modif": oc.TIPO_SERVICIO_MODIFICACION,
            "baja": oc.TIPO_SERVICIO_ELIMINACION, "reno": oc.TIPO_RENOVACION,
            "lote": oc.TIPO_RENOVACION_LOTE,
        }
        for nombre, tipo in esperado.items():
            sm_oid = oc.generar_operacion_id()
            self.oid = sm_oid
            self.llamadas()[nombre]()
            op = self.op()
            self.assertEqual((op.tipo, op.estado), (tipo, oc.ESTADO_CONFIRMADA), nombre)
        with self.assertRaises(TypeError):
            ServicioService.guardar_persistente(serv(), "x")
        with self.assertRaises(Exception):
            PersistenciaOperacion("no-uuid")

    def test_04_tabla_ausente_rechaza_sin_escrituras(self):
        self.externo("DROP TABLE operaciones_comerciales")
        antes = self.snapshot()
        for nombre, f in self.llamadas().items():
            with self.assertRaises(Exception, msg=nombre):
                f()
            reiniciar_bloqueos()
        self.assertEqual(self.snapshot(), antes)
        self.assertFalse(self.sql(
            "SELECT 1 FROM sqlite_master WHERE name='operaciones_comerciales'"))


class IdentidadYReservaTest(Base):
    def test_05_identidad_completa_de_las_cinco_operaciones(self):
        self.alta()
        p = json.loads(self.op().parametros_json)
        for clave in ("cliente_id", "concepto", "descripcion", "cantidad", "importe",
                      "descuento", "activo", "fecha_inicio", "fecha_fin", "renovable",
                      "estado_periodo", "fecha_referencia"):
            self.assertIn(clave, p)
        self.oid = oc.generar_operacion_id()
        self.modif()
        self.assertIn("servicio_id", json.loads(self.op().parametros_json))
        self.oid = oc.generar_operacion_id()
        self.baja(3)
        self.assertEqual(json.loads(self.op().parametros_json), {"servicio_id": 3})
        self.oid = oc.generar_operacion_id()
        self.reno(1)
        self.assertEqual(
            set(json.loads(self.op().parametros_json)), {"servicio_id", "fecha_referencia"})
        self.oid = oc.generar_operacion_id()
        ServicioService.renovar_periodos_persistente([2, 2, 1], self.pers())
        self.assertEqual(json.loads(self.op().parametros_json)["servicio_ids"], [2, 1])

    def test_06_uuid_reutilizado_con_parametros_distintos(self):
        self.alta()
        antes = self.snapshot()
        with self.assertRaises(oc.OperacionConflictoError):
            self.alta(importe=999.0)
        self.assertEqual(self.snapshot(), antes)

    def test_07_concurrencia_rechazada_sin_intencion(self):
        casos = {
            "alta": (sm._ejecucion_escrituras_lock.acquire, sm._ejecucion_escrituras_lock.release,
                     ServicioEscrituraConcurrenteError),
            "modif": (sm._ejecucion_escrituras_lock.acquire, sm._ejecucion_escrituras_lock.release,
                      ServicioEscrituraConcurrenteError),
            "baja": (sm._ejecucion_escrituras_lock.acquire, sm._ejecucion_escrituras_lock.release,
                     ServicioEscrituraConcurrenteError),
            "reno": (sm._adquirir_exclusion_renovaciones, sm._liberar_exclusion_renovaciones,
                     RenovacionConcurrenteError),
            "lote": (sm._adquirir_exclusion_renovaciones, sm._liberar_exclusion_renovaciones,
                     RenovacionConcurrenteError),
        }
        for nombre, (tomar, soltar, error) in casos.items():
            self.assertTrue(tomar())
            try:
                with self.assertRaises(error, msg=nombre):
                    self.llamadas()[nombre]()
            finally:
                soltar()
        self.assertEqual(self.entorno.contar("operaciones_comerciales"), 0)
        self.assertEqual(self.entorno.conexiones, [])

    def test_08_bloqueo_rechazado_sin_intencion(self):
        sm._establecer_bloqueo_renovaciones(
            "x", "commit", sm.EstadoConfirmacion.INCIERTA, sm.EstadoRollback.NO_REALIZADO,
            sm.EstadoRecursos.LIBERADOS, "m")
        for nombre, error in (("alta", ServicioEscriturasBloqueadasError),
                              ("modif", ServicioEscriturasBloqueadasError),
                              ("baja", ServicioEscriturasBloqueadasError),
                              ("reno", RenovacionesBloqueadasError),
                              ("lote", RenovacionesBloqueadasError)):
            with self.assertRaises(error, msg=nombre):
                self.llamadas()[nombre]()
        self.assertEqual(self.entorno.contar("operaciones_comerciales"), 0)
        self.assertEqual(self.entorno.conexiones, [])
        reiniciar_bloqueos()
        sm._establecer_bloqueo_escrituras_servicios(
            "x", "commit", sm.EstadoConfirmacion.INCIERTA, sm.EstadoRollback.NO_REALIZADO,
            sm.EstadoRecursos.LIBERADOS, "m")
        with self.assertRaises(ServicioEscriturasBloqueadasError):
            self.alta()
        self.assertEqual(self.entorno.contar("operaciones_comerciales"), 0)

    def test_09_parametros_invalidos_rechazados_antes_de_conectar(self):
        with self.assertRaises(Exception):
            ServicioService.guardar_persistente(serv(importe=object()), self.pers())
        self.assertEqual(self.entorno.conexiones, [])


class IncertidumbreT0Test(Base):
    def test_10_commit_t0_efectivo_o_no_sin_escrituras(self):
        for modo, existe in (("efectivo", True), ("antes", False)):
            reiniciar_bloqueos()
            self.entorno.conexiones.clear()
            self.entorno.log.clear()
            self.entorno.commit_n = {(0, 1): modo}
            self.oid = oc.generar_operacion_id()
            antes = self.snapshot()
            with self.assertRaises(ErrorTransaccionalServicio) as ctx:
                self.alta()
            self.assertEqual(ctx.exception.fase, "intencion")
            self.assertEqual(ctx.exception.operacion_id, self.oid)
            self.assertEqual(self.op() is not None, existe)
            self.assertEqual(self.snapshot(), antes)
            self.assertNotIn("begin", self.entorno.log)
            self.assertIsNotNone(sm._obtener_bloqueo_escrituras_servicios())
            with self.assertRaises(ServicioEscriturasBloqueadasError):
                self.alta()
            self.assertEqual(len(self.entorno.conexiones), 1)

    def test_11_begin_antes_de_elegibilidad_y_lecturas(self):
        self.reno(1)
        log = self.entorno.log
        self.assertIn("begin", log)
        pos_begin = log.index("begin")
        lecturas_servicios = [
            i for i, l in enumerate(self.entorno.lecturas) if l[0] == "servicios"
        ]
        self.assertTrue(lecturas_servicios)
        for _, en_tx, _ in [l for l in self.entorno.lecturas if l[0] == "servicios"]:
            self.assertTrue(en_tx)
        self.assertEqual(log[:2], [(INS, "operaciones_comerciales"), "commit"])
        self.assertEqual(pos_begin, 2)

    def test_12_fallo_de_begin_no_escribe_ni_registra_rollback(self):
        self.entorno.begin_modo = "falla"
        antes = self.snapshot()
        with self.assertRaises(ErrorTransaccionalServicio) as ctx:
            self.baja()
        self.assertEqual(ctx.exception.fase, "inicio_t1")
        self.assertEqual(self.op().estado, oc.ESTADO_INTENCION)
        self.assertEqual(self.snapshot(), antes)
        self.assertIsNotNone(sm._obtener_bloqueo_escrituras_servicios())


class ConfirmacionAtomicaTest(Base):
    def espiar(self, obs):
        original = oc.confirmar_operacion
        oid_ref = self

        def espia(*a, **k):
            r = original(*a, **k)
            obs["estado"] = oid_ref.op(a[1]).estado if len(a) > 1 else None
            obs["servicios"] = oid_ref.snapshot()
            return r

        p = patch.object(sm._oc, "confirmar_operacion", espia)
        p.start()
        self.addCleanup(p.stop)

    def test_13_confirmacion_atomica_de_las_cinco_operaciones(self):
        for nombre in ("alta", "modif", "baja", "reno", "lote"):
            obs = {}
            self.oid = oc.generar_operacion_id()
            antes = self.snapshot()
            def verificar(*a, **k):
                r = _CONFIRMAR(*a, **k)
                obs["externo"] = self.op().estado
                obs["datos_externos"] = self.snapshot()
                return r

            with patch.object(sm._oc, "confirmar_operacion", verificar):
                self.llamadas()[nombre]()
            self.assertEqual(obs["externo"], oc.ESTADO_INTENCION, nombre)
            self.assertEqual(obs["datos_externos"], antes, nombre)
            self.assertEqual(self.op().estado, oc.ESTADO_CONFIRMADA, nombre)
            self.assertNotEqual(self.snapshot(), antes, nombre)

    def test_14_una_identidad_y_una_t1_en_renovaciones(self):
        self.reno(1)
        self.assertEqual(self.entorno.contar("operaciones_comerciales"), 1)
        self.assertEqual(self.op().tipo, oc.TIPO_RENOVACION)
        self.assertEqual(self.entorno.log.count("begin"), 2 // 2)
        self.entorno.log.clear()
        self.oid = oc.generar_operacion_id()
        self.lote()
        self.assertEqual(self.entorno.log.count("begin"), 1)
        self.assertEqual(self.entorno.log.count("commit"), 2)
        self.assertEqual(self.entorno.contar("operaciones_comerciales"), 2)

    def test_15_orden_deduplicacion_omitidos_y_errores(self):
        self.externo("UPDATE servicios SET renovable=0 WHERE id=3")
        resultado = ServicioService.renovar_periodos_persistente(
            [2, 3, 999, 2, 1], self.pers())
        self.assertEqual([r["servicio_id"] for r in resultado["renovados"]], [2, 1])
        self.assertEqual(resultado["omitidos"], 1)
        self.assertEqual(len(resultado["errores"]), 1)
        r = self.op().resultado
        self.assertEqual(r["solicitados"], [2, 3, 999, 1])
        self.assertEqual(r["servicios_renovados"], [2, 1])
        self.assertEqual(r["omitidos_ids"], [3])
        self.assertEqual(len(r["errores"]), 1)
        self.assertEqual(
            list(self.op().confirmados), [d["renovacion_id"] for d in r["renovados"]])

    def test_16_fecha_efectiva_capturada_una_vez(self):
        # Expectativa modificada (decisión 4.3): fecha_renovacion ya no es un parámetro de
        # identidad único; se toma por fila como en la ruta histórica y se persiste.
        marcas = iter(["2025-03-15T10:30:00", "2025-03-15T10:30:01", "2025-03-15T10:30:02"])
        with patch.object(sm, "_ahora_efectivo", return_value=AHORA) as f, \
                patch.object(sm, "_marca_renovacion", side_effect=lambda: next(marcas)):
            self.lote()
        self.assertEqual(f.call_count, 1)
        p = json.loads(self.op().parametros_json)
        self.assertEqual(p["fecha_referencia"], "2025-03-15")
        self.assertNotIn("fecha_renovacion", p)
        filas = self.sql(
            "SELECT servicio_id, fecha_renovacion FROM servicio_renovaciones WHERE id>3 "
            "ORDER BY id")
        self.assertEqual(filas, [
            (1, "2025-03-15T10:30:00"), (2, "2025-03-15T10:30:01"), (3, "2025-03-15T10:30:02")])
        persistidas = [(d["servicio_id"], d["fecha_renovacion"])
                       for d in self.op().resultado["renovados"]]
        self.assertEqual(persistidas, filas)
        self.oid = oc.generar_operacion_id()
        with patch.object(sm, "_ahora_efectivo", return_value=AHORA) as f:
            self.alta()
        self.assertEqual(f.call_count, 1)


class FallosT1Test(Base):
    def test_17_fallo_de_confirmacion_revierte_el_comercial(self):
        for nombre in ("alta", "modif", "baja", "reno", "lote"):
            self.oid = oc.generar_operacion_id()
            reiniciar_bloqueos()
            antes = self.snapshot()
            with patch.object(sm._oc, "confirmar_operacion",
                              side_effect=RuntimeError("falla")):
                with self.assertRaises(RuntimeError):
                    self.llamadas()[nombre]()
            self.assertEqual(self.snapshot(), antes, nombre)
            self.assertEqual(self.op().estado, oc.ESTADO_REVERTIDA, nombre)
            self.assertIsNone(sm._obtener_bloqueo_escrituras_servicios())
            self.assertIsNone(sm._obtener_bloqueo_renovaciones())

    def test_18_commit_comercial_efectivo_o_no_seguido_de_excepcion(self):
        for modo in ("efectivo", "antes"):
            reiniciar_bloqueos()
            self.entorno.conexiones.clear()
            self.entorno.commit_n = {(0, 2): modo}
            self.oid = oc.generar_operacion_id()
            antes = self.snapshot()
            with self.assertRaises(ErrorTransaccionalServicio) as ctx:
                self.modif(importe=1.0)
            self.assertEqual(ctx.exception.fase, "commit")
            self.assertEqual(ctx.exception.ids_confirmados, ())
            if modo == "efectivo":
                self.assertEqual(self.op().estado, oc.ESTADO_CONFIRMADA)
                self.assertNotEqual(self.snapshot(), antes)
            else:
                self.assertEqual(self.op().estado, oc.ESTADO_INTENCION)
                self.assertEqual(self.snapshot(), antes)
            self.assertIsNotNone(sm._obtener_bloqueo_escrituras_servicios())
            self.assertEqual(len(self.entorno.conexiones), 1)

    def test_19_servicio_inexistente_y_rowcount(self):
        antes = self.snapshot()
        for f in (lambda: self.modif(id=999), lambda: self.baja(999)):
            reiniciar_bloqueos()
            self.oid = oc.generar_operacion_id()
            with self.assertRaises(ServicioInexistenteError):
                f()
            self.assertEqual(self.op().estado, oc.ESTADO_REVERTIDA)
        self.assertEqual(self.snapshot(), antes)
        # La ruta histórica conserva el comportamiento sin error.
        self.assertIsNone(ServicioService.actualizar(serv(id=999)))
        self.assertIsNone(ServicioService.eliminar(999))
        self.oid = oc.generar_operacion_id()
        with patch.object(sm, "_exigir_un_registro",
                          side_effect=sm.ServicioRowcountInesperadoError("x")):
            with self.assertRaises(sm.ServicioRowcountInesperadoError):
                self.modif()
        self.assertEqual(self.op().estado, oc.ESTADO_REVERTIDA)

    def test_20_modificacion_sin_cambio_efectivo_y_evidencia(self):
        fila = self.sql(
            "SELECT concepto, descripcion, cantidad, importe, descuento, activo, "
            "fecha_inicio, fecha_fin, renovable FROM servicios WHERE id=2")[0]
        self.modif(
            concepto=fila[0], descripcion=fila[1], cantidad=fila[2], importe=fila[3],
            descuento=fila[4], activo=fila[5], fecha_inicio=fila[6], fecha_fin=fila[7],
            renovable=fila[8])
        r = self.op().resultado
        self.assertEqual(self.op().estado, oc.ESTADO_CONFIRMADA)
        self.assertEqual(set(r), {"operacion", "vacio", "servicio_id", "antes", "despues",
                                  "sin_cambios"})
        self.oid = oc.generar_operacion_id()
        self.modif(importe=555.0)
        r = self.op().resultado
        self.assertFalse(r["sin_cambios"])
        self.assertEqual(r["despues"]["importe"], 555.0)
        self.assertNotEqual(r["antes"]["importe"], 555.0)

    def test_21_resultados_recuperables_desde_otra_conexion(self):
        nuevo = self.alta()
        r = self.op().resultado
        self.assertEqual((r["servicio_id"], list(self.op().confirmados)), (nuevo, [nuevo]))
        self.assertEqual(r["servicio"]["concepto"], "Radio")
        self.oid = oc.generar_operacion_id()
        self.baja(3)
        r = self.op().resultado
        self.assertEqual(r["eliminados"], 1)
        self.assertEqual(r["antes"]["id"], 3)
        self.assertEqual(r["dependencias_referenciantes"]["renovaciones"], 1)
        self.oid = oc.generar_operacion_id()
        self.reno(1)
        r = self.op().resultado
        d = r["renovados"][0]
        self.assertEqual(
            (d["servicio_id"], d["fecha_fin_anterior"], d["fecha_fin_nueva"]),
            (1, "2025-01-31", "2025-02-28"))
        self.assertEqual(list(self.op().confirmados), [d["renovacion_id"]])

    def test_22_resultado_vacio_legitimo_del_lote(self):
        self.externo("UPDATE servicios SET renovable=0")
        res = self.lote()
        self.assertEqual(res["renovados"], [])
        self.assertEqual(self.op().estado, oc.ESTADO_CONFIRMADA)
        self.assertTrue(self.op().resultado["vacio"])
        self.assertEqual(list(self.op().confirmados), [])

    def test_23_renovacion_individual_sin_efecto_revierte(self):
        self.externo("UPDATE servicios SET renovable=0 WHERE id=1")
        with self.assertRaises(ValueError):
            self.reno(1)
        self.assertEqual(self.op().estado, oc.ESTADO_REVERTIDA)

    def test_24_eliminacion_sin_cascadas(self):
        antes_ren = self.sql("SELECT * FROM servicio_renovaciones ORDER BY id")
        self.baja(3)
        self.assertEqual(self.sql("SELECT * FROM servicio_renovaciones ORDER BY id"), antes_ren)
        self.assertFalse(self.sql("SELECT 1 FROM servicios WHERE id=3"))


class RecuperacionYHabilitacionTest(Base):
    def test_25_intencion_recuperada_no_se_ejecuta(self):
        self.alta()
        n = self.entorno.contar("servicios")
        for estado_prev in ("confirmada",):
            with self.assertRaises(Exception):
                self.alta()
        self.assertEqual(self.entorno.contar("servicios"), n)
        self.assertEqual(self.entorno.contar("operaciones_comerciales"), 1)

    def test_26_intencion_pendiente_recuperada_no_se_ejecuta(self):
        self.entorno.begin_modo = "falla"
        with self.assertRaises(ErrorTransaccionalServicio):
            self.alta()
        self.entorno.begin_modo = None
        reiniciar_bloqueos()
        n = self.entorno.contar("servicios")
        with self.assertRaises(Exception):
            self.alta()
        self.assertEqual(self.entorno.contar("servicios"), n)
        self.assertEqual(self.op().estado, oc.ESTADO_INTENCION)

    def test_27_habilitaciones_invalidadas_en_exito_fallo_e_interrupcion(self):
        capturadas = []
        original = oc.registrar_intencion

        def espia(*a, **k):
            r = original(*a, **k)
            capturadas.append(r.habilitacion)
            return r

        with patch.object(sm._oc, "registrar_intencion", espia):
            self.alta()
            with patch.object(sm._oc, "confirmar_operacion", side_effect=RuntimeError("x")):
                self.oid = oc.generar_operacion_id()
                with self.assertRaises(RuntimeError):
                    self.alta()
            reiniciar_bloqueos()
            self.oid = oc.generar_operacion_id()
            with patch.object(sm._oc, "confirmar_operacion", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    self.alta()
        self.assertEqual(len(capturadas), 3)
        for h in capturadas:
            self.assertEqual(h._estado, oc.HABILITACION_INVALIDADA)

    def test_28_interrupciones_en_cada_fase(self):
        fases = {
            "begin": lambda: setattr(self.entorno, "begin_modo", "base"),
            "commit_t0": lambda: self.entorno.commit_n.update({(0, 1): "base"}),
            "commit_t1": lambda: self.entorno.commit_n.update({(0, 2): "base"}),
        }
        for nombre, preparar in fases.items():
            reiniciar_bloqueos()
            self.entorno.begin_modo = None
            self.entorno.commit_n = {}
            self.entorno.conexiones.clear()
            self.oid = oc.generar_operacion_id()
            preparar()
            with self.assertRaises(KeyboardInterrupt, msg=nombre):
                self.alta()
            self.assertIsNotNone(sm._obtener_bloqueo_escrituras_servicios(), nombre)
            self.assertTrue(sm._ejecucion_escrituras_lock.acquire(blocking=False), nombre)
            sm._ejecucion_escrituras_lock.release()

    def test_29_interrupcion_en_escritura_comercial_libera_reserva(self):
        with patch.object(sm, "_leer_servicio", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.modif()
        self.assertTrue(sm._ejecucion_escrituras_lock.acquire(blocking=False))
        sm._ejecucion_escrituras_lock.release()


class ReversionTest(Base):
    def falla_confirmar(self):
        p = patch.object(sm._oc, "confirmar_operacion", side_effect=RuntimeError("falla"))
        p.start()
        self.addCleanup(p.stop)

    def test_30_commit_de_reversion_efectivo_seguido_de_excepcion(self):
        self.falla_confirmar()
        self.entorno.commit_n = {(1, 1): "efectivo"}
        with self.assertRaises(ErrorTransaccionalServicio) as ctx:
            self.alta()
        self.assertEqual(ctx.exception.fase, "reversion_incierta")
        self.assertEqual(self.op().estado, oc.ESTADO_REVERTIDA)
        self.assertIsNotNone(sm._obtener_bloqueo_escrituras_servicios())
        self.assertEqual(len(self.entorno.conexiones), 2)

    def test_31_commit_de_reversion_no_efectivo_sin_segundo_intento(self):
        self.falla_confirmar()
        self.entorno.commit_n = {(1, 1): "antes"}
        with self.assertRaises(ErrorTransaccionalServicio) as ctx:
            self.alta()
        self.assertEqual(ctx.exception.fase, "reversion_incierta")
        self.assertEqual(self.op().estado, oc.ESTADO_INTENCION)
        self.assertEqual(len(self.entorno.conexiones), 2)
        self.assertEqual(self.entorno.conexiones[1].commits, 1)

    def test_32_fallo_de_cierre_tras_confirmar_revertida(self):
        self.falla_confirmar()
        self.entorno.fallar("close", "falla", offset=1)
        with self.assertRaises(ErrorTransaccionalServicio) as ctx:
            self.alta()
        self.assertEqual(ctx.exception.fase, "reversion_recursos")
        self.assertEqual(self.op().estado, oc.ESTADO_REVERTIDA)
        self.assertIsNotNone(sm._obtener_bloqueo_escrituras_servicios())

    def test_33_habilitacion_consumida_conserva_intencion_pendiente(self):
        def consume(conn, oid, **k):
            oc.confirmar_operacion.__wrapped__ if False else None
            raise RuntimeError("tras consumir")

        original = oc.confirmar_operacion

        def confirmar_y_fallar(*a, **k):
            original(*a, **k)
            raise RuntimeError("tras consumir")

        with patch.object(sm._oc, "confirmar_operacion", confirmar_y_fallar):
            with self.assertRaises(Exception):
                self.alta()
        self.assertEqual(self.entorno.contar("servicios"), 3)
        self.assertEqual(self.op().estado, oc.ESTADO_INTENCION)
        self.assertIsNotNone(sm._obtener_bloqueo_escrituras_servicios())
        self.assertEqual(len(self.entorno.conexiones), 2)
        self.assertEqual(self.entorno.conexiones[1].commits, 0)

    def test_34_confirmado_con_recursos_no_verificados(self):
        self.entorno.fallar("close", "falla")
        with self.assertRaises(ErrorTransaccionalServicio) as ctx:
            self.alta()
        self.assertEqual(ctx.exception.fase, "liberacion")
        self.assertEqual(self.op().estado, oc.ESTADO_CONFIRMADA)
        self.assertEqual(len(ctx.exception.ids_confirmados), 1)
        self.assertEqual(self.entorno.contar("servicios"), 4)

    def test_35_resultado_confirmado_sin_entrega(self):
        with patch.object(sm, "_entregar_resultado_persistente",
                          side_effect=RuntimeError("entrega")):
            with self.assertRaises(ErrorTransaccionalServicio) as ctx:
                self.alta()
        self.assertEqual(ctx.exception.fase, "entrega")
        self.assertEqual(self.op().estado, oc.ESTADO_CONFIRMADA)
        self.assertNotIn("entreg", str(self.op().estado).lower())
        self.assertIsNotNone(sm._obtener_bloqueo_escrituras_servicios())

    def test_36_renovaciones_usan_errores_de_su_familia(self):
        self.entorno.fallar("close", "falla")
        with self.assertRaises(ErrorTransaccionalRenovacion) as ctx:
            self.lote()
        self.assertEqual(self.op().estado, oc.ESTADO_CONFIRMADA)
        self.assertIsNotNone(sm._obtener_bloqueo_renovaciones())
        self.assertGreaterEqual(len(ctx.exception.ids_confirmados), 1)


class ContratosYDecisionesTest(Base):
    FIRMAS = {
        "guardar": ("servicio",), "actualizar": ("servicio",), "eliminar": ("id_servicio",),
        "renovar_periodo": ("id_servicio",), "renovar_periodos": ("servicio_ids",),
    }
    PERSISTENTES = {
        "guardar_persistente": ("servicio", "persistencia"),
        "actualizar_persistente": ("servicio", "persistencia"),
        "eliminar_persistente": ("id_servicio", "persistencia"),
        "renovar_periodo_persistente": ("id_servicio", "persistencia"),
        "renovar_periodos_persistente": ("servicio_ids", "persistencia"),
    }

    def test_37_firmas_historicas_exactas(self):
        for nombre, esperado in self.FIRMAS.items():
            self.assertEqual(
                tuple(inspect.signature(getattr(ServicioService, nombre)).parameters), esperado)

    def test_38_entradas_persistentes_exigen_identidad_explicita(self):
        for nombre, esperado in self.PERSISTENTES.items():
            f = getattr(ServicioService, nombre)
            self.assertEqual(tuple(inspect.signature(f).parameters), esperado)
        argumentos = {
            "guardar_persistente": serv(), "actualizar_persistente": serv(),
            "eliminar_persistente": 2, "renovar_periodo_persistente": 1,
            "renovar_periodos_persistente": [1],
        }
        for nombre, arg in argumentos.items():
            f = getattr(ServicioService, nombre)
            with self.assertRaises(TypeError, msg=nombre):
                f(arg)
            with self.assertRaises(TypeError, msg=nombre):
                f(arg, None)
        self.assertEqual(self.entorno.conexiones, [])

    def test_39_persistentes_no_continuan_por_la_ruta_historica(self):
        self.externo("DROP TABLE operaciones_comerciales")
        historicos = ("guardar", "actualizar", "eliminar", "renovar_periodo", "renovar_periodos")
        patches = [patch.object(ServicioService, n, side_effect=AssertionError(n))
                   for n in historicos]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        antes = self.snapshot()
        for nombre, f in self.llamadas().items():
            reiniciar_bloqueos()
            with self.assertRaises(Exception, msg=nombre) as ctx:
                f()
            self.assertNotIsInstance(ctx.exception, AssertionError, nombre)
        self.assertEqual(self.snapshot(), antes)

    def test_40_rutas_historicas_no_consultan_operaciones_comerciales(self):
        self.externo("DROP TABLE operaciones_comerciales")
        ServicioService.guardar(serv())
        ServicioService.actualizar(serv(id=2, importe=1.0))
        ServicioService.renovar_periodo(1)
        ServicioService.renovar_periodos([2, 3])
        ServicioService.eliminar(3)
        self.assertNotIn("begin", self.entorno.log)
        self.assertFalse([e for e in self.entorno.log
                          if isinstance(e, tuple) and e[1] == "operaciones_comerciales"])

    def test_41_renovacion_individual_registra_una_unica_intencion(self):
        with patch.object(sm._oc, "registrar_intencion", wraps=oc.registrar_intencion) as ri, \
                patch.object(ServicioService, "renovar_periodos") as delegado:
            self.reno(1)
        self.assertEqual(ri.call_count, 1)
        delegado.assert_not_called()
        self.assertEqual(self.entorno.contar("operaciones_comerciales"), 1)
        self.assertEqual(self.op().tipo, oc.TIPO_RENOVACION)

    def test_42_valores_persistidos_coinciden_con_los_registros(self):
        self.lote()
        for d in self.op().resultado["renovados"]:
            fila = self.sql(
                "SELECT servicio_id, fecha_inicio_anterior, fecha_fin_anterior, "
                "fecha_inicio_nueva, fecha_fin_nueva, fecha_renovacion "
                "FROM servicio_renovaciones WHERE id=?", (d["renovacion_id"],))[0]
            self.assertEqual(fila, (
                d["servicio_id"], d["fecha_inicio_anterior"], d["fecha_fin_anterior"],
                d["fecha_inicio_nueva"], d["fecha_fin_nueva"], d["fecha_renovacion"]))
            actual = self.sql(
                "SELECT fecha_inicio, fecha_fin, estado_periodo FROM servicios WHERE id=?",
                (d["servicio_id"],))[0]
            self.assertEqual(actual, (
                d["fecha_inicio_nueva"], d["fecha_fin_nueva"], d["estado_periodo"]))

    def test_43_inexistentes_no_producen_confirmaciones_y_sin_cambios_se_distingue(self):
        for f in (lambda: self.modif(id=999), lambda: self.baja(999)):
            reiniciar_bloqueos()
            self.oid = oc.generar_operacion_id()
            with self.assertRaises(ServicioInexistenteError):
                f()
            self.assertEqual(self.op().estado, oc.ESTADO_REVERTIDA)
        self.assertEqual(self.sql(
            "SELECT COUNT(*) FROM operaciones_comerciales WHERE estado='CONFIRMADA'")[0][0], 0)
        self.oid = oc.generar_operacion_id()
        self.externo(
            "UPDATE servicios SET fecha_inicio='2099-01-01', fecha_fin='2099-02-01', "
            "estado_periodo='Activo', renovable=1, activo=1 WHERE id=2")
        fila = self.sql(
            "SELECT concepto, descripcion, cantidad, importe, descuento, activo, fecha_inicio, "
            "fecha_fin, renovable FROM servicios WHERE id=2")[0]
        self.modif(concepto=fila[0], descripcion=fila[1], cantidad=fila[2], importe=fila[3],
                   descuento=fila[4], activo=fila[5], fecha_inicio=fila[6], fecha_fin=fila[7],
                   renovable=fila[8])
        self.assertEqual(self.op().estado, oc.ESTADO_CONFIRMADA)
        self.assertTrue(self.op().resultado["sin_cambios"])

    def test_44_renovacion_individual_omitida_conserva_el_motivo(self):
        self.externo("UPDATE servicios SET renovable=0 WHERE id=1")
        with self.assertRaises(ValueError) as persistente:
            self.reno(1)
        with self.assertRaises(ValueError) as historico:
            ServicioService.renovar_periodo(1)
        self.assertEqual(str(persistente.exception), str(historico.exception))
        self.assertEqual(self.op().estado, oc.ESTADO_REVERTIDA)
        reiniciar_bloqueos()
        self.oid = oc.generar_operacion_id()
        res = self.lote([1])
        self.assertEqual(res["omitidos"], 1)
        self.assertEqual(self.op().estado, oc.ESTADO_CONFIRMADA)
        self.assertTrue(self.op().resultado["vacio"])

    def test_45_eliminacion_sin_cascadas_conserva_dependencias(self):
        antes_ren = self.sql("SELECT COUNT(*) FROM servicio_renovaciones")[0][0]
        self.baja(1)
        self.assertEqual(
            self.sql("SELECT COUNT(*) FROM servicio_renovaciones")[0][0], antes_ren)
        self.assertEqual(self.sql(
            "SELECT COUNT(*) FROM servicio_renovaciones WHERE servicio_id=1")[0][0], 1)


COLUMNAS_SERVICIO = ", ".join(sm._COLUMNAS_SERVICIO)
CLAVES_SERVICIO = tuple(sm._COLUMNAS_SERVICIO)


class RefuerzoFinalTest(Base):
    """Controles 29, 36, 37, 40 y 41 (refuerzo final)."""

    FAMILIAS = (
        ("alta", ErrorTransaccionalServicio, sm._obtener_bloqueo_escrituras_servicios),
        ("baja", ErrorTransaccionalServicio, sm._obtener_bloqueo_escrituras_servicios),
        ("reno", ErrorTransaccionalRenovacion, sm._obtener_bloqueo_renovaciones),
        ("lote", ErrorTransaccionalRenovacion, sm._obtener_bloqueo_renovaciones),
    )

    def servicio(self, sid):
        filas = self.sql(f"SELECT {COLUMNAS_SERVICIO} FROM servicios WHERE id=?", (sid,))
        return dict(zip(CLAVES_SERVICIO, filas[0])) if filas else None

    def reiniciar(self):
        reiniciar_bloqueos()
        for conn in self.entorno.conexiones:
            conn.forzar_cierre()
        self.entorno.conexiones.clear()
        self.entorno.plan.clear()
        self.entorno.commit_n = {}
        self.entorno.log.clear()
        self.oid = oc.generar_operacion_id()

    def capturar_habilitaciones(self):
        capturadas = []
        original = oc.registrar_intencion

        def espia(*a, **k):
            r = original(*a, **k)
            capturadas.append(r.habilitacion)
            return r

        p = patch.object(sm._oc, "registrar_intencion", espia)
        p.start()
        self.addCleanup(p.stop)
        return capturadas

    def renovacion(self, rid):
        return self.sql(
            "SELECT servicio_id, fecha_renovacion, fecha_inicio_anterior, fecha_fin_anterior, "
            "fecha_inicio_nueva, fecha_fin_nueva FROM servicio_renovaciones WHERE id=?", (rid,))[0]

    # ---- Control 29 -------------------------------------------------------------------
    def test_46_evidencia_de_alta_y_modificacion(self):
        nuevo = self.alta()
        op = self.op()
        r = op.resultado
        self.assertEqual((r["servicio_id"], list(op.confirmados)), (nuevo, [nuevo]))
        self.assertEqual(r["servicio"], self.servicio(nuevo))
        self.assertNotIn("antes", r)
        self.oid = oc.generar_operacion_id()
        previo = self.servicio(2)
        self.modif(importe=555.0)
        r = self.op().resultado
        self.assertEqual((r["antes"], r["despues"]), (previo, self.servicio(2)))
        self.assertFalse(r["sin_cambios"])
        self.assertEqual(list(self.op().confirmados), [2])

    def test_47_evidencia_de_modificacion_sin_cambios_y_de_eliminacion(self):
        self.externo(
            "UPDATE servicios SET fecha_inicio='2099-01-01', fecha_fin='2099-02-01', "
            "estado_periodo='Activo', renovable=1, activo=1 WHERE id=2")
        previo = self.servicio(2)
        self.modif(
            concepto=previo["concepto"], descripcion=previo["descripcion"],
            cantidad=previo["cantidad"], importe=previo["importe"],
            descuento=previo["descuento"], activo=previo["activo"],
            fecha_inicio=previo["fecha_inicio"], fecha_fin=previo["fecha_fin"],
            renovable=previo["renovable"])
        r = self.op().resultado
        self.assertTrue(r["sin_cambios"])
        self.assertEqual((r["antes"], r["despues"]), (previo, self.servicio(2)))
        self.oid = oc.generar_operacion_id()
        previo = self.servicio(3)
        self.baja(3)
        op = self.op()
        r = op.resultado
        self.assertEqual(r["antes"], previo)
        self.assertNotIn("despues", r)
        self.assertIsNone(self.servicio(3))
        self.assertEqual((r["eliminados"], list(op.confirmados)), (1, [3]))
        self.assertEqual(r["dependencias_referenciantes"],
                         {"renovaciones": 1, "conceptos_resumen": 0})

    def test_48_evidencia_de_renovacion_individual_y_multiple(self):
        marcas = iter(["2025-03-15T10:00:00", "2025-03-15T10:00:01", "2025-03-15T10:00:02"])
        with patch.object(sm, "_marca_renovacion", side_effect=lambda: next(marcas)):
            self.reno(1)
        op = self.op()
        d = op.resultado["renovados"][0]
        self.assertEqual(list(op.confirmados), [d["renovacion_id"]])
        self.assertEqual(self.renovacion(d["renovacion_id"]), (
            1, "2025-03-15T10:00:00", d["fecha_inicio_anterior"], d["fecha_fin_anterior"],
            d["fecha_inicio_nueva"], d["fecha_fin_nueva"]))
        self.assertEqual((d["fecha_inicio_anterior"], d["fecha_fin_anterior"]),
                         ("2025-01-01", "2025-01-31"))
        self.assertEqual(d["fecha_renovacion"], "2025-03-15T10:00:00")
        # Lote con renovado, omitido y no encontrado.
        self.externo("UPDATE servicios SET renovable=0 WHERE id=3")
        self.oid = oc.generar_operacion_id()
        with patch.object(sm, "_marca_renovacion", side_effect=lambda: next(marcas)):
            res = ServicioService.renovar_periodos_persistente([2, 3, 999, 1], self.pers())
        op = self.op()
        r = op.resultado
        self.assertEqual(r["servicios_renovados"], [2, 1])
        self.assertEqual(r["omitidos_ids"], [3])
        self.assertEqual((r["omitidos"], len(r["errores"]), r["vacio"]), (1, 1, False))
        self.assertEqual(r["errores"], res["errores"])
        self.assertEqual(list(op.confirmados), [d["renovacion_id"] for d in r["renovados"]])
        for d in r["renovados"]:
            self.assertEqual(self.renovacion(d["renovacion_id"]), (
                d["servicio_id"], d["fecha_renovacion"], d["fecha_inicio_anterior"],
                d["fecha_fin_anterior"], d["fecha_inicio_nueva"], d["fecha_fin_nueva"]))
            self.assertEqual(
                (self.servicio(d["servicio_id"])["fecha_inicio"],
                 self.servicio(d["servicio_id"])["fecha_fin"]),
                (d["fecha_inicio_nueva"], d["fecha_fin_nueva"]))
        self.assertEqual([d["fecha_renovacion"] for d in r["renovados"]],
                         ["2025-03-15T10:00:01", "2025-03-15T10:00:02"])

    def test_49_candidatos_no_se_presentan_como_confirmados_ante_incertidumbre(self):
        for modo, estado in (("antes", oc.ESTADO_INTENCION), ("efectivo", oc.ESTADO_CONFIRMADA)):
            self.reiniciar()
            self.entorno.commit_n = {(0, 2): modo}
            with self.assertRaises(ErrorTransaccionalServicio) as ctx:
                self.alta()
            self.assertEqual(ctx.exception.ids_confirmados, ())
            self.assertEqual(len(ctx.exception.ids_candidatos), 1)
            op = self.op()
            self.assertEqual(op.estado, estado)
            if modo == "antes":
                self.assertFalse(op.tiene_resultado)
                self.assertFalse(op.confirmados)
                self.assertIsNone(self.servicio(ctx.exception.ids_candidatos[0]))
        self.reiniciar()
        self.entorno.commit_n = {(0, 2): "antes"}
        with self.assertRaises(ErrorTransaccionalRenovacion) as ctx:
            self.lote()
        self.assertEqual(ctx.exception.ids_confirmados, ())
        self.assertEqual(len(ctx.exception.ids_candidatos), 3)

    # ---- Controles 36 y 37 ------------------------------------------------------------
    def verificar_reversion(self, nombre, error, bloqueo, antes, habilitaciones, fase, estado_db,
                            recursos):
        self.assertEqual(ctx_fase(error), fase, nombre)
        self.assertEqual(error.operacion_id, self.oid, nombre)
        self.assertEqual(error.estado_confirmacion, sm.EstadoConfirmacion.REVERTIDA, nombre)
        self.assertEqual(error.estado_rollback, sm.EstadoRollback.CONFIRMADO, nombre)
        self.assertEqual(error.estado_recursos, recursos, nombre)
        self.assertEqual(error.ids_confirmados, (), nombre)
        self.assertEqual(self.op().estado, estado_db, nombre)
        self.assertEqual(self.snapshot(), antes, nombre)
        self.assertIsNotNone(bloqueo(), nombre)
        self.assertEqual(len(self.entorno.conexiones), 2, nombre)
        self.assertEqual([c.commits for c in self.entorno.conexiones], [1, 1], nombre)
        self.assertEqual(self.sql(
            "SELECT COUNT(*) FROM operaciones_comerciales WHERE operacion_id=?",
            (self.oid,))[0][0], 1, nombre)
        self.assertEqual(len(habilitaciones), 1, nombre)
        self.assertEqual(habilitaciones[0]._estado, oc.HABILITACION_INVALIDADA, nombre)
        # Sin segunda ejecución: la misma identidad queda rechazada por el bloqueo.
        conexiones = len(self.entorno.conexiones)
        with self.assertRaises(ErrorTransaccionalServicio.__mro__[1]):
            self.llamadas()[nombre]()
        self.assertEqual(len(self.entorno.conexiones), conexiones, nombre)
        self.assertEqual(self.snapshot(), antes, nombre)

    def test_50_reversion_confirmada_con_recursos_no_verificados(self):
        for nombre, clase, bloqueo in self.FAMILIAS:
            with self.subTest(nombre):
                self.reiniciar()
                antes = self.snapshot()
                habilitaciones = self.capturar_habilitaciones()
                self.entorno.fallar("close", "falla", offset=1)
                with patch.object(sm._oc, "confirmar_operacion",
                                  side_effect=RuntimeError("falla")), \
                        patch.object(sm._oc, "registrar_rollback_verificado",
                                     wraps=oc.registrar_rollback_verificado) as rev:
                    with self.assertRaises(clase) as ctx:
                        self.llamadas()[nombre]()
                    self.assertEqual(rev.call_count, 1)
                self.verificar_reversion(
                    nombre, ctx.exception, bloqueo, antes, habilitaciones,
                    "reversion_recursos", oc.ESTADO_REVERTIDA, sm.EstadoRecursos.NO_VERIFICADOS)
                # La incertidumbre es de recursos, no del resultado comercial.
                self.assertEqual(self.entorno.conexiones[0].cerrada, True)

    def test_51_reversion_no_se_repite_en_ninguna_variante(self):
        variantes = (
            ("A_commit_efectivo_con_excepcion", {"commit_n": {(1, 1): "efectivo"}},
             "reversion_incierta", oc.ESTADO_REVERTIDA, sm.EstadoRecursos.LIBERADOS),
            ("B_commit_no_efectivo_con_excepcion", {"commit_n": {(1, 1): "antes"}},
             "reversion_incierta", oc.ESTADO_INTENCION, sm.EstadoRecursos.LIBERADOS),
            ("C_commit_confirmado_y_cierre_fallido", {"cierre": True},
             "reversion_recursos", oc.ESTADO_REVERTIDA, sm.EstadoRecursos.NO_VERIFICADOS),
        )
        for nombre, clase, bloqueo in self.FAMILIAS:
            for etiqueta, plan, fase, estado, recursos in variantes:
                with self.subTest(f"{nombre}:{etiqueta}"):
                    self.reiniciar()
                    antes = self.snapshot()
                    habilitaciones = self.capturar_habilitaciones()
                    if "commit_n" in plan:
                        self.entorno.commit_n = dict(plan["commit_n"])
                    if plan.get("cierre"):
                        self.entorno.fallar("close", "falla", offset=1)
                    with patch.object(sm._oc, "confirmar_operacion",
                                      side_effect=RuntimeError("falla")), \
                            patch.object(sm._oc, "registrar_rollback_verificado",
                                         wraps=oc.registrar_rollback_verificado) as rev:
                        with self.assertRaises(clase) as ctx:
                            self.llamadas()[nombre]()
                        self.assertEqual(rev.call_count, 1)
                    self.verificar_reversion(
                        nombre, ctx.exception, bloqueo, antes, habilitaciones, fase, estado,
                        recursos)
                    self.assertEqual(self.entorno.conexiones[1].commits, 1)
                    if fase == "reversion_incierta":
                        self.assertEqual(self.entorno.conexiones[1].rollbacks, 0)
                    habilitaciones.clear()

    # ---- Control 40 -------------------------------------------------------------------
    def test_52_bloqueos_historicos_se_conservan(self):
        sm._establecer_bloqueo_escrituras_servicios(
            "x", "commit", sm.EstadoConfirmacion.INCIERTA, sm.EstadoRollback.NO_REALIZADO,
            sm.EstadoRecursos.LIBERADOS, "m")
        for f in (lambda: ServicioService.guardar(serv()),
                  lambda: ServicioService.actualizar(serv()),
                  lambda: ServicioService.eliminar(3)):
            with self.assertRaises(ServicioEscriturasBloqueadasError):
                f()
        self.assertEqual(self.entorno.conexiones, [])
        # El bloqueo de escrituras no detiene las renovaciones (política histórica).
        self.assertEqual(ServicioService.renovar_periodo(1), ("2025-01-31", "2025-02-28"))
        reiniciar_bloqueos()
        sm._establecer_bloqueo_renovaciones(
            "x", "commit", sm.EstadoConfirmacion.INCIERTA, sm.EstadoRollback.NO_REALIZADO,
            sm.EstadoRecursos.LIBERADOS, "m")
        conexiones = len(self.entorno.conexiones)
        for f in (lambda: ServicioService.guardar(serv()),
                  lambda: ServicioService.eliminar(3)):
            with self.assertRaises(ServicioEscriturasBloqueadasError) as ctx:
                f()
            self.assertEqual(ctx.exception.origen_bloqueo, "renovaciones")
        for f in (lambda: ServicioService.renovar_periodo(2),
                  lambda: ServicioService.renovar_periodos([2])):
            with self.assertRaises(RenovacionesBloqueadasError):
                f()
        self.assertEqual(len(self.entorno.conexiones), conexiones)
        self.assertEqual(self.entorno.contar("operaciones_comerciales"), 0)

    def test_53_bloqueos_creados_por_la_ruta_persistente_alcanzan_las_rutas_historicas(self):
        self.entorno.commit_n = {(0, 2): "efectivo"}
        with self.assertRaises(ErrorTransaccionalServicio):
            self.baja(3)
        conexiones = len(self.entorno.conexiones)
        for f in (lambda: ServicioService.guardar(serv()),
                  lambda: ServicioService.actualizar(serv()),
                  lambda: ServicioService.eliminar(2)):
            with self.assertRaises(ServicioEscriturasBloqueadasError):
                f()
        self.reiniciar()
        self.entorno.commit_n = {(0, 2): "efectivo"}
        with self.assertRaises(ErrorTransaccionalRenovacion):
            self.lote()
        conexiones = len(self.entorno.conexiones)
        for f in (lambda: ServicioService.renovar_periodo(1),
                  lambda: ServicioService.renovar_periodos([1]),
                  lambda: ServicioService.guardar(serv())):
            with self.assertRaises(ErrorTransaccionalServicio.__mro__[1]):
                f()
        self.assertEqual(len(self.entorno.conexiones), conexiones)

    # ---- Control 41 -------------------------------------------------------------------
    def test_54_eliminacion_no_introduce_cascadas(self):
        self.externo(
            "INSERT INTO resumenes(id, numero, cliente_id, fecha, fecha_vencimiento) "
            "VALUES(1, 1, 1, '2025-03-01', '2025-03-10')",
            "INSERT INTO resumen_conceptos(id, resumen_id, servicio_id, concepto) "
            "VALUES(1, 1, 2, 'c')")
        previo = (
            self.sql("SELECT * FROM resumenes"), self.sql("SELECT * FROM resumen_conceptos"),
            self.sql("SELECT * FROM servicio_renovaciones ORDER BY id"))
        self.baja(2)
        self.assertIsNone(self.servicio(2))
        self.assertEqual((
            self.sql("SELECT * FROM resumenes"), self.sql("SELECT * FROM resumen_conceptos"),
            self.sql("SELECT * FROM servicio_renovaciones ORDER BY id")), previo)
        self.assertEqual(self.op().resultado["dependencias_referenciantes"],
                         {"renovaciones": 1, "conceptos_resumen": 1})
        dml = [e for e in self.entorno.log if isinstance(e, tuple)]
        self.assertFalse([e for e in dml if e[1] in (
            "resumenes", "resumen_conceptos", "servicio_renovaciones")])


def ctx_fase(error):
    return error.fase


if __name__ == "__main__":
    unittest.main()
