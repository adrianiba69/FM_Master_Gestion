"""Etapa 3D.4C.5D.7B.2: separacion del recalculo comercial en crear_base().

``crear_base(conexion=None, *, modo_migracion=False, fecha_referencia=None)``:
la modalidad habitual no cambia; la de migracion es explicita, exige fecha de referencia,
no consulta la fecha del sistema ni recalcula datos preexistentes. Bases ficticias temporales.
"""

import itertools
import shutil
import sqlite3
import unittest
from contextlib import contextmanager
from datetime import date, datetime
from unittest.mock import patch

import database as database_real
import tests.test_diagnostico_recalculo_servicios_3d4c5d7a as diag
from tests.test_compatibilidad_esquemas_historicos_3d4c5c2 import ESQUEMAS_HISTORICOS

REF1 = date(2025, 3, 15)
REF2 = date(2025, 4, 20)
HUELLA_9B = "cceefd20ccfddbe3fee9161e319b9ee9db7d4e1fdef3e105d055b4a588111727"
HUELLA_8C_49 = "b78314c4db609c4c953d4484475e0712695c1a9e5380906b8717e038b36e8a36"
SIN_FECHAS = ("build_0_2_2_9b6a850", "build_0_5_52b0189", "build_0_7_8c81526")
_SEQ = itertools.count()


@contextmanager
def hoy_prohibido():
    class Meta(type(date)):
        def __instancecheck__(cls, obj):
            return isinstance(obj, date)

    class Prohibida(date, metaclass=Meta):
        @classmethod
        def today(cls):
            raise AssertionError("date.today() consultado en modalidad de migracion")

    with patch.object(database_real, "date", Prohibida):
        yield


def migrar(ruta, ref=REF1, *, hoy=None):
    """Migracion con conexion externa; el llamador confirma."""
    con = sqlite3.connect(ruta)
    try:
        con.execute("BEGIN IMMEDIATE")
        if hoy is None:
            with hoy_prohibido():
                database_real.crear_base(con, modo_migracion=True, fecha_referencia=ref)
        else:
            with diag.fecha_del_sistema(hoy, database_real):
                database_real.crear_base(con, modo_migracion=True, fecha_referencia=ref)
        con.commit()
    finally:
        con.close()


def escrituras_servicios(ruta, funcion):
    con = sqlite3.connect(ruta, factory=diag.ConexionInstrumentada)
    try:
        con.execute("BEGIN IMMEDIATE")
        funcion(con)
        con.commit()
        return {e for e in con.escrituras if e[1] == "servicios"}
    finally:
        con.close()


class Base(diag.BaseTemporal):
    def historica(self, nombre, filas=None):
        ruta = self.raiz / f"h_{nombre}_{self.id().split('.')[-1]}_{next(_SEQ)}.db"
        con = sqlite3.connect(ruta)
        for _, _, _, sql in ESQUEMAS_HISTORICOS[nombre][2]:
            con.execute(sql)
        columnas = [f[1] for f in con.execute("PRAGMA table_info(servicios)")]
        if "servicios" in columnas or columnas:
            con.execute("INSERT INTO clientes(id) VALUES (1)")
            for id_, fi, ff, ren, estado in filas or ():
                datos = {"id": id_, "cliente_id": 1, "concepto": f"S{id_}", "importe": 10.5}
                if "fecha_inicio" in columnas:
                    datos.update(fecha_inicio=fi, fecha_fin=ff, renovable=ren, estado_periodo=estado)
                con.execute(f'INSERT INTO servicios({",".join(datos)}) VALUES ({",".join("?" * len(datos))})',
                            tuple(datos.values()))
        con.commit()
        con.close()
        return str(ruta), "fecha_inicio" in columnas


