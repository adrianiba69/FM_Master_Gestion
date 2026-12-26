"""Integración persistente de resúmenes con operaciones_comerciales (SQLite ficticio temporal)."""

import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import services.operaciones_comerciales as oc
import services.resumen_service as resumen_mod
import tests.test_seguridad_transaccional_resumenes_3d4c5d7b3c3c2 as base
from services.resumen_service import (
    ErrorTransaccionalResumen,
    IntencionRecuperadaError,
    OrigenCompensacionError,
    PersistenciaNoDisponibleError,
    PersistenciaOperacion,
    ResumenConcurrenteError,
    ResumenConfirmadoNoEntregadoError,
    ResumenesBloqueadosError,
    ResumenInciertoError,
    ResumenService,
)

REFERENCIA = date(2025, 3, 15)
TABLAS = {"operaciones_comerciales", "resumenes", "resumen_conceptos", "servicio_renovaciones"}
INS, UPD, DEL = sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE


LECTURAS_COMERCIALES = {"clientes", "servicios", "servicio_renovaciones", "resumenes"}


class CursorP(sqlite3.Cursor):
    """Registra BEGIN y permite inyectar fallos en el inicio de T1."""

    def execute(self, sql, *args):
        if sql.strip().upper().startswith("BEGIN"):
            entorno = self.connection.entorno
            entorno.log.append("begin")
            modo = entorno.begin_modo
            if modo == "falla":
                raise sqlite3.OperationalError("database is locked")
            if modo == "base":
                raise KeyboardInterrupt
        return super().execute(sql, *args)


class ConexionP(base.Conexion):
    """Registra DML/commits en orden y permite fallar el n-ésimo commit de una conexión."""

    def autorizar(self, accion, arg1, arg2, nombre_base, origen):
        if accion in (INS, UPD, DEL) and arg1 in TABLAS:
            self.entorno.log.append((accion, arg1))
        elif accion == sqlite3.SQLITE_READ and arg1 in LECTURAS_COMERCIALES:
            self.entorno.lecturas.append((arg1, self.in_transaction, self.indice))
        return super().autorizar(accion, arg1, arg2, nombre_base, origen)

    def cursor(self, *args, **kwargs):
        if self.entorno.cursor_base_tras_commit and self.indice == 0 and self.commits >= 1:
            self.entorno.cursor_base_tras_commit = False
            raise KeyboardInterrupt
        kwargs.setdefault("factory", CursorP)
        return super().cursor(*args, **kwargs)

    def commit(self):
        modo = self.entorno.commit_n.get((self.indice, self.commits + 1))
        if modo is None:
            self.entorno.log.append("commit")
            super().commit()
        else:
            self.commits += 1
            self.entorno.log.append("commit")
            if modo == "antes":
                raise sqlite3.OperationalError("commit ficticio sin efecto")
            if modo == "efectivo":
                sqlite3.Connection.commit(self)
                raise sqlite3.OperationalError("excepcion posterior al commit")
            raise KeyboardInterrupt
        gancho = self.entorno.tras_commit.get((self.indice, self.commits))
        if gancho is not None:
            gancho()


class EntornoP(base.Entorno):
    def __init__(self, caso):
        self.log = []
        self.lecturas = []
        self.commit_n = {}
        self.tras_commit = {}
        self.begin_modo = None
        self.cursor_base_tras_commit = False
        super().__init__(caso)
        conn = sqlite3.connect(self.ruta)
        try:
            oc.crear_esquema_operaciones_comerciales(conn)
            conn.commit()
        finally:
            conn.close()

    def conectar(self):
        if self.fallo_conexion:
            raise sqlite3.OperationalError("conexion ficticia")
        conn = sqlite3.connect(self.ruta, factory=ConexionP)
        conn.entorno = self
        conn.indice = len(self.conexiones)
        conn.set_authorizer(conn.autorizar)
        self.conexiones.append(conn)
        return conn

    def operacion(self, operacion_id):
        conn = sqlite3.connect(self.ruta, timeout=0.2)
        try:
            return oc.consultar_operacion(conn, operacion_id)
        finally:
            conn.close()


class BaseP(unittest.TestCase):
    def setUp(self):
        directorio = tempfile.TemporaryDirectory(prefix="resumenes_persistente_")
        self.addCleanup(directorio.cleanup)
        self.directorio = Path(directorio.name)
        resumen_mod._bloqueo_resumenes = None
        self.addCleanup(setattr, resumen_mod, "_bloqueo_resumenes", None)
        self.entorno = EntornoP(self)
        self.oid = oc.generar_operacion_id()

    def pers(self, operacion_id=None, **kw):
        return PersistenciaOperacion(operacion_id or self.oid, **kw)

    def bloqueo(self):
        return resumen_mod._obtener_bloqueo_resumenes()

    def pendiente(self, cliente=1, **kw):
        return ResumenService.generar_pendiente_cliente(
            cliente, fecha=REFERENCIA, persistencia=self.pers(**kw)
        )

    def contar_operaciones(self):
        return self.entorno.contar("operaciones_comerciales")

    def contar_resumenes(self):
        return self.entorno.contar("resumenes")

    def capturar_habilitacion(self):
        capturadas = []
        original = oc.registrar_intencion

        def espia(*args, **kwargs):
            resultado = original(*args, **kwargs)
            capturadas.append(resultado.habilitacion)
            return resultado

        parche = patch.object(resumen_mod._oc, "registrar_intencion", espia)
        parche.start()
        self.addCleanup(parche.stop)
        return capturadas

    def fallar_confirmacion(self, excepcion=None):
        parche = patch.object(
            resumen_mod._oc, "confirmar_operacion",
            side_effect=excepcion or RuntimeError("confirmacion ficticia"),
        )
        parche.start()
        self.addCleanup(parche.stop)
        return parche


