"""Etapa 3D.4C.5D.7B.1: API explicita ServicioService.recalcular_estados(fecha, conexion=None).

Solo bases ficticias en archivos temporales. La API existente (actualizar_estados_periodo) y las
llamadas automaticas se mantienen; estas pruebas verifican la nueva API y su equivalencia.
"""

import ast
import inspect
import shutil
import sqlite3
import textwrap
import unittest
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import database as database_real
import services.servicio_service as servicio_mod
import tests.test_diagnostico_recalculo_servicios_3d4c5d7a as diag
from services.servicio_service import ConfirmacionIncierta, ServicioService
from tests.test_compatibilidad_esquemas_historicos_3d4c5c2 import ESQUEMAS_HISTORICOS

RAIZ = Path(__file__).resolve().parents[1]
CASOS = diag.ReglasDeEstadoTest.CASOS
D1, D2 = diag.D1, diag.D2


def _con_quick_check(ruta):
    con = sqlite3.connect(ruta)
    try:
        return con.execute("PRAGMA quick_check").fetchall(), con.execute("PRAGMA foreign_key_check").fetchall()
    finally:
        con.close()


def _sin_estado(snapshot):
    # el snapshot intercala (valor, tipo); estado_periodo es el ultimo par
    return [fila[:-2] for fila in snapshot]


class ConexionQueFallaAlConfirmar(diag.ConexionInstrumentada):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.rollbacks = 0

    def commit(self):
        raise sqlite3.OperationalError("commit simulado fallido")

    def rollback(self):
        self.rollbacks += 1
        super().rollback()


def _denegar_updates(con):
    def autorizar(accion, *_):
        return sqlite3.SQLITE_DENY if accion == sqlite3.SQLITE_UPDATE else sqlite3.SQLITE_OK
    con.set_authorizer(autorizar)


class Base(diag.BaseTemporal):
    def sembrar_casos(self, ruta=None, *, estado="Manual"):
        con = sqlite3.connect(ruta or self.ruta)
        for i, (fin, ren, activo, _ref, _esp, _desc) in enumerate(CASOS, 1):
            diag._servicio(con, i, "2025-01-01", fin, ren, activo, estado)
        diag._servicio(con, 100, "2025-01-01", "2025-03-14", -1, 1, None)  # estado NULL, renovable historico
        diag._servicio(con, 101, "2025-01-01", "2025-03-14", "x", 1, "Cancelado")  # renovable texto
        con.commit()
        con.close()

    def con_instrumento(self, **kw):
        instrumento = diag.Instrumento(self.ruta, **kw)
        self.addCleanup(lambda: [c.close() for c in instrumento.conexiones])
        return instrumento


class EquivalenciaComercialTest(Base):
    def test_matriz_de_reglas_coincide_con_la_tabla_diagnostica(self):
        for i, (fin, ren, activo, ref, esperado, descripcion) in enumerate(CASOS, 1):
            with self.subTest(descripcion):
                con = sqlite3.connect(self.ruta)
                con.execute("DELETE FROM servicios")
                diag._servicio(con, 1, "2025-01-01", fin, ren, activo, "Manual")
                con.commit()
                con.close()
                ServicioService.recalcular_estados(ref)
                self.assertEqual(diag._estados(self.ruta)[1], esperado)

    def test_resultado_identico_a_actualizar_estados_periodo_para_varias_fechas(self):
        for referencia in ("2025-03-15", "2024-02-29", "2024-03-01", "2025-01-01", "2030-12-31", "1999-01-01"):
            with self.subTest(referencia):
                a, b = self.raiz / f"a_{referencia}.db", self.raiz / f"b_{referencia}.db"
                shutil.copy(self.plantilla, a)
                shutil.copy(self.plantilla, b)
                self.sembrar_casos(str(a))
                self.sembrar_casos(str(b))
                with patch.object(database_real, "DB_NAME", str(a)):
                    ServicioService.actualizar_estados_periodo(referencia)
                with patch.object(database_real, "DB_NAME", str(b)):
                    ServicioService.recalcular_estados(referencia)
                self.assertEqual(diag._snapshot(str(a)), diag._snapshot(str(b)))

    def test_el_codigo_comparte_una_sola_definicion_de_la_regla(self):
        fuente = (RAIZ / "services" / "servicio_service.py").read_text(encoding="utf-8")
        self.assertEqual(fuente.count("THEN 'Vencido'"), 1)
        self.assertEqual(fuente.count("THEN 'Finalizado'"), 1)

    def test_estado_manual_y_nulo_se_sobrescriben_como_en_la_api_existente(self):
        self.sembrar_casos()
        ServicioService.recalcular_estados("2025-03-15")
        estados = diag._estados(self.ruta)
        self.assertEqual(estados[100], "Activo")  # renovable -1 no es 0 ni 1
        self.assertEqual(estados[101], "Activo")  # renovable 'x'
        self.assertNotIn("Manual", estados.values())

    def test_no_introduce_estados_nuevos(self):
        self.sembrar_casos()
        ServicioService.recalcular_estados("2030-01-01")
        self.assertLessEqual(set(diag._estados(self.ruta).values()), {"Activo", "Vencido", "Finalizado"})


