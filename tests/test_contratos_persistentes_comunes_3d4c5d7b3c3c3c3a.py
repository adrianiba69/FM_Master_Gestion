"""Contratos persistentes comunes de ResumenService y ServicioService (SQLite ficticio temporal)."""

import ast
import inspect
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch

import services.operaciones_comerciales as oc
import services.resumen_service as rm
import services.servicio_service as sm
import tests.test_integracion_persistente_resumenes_3d4c5d7b3c3c3c1 as pr
import tests.test_integracion_persistente_servicios_3d4c5d7b3c3c3c2 as ps

RAIZ = Path(__file__).resolve().parent.parent
NOMBRES_COMUNES = (
    "PersistenciaOperacion", "PersistenciaNoDisponibleError", "IntencionRecuperadaError",
)
FIRMAS_SERVICIO = {
    "guardar": "(servicio)", "actualizar": "(servicio)", "eliminar": "(id_servicio)",
    "renovar_periodo": "(id_servicio)", "renovar_periodos": "(servicio_ids)",
}
FIRMAS_PERSISTENTES = {
    "guardar_persistente": "(servicio, persistencia)",
    "actualizar_persistente": "(servicio, persistencia)",
    "eliminar_persistente": "(id_servicio, persistencia)",
    "renovar_periodo_persistente": "(id_servicio, persistencia)",
    "renovar_periodos_persistente": "(servicio_ids, persistencia)",
}
FIRMAS_RESUMEN = {
    "generar_pendiente_cliente": "(cliente_id, fecha=None, *, persistencia=None)",
    "generar_desde_renovaciones": "(renovacion_ids, fecha=None, *, persistencia=None)",
    "eliminar_generacion": "(resumen_id, *, persistencia=None)",
}


def importaciones(archivo):
    arbol = ast.parse((RAIZ / "services" / archivo).read_text(encoding="utf-8"))
    modulos = set()
    for nodo in ast.walk(arbol):
        if isinstance(nodo, ast.Import):
            modulos.update(a.name for a in nodo.names)
        elif isinstance(nodo, ast.ImportFrom):
            base = nodo.module or ""
            modulos.add(base)
            modulos.update(f"{base}.{a.name}" for a in nodo.names)
    return modulos