class RutaHistoricaYActivacionTest(BaseP):
    def test_01_rutas_historicas_no_usan_la_tabla(self):
        resumen = ResumenService.generar_pendiente_cliente(1, fecha=REFERENCIA)
        self.assertEqual((resumen.id, resumen.numero, resumen.total), (1, 1, 30))
        resultado = ResumenService.generar_desde_renovaciones([3], fecha=REFERENCIA)
        self.assertEqual([r.numero for r in resultado["generados"]], [2])
        self.assertIsNone(ResumenService.eliminar_generacion(2))
        self.assertEqual(self.contar_operaciones(), 0)
        self.assertNotIn((INS, "operaciones_comerciales"), self.entorno.log)

    def test_02_activacion_explicita_registra_la_operacion(self):
        self.assertEqual(self.contar_operaciones(), 0)
        resumen = self.pendiente()
        self.assertEqual(resumen.numero, 1)
        self.assertEqual(self.contar_operaciones(), 1)

    def test_03_tabla_ausente_rechaza_sin_escrituras(self):
        conn = sqlite3.connect(self.entorno.ruta)
        conn.execute("DROP TABLE operaciones_comerciales")
        conn.commit()
        conn.close()
        with self.assertRaises(PersistenciaNoDisponibleError):
            self.pendiente()
        self.assertEqual(self.contar_resumenes(), 0)
        self.assertEqual(self.entorno.log, [])
        self.assertIsNone(self.bloqueo())

    def test_04_argumentos_de_persistencia_invalidos(self):
        with self.assertRaises(oc.IdentidadInvalidaError):
            PersistenciaOperacion("no-es-uuid")
        with self.assertRaises(TypeError):
            ResumenService.generar_pendiente_cliente(1, persistencia="x")
        with self.assertRaises(ValueError):
            ResumenService.generar_pendiente_cliente(
                1, fecha=REFERENCIA,
                persistencia=self.pers(origen_operacion_id=oc.generar_operacion_id()),
            )
        self.assertEqual(self.entorno.conexiones, [])

    def test_05_parametros_no_representables_se_rechazan_antes_de_conectar(self):
        with self.assertRaises(oc.ParametrosNoRepresentablesError):
            ResumenService.generar_pendiente_cliente(
                object(), fecha=REFERENCIA, persistencia=self.pers()
            )
        self.assertEqual(self.entorno.conexiones, [])
        self.assertIsNone(self.bloqueo())


class IdentidadYReservaTest(BaseP):
    def test_06_identidad_y_parametros_completos(self):
        contexto = {"cierre": "2025-02", "modo": "mensual"}
        self.pendiente(contexto=contexto)
        operacion = self.entorno.operacion(self.oid)
        self.assertEqual(operacion.tipo, oc.TIPO_RESUMEN_PENDIENTE)
        self.assertEqual(operacion.parametros_json, '{"cliente_id":1,"fecha_emision":"2025-03-15"}')
        self.assertEqual(operacion.parametros_hash, oc.hash_parametros(
            {"cliente_id": 1, "fecha_emision": "2025-03-15"}))
        self.assertEqual(operacion.contexto, contexto)
        self.assertIsNone(operacion.origen_operacion_id)

    def test_07_parametros_canonicos_de_renovaciones_y_compensacion(self):
        ResumenService.generar_desde_renovaciones(
            [3, 1, 3, 2], fecha="2025-03-15", persistencia=self.pers()
        )
        generacion = self.entorno.operacion(self.oid)
        self.assertEqual(generacion.tipo, oc.TIPO_RESUMEN_RENOVACIONES)
        self.assertEqual(
            generacion.parametros_json,
            '{"fecha_emision":"2025-03-15","renovacion_ids":[3,1,2]}',
        )
        compensacion = oc.generar_operacion_id()
        ResumenService.eliminar_generacion(
            1, persistencia=self.pers(compensacion, origen_operacion_id=self.oid)
        )
        fila = self.entorno.operacion(compensacion)
        self.assertEqual(fila.tipo, oc.TIPO_RESUMEN_COMPENSACION)
        self.assertEqual(fila.parametros_json, '{"resumen_id":1}')

    def test_08_uuid_reutilizado_con_parametros_distintos(self):
        self.pendiente(cliente=1)
        antes = self.contar_resumenes()
        with self.assertRaises(oc.OperacionConflictoError):
            self.pendiente(cliente=2)
        self.assertEqual(self.contar_resumenes(), antes)
        self.assertEqual(self.contar_operaciones(), 1)

    def test_09_concurrencia_rechaza_sin_intencion(self):
        self.assertTrue(resumen_mod._ejecucion_resumenes_lock.acquire(blocking=False))
        try:
            with self.assertRaises(ResumenConcurrenteError):
                self.pendiente()
        finally:
            resumen_mod._ejecucion_resumenes_lock.release()
        self.assertEqual(self.contar_operaciones(), 0)
        self.assertEqual(self.entorno.conexiones, [])

    def test_10_bloqueo_rechaza_sin_intencion(self):
        resumen_mod._establecer_bloqueo_resumenes(
            "previa", "commit", base.EstadoConfirmacion.INCIERTA,
            base.EstadoRollback.NO_REALIZADO, base.EstadoRecursos.LIBERADOS, "previo",
        )
        with self.assertRaises(ResumenesBloqueadosError):
            self.pendiente()
        self.assertEqual(self.contar_operaciones(), 0)
        self.assertEqual(self.entorno.conexiones, [])


class IncertidumbreT0Test(BaseP):
    def test_11_commit_t0_efectivo_seguido_de_excepcion(self):
        self.entorno.commit_n[(0, 1)] = "efectivo"
        with self.assertRaises(ResumenInciertoError) as ctx:
            self.pendiente()
        self.assertEqual((ctx.exception.fase, ctx.exception.operacion_id), ("intencion", self.oid))
        self.assertEqual(self.entorno.operacion(self.oid).estado, oc.ESTADO_INTENCION)
        self.assertEqual(self.contar_resumenes(), 0)
        self.assertIsNotNone(self.bloqueo())
        self.assertEqual(len(self.entorno.conexiones), 1)

    def test_12_commit_t0_no_efectivo_seguido_de_excepcion(self):
        self.entorno.commit_n[(0, 1)] = "antes"
        with self.assertRaises(ResumenInciertoError) as ctx:
            self.pendiente()
        self.assertEqual(ctx.exception.fase, "intencion")
        self.assertIsNone(self.entorno.operacion(self.oid))
        self.assertEqual(self.contar_resumenes(), 0)
        self.assertIsNotNone(self.bloqueo())

    def test_13_incertidumbre_t0_no_escribe_ni_repite(self):
        self.entorno.commit_n[(0, 1)] = "efectivo"
        with self.assertRaises(ResumenInciertoError):
            self.pendiente()
        self.assertEqual(self.entorno.log, [(INS, "operaciones_comerciales"), "commit"])
        with self.assertRaises(ResumenesBloqueadosError):
            self.pendiente()
        self.assertEqual(len(self.entorno.conexiones), 1)

    def test_14_interrupcion_en_commit_t0_bloquea(self):
        self.entorno.commit_n[(0, 1)] = "base"
        with self.assertRaises(KeyboardInterrupt):
            self.pendiente()
        self.assertEqual(self.contar_resumenes(), 0)
        self.assertEqual(self.bloqueo().fase, "intencion")