class FirmaYCombinacionesTest(Base):
    def test_firma_y_validaciones(self):
        con = sqlite3.connect(self.ruta)
        con.execute("BEGIN IMMEDIATE")
        casos = [
            ({"fecha_referencia": REF1}, ValueError),
            ({"modo_migracion": True}, ValueError),
            ({"modo_migracion": True, "fecha_referencia": "2025-02-30"}, ValueError),
            ({"modo_migracion": True, "fecha_referencia": "15/03/2025"}, ValueError),
            ({"modo_migracion": True, "fecha_referencia": ""}, ValueError),
            ({"modo_migracion": True, "fecha_referencia": 20250315}, ValueError),
            ({"modo_migracion": True, "fecha_referencia": datetime(2025, 3, 15)}, TypeError),
            ({"modo_migracion": 1, "fecha_referencia": REF1}, TypeError),
            ({"modo_migracion": "si"}, TypeError),
        ]
        for kwargs, error in casos:
            with self.subTest(kwargs), self.assertRaises(error):
                database_real.crear_base(con, **kwargs)
        with self.assertRaises(TypeError):
            database_real.crear_base(con, True, REF1)  # keyword-only
        self.assertTrue(con.in_transaction)
        con.rollback()
        con.close()

    def test_validacion_antes_de_abrir_conexion(self):
        with patch.object(database_real, "conectar") as conectar:
            with self.assertRaises(ValueError):
                database_real.crear_base(modo_migracion=True)
            with self.assertRaises(ValueError):
                database_real.crear_base(fecha_referencia="2025-03-15")
            conectar.assert_not_called()

    def test_fecha_como_cadena_o_date_equivalen(self):
        self.poblar_actual()
        a = self.ruta + ".a"
        shutil.copy(self.ruta, a)
        migrar(self.ruta, REF1)
        migrar(a, "2025-03-15")
        self.assertEqual(diag._snapshot(self.ruta), diag._snapshot(a))

    def test_modo_migracion_sin_conexion_externa(self):
        self.poblar_actual()
        antes = diag._snapshot(self.ruta)
        with hoy_prohibido():
            database_real.crear_base(modo_migracion=True, fecha_referencia=REF1)
        self.assertEqual(diag._snapshot(self.ruta), antes)


class CompatibilidadHabitualTest(Base):
    def test_sin_parametros_conserva_recalculo(self):
        self.poblar_actual()
        diag._crear_base(self.ruta, diag.D1)
        self.assertEqual(diag._comercial(self.ruta),
                         {k: v for k, v in diag.ESPERADO_D1.items()})

    def test_sin_parametros_con_conexion_externa(self):
        self.poblar_actual()
        con = sqlite3.connect(self.ruta)
        con.execute("BEGIN IMMEDIATE")
        with diag.fecha_del_sistema(diag.D1, database_real):
            database_real.crear_base(con)
        con.commit()
        con.close()
        self.assertEqual(diag._comercial(self.ruta), diag.ESPERADO_D1)

    def test_habitual_llama_inicializar_sin_argumentos_nuevos(self):
        con = sqlite3.connect(self.ruta)
        con.execute("BEGIN IMMEDIATE")
        with patch.object(database_real, "_inicializar_base") as ini:
            database_real.crear_base(con)
            self.assertEqual(ini.call_args.kwargs, {})
        con.rollback()
        con.close()