class FechaDeReferenciaTest(Base):
    def test_fechas_invalidas_se_rechazan_antes_de_abrir_conexion_o_escribir(self):
        self.poblar_actual()
        antes = diag._snapshot(self.ruta)
        for invalida, error in (
            (None, TypeError), (20250315, TypeError), (3.5, TypeError), (b"2025-03-15", TypeError),
            ("", ValueError), ("abc", ValueError), ("2025-13-01", ValueError), ("2025-02-30", ValueError),
            ("2025-3-5", ValueError), (" 2025-03-15", ValueError), ("2025-03-15 10:00", ValueError),
            ("2025/03/15", ValueError),
        ):
            with self.subTest(repr(invalida)):
                instrumento = self.con_instrumento()
                with patch.object(servicio_mod, "conectar", instrumento):
                    with self.assertRaises(error):
                        ServicioService.recalcular_estados(invalida)
                self.assertEqual(instrumento.conexiones, [])
        self.assertEqual(diag._snapshot(self.ruta), antes)

    def test_fecha_invalida_con_conexion_externa_no_escribe(self):
        self.poblar_actual()
        con = sqlite3.connect(self.ruta)
        self.addCleanup(con.close)
        con.execute("BEGIN IMMEDIATE")
        with self.assertRaises(ValueError):
            ServicioService.recalcular_estados("2025-99-99", con)
        self.assertEqual(con.total_changes, 0)
        con.rollback()

    def test_date_datetime_y_texto_estricto_son_equivalentes(self):
        resultados = []
        for valor in (date(2025, 3, 15), datetime(2025, 3, 15, 23, 59), "2025-03-15"):
            shutil.copy(self.plantilla, self.ruta)
            self.sembrar_casos()
            ServicioService.recalcular_estados(valor)
            resultados.append(diag._snapshot(self.ruta))
        self.assertEqual(resultados[0], resultados[1])
        self.assertEqual(resultados[0], resultados[2])

    def test_independiente_de_la_fecha_del_sistema(self):
        class Meta(type):
            def __instancecheck__(cls, obj):
                return isinstance(obj, date)

        class Trampa(metaclass=Meta):
            @classmethod
            def today(cls):
                raise AssertionError("no debe leer la fecha del sistema")

        self.sembrar_casos()
        with patch.object(servicio_mod, "date", Trampa):
            ServicioService.recalcular_estados("2025-03-15")
            ServicioService.recalcular_estados(date(2024, 2, 29))
        fuente = ast.parse(textwrap.dedent(inspect.getsource(ServicioService.recalcular_estados)))
        nombres = {n.attr for n in ast.walk(fuente) if isinstance(n, ast.Attribute)}
        self.assertFalse({"today", "now", "utcnow"} & nombres)

    def test_cambios_de_dia_mes_anio_y_bisiesto(self):
        con = sqlite3.connect(self.ruta)
        for id_, fin in ((1, "2025-01-31"), (2, "2025-02-28"), (3, "2024-02-29"), (4, "2024-12-31")):
            diag._servicio(con, id_, "2024-01-01", fin, 1)
        con.commit()
        con.close()
        pasos = (
            ("2024-02-29", {1: "Activo", 2: "Activo", 3: "Activo", 4: "Activo"}, 0),
            ("2024-03-01", {1: "Activo", 2: "Activo", 3: "Vencido", 4: "Activo"}, 1),
            ("2024-12-31", {1: "Activo", 2: "Activo", 3: "Vencido", 4: "Activo"}, 0),
            ("2025-01-01", {1: "Activo", 2: "Activo", 3: "Vencido", 4: "Vencido"}, 1),
            ("2025-02-01", {1: "Vencido", 2: "Activo", 3: "Vencido", 4: "Vencido"}, 1),
            ("2025-03-01", {1: "Vencido", 2: "Vencido", 3: "Vencido", 4: "Vencido"}, 1),
            ("2024-02-29", {1: "Activo", 2: "Activo", 3: "Activo", 4: "Activo"}, 4),  # fecha anterior
        )
        for ref, esperado, cambios in pasos:
            with self.subTest(ref):
                self.assertEqual(ServicioService.recalcular_estados(ref), cambios)
                self.assertEqual(diag._estados(self.ruta), esperado)


