import dataclasses
import importlib.util
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from services import operaciones_comerciales as oc

RUTA_MODULO = Path(oc.__file__)
TIPO = oc.TIPO_RENOVACION_LOTE
PARAMS = {"servicios": [3, 1, 2], "fecha": "2026-01-31", "importe": 10.5}


class ConexionContada(sqlite3.Connection):
    """Registra commit, rollback y close invocados desde Python."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.registro = []

    def commit(self):
        self.registro.append("commit")
        return super().commit()

    def rollback(self):
        self.registro.append("rollback")
        return super().rollback()

    def close(self):
        self.registro.append("close")
        return super().close()


class ConexionCommitEfectivoLuegoFalla(ConexionContada):
    def commit(self):
        super().commit()
        raise RuntimeError("fallo posterior al commit efectivo")


class ConexionCommitNoEfectivo(ConexionContada):
    def commit(self):
        self.registro.append("commit")
        raise RuntimeError("fallo antes del commit efectivo")


class BaseTest(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.ruta = str(Path(self._dir.name) / "ficticia.db")
        self._abiertas = []
        con = self.abrir()
        oc.crear_esquema_operaciones_comerciales(con)
        con.execute("CREATE TABLE negocio(id INTEGER PRIMARY KEY, dato TEXT)")
        con.execute("CREATE TABLE ajena(id INTEGER PRIMARY KEY, dato TEXT)")
        con.execute("INSERT INTO ajena(dato) VALUES ('x')")
        con.commit()
        self.con = con

    def abrir(self, fabrica=sqlite3.Connection, **kw):
        con = sqlite3.connect(self.ruta, factory=fabrica, **kw)
        self._abiertas.append(con)
        self.addCleanup(self._cerrar, con)
        return con

    @staticmethod
    def _cerrar(con):
        try:
            sqlite3.Connection.close(con)
        except sqlite3.Error:
            pass

    def intencion(self, con=None, op=None, **kw):
        con = con or self.con
        op = op or oc.generar_operacion_id()
        res = oc.registrar_intencion(con, operacion_id=op, tipo=TIPO, parametros=PARAMS, **kw)
        con.commit()
        return res

    def otra(self):
        return self.abrir()

    def confirmar(self, con, res, **kw):
        datos = dict(habilitacion=res.habilitacion, tipo=TIPO, parametros=PARAMS, resultado=1, confirmados=[1])
        datos.update(kw)
        return oc.confirmar_operacion(con, res.operacion.operacion_id, **datos)

    def revertir(self, con, res, **kw):
        datos = dict(habilitacion=res.habilitacion, tipo=TIPO, parametros=PARAMS)
        datos.update(kw)
        return oc.registrar_rollback_verificado(con, res.operacion.operacion_id, **datos)

    def hab_privada(self, operacion_id, parametros=PARAMS, tipo=TIPO):
        """Emite una habilitación por la vía interna para probar las defensas de la capa SQL."""
        return oc._emitir_habilitacion(operacion_id, tipo, 1, oc.representacion_canonica(parametros), None, None)

    def corromper(self, operacion_id, **columnas):
        con = self.otra()
        asignaciones = ", ".join(f"{c} = ?" for c in columnas)
        con.execute(f"UPDATE operaciones_comerciales SET {asignaciones} WHERE operacion_id = ?",
                    (*columnas.values(), operacion_id))
        con.commit()

    def filas(self, sql, con=None):
        return (con or self.otra()).execute(sql).fetchall()


class EsquemaTest(BaseTest):
    def test_importar_no_tiene_efectos(self):
        spec = importlib.util.spec_from_file_location("_oc_copia_importacion", RUTA_MODULO)
        modulo = importlib.util.module_from_spec(spec)
        with patch("sqlite3.connect", side_effect=AssertionError("conexión al importar")):
            spec.loader.exec_module(modulo)
        self.assertTrue(callable(modulo.crear_esquema_operaciones_comerciales))

    def test_crear_esquema_explicito_e_idempotente(self):
        con = self.abrir()
        oc.crear_esquema_operaciones_comerciales(con)
        columnas = {f[1] for f in con.execute("PRAGMA table_info(operaciones_comerciales)")}
        self.assertTrue({"operacion_id", "tipo", "version_formato", "parametros_hash", "estado",
                         "estado_entrega", "candidatos_json", "resultado_json", "confirmados_json"} <= columnas)
        indices = {f[1] for f in con.execute("PRAGMA index_list(operaciones_comerciales)")}
        self.assertIn("idx_operaciones_comerciales_estado", indices)

    def test_crear_esquema_en_transaccion_externa_con_rollback(self):
        ruta = str(Path(self._dir.name) / "otra.db")
        con = sqlite3.connect(ruta, factory=ConexionContada, isolation_level=None)
        self.addCleanup(self._cerrar, con)
        con.execute("BEGIN")
        oc.crear_esquema_operaciones_comerciales(con)
        self.assertTrue(con.in_transaction)
        self.assertEqual(con.registro, [])
        con.execute("ROLLBACK")
        self.assertEqual(con.execute("SELECT count(*) FROM sqlite_master").fetchone()[0], 0)

    def test_crear_esquema_en_transaccion_externa_con_commit_externo(self):
        ruta = str(Path(self._dir.name) / "otra2.db")
        con = sqlite3.connect(ruta, factory=ConexionContada, isolation_level=None)
        self.addCleanup(self._cerrar, con)
        con.execute("BEGIN")
        oc.crear_esquema_operaciones_comerciales(con)
        con.execute("COMMIT")
        lector = sqlite3.connect(ruta)
        self.addCleanup(lector.close)
        self.assertEqual(
            lector.execute("SELECT count(*) FROM sqlite_master WHERE name='operaciones_comerciales'").fetchone()[0], 1)

    def test_conserva_tablas_ajenas_y_pragmas(self):
        ruta = str(Path(self._dir.name) / "tercera.db")
        con = sqlite3.connect(ruta)
        self.addCleanup(con.close)
        con.execute("CREATE TABLE ajena(id INTEGER PRIMARY KEY, dato TEXT)")
        con.execute("INSERT INTO ajena(dato) VALUES ('a')")
        con.commit()
        antes = {r[0] for r in con.execute("SELECT name FROM sqlite_master")}
        pragmas = (con.execute("PRAGMA user_version").fetchone(), con.execute("PRAGMA application_id").fetchone())
        oc.crear_esquema_operaciones_comerciales(con)
        con.commit()
        despues = {r[0] for r in con.execute("SELECT name FROM sqlite_master")}
        self.assertTrue(antes <= despues)
        nuevos = {n for n in despues - antes if "operaciones_comerciales" not in n}
        self.assertEqual(nuevos, {"sqlite_sequence"})
        self.assertEqual(con.execute("SELECT dato FROM ajena").fetchall(), [("a",)])
        self.assertEqual(pragmas, (con.execute("PRAGMA user_version").fetchone(),
                                   con.execute("PRAGMA application_id").fetchone()))

    def test_restricciones_del_esquema(self):
        base = ("INSERT INTO operaciones_comerciales(operacion_id, tipo, version_formato, parametros_json, "
                "parametros_hash, creado_en{x}) VALUES (?, ?, ?, '{{}}', ?, 'ahora'{v})")
        valido = (oc.generar_operacion_id(), TIPO, 1, "a" * 64)
        self.con.execute(base.format(x="", v=""), valido)
        casos = [
            (oc.generar_operacion_id().upper(), TIPO, 1, "a" * 64),
            ("abc", TIPO, 1, "a" * 64),
            (oc.generar_operacion_id(), "OTRO", 1, "a" * 64),
            (oc.generar_operacion_id(), TIPO, 0, "a" * 64),
            (oc.generar_operacion_id(), TIPO, 1, "a" * 10),
            valido,
        ]
        for caso in casos:
            with self.subTest(caso=caso), self.assertRaises(sqlite3.IntegrityError):
                self.con.execute(base.format(x="", v=""), caso)
        with self.assertRaises(sqlite3.IntegrityError):
            self.con.execute(base.format(x=", estado", v=", 'INCIERTA'"), (oc.generar_operacion_id(), TIPO, 1, "a" * 64))
        with self.assertRaises(sqlite3.IntegrityError):
            self.con.execute(base.format(x=", estado, estado_entrega", v=", 'CONFIRMADA', 'PENDIENTE'"),
                             (oc.generar_operacion_id(), TIPO, 1, "a" * 64))


class IdentidadTest(unittest.TestCase):
    def test_generacion_y_validacion(self):
        a, b = oc.generar_operacion_id(), oc.generar_operacion_id()
        self.assertNotEqual(a, b)
        self.assertEqual(oc.validar_operacion_id(a), a)
        for malo in (a.upper(), a[:-1], str(__import__("uuid").UUID(a)), None, 5, a + "0", "g" * 32):
            with self.subTest(malo=malo), self.assertRaises(oc.IdentidadInvalidaError):
                oc.validar_operacion_id(malo)

    def test_validacion_de_tipo_y_version(self):
        for tipo in oc.TIPOS_OPERACION:
            self.assertEqual(oc.validar_tipo(tipo), tipo)
        for malo in ("x", None, "renovacion"):
            with self.assertRaises(oc.IdentidadInvalidaError):
                oc.validar_tipo(malo)
        for malo in (0, 2, True, "1", 1.0):
            with self.subTest(malo=malo), self.assertRaises(oc.IdentidadInvalidaError):
                oc.validar_version_formato(malo)
        self.assertEqual(oc.validar_version_formato(1), 1)

    def test_normalizacion_determinista(self):
        a = {"b": 1, "a": [1, 2], "c": {"y": None, "x": "é"}}
        b = {"c": {"x": "é", "y": None}, "a": [1, 2], "b": 1}
        self.assertEqual(oc.representacion_canonica(a), oc.representacion_canonica(b))
        self.assertEqual(oc.hash_parametros(a), oc.hash_parametros(b))
        self.assertRegex(oc.hash_parametros(a), r"^[0-9a-f]{64}$")
        self.assertEqual(oc.representacion_canonica((1, 2)), oc.representacion_canonica([1, 2]))

    def test_diferencias_significativas_se_preservan(self):
        h = oc.hash_parametros
        self.assertNotEqual(h([1, 2]), h([2, 1]))
        self.assertNotEqual(h(True), h(1))
        self.assertNotEqual(h(False), h(0))
        self.assertNotEqual(h(1), h(1.0))
        self.assertNotEqual(h("1"), h(1))
        self.assertNotEqual(h(None), h("null"))
        self.assertNotEqual(h({"a": 1}), h({"a": 2}))
        self.assertNotEqual(h("a "), h("a"))

    def test_valores_no_representables(self):
        import datetime
        import decimal
        for malo in (float("nan"), float("inf"), -float("inf"), datetime.date(2026, 1, 1),
                     decimal.Decimal("1"), b"x", {1, 2}, {1: "a"}, object(), "\ud800", [float("nan")]):
            with self.subTest(malo=repr(malo)), self.assertRaises(oc.ParametrosNoRepresentablesError):
                oc.representacion_canonica(malo)
        profundo = []
        actual = profundo
        for _ in range(100):
            nuevo = []
            actual.append(nuevo)
            actual = nuevo
        with self.assertRaises(oc.ParametrosNoRepresentablesError):
            oc.representacion_canonica(profundo)


class IntencionTest(BaseTest):
    def test_intencion_nueva_persiste_y_es_visible_desde_otra_conexion(self):
        res = self.intencion(candidatos=[10, 11])
        self.assertTrue(res.creada)
        self.assertFalse(res.recuperada)
        op = res.operacion
        self.assertEqual((op.estado, op.estado_entrega, op.tipo, op.version_formato),
                         (oc.ESTADO_INTENCION, oc.ENTREGA_NO_APLICA, TIPO, 1))
        leida = oc.consultar_operacion(self.otra(), op.operacion_id)
        self.assertEqual(leida, op)
        self.assertEqual(leida.parametros_hash, oc.hash_parametros(PARAMS))

    def test_intencion_existente_se_recupera_sin_modificarla(self):
        res = self.intencion(candidatos=[1])
        antes = self.filas("SELECT * FROM operaciones_comerciales")
        cambios = self.con.total_changes
        otra = oc.registrar_intencion(self.con, operacion_id=res.operacion.operacion_id, tipo=TIPO,
                                      parametros=dict(PARAMS), candidatos=[99])
        self.assertFalse(otra.creada)
        self.assertEqual(otra.operacion, res.operacion)
        self.assertEqual(self.con.total_changes, cambios)
        self.assertEqual(self.filas("SELECT * FROM operaciones_comerciales"), antes)

    def test_conflictos_de_uuid(self):
        res = self.intencion(origen_operacion_id=oc.generar_operacion_id())
        op = res.operacion
        casos = [
            dict(tipo=oc.TIPO_RENOVACION, parametros=PARAMS, origen_operacion_id=op.origen_operacion_id),
            dict(tipo=TIPO, parametros={**PARAMS, "importe": 10.6}, origen_operacion_id=op.origen_operacion_id),
            dict(tipo=TIPO, parametros={**PARAMS, "servicios": [1, 2, 3]}, origen_operacion_id=op.origen_operacion_id),
            dict(tipo=TIPO, parametros=PARAMS, origen_operacion_id=oc.generar_operacion_id()),
            dict(tipo=TIPO, parametros=PARAMS, origen_operacion_id=op.origen_operacion_id, contexto={"p": 1}),
        ]
        for caso in casos:
            with self.subTest(caso=caso), self.assertRaises(oc.OperacionConflictoError):
                oc.registrar_intencion(self.con, operacion_id=op.operacion_id, **caso)
        with self.assertRaises(oc.OperacionConflictoError):
            oc.verificar_coincidencia(dataclasses.replace(op, version_formato=2), tipo=TIPO, parametros=PARAMS,
                                      origen_operacion_id=op.origen_operacion_id)
        with self.assertRaises(oc.IdentidadInvalidaError):
            oc.registrar_intencion(self.con, operacion_id=op.operacion_id, tipo=TIPO, parametros=PARAMS,
                                   version_formato=2)
        self.assertEqual(self.filas("SELECT count(*) FROM operaciones_comerciales")[0][0], 1)

    def test_mismos_parametros_con_distinto_uuid_son_operaciones_distintas(self):
        a, b = self.intencion(), self.intencion()
        self.assertNotEqual(a.operacion.operacion_id, b.operacion.operacion_id)
        self.assertEqual(a.operacion.parametros_hash, b.operacion.parametros_hash)
        self.assertEqual(len(oc.listar_pendientes_verificacion(self.con)), 2)

    def test_origen_y_contexto_se_conservan(self):
        origen = oc.generar_operacion_id()
        res = oc.registrar_intencion(self.con, operacion_id=oc.generar_operacion_id(),
                                     tipo=oc.TIPO_RESUMEN_COMPENSACION, parametros={"resumen_id": 4},
                                     origen_operacion_id=origen, contexto={"periodo": "2026-01", "paso": 3},
                                     ahora="2026-02-01T00:00:00Z")
        self.con.commit()
        leida = oc.consultar_operacion(self.otra(), res.operacion.operacion_id)
        self.assertEqual((leida.origen_operacion_id, leida.contexto, leida.creado_en),
                         (origen, {"periodo": "2026-01", "paso": 3}, "2026-02-01T00:00:00Z"))

    def test_candidatos_no_aparecen_como_confirmados(self):
        res = self.intencion(candidatos=[10, 11])
        op = oc.consultar_operacion(self.otra(), res.operacion.operacion_id)
        self.assertEqual(op.candidatos, [10, 11])
        self.assertIsNone(op.confirmados)
        self.assertFalse(op.tiene_resultado)
        self.assertEqual(oc.listar_pendientes_entrega(self.con), ())

    def test_intencion_recuperada_no_es_elegible_automaticamente(self):
        # Adaptada: ya no existe autorizar_recuperada; la recuperada nunca es elegible.
        res = self.intencion()
        recuperada = oc.registrar_intencion(self.con, operacion_id=res.operacion.operacion_id, tipo=TIPO,
                                            parametros=PARAMS)
        kw = dict(tipo=TIPO, parametros=PARAMS)
        self.assertEqual(oc.verificar_elegibilidad_ejecucion(self.con, res, **kw).estado, oc.ESTADO_INTENCION)
        with self.assertRaises(oc.OperacionNoElegibleError):
            oc.verificar_elegibilidad_ejecucion(self.con, recuperada, **kw)
        with self.assertRaises(TypeError):
            oc.verificar_elegibilidad_ejecucion(self.con, recuperada, autorizar_recuperada=True, **kw)
        with self.assertRaises(oc.OperacionConflictoError):
            oc.verificar_elegibilidad_ejecucion(self.con, res, tipo=TIPO, parametros={"otro": 1})

    def test_elegibilidad_relee_estado_y_rechaza_no_intenciones(self):
        res = self.intencion()
        self.con.execute("INSERT INTO negocio(dato) VALUES ('x')")
        self.confirmar(self.con, res)
        self.con.commit()
        with self.assertRaises(oc.OperacionNoElegibleError):
            oc.verificar_elegibilidad_ejecucion(self.con, res, tipo=TIPO, parametros=PARAMS)
        rev = self.intencion()
        self.revertir(self.con, rev)
        with self.assertRaises(oc.OperacionNoElegibleError):
            oc.verificar_elegibilidad_ejecucion(self.con, rev, tipo=TIPO, parametros=PARAMS)
        with self.assertRaises(oc.OperacionNoEncontradaError):
            oc.verificar_elegibilidad_ejecucion(
                self.con, oc.ResultadoIntencion(dataclasses.replace(res.operacion, operacion_id=oc.generar_operacion_id()), True),
                tipo=TIPO, parametros=PARAMS)


class ConfirmacionTest(BaseTest):
    def escribir_negocio(self, con, dato="venta"):
        con.execute("INSERT INTO negocio(dato) VALUES (?)", (dato,))

    def test_confirmacion_atomica_con_escritura_comercial(self):
        res = self.intencion()
        op = res.operacion.operacion_id
        self.escribir_negocio(self.con)
        self.confirmar(self.con, res, resultado={"n": 1}, confirmados={"negocio_id": [1]})
        self.con.commit()
        lector = self.otra()
        self.assertEqual(lector.execute("SELECT count(*) FROM negocio").fetchone()[0], 1)
        leida = oc.consultar_operacion(lector, op)
        self.assertEqual((leida.estado, leida.estado_entrega), (oc.ESTADO_CONFIRMADA, oc.ENTREGA_PENDIENTE))
        self.assertEqual((leida.resultado, leida.confirmados), ({"n": 1}, {"negocio_id": [1]}))
        self.assertIsNotNone(leida.confirmado_en)

    def test_rollback_revierte_escritura_y_confirmacion(self):
        res = self.intencion()
        op = res.operacion.operacion_id
        self.escribir_negocio(self.con)
        self.confirmar(self.con, res)
        self.con.rollback()
        lector = self.otra()
        self.assertEqual(lector.execute("SELECT count(*) FROM negocio").fetchone()[0], 0)
        leida = oc.consultar_operacion(lector, op)
        self.assertEqual(leida.estado, oc.ESTADO_INTENCION)
        self.assertFalse(leida.tiene_resultado)
        self.assertIsNone(leida.confirmados)

    def test_fallo_del_registro_impide_confirmar_la_escritura(self):
        res = self.intencion()
        self.escribir_negocio(self.con)
        ajena = oc.generar_operacion_id()
        with self.assertRaises(oc.OperacionNoElegibleError):
            oc.confirmar_operacion(self.con, ajena, habilitacion=res.habilitacion, tipo=TIPO, parametros=PARAMS,
                                   resultado=1, confirmados=[1])
        self.con.rollback()
        self.assertEqual(self.otra().execute("SELECT count(*) FROM negocio").fetchone()[0], 0)

    def test_confirmacion_invalida_no_modifica_la_intencion(self):
        res = self.intencion()
        op = res.operacion.operacion_id
        self.escribir_negocio(self.con)
        for kw in (dict(resultado=float("nan"), confirmados=[1]), dict(resultado=1, confirmados=5),
                   dict(resultado=1, confirmados=None)):
            with self.subTest(kw=kw), self.assertRaises(oc.ParametrosNoRepresentablesError):
                self.confirmar(self.con, res, **kw)
        self.assertEqual(oc.consultar_operacion(self.con, op).estado, oc.ESTADO_INTENCION)
        self.assertEqual(res.habilitacion.estado, oc.HABILITACION_VIGENTE)
        self.con.rollback()

    def test_confirmacion_exige_transaccion_comercial_abierta(self):
        res = self.intencion()
        op = res.operacion.operacion_id
        self.assertFalse(self.con.in_transaction)
        with self.assertRaises(oc.TransaccionRequeridaError):
            self.confirmar(self.con, res)
        self.assertEqual(oc.consultar_operacion(self.otra(), op).estado, oc.ESTADO_INTENCION)

    def test_commit_efectivo_seguido_de_excepcion(self):
        con = self.abrir(ConexionCommitEfectivoLuegoFalla)
        res = self.intencion(con=self.con)
        op = res.operacion.operacion_id
        self.escribir_negocio(con)
        self.confirmar(con, res, resultado={"ok": True}, confirmados=[7])
        with self.assertRaises(RuntimeError):
            con.commit()
        leida = oc.consultar_operacion(self.otra(), op)
        self.assertEqual((leida.estado, leida.confirmados), (oc.ESTADO_CONFIRMADA, [7]))
        self.assertEqual(self.otra().execute("SELECT count(*) FROM negocio").fetchone()[0], 1)
        self.assertEqual([x.operacion_id for x in oc.listar_pendientes_entrega(self.otra())], [op])
        with self.assertRaises(sqlite3.IntegrityError):
            self.con.execute("UPDATE operaciones_comerciales SET estado='INCIERTA'")

    def test_commit_no_efectivo_seguido_de_excepcion(self):
        con = self.abrir(ConexionCommitNoEfectivo)
        res = self.intencion(con=self.con)
        op = res.operacion.operacion_id
        self.escribir_negocio(con)
        self.confirmar(con, res)
        with self.assertRaises(RuntimeError):
            con.commit()
        sqlite3.Connection.rollback(con)
        leida = oc.consultar_operacion(self.otra(), op)
        self.assertEqual(leida.estado, oc.ESTADO_INTENCION)
        self.assertEqual(self.otra().execute("SELECT count(*) FROM negocio").fetchone()[0], 0)
        # Un commit incierto no se reinterpreta como rollback confirmado: la habilitación sigue consumida.
        with self.assertRaises(oc.OperacionNoElegibleError):
            self.revertir(self.con, res)

    def test_resultado_none_confirmado_difiere_de_resultado_ausente(self):
        pendiente = self.intencion().operacion.operacion_id
        res = self.intencion()
        confirmada = res.operacion.operacion_id
        self.escribir_negocio(self.con)
        self.confirmar(self.con, res, resultado=None, confirmados=[])
        self.con.commit()
        lector = self.otra()
        a, b = oc.consultar_operacion(lector, pendiente), oc.consultar_operacion(lector, confirmada)
        self.assertFalse(a.tiene_resultado)
        self.assertIsNone(a.resultado)
        self.assertTrue(b.tiene_resultado)
        self.assertIsNone(b.resultado)
        crudo = dict(lector.execute("SELECT operacion_id, resultado_json FROM operaciones_comerciales").fetchall())
        self.assertIsNone(crudo[pendiente])
        self.assertEqual(crudo[confirmada], "null")

    def test_confirmacion_no_se_sobrescribe_ni_vuelve_a_intencion(self):
        # Adaptada: la segunda confirmación ya falla por habilitación consumida; la prueba de SQL directo
        # solo demuestra coherencia de fila (ver SqlDirectoVsFuncionesTest para las transiciones).
        res = self.intencion()
        op = res.operacion.operacion_id
        self.escribir_negocio(self.con)
        self.confirmar(self.con, res)
        self.con.commit()
        self.escribir_negocio(self.con)
        with self.assertRaises(oc.OperacionNoElegibleError):
            self.confirmar(self.con, res, resultado=2, confirmados=[2])
        self.con.rollback()
        self.assertEqual(oc.consultar_operacion(self.con, op).confirmados, [1])
        with self.assertRaises(sqlite3.IntegrityError):
            self.con.execute("UPDATE operaciones_comerciales SET estado='INTENCION', estado_entrega='NO_APLICA' "
                             "WHERE operacion_id=?", (op,))


class EntregaYTransicionesTest(BaseTest):
    def confirmada(self):
        res = self.intencion()
        self.con.execute("INSERT INTO negocio(dato) VALUES ('x')")
        self.confirmar(self.con, res, resultado={"r": 1}, confirmados=[1, 2])
        self.con.commit()
        return res.operacion.operacion_id

    def test_pendiente_de_entrega_recuperable_tras_reapertura(self):
        op = self.confirmada()
        self.con.close()
        nueva = self.abrir()
        pendientes = oc.listar_pendientes_entrega(nueva)
        self.assertEqual([p.operacion_id for p in pendientes], [op])
        self.assertEqual((pendientes[0].resultado, pendientes[0].confirmados), ({"r": 1}, [1, 2]))
        self.assertEqual(oc.listar_pendientes_verificacion(nueva), ())

    def test_intencion_pendiente_tras_reapertura(self):
        op = self.intencion(candidatos=[5]).operacion.operacion_id
        self.con.close()
        pendientes = oc.listar_pendientes_verificacion(self.abrir())
        self.assertEqual([p.operacion_id for p in pendientes], [op])
        self.assertEqual(pendientes[0].estado, oc.ESTADO_INTENCION)
        self.assertEqual(oc.listar_pendientes_verificacion(self.abrir(), tipo=oc.TIPO_RENOVACION), ())

    def test_entrega_no_altera_la_confirmacion(self):
        op = self.confirmada()
        antes = oc.consultar_operacion(self.con, op)
        despues = oc.registrar_entrega(self.con, op, ahora="2026-03-01T00:00:00Z")
        self.con.commit()
        self.assertEqual(despues.estado_entrega, oc.ENTREGA_ENTREGADA)
        self.assertEqual(dataclasses.replace(despues, estado_entrega=antes.estado_entrega, entregado_en=None), antes)
        leida = oc.consultar_operacion(self.otra(), op)
        self.assertEqual((leida.estado, leida.confirmados, leida.entregado_en),
                         (oc.ESTADO_CONFIRMADA, [1, 2], "2026-03-01T00:00:00Z"))
        self.assertEqual(oc.listar_pendientes_entrega(self.con), ())

    def test_transiciones_invalidas(self):
        # Adaptada: las funciones públicas exigen habilitación; se usan habilitaciones internas
        # para comprobar también el guard condicionado a INTENCION en la capa SQL.
        op = self.confirmada()
        oc.registrar_entrega(self.con, op)
        pendiente = self.intencion().operacion.operacion_id
        rev = self.intencion()
        self.revertir(self.con, rev)
        revertida = rev.operacion.operacion_id
        self.con.commit()
        rollback = oc.registrar_rollback_verificado
        casos = [
            lambda: oc.registrar_entrega(self.con, op),
            lambda: oc.registrar_entrega(self.con, pendiente),
            lambda: oc.registrar_entrega(self.con, revertida),
            lambda: rollback(self.con, op, habilitacion=self.hab_privada(op), tipo=TIPO, parametros=PARAMS),
            lambda: rollback(self.con, revertida, habilitacion=self.hab_privada(revertida), tipo=TIPO,
                             parametros=PARAMS),
        ]
        for caso in casos:
            with self.subTest(caso=caso), self.assertRaises(oc.TransicionInvalidaError):
                caso()
        self.con.execute("INSERT INTO negocio(dato) VALUES ('y')")
        with self.assertRaises(oc.TransicionInvalidaError):
            oc.confirmar_operacion(self.con, revertida, habilitacion=self.hab_privada(revertida), tipo=TIPO,
                                   parametros=PARAMS, resultado=1, confirmados=[1])
        self.con.rollback()
        with self.assertRaises(oc.OperacionNoEncontradaError):
            oc.registrar_entrega(self.con, oc.generar_operacion_id())
        self.assertEqual(oc.consultar_operacion(self.con, op).estado_entrega, oc.ENTREGA_ENTREGADA)

    def test_rollback_verificado_exige_evidencia_reconocida(self):
        res = self.intencion()
        op = res.operacion.operacion_id
        for malo in (None, "", "porque si", "rollback_confirmado"):
            with self.subTest(malo=malo), self.assertRaises(oc.IdentidadInvalidaError):
                self.revertir(self.con, res, evidencia=malo)
        self.assertEqual(oc.consultar_operacion(self.con, op).estado, oc.ESTADO_INTENCION)
        revertida = self.revertir(self.con, res, evidencia=oc.EVIDENCIA_ROLLBACK_CONFIRMADO)
        self.con.commit()
        leida = oc.consultar_operacion(self.otra(), op)
        self.assertEqual((leida.estado, leida.evidencia_rollback), (oc.ESTADO_REVERTIDA, oc.EVIDENCIA_ROLLBACK_CONFIRMADO))
        self.assertIsNotNone(revertida.revertido_en)
        self.assertEqual(res.habilitacion.estado, oc.HABILITACION_INVALIDADA)
        self.assertEqual(oc.listar_pendientes_verificacion(self.con), ())

    def test_matriz_de_transiciones_declarada(self):
        self.assertEqual(oc.TRANSICIONES_PERMITIDAS[(oc.ESTADO_INTENCION, oc.ENTREGA_NO_APLICA)],
                         ((oc.ESTADO_CONFIRMADA, oc.ENTREGA_PENDIENTE), (oc.ESTADO_REVERTIDA, oc.ENTREGA_NO_APLICA)))
        self.assertEqual(oc.TRANSICIONES_PERMITIDAS[(oc.ESTADO_REVERTIDA, oc.ENTREGA_NO_APLICA)], ())
        self.assertEqual(oc.TRANSICIONES_PERMITIDAS[(oc.ESTADO_CONFIRMADA, oc.ENTREGA_ENTREGADA)], ())


class ConexionAjenaTest(BaseTest):
    def test_primitivas_no_ejecutan_commit_rollback_ni_close(self):
        con = self.abrir(ConexionContada)
        op = oc.generar_operacion_id()
        res = oc.registrar_intencion(con, operacion_id=op, tipo=TIPO, parametros=PARAMS, candidatos=[1])
        oc.registrar_intencion(con, operacion_id=op, tipo=TIPO, parametros=PARAMS)
        oc.consultar_operacion(con, op)
        oc.verificar_coincidencia(res.operacion, tipo=TIPO, parametros=PARAMS)
        oc.verificar_elegibilidad_ejecucion(con, res, tipo=TIPO, parametros=PARAMS)
        con.execute("INSERT INTO negocio(dato) VALUES ('x')")
        self.confirmar(con, res)
        oc.registrar_entrega(con, op)
        otra = oc.registrar_intencion(con, operacion_id=oc.generar_operacion_id(), tipo=TIPO, parametros=PARAMS)
        self.revertir(con, otra)
        oc.listar_pendientes_verificacion(con)
        oc.listar_pendientes_entrega(con)
        oc.crear_esquema_operaciones_comerciales(con)
        self.assertEqual(con.registro, [])
        self.assertTrue(con.in_transaction)
        self.assertEqual(self.otra().execute("SELECT count(*) FROM operaciones_comerciales").fetchone()[0], 0)
        con.rollback()
        self.assertEqual(con.registro, ["rollback"])

    def test_consultas_y_verificaciones_no_escriben_ni_reintentan(self):
        op = self.intencion(candidatos=[1]).operacion.operacion_id
        antes = self.filas("SELECT * FROM operaciones_comerciales")
        cambios = self.con.total_changes
        res = oc.registrar_intencion(self.con, operacion_id=op, tipo=TIPO, parametros=PARAMS)
        oc.consultar_operacion(self.con, op)
        oc.listar_pendientes_verificacion(self.con)
        oc.listar_pendientes_entrega(self.con)
        with self.assertRaises(oc.OperacionNoElegibleError):
            oc.verificar_elegibilidad_ejecucion(self.con, res, tipo=TIPO, parametros=PARAMS)
        self.assertEqual(self.con.total_changes, cambios)
        self.assertFalse(self.con.in_transaction)
        self.assertEqual(self.filas("SELECT * FROM operaciones_comerciales"), antes)
        self.assertEqual(oc.consultar_operacion(self.con, op).estado, oc.ESTADO_INTENCION)

    def test_conexion_sigue_utilizable_y_abierta(self):
        con = self.abrir(ConexionContada)
        self.intencion(con=con)
        self.assertEqual(con.execute("SELECT count(*) FROM operaciones_comerciales").fetchone()[0], 1)
        self.assertNotIn("close", con.registro)


class HabilitacionTest(BaseTest):
    def test_confirmacion_sin_habilitacion(self):
        res = self.intencion()
        self.con.execute("INSERT INTO negocio(dato) VALUES ('x')")
        with self.assertRaises(oc.OperacionNoElegibleError):
            self.confirmar(self.con, res, habilitacion=None)
        with self.assertRaises(TypeError):
            oc.confirmar_operacion(self.con, res.operacion.operacion_id, tipo=TIPO, parametros=PARAMS,
                                   resultado=1, confirmados=[1])
        self.assertEqual(oc.consultar_operacion(self.con, res.operacion.operacion_id).estado, oc.ESTADO_INTENCION)
        self.con.rollback()

    def test_confirmacion_directa_de_intencion_recuperada(self):
        res = self.intencion()
        recuperada = oc.registrar_intencion(self.con, operacion_id=res.operacion.operacion_id, tipo=TIPO,
                                            parametros=PARAMS)
        self.assertIsNone(recuperada.habilitacion)
        self.con.execute("INSERT INTO negocio(dato) VALUES ('x')")
        with self.assertRaises(oc.OperacionNoElegibleError):
            self.confirmar(self.con, recuperada)
        with self.assertRaises(oc.OperacionNoElegibleError):
            oc.verificar_elegibilidad_ejecucion(self.con, recuperada, tipo=TIPO, parametros=PARAMS)
        self.assertEqual(res.habilitacion.estado, oc.HABILITACION_VIGENTE)
        self.con.rollback()

    def test_resultado_intencion_construido_manualmente(self):
        res = self.intencion()
        manual = oc.ResultadoIntencion(res.operacion, True)
        with self.assertRaises(oc.OperacionNoElegibleError):
            oc.verificar_elegibilidad_ejecucion(self.con, manual, tipo=TIPO, parametros=PARAMS)
        with self.assertRaises(TypeError):
            oc.ResultadoIntencion(res.operacion, True, habilitacion="vigente")
        with self.assertRaises(oc.OperacionNoElegibleError):
            oc.ResultadoIntencion(res.operacion, False, res.habilitacion)
        with self.assertRaises(TypeError):
            oc.HabilitacionEjecucion(object(), res.operacion.operacion_id, TIPO, 1, "{}", None, None)
        with self.assertRaises(TypeError):
            oc.HabilitacionEjecucion(None, res.operacion.operacion_id, TIPO, 1, "{}", None, None)

    def test_habilitacion_no_se_copia_ni_serializa(self):
        import copy
        import pickle
        hab = self.intencion().habilitacion
        for accion in (copy.copy, copy.deepcopy, pickle.dumps):
            with self.subTest(accion=accion), self.assertRaises(TypeError):
                accion(hab)

    def test_habilitacion_de_otra_operacion(self):
        a, b = self.intencion(), self.intencion()
        self.con.execute("INSERT INTO negocio(dato) VALUES ('x')")
        with self.assertRaises(oc.OperacionNoElegibleError):
            oc.confirmar_operacion(self.con, b.operacion.operacion_id, habilitacion=a.habilitacion, tipo=TIPO,
                                   parametros=PARAMS, resultado=1, confirmados=[1])
        mezcla = oc.ResultadoIntencion(b.operacion, True, a.habilitacion)
        with self.assertRaises(oc.OperacionNoElegibleError):
            oc.verificar_elegibilidad_ejecucion(self.con, mezcla, tipo=TIPO, parametros=PARAMS)
        self.assertEqual((a.habilitacion.estado, b.habilitacion.estado),
                         (oc.HABILITACION_VIGENTE, oc.HABILITACION_VIGENTE))
        self.con.rollback()

    def test_habilitacion_con_parametros_distintos(self):
        res = self.intencion()
        self.con.execute("INSERT INTO negocio(dato) VALUES ('x')")
        with self.assertRaises(oc.OperacionConflictoError):
            self.confirmar(self.con, res, parametros={"otro": 1})
        with self.assertRaises(oc.OperacionConflictoError):
            oc.verificar_elegibilidad_ejecucion(self.con, res, tipo=TIPO, parametros={"otro": 1})
        self.assertEqual(res.habilitacion.estado, oc.HABILITACION_VIGENTE)
        self.con.rollback()

    def test_habilitacion_consumida_no_se_reutiliza(self):
        res = self.intencion()
        self.con.execute("INSERT INTO negocio(dato) VALUES ('x')")
        self.confirmar(self.con, res)
        self.assertEqual(res.habilitacion.estado, oc.HABILITACION_CONSUMIDA)
        self.con.commit()
        self.con.execute("INSERT INTO negocio(dato) VALUES ('y')")
        for accion in (lambda: self.confirmar(self.con, res),
                       lambda: oc.verificar_elegibilidad_ejecucion(self.con, res, tipo=TIPO, parametros=PARAMS),
                       lambda: self.revertir(self.con, res)):
            with self.subTest(accion=accion), self.assertRaises(oc.OperacionNoElegibleError):
                accion()
        self.con.rollback()

    def test_invalidacion_despues_de_finalizar_la_ejecucion(self):
        res = self.intencion()
        oc.invalidar_habilitacion(res.habilitacion)
        self.assertEqual(res.habilitacion.estado, oc.HABILITACION_INVALIDADA)
        self.con.execute("INSERT INTO negocio(dato) VALUES ('x')")
        with self.assertRaises(oc.OperacionNoElegibleError):
            self.confirmar(self.con, res)
        with self.assertRaises(oc.OperacionNoElegibleError):
            oc.verificar_elegibilidad_ejecucion(self.con, res, tipo=TIPO, parametros=PARAMS)
        with self.assertRaises(oc.OperacionNoElegibleError):
            self.revertir(self.con, res)
        self.con.rollback()
        with self.assertRaises(TypeError):
            oc.invalidar_habilitacion(None)
        self.assertEqual(oc.consultar_operacion(self.otra(), res.operacion.operacion_id).estado, oc.ESTADO_INTENCION)

    def test_intencion_recuperada_despues_de_reapertura(self):
        res = self.intencion()
        op = res.operacion.operacion_id
        self.con.close()
        nueva = self.abrir()
        recuperada = oc.registrar_intencion(nueva, operacion_id=op, tipo=TIPO, parametros=PARAMS)
        self.assertTrue(recuperada.recuperada)
        self.assertIsNone(recuperada.habilitacion)
        nueva.execute("INSERT INTO negocio(dato) VALUES ('x')")
        with self.assertRaises(oc.OperacionNoElegibleError):
            oc.verificar_elegibilidad_ejecucion(nueva, recuperada, tipo=TIPO, parametros=PARAMS)
        with self.assertRaises(oc.OperacionNoElegibleError):
            self.confirmar(nueva, recuperada)
        nueva.rollback()
        self.assertEqual(oc.consultar_operacion(nueva, op).estado, oc.ESTADO_INTENCION)

    def test_identidad_incorrecta_en_confirmacion(self):
        origen = oc.generar_operacion_id()
        res = self.intencion(origen_operacion_id=origen, contexto={"p": 1})
        base = dict(origen_operacion_id=origen, contexto={"p": 1})
        self.con.execute("INSERT INTO negocio(dato) VALUES ('x')")
        casos = [
            (oc.OperacionConflictoError, dict(base, tipo=oc.TIPO_RENOVACION)),
            (oc.IdentidadInvalidaError, dict(base, version_formato=2)),
            (oc.OperacionConflictoError, dict(base, origen_operacion_id=oc.generar_operacion_id())),
            (oc.OperacionConflictoError, dict(base, origen_operacion_id=None)),
            (oc.OperacionConflictoError, dict(base, contexto={"p": 2})),
            (oc.OperacionConflictoError, dict(base, contexto=None)),
        ]
        for error, kw in casos:
            with self.subTest(kw=kw), self.assertRaises(error):
                self.confirmar(self.con, res, **kw)
        self.assertEqual(res.habilitacion.estado, oc.HABILITACION_VIGENTE)
        self.confirmar(self.con, res, **base)
        self.con.commit()

    def test_fallo_de_confirmacion_con_escritura_previa_y_rollback_del_integrador(self):
        res = self.intencion()
        op = res.operacion.operacion_id
        borrador = self.otra()
        borrador.execute("DELETE FROM operaciones_comerciales WHERE operacion_id = ?", (op,))
        borrador.commit()
        self.con.execute("INSERT INTO negocio(dato) VALUES ('escritura')")
        with self.assertRaises(oc.OperacionNoEncontradaError):
            self.confirmar(self.con, res)
        self.assertEqual(res.habilitacion.estado, oc.HABILITACION_FALLIDA)
        # La escritura comercial sigue pendiente en la transacción: la revierte el integrador.
        self.assertEqual(self.con.execute("SELECT count(*) FROM negocio").fetchone()[0], 1)
        self.con.rollback()
        self.assertEqual(self.otra().execute("SELECT count(*) FROM negocio").fetchone()[0], 0)
        with self.assertRaises(oc.OperacionNoEncontradaError):
            oc.verificar_elegibilidad_ejecucion(self.con, res, tipo=TIPO, parametros=PARAMS)
        self.con.execute("INSERT INTO negocio(dato) VALUES ('otra')")
        with self.assertRaises(oc.OperacionNoElegibleError):
            self.confirmar(self.con, res)
        self.con.rollback()

    def test_rechazo_de_verificacion_operador(self):
        res = self.intencion()
        with self.assertRaises(oc.RecuperacionNoHabilitadaError):
            self.revertir(self.con, res, evidencia=oc.EVIDENCIA_VERIFICACION_OPERADOR)
        recuperada = oc.registrar_intencion(self.con, operacion_id=res.operacion.operacion_id, tipo=TIPO,
                                            parametros=PARAMS)
        with self.assertRaises(oc.RecuperacionNoHabilitadaError):
            self.revertir(self.con, recuperada, evidencia=oc.EVIDENCIA_VERIFICACION_OPERADOR)
        with self.assertRaises(oc.OperacionNoElegibleError):
            self.revertir(self.con, recuperada)
        self.assertEqual(oc.consultar_operacion(self.con, res.operacion.operacion_id).estado, oc.ESTADO_INTENCION)
        self.assertEqual(res.habilitacion.estado, oc.HABILITACION_VIGENTE)

    def test_rollback_tras_commit_incierto_no_se_acepta(self):
        res = self.intencion()
        self.con.execute("INSERT INTO negocio(dato) VALUES ('x')")
        self.confirmar(self.con, res)
        self.con.rollback()
        with self.assertRaises(oc.OperacionNoElegibleError):
            self.revertir(self.con, res)
        self.assertEqual(oc.consultar_operacion(self.con, res.operacion.operacion_id).estado, oc.ESTADO_INTENCION)

    def test_confirmacion_se_conserva_ante_fallos_posteriores(self):
        res = self.intencion()
        op = res.operacion.operacion_id
        self.con.execute("INSERT INTO negocio(dato) VALUES ('x')")
        self.confirmar(self.con, res, resultado={"r": 1}, confirmados=[9])
        self.con.commit()
        self.con.execute("INSERT INTO negocio(dato) VALUES ('y')")
        with self.assertRaises(oc.OperacionNoElegibleError):
            self.revertir(self.con, res)
        with self.assertRaises(oc.OperacionNoElegibleError):
            self.confirmar(self.con, res)
        with self.assertRaises(oc.TransicionInvalidaError):
            self.revertir(self.con, res, habilitacion=self.hab_privada(op))
        with self.assertRaises(oc.OperacionNoEncontradaError):
            oc.registrar_entrega(self.con, oc.generar_operacion_id())
        oc.invalidar_habilitacion(res.habilitacion)
        self.con.rollback()
        leida = oc.consultar_operacion(self.otra(), op)
        self.assertEqual((leida.estado, leida.estado_entrega, leida.confirmados),
                         (oc.ESTADO_CONFIRMADA, oc.ENTREGA_PENDIENTE, [9]))
        self.assertEqual([x.operacion_id for x in oc.listar_pendientes_entrega(self.otra())], [op])

    def test_rutas_de_error_no_ejecutan_commit_rollback_ni_close(self):
        con = self.abrir(ConexionContada)
        res = oc.registrar_intencion(con, operacion_id=oc.generar_operacion_id(), tipo=TIPO, parametros=PARAMS)
        recuperada = oc.registrar_intencion(con, operacion_id=res.operacion.operacion_id, tipo=TIPO,
                                            parametros=PARAMS)
        con.execute("INSERT INTO negocio(dato) VALUES ('x')")
        errores = [
            lambda: self.confirmar(con, recuperada),
            lambda: self.confirmar(con, res, parametros={"otro": 1}),
            lambda: self.revertir(con, res, evidencia=oc.EVIDENCIA_VERIFICACION_OPERADOR),
            lambda: oc.verificar_elegibilidad_ejecucion(con, recuperada, tipo=TIPO, parametros=PARAMS),
        ]
        for accion in errores:
            with self.subTest(accion=accion), self.assertRaises(oc.OperacionesComercialesError):
                accion()
        self.confirmar(con, res)
        with self.assertRaises(oc.OperacionNoElegibleError):
            self.confirmar(con, res)
        self.assertEqual(con.registro, [])
        self.assertTrue(con.in_transaction)
        con.rollback()


class DatosPersistidosTest(BaseTest):
    def pendiente(self):
        return self.intencion().operacion.operacion_id

    def confirmada(self):
        res = self.intencion()
        self.con.execute("INSERT INTO negocio(dato) VALUES ('x')")
        self.confirmar(self.con, res)
        self.con.commit()
        return res.operacion.operacion_id

    def assertInvalida(self, op):
        with self.assertRaises(oc.OperacionPersistidaInvalidaError):
            oc.consultar_operacion(self.otra(), op)

    def test_error_especifico_dentro_de_la_jerarquia(self):
        self.assertTrue(issubclass(oc.OperacionPersistidaInvalidaError, oc.OperacionesComercialesError))
        self.assertTrue(issubclass(oc.RecuperacionNoHabilitadaError, oc.OperacionesComercialesError))

    def test_json_persistido_invalido(self):
        for texto in ("{", "", "no es json", "[1,]"):
            with self.subTest(texto=texto):
                op = self.pendiente()
                self.corromper(op, parametros_json=texto)
                self.assertInvalida(op)

    def test_hash_incompatible_con_parametros_persistidos(self):
        op = self.pendiente()
        self.corromper(op, parametros_hash="0" * 64)
        self.assertInvalida(op)

    def test_parametros_persistidos_no_canonicos(self):
        op = self.pendiente()
        canonico = oc.representacion_canonica(PARAMS)
        self.corromper(op, parametros_json=canonico.replace(",", ", ", 1))
        self.assertInvalida(op)

    def test_claves_json_duplicadas(self):
        op = self.pendiente()
        self.corromper(op, parametros_json='{"a":1,"a":2}')
        self.assertInvalida(op)

    def test_valores_no_finitos_persistidos(self):
        for texto in ('{"a":NaN}', '{"a":Infinity}', '{"a":-Infinity}', '{"a":1e999}'):
            with self.subTest(texto=texto):
                op = self.pendiente()
                self.corromper(op, parametros_json=texto)
                self.assertInvalida(op)

    def test_version_persistida_desconocida(self):
        op = self.pendiente()
        self.corromper(op, version_formato=99)
        self.assertInvalida(op)

    def test_resultados_y_confirmados_incompatibles(self):
        op = self.confirmada()
        for columnas in (dict(confirmados_json="5"), dict(confirmados_json='"x"'), dict(confirmados_json="null"),
                         dict(resultado_json="{"), dict(resultado_json=""),
                         dict(resultado_json='{"a": 1}')):
            with self.subTest(columnas=columnas):
                self.corromper(op, **columnas)
                self.assertInvalida(op)
                self.corromper(op, resultado_json="1", confirmados_json="[1]")
                oc.consultar_operacion(self.otra(), op)

    def test_estado_y_origen_persistidos_incoherentes(self):
        op = self.pendiente()
        self.corromper(op, candidatos_json="7")
        self.assertInvalida(op)
        self.corromper(op, candidatos_json=None, contexto_json="[")
        self.assertInvalida(op)
        self.corromper(op, contexto_json=None)
        oc.consultar_operacion(self.otra(), op)

    def test_listados_con_una_operacion_corrupta(self):
        buena = self.pendiente()
        mala = self.pendiente()
        self.corromper(mala, parametros_hash="1" * 64)
        for listar in (oc.listar_pendientes_verificacion,):
            with self.assertRaises(oc.OperacionPersistidaInvalidaError):
                listar(self.otra())
        confirmada_buena = self.confirmada()
        confirmada_mala = self.confirmada()
        self.corromper(confirmada_mala, confirmados_json="5")
        with self.assertRaises(oc.OperacionPersistidaInvalidaError):
            oc.listar_pendientes_entrega(self.otra())
        self.assertEqual(oc.consultar_operacion(self.otra(), buena).estado, oc.ESTADO_INTENCION)
        self.assertEqual(oc.consultar_operacion(self.otra(), confirmada_buena).estado, oc.ESTADO_CONFIRMADA)

    def test_no_se_repara_automaticamente(self):
        op = self.pendiente()
        self.corromper(op, parametros_hash="2" * 64)
        antes = self.filas("SELECT * FROM operaciones_comerciales")
        self.assertInvalida(op)
        with self.assertRaises(oc.OperacionPersistidaInvalidaError):
            oc.registrar_intencion(self.con, operacion_id=op, tipo=TIPO, parametros=PARAMS)
        self.assertEqual(self.filas("SELECT * FROM operaciones_comerciales"), antes)

    def test_resultado_none_confirmado_se_recupera_como_valido(self):
        res = self.intencion()
        self.con.execute("INSERT INTO negocio(dato) VALUES ('x')")
        self.confirmar(self.con, res, resultado=None, confirmados=[])
        self.con.commit()
        leida = oc.consultar_operacion(self.otra(), res.operacion.operacion_id)
        self.assertTrue(leida.tiene_resultado)
        self.assertIsNone(leida.resultado)
        self.assertEqual(leida.confirmados, [])

    def test_equivalencia_de_tuplas_y_listas_y_orden(self):
        a = oc.representacion_canonica({"s": (3, 1, 2)})
        self.assertEqual(a, oc.representacion_canonica({"s": [3, 1, 2]}))
        self.assertNotEqual(a, oc.representacion_canonica({"s": [1, 2, 3]}))
        self.assertNotEqual(oc.representacion_canonica({"s": [True]}), oc.representacion_canonica({"s": [1]}))
        self.assertNotEqual(oc.representacion_canonica({"s": ["1"]}), oc.representacion_canonica({"s": [1]}))


class SqlDirectoVsFuncionesTest(BaseTest):
    def test_coherencia_sql_no_es_inmutabilidad_de_transiciones(self):
        res = self.intencion()
        op = res.operacion.operacion_id
        self.con.execute("INSERT INTO negocio(dato) VALUES ('x')")
        self.confirmar(self.con, res)
        self.con.commit()
        directa = self.otra()
        # 1. UPDATE directo que deja una fila incoherente: lo rechaza el CHECK de fila.
        with self.assertRaises(sqlite3.IntegrityError):
            directa.execute("UPDATE operaciones_comerciales SET estado = 'INTENCION' WHERE operacion_id = ?", (op,))
        directa.rollback()
        self.assertEqual(oc.consultar_operacion(self.con, op).estado, oc.ESTADO_CONFIRMADA)
        # 2. UPDATE directo que reconstruye una fila INTENCION coherente: SQLite lo acepta
        #    (el CHECK no protege transiciones; la tabla no es inmutable frente a SQL directo).
        directa.execute(
            "UPDATE operaciones_comerciales SET estado = 'INTENCION', estado_entrega = 'NO_APLICA', "
            "confirmado_en = NULL, entregado_en = NULL, resultado_json = NULL, confirmados_json = NULL "
            "WHERE operacion_id = ?", (op,))
        directa.commit()
        self.assertEqual(oc.consultar_operacion(self.con, op).estado, oc.ESTADO_INTENCION)

    def test_transicion_equivalente_rechazada_por_funciones_publicas(self):
        res = self.intencion()
        op = res.operacion.operacion_id
        self.con.execute("INSERT INTO negocio(dato) VALUES ('x')")
        self.confirmar(self.con, res)
        self.con.commit()
        self.con.execute("INSERT INTO negocio(dato) VALUES ('y')")
        with self.assertRaises(oc.OperacionNoElegibleError):
            self.confirmar(self.con, res)
        with self.assertRaises(oc.TransicionInvalidaError):
            oc.confirmar_operacion(self.con, op, habilitacion=self.hab_privada(op), tipo=TIPO, parametros=PARAMS,
                                   resultado=2, confirmados=[2])
        with self.assertRaises(oc.TransicionInvalidaError):
            oc.registrar_rollback_verificado(self.con, op, habilitacion=self.hab_privada(op), tipo=TIPO,
                                             parametros=PARAMS)
        self.con.rollback()
        self.assertEqual(oc.consultar_operacion(self.con, op).confirmados, [1])


if __name__ == "__main__":
    unittest.main()