class ContratosComunesTest(unittest.TestCase):
    def test_01_identidad_comun_de_los_contratos(self):
        for nombre in NOMBRES_COMUNES + ("OrigenCompensacionError",):
            comun = getattr(oc, nombre)
            self.assertIs(getattr(rm, nombre), comun, nombre)
            if nombre != "OrigenCompensacionError":
                self.assertIs(getattr(sm, nombre), comun, nombre)

    def test_02_construcciones_previamente_aprobadas(self):
        oid, otro = oc.generar_operacion_id(), oc.generar_operacion_id()
        for modulo in (rm, sm):
            P = modulo.PersistenciaOperacion
            self.assertEqual(P(oid), P(operacion_id=oid))
            self.assertEqual(P(oid, {"a": 1}).contexto, {"a": 1})
            self.assertIsNone(P(oid).origen_operacion_id)
            self.assertEqual(P(oid, None, otro).origen_operacion_id, otro)
            self.assertEqual(
                [c.name for c in __import__("dataclasses").fields(P)],
                ["operacion_id", "contexto", "origen_operacion_id"])
            with self.assertRaises(Exception):
                P("no-uuid")
            with self.assertRaises(Exception):
                P(oid, origen_operacion_id="no-uuid")
            with self.assertRaises(Exception):
                P(oid, contexto={1, 2})
            with self.assertRaises(Exception):
                P(oid).operacion_id = otro

    def test_03_nombres_importables_desde_los_modulos_originales(self):
        for modulo in (rm, sm):
            for nombre in NOMBRES_COMUNES:
                self.assertTrue(hasattr(modulo, nombre), (modulo.__name__, nombre))
        self.assertTrue(hasattr(rm, "OrigenCompensacionError"))
        for nombre in ("ErrorTransaccionalResumen", "ResumenInciertoError",
                       "ResumenesBloqueadosError", "ResumenConcurrenteError"):
            self.assertTrue(hasattr(rm, nombre), nombre)
        for nombre in ("ErrorTransaccionalServicio", "ErrorTransaccionalRenovacion",
                       "ServicioInexistenteError", "ServicioRowcountInesperadoError"):
            self.assertTrue(hasattr(sm, nombre), nombre)

    def test_04_excepciones_jerarquia_mensajes_y_atributos(self):
        self.assertTrue(issubclass(oc.PersistenciaNoDisponibleError, RuntimeError))
        self.assertTrue(issubclass(oc.IntencionRecuperadaError, RuntimeError))
        self.assertTrue(issubclass(oc.OrigenCompensacionError, ValueError))
        self.assertFalse(issubclass(oc.IntencionRecuperadaError, oc.OperacionesComercialesError))
        operacion = oc.OperacionComercial.__new__(oc.OperacionComercial)
        for atributo, valor in (("operacion_id", "a" * 32), ("estado", oc.ESTADO_INTENCION)):
            object.__setattr__(operacion, atributo, valor)
        error = oc.IntencionRecuperadaError(operacion)
        self.assertEqual(
            str(error), f"La operación {'a' * 32} ya existe (INTENCION); no se ejecutó.")
        self.assertIs(error.operacion, operacion)
        self.assertEqual(error.estado, oc.ESTADO_INTENCION)

    def test_07_sin_dependencias_circulares(self):
        comun = importaciones("operaciones_comerciales.py")
        self.assertFalse({m for m in comun if m.startswith("services.") and
                          m != "services.operaciones_comerciales"}, comun)
        self.assertFalse({m for m in comun if "resumen_service" in m or "servicio_service" in m})
        servicio = importaciones("servicio_service.py")
        self.assertFalse({m for m in servicio if "resumen_service" in m})
        self.assertIn("services.operaciones_comerciales", servicio)
        self.assertIn("services.operaciones_comerciales", importaciones("resumen_service.py"))

    def test_12_firmas_historicas_de_servicio_y_resumen(self):
        for nombre, firma in FIRMAS_SERVICIO.items():
            self.assertEqual(str(inspect.signature(getattr(sm.ServicioService, nombre))), firma)
            self.assertNotIn("persistencia", firma)
        for nombre, firma in FIRMAS_RESUMEN.items():
            self.assertEqual(str(inspect.signature(getattr(rm.ResumenService, nombre))), firma)

    def test_13_entradas_persistentes_aprobadas(self):
        for nombre, firma in FIRMAS_PERSISTENTES.items():
            self.assertEqual(str(inspect.signature(getattr(sm.ServicioService, nombre))), firma)
        for nombre in FIRMAS_PERSISTENTES:
            with self.assertRaises(TypeError):
                getattr(sm.ServicioService, nombre)(*(None, None))

    def test_14_sin_activacion_automatica(self):
        texto = (RAIZ / "main.py").read_text(encoding="utf-8")
        self.assertIn("ACTUALIZACION_ESTADOS_HABILITADA = False", texto)
        for archivo in ("servicio_service.py", "resumen_service.py"):
            fuente = (RAIZ / "services" / archivo).read_text(encoding="utf-8")
            self.assertNotIn("crear_esquema_operaciones_comerciales", fuente, archivo)
            self.assertNotIn("CREATE TABLE", fuente.upper().replace("CREATE TABLE IF", "X"), archivo)


class HistoricoServiciosTest(ps.Base):
    def test_14b_rutas_historicas_de_servicios_no_consultan_operaciones(self):
        nuevo = sm.ServicioService.guardar(ps.serv())
        sm.ServicioService.actualizar(ps.serv(id=nuevo, importe=7.0))
        sm.ServicioService.renovar_periodo(1)
        sm.ServicioService.renovar_periodos([2])
        sm.ServicioService.eliminar(nuevo)
        self.assertEqual(self.entorno.contar("operaciones_comerciales"), 0)
        self.assertNotIn("begin", self.entorno.log)

    def test_05_origen_no_autorizado_rechazado_en_servicios_y_renovaciones(self):
        origen = oc.generar_operacion_id()
        persistencia = sm.PersistenciaOperacion(self.oid, None, origen)
        antes = self.snapshot()
        entradas = (
            lambda: sm.ServicioService.guardar_persistente(ps.serv(), persistencia),
            lambda: sm.ServicioService.actualizar_persistente(ps.serv(), persistencia),
            lambda: sm.ServicioService.eliminar_persistente(3, persistencia),
            lambda: sm.ServicioService.renovar_periodo_persistente(1, persistencia),
            lambda: sm.ServicioService.renovar_periodos_persistente([1, 2], persistencia),
        )
        for entrada in entradas:
            with self.assertRaisesRegex(ValueError, "solo corresponde a eliminar_generacion"):
                entrada()
        self.assertEqual(self.entorno.conexiones, [])
        self.assertEqual(self.entorno.contar("operaciones_comerciales"), 0)
        self.assertEqual(self.snapshot(), antes)
        self.assertIsNone(sm._obtener_bloqueo_escrituras_servicios())
        self.assertIsNone(sm._obtener_bloqueo_renovaciones())
        # Sin origen, la misma identidad sigue aceptada.
        self.assertIsInstance(
            sm.ServicioService.guardar_persistente(ps.serv(), self.pers()), int)

    def test_05b_servicios_siguen_rechazando_tipos_ajenos(self):
        with self.assertRaises(TypeError):
            sm.ServicioService.guardar_persistente(ps.serv(), object())