class IdempotenciaTest(Base):
    def test_segunda_ejecucion_no_modifica_filas_y_conserva_todo(self):
        self.sembrar_casos()
        modificadas = ServicioService.recalcular_estados("2025-03-15")
        self.assertGreater(modificadas, 0)
        snap, ctx = diag._snapshot(self.ruta), diag._contexto(self.ruta)
        instrumento = self.con_instrumento()
        with patch.object(servicio_mod, "conectar", instrumento):
            self.assertEqual(ServicioService.recalcular_estados("2025-03-15"), 0)
        self.assertEqual(diag._snapshot(self.ruta), snap)
        self.assertEqual(diag._contexto(self.ruta), ctx)
        # sentencia UPDATE ejecutada pero sin ninguna fila modificada efectivamente
        self.assertEqual(instrumento.escrituras, {("UPDATE", "servicios", "estado_periodo")})
        self.assertEqual(instrumento.commits, [0])

    def test_actualizar_estados_periodo_en_cambio_modifica_todas_las_filas(self):
        self.sembrar_casos()
        ServicioService.recalcular_estados("2025-03-15")
        total = len(CASOS) + 2
        instrumento = self.con_instrumento()
        with patch.object(servicio_mod, "conectar", instrumento):
            ServicioService.actualizar_estados_periodo("2025-03-15")
        self.assertEqual(instrumento.commits, [total])  # la API existente conserva su contrato

    def test_actualizacion_parcial_solo_toca_las_filas_desactualizadas(self):
        self.sembrar_casos()
        ServicioService.recalcular_estados("2025-03-15")
        antes = diag._snapshot(self.ruta)
        con = sqlite3.connect(self.ruta)
        con.execute("UPDATE servicios SET estado_periodo='Manual' WHERE id IN (1, 2)")
        con.execute("UPDATE servicios SET estado_periodo=NULL WHERE id=3")
        con.commit()
        con.close()
        self.assertEqual(ServicioService.recalcular_estados("2025-03-15"), 3)
        self.assertEqual(diag._snapshot(self.ruta), antes)

    def test_cambio_de_fecha_genera_solo_los_vencimientos_nuevos(self):
        self.sembrar_casos()
        ServicioService.recalcular_estados("2025-03-15")
        antes = diag._estados(self.ruta)
        ServicioService.recalcular_estados("2030-01-01")
        despues = diag._estados(self.ruta)
        self.assertNotEqual(antes, despues)
        self.assertLessEqual(set(despues.values()), {"Activo", "Vencido", "Finalizado"})