class ConfirmacionAtomicaTest(BaseP):
    def espiar_confirmacion(self, observaciones):
        original = oc.confirmar_operacion
        oid = self.oid

        def espia(*args, **kwargs):
            resultado = original(*args, **kwargs)
            observaciones["estado_externo"] = self.entorno.operacion(oid).estado
            observaciones["resumenes_externos"] = self.entorno.contar("resumenes")
            return resultado

        parche = patch.object(resumen_mod._oc, "confirmar_operacion", espia)
        parche.start()
        self.addCleanup(parche.stop)

    def test_15_generar_pendiente_confirma_atomicamente(self):
        observaciones = {}
        self.espiar_confirmacion(observaciones)
        resumen = self.pendiente()
        self.assertEqual(observaciones, {
            "estado_externo": oc.ESTADO_INTENCION, "resumenes_externos": 0})
        operacion = self.entorno.operacion(self.oid)
        self.assertEqual(operacion.estado, oc.ESTADO_CONFIRMADA)
        self.assertEqual(operacion.confirmados, [resumen.id])
        self.assertEqual(self.contar_resumenes(), 1)
        log = self.entorno.log
        self.assertEqual(log[:2], [(INS, "operaciones_comerciales"), "commit"])
        self.assertEqual(log[-2:], [(UPD, "operaciones_comerciales"), "commit"])
        self.assertIn((INS, "resumenes"), log[2:-2])
        self.assertEqual(self.entorno.conexiones[0].commits, 2)

    def test_16_generar_desde_renovaciones_confirma_atomicamente(self):
        observaciones = {}
        self.espiar_confirmacion(observaciones)
        resultado = ResumenService.generar_desde_renovaciones(
            [1, 2, 3], fecha=REFERENCIA, persistencia=self.pers()
        )
        self.assertEqual([r.numero for r in resultado["generados"]], [1, 2])
        self.assertEqual(observaciones["estado_externo"], oc.ESTADO_INTENCION)
        self.assertEqual(observaciones["resumenes_externos"], 0)
        operacion = self.entorno.operacion(self.oid)
        self.assertEqual(operacion.estado, oc.ESTADO_CONFIRMADA)
        self.assertEqual(operacion.confirmados, [1, 2])
        self.assertEqual(
            [(r["id"], r["numero"], r["cliente_id"], r["total"], r["renovacion_ids"])
             for r in operacion.resultado["resumenes"]],
            [(1, 1, 1, 30.0, [1, 2]), (2, 2, 2, 30.0, [3])],
        )
        self.assertEqual(
            self.entorno.consultar("SELECT resumen_id FROM servicio_renovaciones ORDER BY id"),
            [(1,), (1,), (2,)],
        )

    def test_17_eliminar_generacion_confirma_atomicamente(self):
        self.pendiente()
        compensacion = oc.generar_operacion_id()
        observaciones = {}
        self.oid, original = compensacion, self.oid
        self.espiar_confirmacion(observaciones)
        resultado = ResumenService.eliminar_generacion(
            1, persistencia=self.pers(origen_operacion_id=original)
        )
        self.assertIsNone(resultado)
        self.assertEqual(observaciones, {
            "estado_externo": oc.ESTADO_INTENCION, "resumenes_externos": 1})
        fila = self.entorno.operacion(compensacion)
        self.assertEqual(fila.estado, oc.ESTADO_CONFIRMADA)
        self.assertEqual(fila.confirmados, [1])
        self.assertEqual(self.contar_resumenes(), 0)
        self.assertEqual(self.entorno.contar("resumen_conceptos"), 0)
        self.assertEqual(fila.resultado["resumenes_eliminados"], 1)
        self.assertEqual(fila.resultado["conceptos_eliminados"], 2)

    def test_18_fallo_de_confirmacion_revierte_el_comercial(self):
        self.fallar_confirmacion()
        habilitaciones = self.capturar_habilitacion()
        with self.assertRaises(RuntimeError):
            self.pendiente()
        self.assertEqual(self.contar_resumenes(), 0)
        operacion = self.entorno.operacion(self.oid)
        self.assertEqual(operacion.estado, oc.ESTADO_REVERTIDA)
        self.assertEqual(operacion.evidencia_rollback, oc.EVIDENCIA_ROLLBACK_CONFIRMADO)
        self.assertIsNone(self.bloqueo())
        self.assertEqual(habilitaciones[0].estado, oc.HABILITACION_INVALIDADA)

    def test_19_fallo_real_de_confirmacion_y_reversion_deja_pendiente_y_bloquea(self):
        self.entorno.denegados.add((UPD, "operaciones_comerciales"))
        with self.assertRaises(ErrorTransaccionalResumen) as ctx:
            self.pendiente()
        self.assertEqual(ctx.exception.fase, "intencion")
        self.assertEqual(self.contar_resumenes(), 0)
        self.assertEqual(self.entorno.operacion(self.oid).estado, oc.ESTADO_INTENCION)
        self.assertIsNotNone(self.bloqueo())

    def test_20_rollback_no_verificado_no_registra_reversion(self):
        self.fallar_confirmacion()
        self.entorno.fallar("rollback", "falla")
        with self.assertRaises(ErrorTransaccionalResumen):
            self.pendiente()
        self.assertEqual(self.entorno.operacion(self.oid).estado, oc.ESTADO_INTENCION)
        self.assertIsNotNone(self.bloqueo())

    def test_21_fallo_al_registrar_la_reversion_conserva_intencion_y_bloqueo(self):
        self.fallar_confirmacion()
        self.entorno.commit_n[(1, 1)] = "antes"
        with self.assertRaises(ErrorTransaccionalResumen) as ctx:
            self.pendiente()
        # Adaptada por H6: el commit no efectivo de la reversión es un registro incierto.
        self.assertEqual(ctx.exception.fase, "reversion_incierta")
        self.assertEqual(self.entorno.operacion(self.oid).estado, oc.ESTADO_INTENCION)
        self.assertIsNotNone(self.bloqueo())

    def test_22_fallo_comercial_ordinario_revierte_la_intencion(self):
        with self.assertRaises(ValueError):
            ResumenService.generar_pendiente_cliente(
                99, fecha=REFERENCIA, persistencia=self.pers()
            )
        operacion = self.entorno.operacion(self.oid)
        self.assertEqual(operacion.estado, oc.ESTADO_REVERTIDA)
        self.assertIsNone(self.bloqueo())