class ConservacionComercialTest(Base):
    def test_actual_poblada_conserva_todo(self):
        self.poblar_actual()
        antes = diag._snapshot(self.ruta)
        ctx_antes = diag._contexto(self.ruta)
        migrar(self.ruta, REF1)
        self.assertEqual(diag._snapshot(self.ruta), antes)
        ctx = diag._contexto(self.ruta)
        self.assertEqual(ctx["tablas"]["servicios"], len(diag.FILAS_ACTUALES))
        self.assertEqual(ctx["secuencias"]["servicios"], 99)
        self.assertEqual(ctx["integridad"], [("ok",)])
        self.assertEqual(ctx["fk"], [])
        self.assertEqual(ctx["huella"], diag.HUELLA_ACTUAL)
        self.assertEqual(ctx_antes["huella"], diag.HUELLA_ACTUAL)

    def test_valores_y_tipos_especificos(self):
        self.poblar_actual()
        migrar(self.ruta, REF2)
        filas = {f[0]: f for f in diag._snapshot(self.ruta)}
        # renovable 2 no se normaliza; NULL, fechas vacias/invalidas y estado manual intactos
        indice = {c: i for i, c in enumerate(
            [x for c in diag.COLUMNAS for x in (c, c + "_t")])}
        self.assertEqual(filas[5][indice["renovable"]], 2)
        self.assertEqual(filas[5][indice["fecha_inicio"]], "basura")
        self.assertEqual(filas[4][indice["fecha_inicio"]], None)
        self.assertEqual(filas[4][indice["renovable_t"]], "null")
        self.assertEqual(filas[4][indice["estado_periodo"]], "Cancelado")
        self.assertEqual(filas[4][indice["activo"]], 0)
        self.assertEqual(filas[7][indice["fecha_fin"]], "")
        self.assertEqual(filas[2][indice["estado_periodo"]], "Activo")  # vencido sin recalcular
        self.assertEqual(filas[3][indice["renovable"]], 0)
        self.assertEqual(filas[1][indice["importe"]], 100.5)
        self.assertEqual(filas[1][indice["descuento"]], 0.5)

    def test_base_actual_vacia(self):
        migrar(self.ruta, REF1)
        ctx = diag._contexto(self.ruta)
        self.assertEqual(ctx["tablas"]["servicios"], 0)
        self.assertEqual(ctx["huella"], diag.HUELLA_ACTUAL)
        self.assertEqual(ctx["integridad"], [("ok",)])

    def test_relaciones_con_otras_tablas(self):
        self.poblar_actual()
        con = sqlite3.connect(self.ruta)
        antes = {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                 for t in ("clientes", "servicio_renovaciones", "resumen_conceptos")}
        con.close()
        migrar(self.ruta, REF1)
        con = sqlite3.connect(self.ruta)
        for t, n in antes.items():
            self.assertEqual(con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0], n)
        self.assertEqual(con.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(con.execute("PRAGMA quick_check").fetchall(), [("ok",)])
        con.close()


class AdaptacionHistoricaTest(Base):
    FILAS = [(1, "2025-03-01", "2025-03-31", 1, "Activo"),
             (2, "2025-01-01", "2025-02-01", 0, "Finalizado"),
             (3, None, None, None, "Manual"),
             (4, "", "x", 2, "Activo")]

    def test_ocho_esquemas(self):
        self.assertEqual(len(ESQUEMAS_HISTORICOS), 8)
        for nombre in ESQUEMAS_HISTORICOS:
            with self.subTest(nombre):
                ruta, tiene = self.historica(nombre, self.FILAS if nombre != SIN_FECHAS[0] else None)
                migrar(ruta, REF1)
                filas = diag._comercial(ruta)
                con = sqlite3.connect(ruta)
                self.assertEqual(con.execute("PRAGMA quick_check").fetchall(), [("ok",)])
                self.assertEqual(con.execute("PRAGMA foreign_key_check").fetchall(), [])
                con.close()
                if nombre == SIN_FECHAS[0]:
                    self.assertEqual(filas, {})
                elif tiene:
                    self.assertEqual(filas[1], ("2025-03-01", "2025-03-31", 1, "Activo"))
                    self.assertEqual(filas[2], ("2025-01-01", "2025-02-01", 0, "Finalizado"))
                    self.assertEqual(filas[3], (None, None, None, "Manual"))
                    self.assertEqual(filas[4], ("", "x", 2, "Activo"))
                else:
                    for id_ in (1, 2, 3, 4):
                        self.assertEqual(filas[id_], ("2025-03-15", "2025-04-15", 1, "Activo"))

    def test_huellas_tras_migracion(self):
        esperado = {"build_0_2_2_9b6a850": HUELLA_9B, "build_0_7_8c81526": HUELLA_8C_49,
                    "build_1_7_4994dc6": HUELLA_8C_49}
        for nombre, huella in esperado.items():
            with self.subTest(nombre):
                ruta, _ = self.historica(nombre, self.FILAS)
                migrar(ruta, REF1)
                self.assertEqual(diag._contexto(ruta)["huella"], huella)

    def test_columnas_nuevas_con_fechas_de_referencia_especiales(self):
        casos = {date(2025, 1, 31): "2025-02-28", date(2024, 1, 31): "2024-02-29",
                 date(2025, 12, 15): "2026-01-15", date(2025, 2, 28): "2025-03-28"}
        for ref, fin in casos.items():
            with self.subTest(ref):
                ruta, _ = self.historica("build_0_7_8c81526", self.FILAS)
                migrar(ruta, ref)
                filas = diag._comercial(ruta)
                self.assertEqual(filas[1], (ref.isoformat(), fin, 1, "Activo"))

    def test_una_sola_fecha_nueva_es_ambigua_y_revierte(self):
        ruta, _ = self.historica("build_1_7_4994dc6", self.FILAS)
        con = sqlite3.connect(ruta)
        con.execute("ALTER TABLE servicios RENAME COLUMN fecha_fin TO fin_tmp")
        con.execute("ALTER TABLE servicios DROP COLUMN fin_tmp")
        con.commit()
        con.close()
        con = sqlite3.connect(ruta)
        con.execute("BEGIN IMMEDIATE")
        with self.assertRaises(RuntimeError):
            database_real.crear_base(con, modo_migracion=True, fecha_referencia=REF1)
        con.rollback()
        columnas = [f[1] for f in con.execute("PRAGMA table_info(servicios)")]
        con.close()
        self.assertNotIn("fecha_fin", columnas)


class ReproducibilidadEIdempotenciaTest(Base):
    def test_misma_referencia_distinto_dia_real(self):
        ruta, _ = self.historica("build_0_7_8c81526", AdaptacionHistoricaTest.FILAS)
        copia = ruta + ".c"
        shutil.copy(ruta, copia)
        migrar(ruta, REF1, hoy=date(2030, 1, 1))
        migrar(copia, REF1, hoy=date(2019, 7, 9))
        self.assertEqual(diag._snapshot(ruta), diag._snapshot(copia))

    def test_segunda_ejecucion_otro_dia_y_otra_referencia(self):
        self.poblar_actual()
        migrar(self.ruta, REF1)
        antes = diag._snapshot(self.ruta)
        migrar(self.ruta, REF2, hoy=date(2031, 5, 5))
        self.assertEqual(diag._snapshot(self.ruta), antes)
        ruta, _ = self.historica("build_0_7_8c81526", AdaptacionHistoricaTest.FILAS)
        migrar(ruta, REF1)
        antes = diag._snapshot(ruta)
        migrar(ruta, REF2, hoy=date(2031, 5, 5))
        self.assertEqual(diag._snapshot(ruta), antes)

    def test_sin_update_comercial_en_columnas_preexistentes(self):
        self.poblar_actual()
        e = escrituras_servicios(self.ruta, lambda c: database_real.crear_base(
            c, modo_migracion=True, fecha_referencia=REF1))
        self.assertFalse({x for x in e if x[0] in ("UPDATE", "DELETE")}, e)

    def test_update_solo_en_fechas_de_columnas_nuevas(self):
        ruta, _ = self.historica("build_0_7_8c81526", AdaptacionHistoricaTest.FILAS)
        e = escrituras_servicios(ruta, lambda c: database_real.crear_base(
            c, modo_migracion=True, fecha_referencia=REF1))
        columnas = {x[2] for x in e if x[0] == "UPDATE"}
        self.assertLessEqual(columnas, {"fecha_inicio", "fecha_fin"})
        # segunda ejecucion: sin UPDATE sobre servicios
        e2 = escrituras_servicios(ruta, lambda c: database_real.crear_base(
            c, modo_migracion=True, fecha_referencia=REF2))
        self.assertFalse({x for x in e2 if x[0] == "UPDATE"}, e2)

    def test_modo_habitual_si_actualiza_servicios(self):
        self.poblar_actual()
        with diag.fecha_del_sistema(diag.D1, database_real):
            e = escrituras_servicios(self.ruta, database_real.crear_base)
        self.assertIn(("UPDATE", "servicios", "estado_periodo"), e)

    def test_modo_migracion_no_invoca_recalculo_de_servicios(self):
        import services.servicio_service as ss
        self.poblar_actual()
        with patch.object(ss.ServicioService, "actualizar_estados_periodo") as a, \
                patch.object(ss.ServicioService, "recalcular_estados") as r:
            migrar(self.ruta, REF1)
        a.assert_not_called()
        r.assert_not_called()


class TransaccionesTest(Base):
    def test_sin_transaccion_activa_rechaza(self):
        con = sqlite3.connect(self.ruta)
        with self.assertRaises(ValueError):
            database_real.crear_base(con, modo_migracion=True, fecha_referencia=REF1)
        con.close()

    def test_sin_commit_ni_conexion_adicional_y_rollback_del_llamador(self):
        self.poblar_actual()
        ruta, _ = self.historica("build_0_7_8c81526", AdaptacionHistoricaTest.FILAS)
        con = sqlite3.connect(ruta, factory=diag.ConexionInstrumentada)
        con.execute("BEGIN IMMEDIATE")
        con.execute("INSERT INTO clientes(id) VALUES (50)")
        with patch.object(database_real, "conectar") as conectar, \
                patch.object(sqlite3, "connect") as conectar_sqlite:
            database_real.crear_base(con, modo_migracion=True, fecha_referencia=REF1)
        conectar.assert_not_called()
        conectar_sqlite.assert_not_called()
        self.assertEqual(con.commits, [])
        self.assertTrue(con.in_transaction)
        otro = sqlite3.connect(ruta)
        self.assertEqual([f[1] for f in otro.execute("PRAGMA table_info(servicios)")].count("fecha_inicio"), 0)
        otro.close()
        con.rollback()
        con.close()
        otro = sqlite3.connect(ruta)
        self.assertEqual(otro.execute("SELECT COUNT(*) FROM clientes WHERE id=50").fetchone()[0], 0)
        self.assertNotIn("fecha_inicio", [f[1] for f in otro.execute("PRAGMA table_info(servicios)")])
        self.assertEqual(otro.execute("SELECT COUNT(*) FROM clientes WHERE id=1").fetchone()[0], 1)
        otro.close()

    def test_confirmacion_posterior_por_el_propietario(self):
        ruta, _ = self.historica("build_0_7_8c81526", AdaptacionHistoricaTest.FILAS)
        con = sqlite3.connect(ruta)
        con.execute("BEGIN IMMEDIATE")
        con.execute("INSERT INTO clientes(id) VALUES (50)")
        database_real.crear_base(con, modo_migracion=True, fecha_referencia=REF1)
        con.commit()
        con.close()
        otro = sqlite3.connect(ruta)
        self.assertEqual(otro.execute("SELECT COUNT(*) FROM clientes WHERE id=50").fetchone()[0], 1)
        self.assertEqual(otro.execute(
            "SELECT fecha_inicio FROM servicios WHERE id=1").fetchone()[0], "2025-03-15")
        otro.close()

    def test_fallo_durante_adaptacion_se_propaga_y_no_persiste(self):
        ruta, _ = self.historica("build_0_7_8c81526", AdaptacionHistoricaTest.FILAS)
        con = sqlite3.connect(ruta)
        con.execute("BEGIN IMMEDIATE")
        with patch.object(database_real, "sumar_un_mes", side_effect=RuntimeError("boom")):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                database_real.crear_base(con, modo_migracion=True, fecha_referencia=REF1)
        con.rollback()
        con.close()
        otro = sqlite3.connect(ruta)
        self.assertNotIn("fecha_inicio", [f[1] for f in otro.execute("PRAGMA table_info(servicios)")])
        otro.close()

    def test_sin_conexion_externa_fallo_revierte(self):
        ruta, _ = self.historica("build_0_7_8c81526", AdaptacionHistoricaTest.FILAS)
        with patch.object(database_real, "DB_NAME", ruta), \
                patch.object(database_real, "sumar_un_mes", side_effect=RuntimeError("boom")):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                database_real.crear_base(modo_migracion=True, fecha_referencia=REF1)
        otro = sqlite3.connect(ruta)
        self.assertNotIn("fecha_inicio", [f[1] for f in otro.execute("PRAGMA table_info(servicios)")])
        otro.close()


if __name__ == "__main__":
    unittest.main()