class ConexionPropiaTest(Base):
    def setUp(self):
        super().setUp()
        self.sembrar_casos()

    def test_confirma_cierra_y_es_visible_desde_otra_conexion(self):
        instrumento = self.con_instrumento()
        with patch.object(servicio_mod, "conectar", instrumento):
            modificadas = ServicioService.recalcular_estados("2025-03-15")
        self.assertEqual(len(instrumento.conexiones), 1)
        self.assertEqual(len(instrumento.commits), 1)
        self.assertEqual(instrumento.commits[0], modificadas)
        with self.assertRaises(sqlite3.ProgrammingError):
            instrumento.conexiones[0].execute("SELECT 1")  # conexion cerrada
        self.assertNotIn("Manual", diag._estados(self.ruta).values())  # persistido (otra conexion)
        self.assertEqual(instrumento.escrituras, {("UPDATE", "servicios", "estado_periodo")})

    def test_error_previo_al_commit_revierte_cierra_y_propaga(self):
        antes = diag._snapshot(self.ruta)
        instrumento = self.con_instrumento()

        def conectar():
            con = instrumento()
            _denegar_updates(con)
            return con

        with patch.object(servicio_mod, "conectar", conectar):
            with self.assertRaises(sqlite3.DatabaseError):
                ServicioService.recalcular_estados("2025-03-15")
        self.assertEqual(instrumento.commits, [])
        with self.assertRaises(sqlite3.ProgrammingError):
            instrumento.conexiones[0].execute("SELECT 1")
        self.assertEqual(diag._snapshot(self.ruta), antes)

    def test_fallo_de_commit_es_incierto_sin_afirmar_rollback_ni_reintentar(self):
        creadas = []

        def conectar():
            con = sqlite3.connect(Path(self.ruta).resolve().as_uri() + "?mode=rw", uri=True,
                                  factory=ConexionQueFallaAlConfirmar)
            creadas.append(con)
            return con

        with patch.object(servicio_mod, "conectar", conectar):
            with self.assertRaises(ConfirmacionIncierta) as ctx:
                ServicioService.recalcular_estados("2025-03-15")
        self.assertIsInstance(ctx.exception.__cause__, sqlite3.OperationalError)
        self.assertNotRegex(str(ctx.exception).lower(), r"revertid|rollback")
        self.assertEqual(len(creadas), 1)  # sin reintentos
        self.assertEqual(creadas[0].rollbacks, 0)  # no declara una reversion
        with self.assertRaises(sqlite3.ProgrammingError):
            creadas[0].execute("SELECT 1")

    def test_otro_escritor_activo_en_delete_y_wal(self):
        for modo in ("DELETE", "WAL"):
            with self.subTest(modo):
                ruta = str(self.raiz / f"escritor_{modo}.db")
                shutil.copy(self.plantilla, ruta)
                self.sembrar_casos(ruta)
                con = sqlite3.connect(ruta, isolation_level=None)
                con.execute(f"PRAGMA journal_mode={modo}")
                con.execute("BEGIN IMMEDIATE")
                con.execute("UPDATE clientes SET observaciones='otro' WHERE id=1")
                instrumento = diag.Instrumento(ruta)
                try:
                    with patch.object(servicio_mod, "conectar", instrumento):
                        with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                            ServicioService.recalcular_estados("2025-03-15")
                finally:
                    con.execute("ROLLBACK")
                    con.close()
                self.assertEqual(instrumento.commits, [])
                self.assertIn("Manual", diag._estados(ruta).values())  # nada persistido
                for c in instrumento.conexiones:
                    c.close()