class IncertidumbreComercialTest(BaseP):
    def test_23_commit_comercial_efectivo_seguido_de_excepcion(self):
        self.entorno.commit_n[(0, 2)] = "efectivo"
        with self.assertRaises(ResumenInciertoError) as ctx:
            self.pendiente()
        self.assertEqual(ctx.exception.fase, "commit")
        self.assertEqual(self.contar_resumenes(), 1)
        self.assertEqual(self.entorno.operacion(self.oid).estado, oc.ESTADO_CONFIRMADA)
        self.assertIsNotNone(self.bloqueo())

    def test_24_commit_comercial_no_efectivo_seguido_de_excepcion(self):
        self.entorno.commit_n[(0, 2)] = "antes"
        with self.assertRaises(ResumenInciertoError):
            self.pendiente()
        self.assertEqual(self.contar_resumenes(), 0)
        self.assertEqual(self.entorno.operacion(self.oid).estado, oc.ESTADO_INTENCION)
        self.assertEqual(len(self.entorno.conexiones), 1)
        self.assertIsNotNone(self.bloqueo())

    def test_25_compensacion_incierta_no_se_repite(self):
        self.pendiente()
        compensacion = oc.generar_operacion_id()
        conexiones = len(self.entorno.conexiones)
        self.entorno.commit_n[(conexiones, 2)] = "efectivo"
        persistencia = self.pers(compensacion, origen_operacion_id=self.oid)
        with self.assertRaises(ResumenInciertoError):
            ResumenService.eliminar_generacion(1, persistencia=persistencia)
        despues = len(self.entorno.conexiones)
        with self.assertRaises(ResumenesBloqueadosError):
            ResumenService.eliminar_generacion(1, persistencia=persistencia)
        self.assertEqual(len(self.entorno.conexiones), despues)
        self.assertEqual(self.entorno.operacion(compensacion).estado, oc.ESTADO_CONFIRMADA)


class ResultadosYEntregaTest(BaseP):
    def test_26_resultado_recuperable_desde_otra_conexion(self):
        resumen = self.pendiente()
        operacion = self.entorno.operacion(self.oid)
        self.assertTrue(operacion.confirmada)
        self.assertEqual(operacion.confirmados, [resumen.id])
        self.assertEqual(operacion.resultado, {
            "operacion": "generar_pendiente_cliente", "vacio": False, "resumenes": [{
                "id": 1, "numero": 1, "cliente_id": 1, "total": 30.0,
                "fecha_emision": "2025-03-15"}]})
        self.assertIsNone(operacion.candidatos)

    def test_27_resultado_vacio_legitimo(self):
        self.assertIsNone(self.pendiente(cliente=3))
        operacion = self.entorno.operacion(self.oid)
        self.assertEqual(operacion.estado, oc.ESTADO_CONFIRMADA)
        self.assertEqual(operacion.confirmados, [])
        self.assertTrue(operacion.resultado["vacio"])
        self.assertEqual(self.contar_resumenes(), 0)
        otra = oc.generar_operacion_id()
        resultado = ResumenService.generar_desde_renovaciones(
            [], fecha=REFERENCIA, persistencia=self.pers(otra)
        )
        self.assertEqual(resultado["generados"], [])
        self.assertTrue(self.entorno.operacion(otra).resultado["vacio"])

    def test_28_fallo_posterior_al_commit_conserva_confirmacion_e_ids(self):
        with patch.object(ResumenService, "obtener", side_effect=RuntimeError("lectura")):
            with self.assertRaises(ResumenConfirmadoNoEntregadoError) as ctx:
                self.pendiente()
        self.assertEqual(ctx.exception.resumen_ids_confirmados, (1,))
        operacion = self.entorno.operacion(self.oid)
        self.assertEqual(operacion.estado, oc.ESTADO_CONFIRMADA)
        self.assertEqual(operacion.confirmados, [1])
        self.assertEqual(operacion.estado_entrega, oc.ENTREGA_PENDIENTE)
        self.assertEqual(self.contar_resumenes(), 1)

    def test_29_entrega_queda_pendiente_para_el_consumidor(self):
        self.pendiente()
        conn = sqlite3.connect(self.entorno.ruta)
        try:
            pendientes = oc.listar_pendientes_entrega(conn)
        finally:
            conn.close()
        self.assertEqual([p.operacion_id for p in pendientes], [self.oid])
        self.assertTrue(pendientes[0].entrega_pendiente)
        self.assertIsNone(pendientes[0].entregado_en)

    def test_30_habilitaciones_invalidadas_en_exito_y_fallo(self):
        habilitaciones = self.capturar_habilitacion()
        self.pendiente()
        self.assertEqual(habilitaciones[0].estado, oc.HABILITACION_INVALIDADA)
        self.entorno.commit_n[(2, 2)] = "efectivo"
        otra = oc.generar_operacion_id()
        with self.assertRaises(ResumenInciertoError):
            ResumenService.generar_pendiente_cliente(
                2, fecha=REFERENCIA, persistencia=self.pers(otra))
        self.assertEqual(len(habilitaciones), 2)
        self.assertEqual(habilitaciones[1].estado, oc.HABILITACION_INVALIDADA)