class CompensacionesComunesTest(pr.AyudasP):
    def test_06_origen_valido_se_conserva_en_la_compensacion(self):
        origen = self.generar_origen()
        compensacion = oc.generar_operacion_id()
        persistencia = rm.PersistenciaOperacion(compensacion, None, origen)
        self.assertIs(type(persistencia), sm.PersistenciaOperacion)
        rm.ResumenService.eliminar_generacion(1, persistencia=persistencia)
        fila = self.entorno.operacion(compensacion)
        self.assertEqual((fila.tipo, fila.estado), (oc.TIPO_RESUMEN_COMPENSACION,
                                                    oc.ESTADO_CONFIRMADA))
        self.assertEqual(fila.origen_operacion_id, origen)
        self.assertEqual(
            self.consulta("SELECT origen_operacion_id FROM operaciones_comerciales "
                          "WHERE operacion_id=?", (compensacion,)), [(origen,)])

    def test_06b_resumenes_rechaza_origen_fuera_de_compensacion(self):
        origen = oc.generar_operacion_id()
        with self.assertRaisesRegex(ValueError, "solo corresponde a eliminar_generacion"):
            rm.ResumenService.generar_pendiente_cliente(
                1, fecha=pr.REFERENCIA,
                persistencia=rm.PersistenciaOperacion(self.oid, None, origen))
        self.assertEqual(self.entorno.contar("operaciones_comerciales"), 0)

    def test_08_consulta_publica_de_operaciones_confirmadas(self):
        origen = self.generar_origen(renovaciones=True)
        self.compensar(1, origen)
        conn = sqlite3.connect(self.entorno.ruta, timeout=0.2)
        try:
            confirmadas = oc.listar_operaciones_por_estado(
                conn, estados=(oc.ESTADO_CONFIRMADA,), tipo=oc.TIPO_RESUMEN_COMPENSACION)
            todas = oc.listar_operaciones_por_estado(conn, estados=oc.ESTADOS_OPERACION)
            vacio = oc.listar_operaciones_por_estado(
                conn, estados=(oc.ESTADO_REVERTIDA,), tipo=oc.TIPO_RESUMEN_COMPENSACION)
            solo_tipo = oc.listar_operaciones_por_estado(
                conn, estados=(oc.ESTADO_CONFIRMADA,), tipo=oc.TIPO_RESUMEN_RENOVACIONES)
        finally:
            conn.close()
        self.assertIsInstance(confirmadas, tuple)
        self.assertEqual(len(confirmadas), 1)
        self.assertTrue(all(isinstance(o, oc.OperacionComercial) for o in confirmadas))
        self.assertEqual(confirmadas[0].origen_operacion_id, origen)
        self.assertEqual(confirmadas[0].estado, oc.ESTADO_CONFIRMADA)
        self.assertEqual([o.operacion_id for o in solo_tipo], [origen])
        self.assertEqual(vacio, ())
        self.assertGreaterEqual(len(todas), 2)
        conn = sqlite3.connect(self.entorno.ruta)
        try:
            for invalido in ("CONFIRMADA", (), ("NO_EXISTE",), None):
                with self.assertRaises(ValueError, msg=repr(invalido)):
                    oc.listar_operaciones_por_estado(conn, estados=invalido)
            with self.assertRaises(Exception):
                oc.listar_operaciones_por_estado(
                    conn, estados=(oc.ESTADO_CONFIRMADA,), tipo="TIPO_NO_PERMITIDO")
        finally:
            conn.close()

    def test_09_fila_persistida_invalida_no_se_omite_ni_se_repara(self):
        origen = self.generar_origen(renovaciones=True)
        self.compensar(1, origen)
        self.externo(("UPDATE operaciones_comerciales SET parametros_hash=? WHERE tipo=?",
                      ("0" * 64, oc.TIPO_RESUMEN_COMPENSACION)))
        antes = self.consulta("SELECT * FROM operaciones_comerciales ORDER BY id")
        conn = sqlite3.connect(self.entorno.ruta)
        try:
            with self.assertRaises(oc.OperacionPersistidaInvalidaError):
                oc.listar_operaciones_por_estado(
                    conn, estados=(oc.ESTADO_CONFIRMADA,), tipo=oc.TIPO_RESUMEN_COMPENSACION)
            # Las filas válidas de otro tipo siguen consultándose.
            self.assertEqual(len(oc.listar_operaciones_por_estado(
                conn, estados=(oc.ESTADO_CONFIRMADA,), tipo=oc.TIPO_RESUMEN_RENOVACIONES)), 1)
        finally:
            conn.close()
        with self.assertRaises(oc.OperacionPersistidaInvalidaError):
            self.compensar(2, origen)
        despues = self.consulta("SELECT * FROM operaciones_comerciales ORDER BY id")
        self.assertEqual(despues[:len(antes)], antes)

    def test_10_la_consulta_no_escribe_ni_cierra_conexiones_ajenas(self):
        origen = self.generar_origen()
        self.compensar(1, origen)
        escrituras = []
        permitidas = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION}

        def autorizador(accion, *args):
            if accion not in permitidas:
                escrituras.append(accion)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        conn = sqlite3.connect(self.entorno.ruta)
        try:
            cambios = conn.total_changes
            conn.set_authorizer(autorizador)
            oc.listar_operaciones_por_estado(conn, estados=oc.ESTADOS_OPERACION)
            conn.set_authorizer(None)
            self.assertEqual((escrituras, conn.total_changes, conn.in_transaction),
                             ([], cambios, False))
            conn.execute("SELECT 1")  # la conexión del llamador sigue abierta
        finally:
            conn.close()
        fuente = inspect.getsource(oc.listar_operaciones_por_estado)
        for palabra in (".commit(", ".rollback(", ".close(", "INSERT", "UPDATE", "DELETE"):
            self.assertNotIn(palabra, fuente)

    def test_11_protecciones_contra_compensaciones_repetidas(self):
        origen = self.generar_origen()
        primera = oc.generar_operacion_id()
        self.compensar(1, origen, primera)
        antes = self.entorno.operacion(primera)
        segunda = oc.generar_operacion_id()
        with self.assertRaisesRegex(rm.OrigenCompensacionError, "ya fue compensado"):
            self.compensar(1, origen, segunda)
        self.assertEqual(self.entorno.operacion(primera), antes)
        self.assertEqual(self.entorno.operacion(segunda).estado, oc.ESTADO_REVERTIDA)
        self.assertEqual(self.compensaciones_confirmadas(), 1)
        # Compensación pendiente del mismo resumen: no se inicia otra.
        origen2 = self.generar_origen(renovaciones=True)
        pendiente = oc.generar_operacion_id()
        with patch.object(rm, "_validar_compensacion_t1", side_effect=RuntimeError("t1")):
            with self.assertRaises(Exception):
                self.compensar(2, origen2, pendiente)
        self.assertEqual(self.entorno.operacion(pendiente).estado, oc.ESTADO_REVERTIDA)
        # La rama de lectura pública detecta una pendiente real.
        self.externo(("UPDATE operaciones_comerciales SET estado='INTENCION', "
                      "revertido_en=NULL, evidencia_rollback=NULL, estado_entrega='NO_APLICA' "
                      "WHERE operacion_id=?", (pendiente,)))
        with self.assertRaisesRegex(rm.OrigenCompensacionError, "pendiente"):
            self.compensar(2, origen2)


if __name__ == "__main__":
    unittest.main()