class ConexionExternaTest(Base):
    def setUp(self):
        super().setUp()
        self.sembrar_casos()
        self.externa = sqlite3.connect(self.ruta, factory=diag.ConexionInstrumentada)
        self.addCleanup(self.externa.close)

    def _estados_externos(self):
        return diag._estados(self.ruta)

    def test_sin_transaccion_activa_se_rechaza_sin_escribir(self):
        with self.assertRaisesRegex(RuntimeError, "transaccion activa"):
            ServicioService.recalcular_estados("2025-03-15", self.externa)
        self.assertFalse(self.externa.in_transaction)
        self.assertIn("Manual", self._estados_externos().values())

    def test_objetos_incompatibles_se_rechazan(self):
        for objeto in (object(), SimpleNamespace(execute=lambda *a: None, in_transaction=True), MagicMock()):
            with self.subTest(type(objeto).__name__):
                with self.assertRaises(TypeError):
                    ServicioService.recalcular_estados("2025-03-15", objeto)

    def test_no_abre_conexiones_no_confirma_no_cierra_y_deja_pendiente_el_cambio(self):
        self.externa.execute("BEGIN IMMEDIATE")
        self.externa.execute("INSERT INTO servicios(id, cliente_id, concepto, importe, fecha_fin, renovable)"
                             " VALUES (500, 1, 'previo', 1, '2025-01-01', 1)")
        aislamiento, autocommit = self.externa.isolation_level, self.externa.autocommit
        with patch.object(servicio_mod, "conectar", side_effect=AssertionError("conexion adicional")):
            modificadas = ServicioService.recalcular_estados("2025-03-15", self.externa)
        self.assertGreater(modificadas, 0)
        self.assertTrue(self.externa.in_transaction)
        self.assertEqual(self.externa.commits, [])
        self.assertEqual((self.externa.isolation_level, self.externa.autocommit), (aislamiento, autocommit))
        self.assertEqual(self.externa.execute("SELECT 1").fetchone(), (1,))  # sigue abierta
        self.assertIn("Manual", self._estados_externos().values())  # otra conexion: aun nada confirmado
        self.assertNotIn(500, self._estados_externos())
        # el llamador ve sus propios cambios pendientes
        estado = self.externa.execute("SELECT estado_periodo FROM servicios WHERE id=500").fetchone()[0]
        self.assertEqual(estado, "Vencido")

    def test_commit_del_llamador_persiste_cambios_propios_y_del_recalculo(self):
        self.externa.execute("BEGIN IMMEDIATE")
        self.externa.execute("INSERT INTO servicios(id, cliente_id, concepto, importe, fecha_fin, renovable)"
                             " VALUES (500, 1, 'previo', 1, '2025-01-01', 1)")
        ServicioService.recalcular_estados("2025-03-15", self.externa)
        self.externa.commit()
        estados = self._estados_externos()
        self.assertEqual(estados[500], "Vencido")
        self.assertNotIn("Manual", estados.values())

    def test_rollback_del_llamador_descarta_recalculo_y_escrituras_previas(self):
        antes = diag._snapshot(self.ruta)
        self.externa.execute("BEGIN IMMEDIATE")
        self.externa.execute("INSERT INTO servicios(id, cliente_id, concepto, importe) VALUES (500, 1, 'p', 1)")
        ServicioService.recalcular_estados("2025-03-15", self.externa)
        self.externa.rollback()
        self.assertEqual(diag._snapshot(self.ruta), antes)

    def test_error_en_el_recalculo_se_propaga_sin_revertir_la_transaccion_del_llamador(self):
        self.externa.execute("BEGIN IMMEDIATE")
        self.externa.execute("INSERT INTO servicios(id, cliente_id, concepto, importe) VALUES (500, 1, 'p', 1)")
        _denegar_updates(self.externa)
        with self.assertRaises(sqlite3.DatabaseError):
            ServicioService.recalcular_estados("2025-03-15", self.externa)
        self.assertTrue(self.externa.in_transaction)
        self.assertEqual(self.externa.execute("SELECT COUNT(*) FROM servicios WHERE id=500").fetchone()[0], 1)
        self.assertEqual(self.externa.commits, [])
        self.externa.rollback()

    def test_otro_escritor_activo_en_delete_y_wal(self):
        for modo in ("DELETE", "WAL"):
            with self.subTest(modo):
                ruta = str(self.raiz / f"externa_{modo}.db")
                shutil.copy(self.plantilla, ruta)
                self.sembrar_casos(ruta)
                otro = sqlite3.connect(ruta, isolation_level=None)
                otro.execute(f"PRAGMA journal_mode={modo}")
                propia = sqlite3.connect(ruta, timeout=0.2, factory=diag.ConexionInstrumentada)
                propia.execute("BEGIN")  # transaccion diferida del llamador
                otro.execute("BEGIN IMMEDIATE")
                otro.execute("UPDATE clientes SET observaciones='otro' WHERE id=1")
                try:
                    with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                        ServicioService.recalcular_estados("2025-03-15", propia)
                    self.assertTrue(propia.in_transaction)  # el propietario decide
                    self.assertEqual(propia.commits, [])
                finally:
                    otro.execute("ROLLBACK")
                    otro.close()
                    propia.rollback()
                    propia.close()
                self.assertIn("Manual", diag._estados(ruta).values())