class CompensacionYRecuperacionTest(BaseP):
    def test_31_compensacion_vinculada_conserva_la_evidencia_original(self):
        self.pendiente()
        antes = self.entorno.operacion(self.oid)
        compensacion = oc.generar_operacion_id()
        ResumenService.eliminar_generacion(
            1, persistencia=self.pers(compensacion, origen_operacion_id=self.oid)
        )
        self.assertEqual(self.entorno.operacion(self.oid), antes)
        fila = self.entorno.operacion(compensacion)
        self.assertEqual(fila.origen_operacion_id, self.oid)
        self.assertEqual(fila.resultado["origen_operacion_id"], self.oid)

    def test_32_compensacion_rechaza_origenes_no_verificados(self):
        compensacion = oc.generar_operacion_id()
        with self.assertRaises(OrigenCompensacionError):
            ResumenService.eliminar_generacion(
                1, persistencia=self.pers(compensacion, origen_operacion_id=self.oid))
        self.pendiente(cliente=2)
        with self.assertRaises(OrigenCompensacionError):
            ResumenService.eliminar_generacion(
                2, persistencia=self.pers(compensacion, origen_operacion_id=self.oid))
        self.assertIsNone(self.entorno.operacion(compensacion))
        self.assertEqual(self.contar_operaciones(), 1)
        self.assertEqual(self.contar_resumenes(), 1)
        self.assertIsNone(self.bloqueo())

    def test_33_intencion_recuperada_no_se_ejecuta(self):
        conn = sqlite3.connect(self.entorno.ruta)
        try:
            oc.registrar_intencion(
                conn, operacion_id=self.oid, tipo=oc.TIPO_RESUMEN_PENDIENTE,
                parametros={"cliente_id": 1, "fecha_emision": "2025-03-15"},
            )
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(IntencionRecuperadaError) as ctx:
            self.pendiente()
        self.assertEqual(ctx.exception.estado, oc.ESTADO_INTENCION)
        self.assertEqual(self.contar_resumenes(), 0)
        self.assertEqual(self.entorno.operacion(self.oid).estado, oc.ESTADO_INTENCION)

    def test_34_operacion_confirmada_recuperada_no_se_repite(self):
        self.pendiente()
        with self.assertRaises(IntencionRecuperadaError) as ctx:
            self.pendiente()
        self.assertEqual(ctx.exception.estado, oc.ESTADO_CONFIRMADA)
        self.assertEqual(self.contar_resumenes(), 1)

    def test_35_intencion_revertida_recuperada_no_se_repite(self):
        parche = self.fallar_confirmacion()
        with self.assertRaises(RuntimeError):
            self.pendiente()
        parche.stop()
        with self.assertRaises(IntencionRecuperadaError) as ctx:
            self.pendiente()
        self.assertEqual(ctx.exception.estado, oc.ESTADO_REVERTIDA)
        self.assertEqual(self.contar_resumenes(), 0)


class AyudasP(BaseP):
    def externo(self, *sentencias):
        conn = sqlite3.connect(self.entorno.ruta, timeout=0.2)
        try:
            for sql, *parametros in sentencias:
                conn.execute(sql, parametros[0] if parametros else ())
            conn.commit()
        finally:
            conn.close()

    def consulta(self, sql, parametros=()):
        conn = sqlite3.connect(self.entorno.ruta, timeout=0.2)
        try:
            return conn.execute(sql, parametros).fetchall()
        finally:
            conn.close()

    def generar_origen(self, renovaciones=False):
        """Genera y confirma una generación; deja un operacion_id nuevo en self.oid."""
        origen = self.oid
        if renovaciones:
            ResumenService.generar_desde_renovaciones(
                [1, 2, 3], fecha=REFERENCIA, persistencia=self.pers(origen))
        else:
            self.pendiente()
        self.oid = oc.generar_operacion_id()
        return origen

    def compensar(self, resumen_id, origen, operacion_id=None):
        operacion_id = operacion_id or oc.generar_operacion_id()
        return ResumenService.eliminar_generacion(
            resumen_id, persistencia=self.pers(operacion_id, origen_operacion_id=origen))

    def compensaciones_confirmadas(self):
        return self.consulta(
            "SELECT COUNT(*) FROM operaciones_comerciales WHERE tipo=? AND estado='CONFIRMADA'",
            (oc.TIPO_RESUMEN_COMPENSACION,),
        )[0][0]


class TransaccionT1Test(AyudasP):
    def lecturas_de(self, indice):
        return [(tabla, activa) for tabla, activa, i in self.entorno.lecturas if i == indice]

    def test_36_elegibilidad_y_consultas_comerciales_dentro_de_t1(self):
        elegibilidad = []
        original = oc.verificar_elegibilidad_ejecucion

        def espia(conn, *args, **kwargs):
            elegibilidad.append(conn.in_transaction)
            return original(conn, *args, **kwargs)

        parche = patch.object(resumen_mod._oc, "verificar_elegibilidad_ejecucion", espia)
        parche.start()
        self.addCleanup(parche.stop)
        origen = self.generar_origen(renovaciones=True)
        indices = {}
        for nombre, operacion in (
            ("pendiente", lambda: self.pendiente(cliente=3)),
            ("renovaciones", lambda: ResumenService.generar_desde_renovaciones(
                [1], fecha=REFERENCIA, persistencia=self.pers(oc.generar_operacion_id()))),
            ("compensacion", lambda: self.compensar(1, origen)),
        ):
            indices[nombre] = len(self.entorno.conexiones)
            operacion()
        self.assertEqual(elegibilidad, [True] * 4)
        pendiente = self.lecturas_de(indices["pendiente"])
        self.assertTrue(pendiente)
        self.assertTrue(all(activa for _, activa in pendiente))
        compensacion = self.lecturas_de(indices["compensacion"])
        self.assertIn(("resumenes", True), compensacion)
        self.assertTrue(all(activa for _, activa in compensacion))
        # Selección y numeración de la generación original, también bajo T1.
        generacion = self.lecturas_de(0)
        for tabla in ("servicio_renovaciones", "resumenes"):
            self.assertIn((tabla, True), generacion)
        self.assertTrue(all(activa for _, activa in generacion))

    def test_37_resultado_vacio_usa_una_sola_transaccion_t1(self):
        self.assertIsNone(self.pendiente(cliente=3))
        colapsado = [e for i, e in enumerate(self.entorno.log)
                     if i == 0 or e != self.entorno.log[i - 1]]
        self.assertEqual(
            colapsado,
            [(INS, "operaciones_comerciales"), "commit", "begin",
             (UPD, "operaciones_comerciales"), "commit"],
        )
        self.assertEqual(self.entorno.conexiones[0].commits, 2)
        self.assertEqual(self.entorno.operacion(self.oid).estado, oc.ESTADO_CONFIRMADA)
        self.assertEqual(self.entorno.operacion(self.oid).confirmados, [])

    def test_38_fallo_de_begin_immediate_no_escribe_ni_registra_reversion(self):
        habilitaciones = self.capturar_habilitacion()
        self.entorno.begin_modo = "falla"
        with self.assertRaises(ErrorTransaccionalResumen) as ctx:
            self.pendiente()
        error = ctx.exception
        self.assertEqual((error.fase, error.operacion_id), ("inicio_t1", self.oid))
        self.assertEqual(error.estado_confirmacion, base.EstadoConfirmacion.NO_INICIADA)
        self.assertEqual(self.contar_resumenes(), 0)
        self.assertEqual(self.entorno.operacion(self.oid).estado, oc.ESTADO_INTENCION)
        self.assertEqual(self.entorno.log, [(INS, "operaciones_comerciales"), "commit", "begin"])
        self.assertEqual(len(self.entorno.conexiones), 1)
        self.assertEqual(self.bloqueo().fase, "inicio_t1")
        self.assertEqual(habilitaciones[0].estado, oc.HABILITACION_INVALIDADA)
        with self.assertRaises(ResumenesBloqueadosError):
            self.pendiente()
        self.assertEqual(self.entorno.log.count("begin"), 1)