class ConservacionDeDatosTest(Base):
    def test_solo_cambia_estado_periodo_y_se_conserva_la_estructura(self):
        self.poblar_actual()
        diag._crear_base(self.ruta, D1)
        antes_snap, antes_ctx = diag._snapshot(self.ruta), diag._contexto(self.ruta)
        ServicioService.recalcular_estados(D2)
        despues_snap, despues_ctx = diag._snapshot(self.ruta), diag._contexto(self.ruta)
        self.assertEqual(_sin_estado(antes_snap), _sin_estado(despues_snap))  # valores y tipos
        self.assertNotEqual(antes_snap, despues_snap)
        self.assertEqual(antes_ctx, despues_ctx)  # ids, conteos, sqlite_sequence, huella, fk
        self.assertEqual(despues_ctx["huella"], diag.HUELLA_ACTUAL)
        self.assertEqual(despues_ctx["secuencias"]["servicios"], 99)
        self.assertEqual(_con_quick_check(self.ruta), ([("ok",)], []))

    def test_compatible_con_esquemas_historicos_migrados(self):
        nombres = [n for n in ESQUEMAS_HISTORICOS if n != "build_0_2_2_9b6a850"]
        for nombre in nombres:
            with self.subTest(nombre):
                ruta = self.raiz / f"h_{nombre}.db"
                con = sqlite3.connect(ruta)
                for _, _, _, sql in ESQUEMAS_HISTORICOS[nombre][2]:
                    con.execute(sql)
                con.execute("INSERT INTO clientes(id) VALUES (1)")
                for id_ in (1, 2, 3):
                    con.execute("INSERT INTO servicios(id, cliente_id, concepto, importe) VALUES (?,1,'s',10.5)",
                                (id_,))
                con.execute("INSERT INTO servicios(id, cliente_id, concepto, importe) VALUES (99,1,'t',1)")
                con.execute("DELETE FROM servicios WHERE id=99")
                con.commit()
                con.close()
                diag._crear_base(str(ruta), D1)
                copia = self.raiz / f"h_{nombre}_c.db"
                shutil.copy(ruta, copia)
                antes_snap, antes_ctx = diag._snapshot(str(ruta)), diag._contexto(str(ruta))
                with patch.object(database_real, "DB_NAME", str(ruta)):
                    ServicioService.recalcular_estados(D2)
                with patch.object(database_real, "DB_NAME", str(copia)):
                    ServicioService.actualizar_estados_periodo(D2)
                self.assertEqual(diag._snapshot(str(ruta)), diag._snapshot(str(copia)))
                self.assertEqual(_sin_estado(antes_snap), _sin_estado(diag._snapshot(str(ruta))))
                self.assertEqual(diag._contexto(str(ruta)), antes_ctx)
                self.assertEqual(_con_quick_check(str(ruta)), ([("ok",)], []))
                self.assertEqual(set(diag._estados(str(ruta)).values()), {"Vencido"})

    def test_la_api_existente_y_las_llamadas_automaticas_siguen_presentes(self):
        arbol = ast.parse((RAIZ / "services" / "servicio_service.py").read_text(encoding="utf-8"))
        metodos = {n.name for c in arbol.body if isinstance(c, ast.ClassDef) for n in c.body
                   if isinstance(n, ast.FunctionDef)}
        self.assertTrue({"actualizar_estados_periodo", "recalcular_estados", "listar", "obtener",
                         "listar_para_renovacion"} <= metodos)
        self.assertEqual(list(inspect.signature(ServicioService.actualizar_estados_periodo).parameters),
                         ["fecha_referencia"])
        self.assertEqual(list(inspect.signature(ServicioService.recalcular_estados).parameters),
                         ["fecha", "conexion"])


if __name__ == "__main__":
    unittest.main()