class CompensacionEndurecidaTest(AyudasP):
    def test_39_compensacion_persistente_sin_origen_rechazada(self):
        self.generar_origen()
        conexiones, operaciones = len(self.entorno.conexiones), self.contar_operaciones()
        with self.assertRaises(OrigenCompensacionError):
            ResumenService.eliminar_generacion(1, persistencia=self.pers())
        self.assertEqual(len(self.entorno.conexiones), conexiones)
        self.assertEqual(self.contar_operaciones(), operaciones)
        self.assertEqual(self.contar_resumenes(), 1)
        self.assertIsNone(self.bloqueo())

    def test_40_origen_inexistente_o_invalido(self):
        origen = self.generar_origen()
        revertida = oc.generar_operacion_id()
        parche = self.fallar_confirmacion()
        with self.assertRaises(RuntimeError):
            ResumenService.generar_pendiente_cliente(
                2, fecha=REFERENCIA, persistencia=self.pers(revertida))
        parche.stop()
        pendiente = oc.generar_operacion_id()
        conn = sqlite3.connect(self.entorno.ruta)
        try:
            oc.registrar_intencion(
                conn, operacion_id=pendiente, tipo=oc.TIPO_RESUMEN_PENDIENTE,
                parametros={"cliente_id": 2, "fecha_emision": "2025-03-15"})
            conn.commit()
        finally:
            conn.close()
        self.compensar(1, origen)
        compensacion = self.consulta(
            "SELECT operacion_id FROM operaciones_comerciales WHERE tipo=?",
            (oc.TIPO_RESUMEN_COMPENSACION,))[0][0]
        casos = {
            "inexistente": (oc.generar_operacion_id(), 1),
            "revertida": (revertida, 1),
            "intencion_pendiente": (pendiente, 1),
            "tipo_compensacion": (compensacion, 1),
            "no_contiene_el_resumen": (origen, 2),
        }
        for nombre, (origen_invalido, resumen_id) in casos.items():
            with self.subTest(nombre):
                antes = self.contar_operaciones()
                with self.assertRaises(OrigenCompensacionError):
                    self.compensar(resumen_id, origen_invalido)
                self.assertEqual(self.contar_operaciones(), antes)
                self.assertIsNone(self.bloqueo())

    def test_41_origen_se_verifica_de_nuevo_en_t1(self):
        origen = self.generar_origen()
        llamadas = []
        original = resumen_mod._validar_origen_compensacion

        def espia(conn, protocolo):
            llamadas.append(conn.in_transaction)
            return original(conn, protocolo)

        parche = patch.object(resumen_mod, "_validar_origen_compensacion", espia)
        parche.start()
        self.addCleanup(parche.stop)
        self.compensar(1, origen)
        self.assertEqual(llamadas, [False, True])
        # El origen cambia después de confirmar T0: solo la verificación de T1 puede detectarlo.
        origen = self.generar_origen()
        resumen_id = self.entorno.operacion(origen).confirmados[0]
        compensacion = self.oid
        self.entorno.tras_commit[(len(self.entorno.conexiones), 1)] = lambda: self.externo((
            "UPDATE operaciones_comerciales SET confirmados_json='[99]' WHERE operacion_id=?",
            (origen,)))
        with self.assertRaises(OrigenCompensacionError):
            self.compensar(resumen_id, origen, compensacion)
        fila = self.entorno.operacion(compensacion)
        self.assertEqual(fila.estado, oc.ESTADO_REVERTIDA)
        self.assertEqual(self.contar_resumenes(), 1)
        self.assertEqual(llamadas[-2:], [False, True])

    def test_42_segunda_compensacion_del_mismo_origen_y_resumen_rechazada(self):
        origen = self.generar_origen()
        primera = oc.generar_operacion_id()
        self.compensar(1, origen, primera)
        antes = self.entorno.operacion(primera)
        segunda = oc.generar_operacion_id()
        with self.assertRaisesRegex(OrigenCompensacionError, "ya fue compensado"):
            self.compensar(1, origen, segunda)
        self.assertEqual(self.entorno.operacion(primera), antes)
        self.assertEqual(self.entorno.operacion(segunda).estado, oc.ESTADO_REVERTIDA)
        self.assertEqual(self.compensaciones_confirmadas(), 1)

    def test_43_compensaciones_independientes_de_dos_resumenes_de_un_origen(self):
        origen = self.generar_origen(renovaciones=True)
        evidencia = self.entorno.operacion(origen)
        self.compensar(1, origen)
        self.compensar(2, origen)
        self.assertEqual(self.compensaciones_confirmadas(), 2)
        self.assertEqual(self.contar_resumenes(), 0)
        self.assertEqual(self.entorno.operacion(origen), evidencia)
        self.assertIsNone(self.bloqueo())

    def test_44_compensacion_previa_pendiente_no_se_duplica(self):
        origen = self.generar_origen()
        pendiente = oc.generar_operacion_id()
        conn = sqlite3.connect(self.entorno.ruta)
        try:
            oc.registrar_intencion(
                conn, operacion_id=pendiente, tipo=oc.TIPO_RESUMEN_COMPENSACION,
                parametros={"resumen_id": 1}, origen_operacion_id=origen)
            conn.commit()
        finally:
            conn.close()
        nueva = oc.generar_operacion_id()
        with self.assertRaisesRegex(OrigenCompensacionError, "pendiente"):
            self.compensar(1, origen, nueva)
        self.assertEqual(self.entorno.operacion(pendiente).estado, oc.ESTADO_INTENCION)
        self.assertEqual(self.entorno.operacion(nueva).estado, oc.ESTADO_REVERTIDA)
        self.assertEqual(self.contar_resumenes(), 1)
        self.assertEqual(self.compensaciones_confirmadas(), 0)

    def test_45_resumen_inexistente_rechazado(self):
        origen = self.generar_origen(renovaciones=True)
        self.externo(
            ("DELETE FROM resumen_conceptos WHERE resumen_id=2",),
            ("UPDATE servicio_renovaciones SET resumen_id=NULL WHERE resumen_id=2",),
            ("DELETE FROM resumenes WHERE id=2",),
        )
        nueva = oc.generar_operacion_id()
        with self.assertRaisesRegex(OrigenCompensacionError, "no existe"):
            self.compensar(2, origen, nueva)
        self.assertEqual(self.entorno.operacion(nueva).estado, oc.ESTADO_REVERTIDA)
        self.assertEqual(self.compensaciones_confirmadas(), 0)
        self.assertEqual(self.contar_resumenes(), 1)

    def test_46_evidencia_comercial_contradictoria_rechazada(self):
        origen = self.generar_origen()
        for columna, valor in (
            ("numero", 99), ("total", 31.0), ("cliente_id", 2), ("fecha", "2025-03-16"),
        ):
            with self.subTest(columna):
                original = self.consulta(f"SELECT {columna} FROM resumenes WHERE id=1")[0][0]
                self.externo((f"UPDATE resumenes SET {columna}=? WHERE id=1", (valor,)))
                with self.assertRaisesRegex(OrigenCompensacionError, "contradice"):
                    self.compensar(1, origen)
                self.externo((f"UPDATE resumenes SET {columna}=? WHERE id=1", (original,)))
                self.assertEqual(self.contar_resumenes(), 1)
                self.assertEqual(self.entorno.contar("resumen_conceptos"), 2)
        self.assertEqual(self.compensaciones_confirmadas(), 0)
        self.assertIsNone(self.bloqueo())

    def test_47_eliminacion_con_rowcount_inesperado_revierte(self):
        origen = self.generar_origen(renovaciones=True)
        vinculos = self.consulta("SELECT resumen_id FROM servicio_renovaciones ORDER BY id")
        self.externo((
            "CREATE TRIGGER ignora_baja BEFORE DELETE ON resumenes "
            "BEGIN SELECT RAISE(IGNORE); END",))
        nueva = oc.generar_operacion_id()
        with self.assertRaisesRegex(OrigenCompensacionError, "exactamente"):
            self.compensar(1, origen, nueva)
        self.assertEqual(self.contar_resumenes(), 2)
        self.assertEqual(self.entorno.contar("resumen_conceptos"), 3)
        self.assertEqual(
            self.consulta("SELECT resumen_id FROM servicio_renovaciones ORDER BY id"), vinculos)
        self.assertEqual(self.entorno.operacion(nueva).estado, oc.ESTADO_REVERTIDA)
        self.assertEqual(self.compensaciones_confirmadas(), 0)


class ReversionPersistenteTest(AyudasP):
    def test_48_commit_de_reversion_efectivo_seguido_de_excepcion(self):
        self.fallar_confirmacion()
        self.entorno.commit_n[(1, 1)] = "efectivo"
        with self.assertRaises(ErrorTransaccionalResumen) as ctx:
            self.pendiente()
        error = ctx.exception
        self.assertEqual((error.fase, error.operacion_id), ("reversion_incierta", self.oid))
        self.assertEqual(error.estado_confirmacion, base.EstadoConfirmacion.REVERTIDA)
        self.assertEqual(error.estado_rollback, base.EstadoRollback.CONFIRMADO)
        self.assertEqual(self.contar_resumenes(), 0)
        self.assertEqual(self.entorno.operacion(self.oid).estado, oc.ESTADO_REVERTIDA)
        self.assertEqual(self.entorno.conexiones[1].commits, 1)
        self.assertEqual(self.entorno.conexiones[1].rollbacks, 0)
        self.assertEqual(self.bloqueo().fase, "reversion_incierta")
        self.assertEqual(len(self.entorno.conexiones), 2)

    def test_49_commit_de_reversion_no_efectivo_seguido_de_excepcion(self):
        self.fallar_confirmacion()
        self.entorno.commit_n[(1, 1)] = "antes"
        with self.assertRaises(ErrorTransaccionalResumen) as ctx:
            self.pendiente()
        error = ctx.exception
        self.assertEqual(error.fase, "reversion_incierta")
        self.assertEqual(error.estado_rollback, base.EstadoRollback.CONFIRMADO)
        self.assertEqual(self.entorno.operacion(self.oid).estado, oc.ESTADO_INTENCION)
        self.assertIsNotNone(self.bloqueo())
        # Un commit incierto no se resuelve con un rollback posterior ni con otro intento.
        self.assertEqual(self.entorno.conexiones[1].rollbacks, 0)
        self.assertEqual(len(self.entorno.conexiones), 2)
        with self.assertRaises(ResumenesBloqueadosError):
            self.pendiente()
        self.assertEqual(len(self.entorno.conexiones), 2)

    def test_50_fallo_de_cierre_despues_de_confirmar_reversion(self):
        self.fallar_confirmacion()
        self.entorno.fallar("close", "falla", offset=1)
        with self.assertRaises(ErrorTransaccionalResumen) as ctx:
            self.pendiente()
        error = ctx.exception
        self.assertEqual(error.fase, "reversion_recursos")
        self.assertEqual(error.estado_rollback, base.EstadoRollback.CONFIRMADO)
        self.assertEqual(self.entorno.operacion(self.oid).estado, oc.ESTADO_REVERTIDA)
        self.assertEqual(self.entorno.conexiones[1].commits, 1)
        self.assertEqual(len(self.entorno.conexiones), 2)
        self.assertEqual(self.bloqueo().fase, "reversion_recursos")

    def test_51_habilitacion_consumida_no_permite_registrar_la_reversion(self):
        habilitaciones = self.capturar_habilitacion()

        def consumir(conn, operacion_id, **kwargs):
            kwargs["habilitacion"]._pasar(
                (oc.HABILITACION_VIGENTE,), oc.HABILITACION_CONSUMIDA)
            raise RuntimeError("confirmacion ficticia")

        parche = patch.object(resumen_mod._oc, "confirmar_operacion", side_effect=consumir)
        parche.start()
        self.addCleanup(parche.stop)
        with self.assertRaises(ErrorTransaccionalResumen) as ctx:
            self.pendiente()
        self.assertEqual(ctx.exception.fase, "intencion")
        self.assertEqual(self.entorno.operacion(self.oid).estado, oc.ESTADO_INTENCION)
        self.assertNotIn((UPD, "operaciones_comerciales"), self.entorno.log)
        self.assertEqual(len(habilitaciones), 1)
        self.assertEqual(habilitaciones[0].estado, oc.HABILITACION_INVALIDADA)
        self.assertIsNotNone(self.bloqueo())

    def test_52_reversion_registrada_una_sola_vez(self):
        original = oc.registrar_rollback_verificado
        llamadas = []

        def espia(*args, **kwargs):
            llamadas.append(1)
            return original(*args, **kwargs)

        parche = patch.object(resumen_mod._oc, "registrar_rollback_verificado", espia)
        parche.start()
        self.addCleanup(parche.stop)
        self.entorno.commit_n[(1, 1)] = "antes"
        self.fallar_confirmacion()
        with self.assertRaises(ErrorTransaccionalResumen):
            self.pendiente()
        self.assertEqual(len(llamadas), 1)


class InterrupcionesTest(AyudasP):
    def verificar(self, habilitaciones, estado, fase):
        self.assertEqual(self.entorno.operacion(self.oid).estado, estado)
        self.assertEqual(self.bloqueo().fase, fase)
        self.assertEqual(self.contar_resumenes(), 0)
        self.assertEqual(habilitaciones[0].estado, oc.HABILITACION_INVALIDADA)

    def test_53_base_exception_despues_de_t0_y_antes_de_t1(self):
        habilitaciones = self.capturar_habilitacion()
        self.entorno.cursor_base_tras_commit = True
        with self.assertRaises(KeyboardInterrupt):
            self.pendiente()
        self.verificar(habilitaciones, oc.ESTADO_INTENCION, "inicio_t1")
        self.assertNotIn("begin", self.entorno.log)
        self.assertEqual(len(self.entorno.conexiones), 1)

    def test_54_base_exception_durante_begin_immediate(self):
        habilitaciones = self.capturar_habilitacion()
        self.entorno.begin_modo = "base"
        with self.assertRaises(KeyboardInterrupt):
            self.pendiente()
        self.verificar(habilitaciones, oc.ESTADO_INTENCION, "inicio_t1")
        self.assertEqual(self.entorno.log, [(INS, "operaciones_comerciales"), "commit", "begin"])

    def test_55_base_exception_durante_la_elegibilidad(self):
        habilitaciones = self.capturar_habilitacion()
        parche = patch.object(
            resumen_mod._oc, "verificar_elegibilidad_ejecucion", side_effect=KeyboardInterrupt)
        parche.start()
        self.addCleanup(parche.stop)
        with self.assertRaises(KeyboardInterrupt):
            self.pendiente()
        self.verificar(habilitaciones, oc.ESTADO_INTENCION, "intencion")
        self.assertEqual(len(self.entorno.conexiones), 1)
        self.assertEqual(self.entorno.conexiones[0].rollbacks, 1)

    def test_56_base_exception_despues_de_confirmar_y_antes_del_commit_comercial(self):
        habilitaciones = self.capturar_habilitacion()
        original = oc.confirmar_operacion

        def confirmar_e_interrumpir(*args, **kwargs):
            original(*args, **kwargs)
            raise KeyboardInterrupt

        parche = patch.object(resumen_mod._oc, "confirmar_operacion", confirmar_e_interrumpir)
        parche.start()
        self.addCleanup(parche.stop)
        with self.assertRaises(KeyboardInterrupt):
            self.pendiente()
        self.verificar(habilitaciones, oc.ESTADO_INTENCION, "intencion")
        self.assertEqual(self.entorno.conexiones[0].commits, 1)

    def test_57_base_exception_durante_el_registro_de_reversion(self):
        habilitaciones = self.capturar_habilitacion()
        self.fallar_confirmacion()
        self.entorno.commit_n[(1, 1)] = "base"
        with self.assertRaises(KeyboardInterrupt):
            self.pendiente()
        self.verificar(habilitaciones, oc.ESTADO_INTENCION, "reversion_incierta")
        self.assertEqual(len(self.entorno.conexiones), 2)
        self.assertEqual(self.entorno.conexiones[1].rollbacks, 0)

    def test_58_base_exception_durante_la_liberacion_de_recursos(self):
        habilitaciones = self.capturar_habilitacion()
        self.entorno.fallar("close", "base_una_vez")
        with self.assertRaises(KeyboardInterrupt) as ctx:
            self.pendiente()
        self.assertEqual(ctx.exception.resumen_ids_confirmados, (1,))
        operacion = self.entorno.operacion(self.oid)
        self.assertEqual((operacion.estado, operacion.confirmados), (oc.ESTADO_CONFIRMADA, [1]))
        self.assertEqual(self.bloqueo().fase, "liberacion")
        self.assertEqual(habilitaciones[0].estado, oc.HABILITACION_INVALIDADA)


class RutaHistoricaReforzadaTest(AyudasP):
    def test_59_fechas_invalidas_conservan_el_momento_de_validacion_historico(self):
        with self.assertRaises(ValueError):
            ResumenService.generar_pendiente_cliente(1, fecha="2025-99-99")
        self.assertEqual(self.entorno.conexiones, [])
        with self.assertRaises(AttributeError):
            ResumenService.generar_pendiente_cliente(1, fecha=5)
        self.assertEqual(len(self.entorno.conexiones), 1)
        self.assertEqual(self.contar_operaciones(), 0)
        self.assertIsNone(self.bloqueo())
        with self.assertRaises(AttributeError):
            ResumenService.generar_pendiente_cliente(1, fecha=5, persistencia=self.pers())
        self.assertEqual(len(self.entorno.conexiones), 1)

    def test_60_compensacion_historica_no_exige_origen_ni_usa_la_tabla(self):
        resumen = ResumenService.generar_pendiente_cliente(1, fecha=REFERENCIA)
        self.assertIsNone(ResumenService.eliminar_generacion(resumen.id))
        self.assertIsNone(ResumenService.eliminar_generacion(resumen.id))
        self.assertEqual(self.contar_resumenes(), 0)
        self.assertEqual(self.contar_operaciones(), 0)
        self.assertNotIn("begin", self.entorno.log)
        self.assertFalse(any(
            isinstance(e, tuple) and e[1] == "operaciones_comerciales" for e in self.entorno.log))

if __name__ == "__main__":
    unittest.main()
