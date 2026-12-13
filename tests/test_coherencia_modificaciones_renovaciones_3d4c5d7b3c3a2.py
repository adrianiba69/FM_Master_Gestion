"""Coherencia temporal de modificaciones y renovaciones con SQLite ficticia."""

import ast
import inspect
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack, closing
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import database as database_mod
import services.cierre_mensual_service as cierre_mod
import services.servicio_service as servicio_mod
import views.renovaciones as renovaciones_mod
import views.servicios as servicios_mod
from models.servicio import Servicio
from services.servicio_service import ServicioService
from services.sqlite_huella_estructural import calcular_huella_estructural_sqlite


HUELLA_CANONICA = "650cc300b59db14e5621f922cd77a55d08739ec843729bdb61ccf6e33e4b7fa3"


def _reloj_fecha(*referencias):
    class Reloj(date):
        llamadas = []

        @classmethod
        def today(cls):
            indice = len(cls.llamadas)
            referencia = referencias[min(indice, len(referencias) - 1)]
            cls.llamadas.append(referencia)
            return cls(referencia.year, referencia.month, referencia.day)

    return Reloj


def _reloj_datetime(*referencias):
    class Reloj(datetime):
        llamadas = []

        @classmethod
        def now(cls, tz=None):
            indice = len(cls.llamadas)
            referencia = referencias[min(indice, len(referencias) - 1)]
            cls.llamadas.append(referencia)
            return cls(
                referencia.year,
                referencia.month,
                referencia.day,
                referencia.hour,
                referencia.minute,
                referencia.second,
                referencia.microsecond,
                tzinfo=tz or referencia.tzinfo,
            )

    return Reloj


class _CursorRegistrado(sqlite3.Cursor):
    def execute(self, sql, parameters=()):
        self.connection.sentencias.append((sql, parameters))
        return super().execute(sql, parameters)


class _ConexionRegistrada(sqlite3.Connection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.sentencias = []
        self.commits = 0
        self.rollbacks = 0
        self.cierres = 0

    def cursor(self, factory=_CursorRegistrado):
        return super().cursor(factory=factory)

    def commit(self):
        self.commits += 1
        return super().commit()

    def rollback(self):
        self.rollbacks += 1
        return super().rollback()

    def close(self):
        self.cierres += 1
        return super().close()


class CoherenciaModificacionesRenovacionesTest(unittest.TestCase):
    def setUp(self):
        self.temporal = tempfile.TemporaryDirectory()
        self.addCleanup(self._limpiar_temporal)
        self.ruta = Path(self.temporal.name) / "servicios.sqlite"
        self.conexiones = []
        with closing(sqlite3.connect(self.ruta)) as conexion:
            conexion.execute("PRAGMA foreign_keys=ON")
            conexion.execute("BEGIN IMMEDIATE")
            database_mod.crear_base(conexion=conexion)
            conexion.execute(
                "INSERT INTO clientes(id, codigo, razon_social) VALUES (?, ?, ?)",
                (1, "CLIENTE-1", "Cliente ficticio 1"),
            )
            conexion.execute(
                "INSERT INTO clientes(id, codigo, razon_social) VALUES (?, ?, ?)",
                (2, "CLIENTE-2", "Cliente ficticio 2"),
            )
            conexion.commit()

    def _limpiar_temporal(self):
        ruta = Path(self.temporal.name)
        self.temporal.cleanup()
        self.assertFalse(ruta.exists())

    def _parches_servicio(self, reloj, reloj_datetime=None):
        pila = ExitStack()
        pila.enter_context(patch.object(servicio_mod, "date", reloj))
        pila.enter_context(patch.object(servicio_mod, "conectar", self._conectar))
        if reloj_datetime is not None:
            pila.enter_context(patch.object(servicio_mod, "datetime", reloj_datetime))
        return pila

    def _conectar(self):
        conexion = sqlite3.connect(self.ruta, factory=_ConexionRegistrada)
        conexion.execute("PRAGMA foreign_keys=ON")
        self.conexiones.append(conexion)
        return conexion

    def _insertar(
        self,
        id_,
        *,
        cliente_id=1,
        concepto=None,
        descripcion=None,
        cantidad=2,
        importe=25.5,
        descuento=3.5,
        activo=1,
        fecha_inicio="2025-01-15",
        fecha_fin="2025-02-15",
        renovable=1,
        estado="Manual",
    ):
        with closing(sqlite3.connect(self.ruta)) as conexion:
            conexion.execute(
                "INSERT INTO servicios("
                "id, cliente_id, concepto, descripcion, cantidad, importe, descuento, "
                "activo, fecha_inicio, fecha_fin, renovable, estado_periodo"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    id_,
                    cliente_id,
                    concepto or f"Servicio {id_}",
                    descripcion or f"Descripcion {id_}",
                    cantidad,
                    importe,
                    descuento,
                    activo,
                    fecha_inicio,
                    fecha_fin,
                    renovable,
                    estado,
                ),
            )
            conexion.commit()

    def _fila(self, id_, columnas="*"):
        with closing(sqlite3.connect(self.ruta)) as conexion:
            return conexion.execute(
                f"SELECT {columnas} FROM servicios WHERE id=?", (id_,)
            ).fetchone()

    def _snapshot(self):
        with closing(sqlite3.connect(self.ruta)) as conexion:
            return conexion.execute(
                "SELECT * FROM servicios ORDER BY id"
            ).fetchall()

    def _assert_conexiones_cerradas(self):
        for conexion in self.conexiones:
            self.assertEqual(conexion.cierres, 1)
            with self.assertRaises(sqlite3.ProgrammingError):
                _ = conexion.in_transaction

    def _servicio_actualizar(self, id_, **cambios):
        datos = {
            "id": id_,
            "cliente_id": 1,
            "concepto": f"Actualizado {id_}",
            "descripcion": f"Descripcion editada {id_}",
            "cantidad": 4,
            "importe": 80.0,
            "descuento": 7.5,
            "activo": 1,
            "fecha_inicio": "2025-01-15",
            "fecha_fin": "2025-02-15",
            "renovable": 1,
        }
        datos.update(cambios)
        return Servicio(**datos)

    def test_01_actualizar_con_inicio_explicito_captura_una_referencia(self):
        referencia = date(2025, 3, 15)
        self._insertar(1)
        reloj = _reloj_fecha(referencia, date(2025, 3, 16))
        with self._parches_servicio(reloj):
            resultado = ServicioService.actualizar(
                self._servicio_actualizar(
                    1,
                    fecha_inicio="2025-01-01",
                    fecha_fin="2025-03-14",
                    renovable=1,
                )
            )

        self.assertIsNone(resultado)
        self.assertEqual(reloj.llamadas, [referencia])
        self.assertEqual(
            self._fila(1, "fecha_inicio, fecha_fin, estado_periodo"),
            ("2025-01-01", "2025-03-14", "Vencido"),
        )
        self.assertEqual(self.conexiones[0].commits, 1)
        self.assertEqual(self.conexiones[0].cierres, 1)

    def test_02_inicio_omitido_usa_la_misma_fecha_aunque_cambie_el_reloj(self):
        referencia = date(2025, 3, 15)
        self._insertar(1)
        reloj = _reloj_fecha(referencia, date(2025, 3, 16))
        with self._parches_servicio(reloj):
            ServicioService.actualizar(
                self._servicio_actualizar(
                    1,
                    fecha_inicio="",
                    fecha_fin="2025-03-15",
                    renovable=1,
                )
            )

        self.assertEqual(reloj.llamadas, [referencia])
        self.assertEqual(
            self._fila(1, "fecha_inicio, estado_periodo"),
            ("2025-03-15", "Activo"),
        )

    def test_03_limites_de_estado_y_campo_activo_independiente(self):
        referencia = date(2025, 3, 15)
        casos = (
            ("2025-03-14", 1, 1, "Vencido"),
            ("2025-03-14", 0, 0, "Finalizado"),
            ("2025-03-15", 1, 0, "Activo"),
            ("2025-03-16", 0, 1, "Activo"),
        )
        for id_, (fin, renovable, activo, esperado) in enumerate(casos, 1):
            with self.subTest(fin=fin, renovable=renovable, activo=activo):
                self._insertar(id_)
                reloj = _reloj_fecha(referencia)
                with self._parches_servicio(reloj):
                    ServicioService.actualizar(
                        self._servicio_actualizar(
                            id_,
                            fecha_fin=fin,
                            renovable=renovable,
                            activo=activo,
                        )
                    )
                self.assertEqual(
                    self._fila(id_, "estado_periodo, activo, renovable"),
                    (esperado, activo, renovable),
                )
                self.assertEqual(len(reloj.llamadas), 1)

    def test_04_fin_none_vacio_y_espacios_se_deriva_del_inicio(self):
        referencia = date(2025, 1, 1)
        inicios = ("2024-01-31", "2024-12-31", "2023-01-31")
        fines_entrada = (None, "", "   ")
        esperados = ("2024-02-29", "2025-01-31", "2023-02-28")
        for id_, (inicio, fin, esperado) in enumerate(
            zip(inicios, fines_entrada, esperados), 1
        ):
            with self.subTest(inicio=inicio, fin=fin):
                self._insertar(id_)
                reloj = _reloj_fecha(referencia)
                with self._parches_servicio(reloj):
                    ServicioService.actualizar(
                        self._servicio_actualizar(
                            id_, fecha_inicio=inicio, fecha_fin=fin
                        )
                    )
                self.assertEqual(self._fila(id_, "fecha_fin"), (esperado,))

    def test_05_derivacion_de_mes_ano_y_bisiesto(self):
        casos = (
            ("2024-01-31", "2024-02-29"),
            ("2023-01-31", "2023-02-28"),
            ("2024-12-31", "2025-01-31"),
            ("2025-03-31", "2025-04-30"),
        )
        for id_, (inicio, esperado) in enumerate(casos, 1):
            with self.subTest(inicio=inicio):
                self._insertar(id_)
                reloj = _reloj_fecha(date(2020, 1, 1))
                with self._parches_servicio(reloj):
                    ServicioService.actualizar(
                        self._servicio_actualizar(
                            id_, fecha_inicio=inicio, fecha_fin=None
                        )
                    )
                self.assertEqual(self._fila(id_, "fecha_fin"), (esperado,))

    def test_06_fechas_invalidas_fallan_antes_de_conectar(self):
        referencia = date(2025, 3, 15)
        casos = (
            {"fecha_inicio": "2025-02-30", "fecha_fin": "2025-03-01"},
            {"fecha_inicio": "2025-02-01", "fecha_fin": "no-es-fecha"},
        )
        for cambios in casos:
            with self.subTest(cambios=cambios):
                reloj = _reloj_fecha(referencia)
                with patch.object(servicio_mod, "date", reloj), \
                        patch.object(servicio_mod, "conectar") as conectar:
                    with self.assertRaises(ValueError):
                        ServicioService.actualizar(
                            self._servicio_actualizar(1, **cambios)
                        )
                conectar.assert_not_called()
                self.assertEqual(len(reloj.llamadas), 1)

    def test_07_actualizar_conserva_normalizacion_de_flags_escalares(self):
        referencia = date(2025, 3, 15)
        casos = (
            (0, 0, "Finalizado"),
            (False, 0, "Finalizado"),
            (None, 0, "Finalizado"),
            ("", 0, "Finalizado"),
            (1, 1, "Vencido"),
            (True, 1, "Vencido"),
            (2, 1, "Vencido"),
            (-1, 1, "Vencido"),
            ("texto", 1, "Vencido"),
            ("0", 1, "Vencido"),
        )
        for id_, (entrada, guardado, esperado) in enumerate(casos, 1):
            with self.subTest(renovable=entrada):
                self._insertar(id_)
                reloj = _reloj_fecha(referencia)
                with self._parches_servicio(reloj):
                    ServicioService.actualizar(
                        self._servicio_actualizar(
                            id_, fecha_fin="2025-03-14", renovable=entrada
                        )
                    )
                self.assertEqual(
                    self._fila(id_, "renovable, estado_periodo"),
                    (guardado, esperado),
                )

    def test_08_actualizar_conserva_campos_y_no_modifica_otra_fila(self):
        self._insertar(1, concepto="Original", descripcion="Antes")
        self._insertar(2, cliente_id=2, concepto="Ajeno", descripcion="Intacto")
        ajena_antes = self._fila(2)
        reloj = _reloj_fecha(date(2025, 3, 15))
        servicio = self._servicio_actualizar(
            1,
            concepto="Concepto final",
            descripcion="Descripcion final",
            cantidad=7,
            importe=123.45,
            descuento=6.75,
            activo=0,
            fecha_inicio="2025-03-01",
            fecha_fin="2025-03-20",
            renovable=1,
        )
        with self._parches_servicio(reloj):
            ServicioService.actualizar(servicio)

        self.assertEqual(
            self._fila(
                1,
                "concepto, descripcion, cantidad, importe, descuento, activo, "
                "fecha_inicio, fecha_fin, renovable, estado_periodo",
            ),
            (
                "Concepto final",
                "Descripcion final",
                7.0,
                123.45,
                6.75,
                0,
                "2025-03-01",
                "2025-03-20",
                1,
                "Activo",
            ),
        )
        self.assertEqual(self._fila(2), ajena_antes)
        self.assertEqual(self.conexiones[0].commits, 1)
        self.assertEqual(self.conexiones[0].cierres, 1)

    def test_09_id_inexistente_conserva_el_noop_y_retorno_none(self):
        antes = self._snapshot()
        reloj = _reloj_fecha(date(2025, 3, 15))
        with self._parches_servicio(reloj):
            resultado = ServicioService.actualizar(self._servicio_actualizar(999))

        self.assertIsNone(resultado)
        self.assertEqual(self._snapshot(), antes)
        self.assertEqual(self.conexiones[0].commits, 1)
        self.assertEqual(self.conexiones[0].cierres, 1)

    def test_10_renovacion_individual_delega_y_conserva_retorno(self):
        renovacion = {
            "fecha_inicio_nueva": "2025-03-15",
            "fecha_fin_nueva": "2025-04-15",
        }
        with patch.object(
            ServicioService,
            "renovar_periodos",
            return_value={"renovados": [renovacion], "omitidos": 0, "errores": []},
        ) as renovar:
            resultado = ServicioService.renovar_periodo(17)

        renovar.assert_called_once_with([17])
        self.assertEqual(resultado, ("2025-03-15", "2025-04-15"))

    def test_11_renovacion_individual_inexistente_inactiva_y_no_renovable(self):
        self._insertar(1, fecha_fin="2025-02-15", activo=0)
        self._insertar(2, fecha_fin="2025-02-15", renovable=0)
        reloj = _reloj_fecha(date(2025, 3, 15))
        with self._parches_servicio(reloj):
            with self.assertRaisesRegex(ValueError, "Servicio 99: no encontrado"):
                ServicioService.renovar_periodo(99)
            with self.assertRaisesRegex(ValueError, "^No se pudo renovar\\.$"):
                ServicioService.renovar_periodo(1)
            with self.assertRaisesRegex(ValueError, "^No se pudo renovar\\.$"):
                ServicioService.renovar_periodo(2)

        self.assertEqual(len(reloj.llamadas), 3)
        self.assertEqual(
            self._fila(1, "fecha_inicio, fecha_fin, estado_periodo"),
            ("2025-01-15", "2025-02-15", "Manual"),
        )
        self.assertEqual(
            self._fila(2, "fecha_inicio, fecha_fin, estado_periodo"),
            ("2025-01-15", "2025-02-15", "Manual"),
        )

    def test_12_tanda_usa_una_fecha_antes_de_procesar_todas_las_filas(self):
        self._insertar(1, fecha_fin="2025-02-15")
        self._insertar(2, fecha_fin="2025-02-15")
        reloj = _reloj_fecha(date(2025, 3, 15), date(2025, 3, 16))
        original_conectar = self._conectar

        def conectar_tras_captura():
            self.assertEqual(len(reloj.llamadas), 1)
            return original_conectar()

        with patch.object(servicio_mod, "date", reloj), \
                patch.object(servicio_mod, "conectar", conectar_tras_captura):
            resultado = ServicioService.renovar_periodos([1, 2])

        self.assertEqual(len(reloj.llamadas), 1)
        self.assertEqual([r["servicio_id"] for r in resultado["renovados"]], [1, 2])
        self.assertEqual(
            [self._fila(i, "fecha_fin, estado_periodo") for i in (1, 2)],
            [("2025-03-15", "Activo"), ("2025-03-15", "Activo")],
        )
        self.assertEqual(self.conexiones[0].commits, 1)
        self.assertEqual(self.conexiones[0].cierres, 1)

    def test_13_estado_de_renovacion_usa_nueva_fecha_menor_igual_o_mayor(self):
        referencia = date(2025, 3, 15)
        for id_, fin_anterior, fin_nuevo, estado in (
            (1, "2025-02-14", "2025-03-14", "Vencido"),
            (2, "2025-02-15", "2025-03-15", "Activo"),
            (3, "2025-02-16", "2025-03-16", "Activo"),
        ):
            self._insertar(id_, fecha_fin=fin_anterior)
        reloj = _reloj_fecha(referencia)
        with self._parches_servicio(reloj):
            resultado = ServicioService.renovar_periodos([1, 2, 3])

        self.assertEqual(len(reloj.llamadas), 1)
        self.assertEqual(len(resultado["renovados"]), 3)
        self.assertEqual(
            [self._fila(i, "fecha_fin, estado_periodo") for i in (1, 2, 3)],
            [
                ("2025-03-14", "Vencido"),
                ("2025-03-15", "Activo"),
                ("2025-03-16", "Activo"),
            ],
        )

    def test_14_renovacion_ajusta_fin_de_mes_ano_y_bisiesto(self):
        casos = (
            (1, "2024-01-31", "2024-02-29"),
            (2, "2024-12-31", "2025-01-31"),
            (3, "2023-01-31", "2023-02-28"),
        )
        for id_, fin_anterior, _ in casos:
            self._insertar(id_, fecha_fin=fin_anterior)
        reloj = _reloj_fecha(date(2023, 1, 1))
        with self._parches_servicio(reloj):
            resultado = ServicioService.renovar_periodos([1, 2, 3])

        self.assertEqual(len(resultado["renovados"]), 3)
        for id_, _, fin_esperado in casos:
            self.assertEqual(self._fila(id_, "fecha_fin"), (fin_esperado,))

    def test_15_ids_duplicados_orden_omitidos_errores_y_resultado(self):
        self._insertar(2, fecha_fin="2025-02-15")
        self._insertar(1, fecha_fin="2025-02-15")
        self._insertar(3, fecha_fin="2025-02-15", activo=0)
        self._insertar(4, fecha_fin="2025-02-15", renovable=0)
        reloj = _reloj_fecha(date(2025, 3, 15))
        with self._parches_servicio(reloj):
            resultado = ServicioService.renovar_periodos([2, 1, 2, 99, 3, 4])

        self.assertEqual(set(resultado), {"renovados", "omitidos", "errores"})
        self.assertEqual(
            [r["servicio_id"] for r in resultado["renovados"]], [2, 1]
        )
        self.assertEqual(resultado["omitidos"], 2)
        self.assertEqual(resultado["errores"], ["Servicio 99: no encontrado."])
        self.assertEqual(len(reloj.llamadas), 1)
        self.assertEqual(self.conexiones[0].commits, 1)
        self.assertEqual(self.conexiones[0].cierres, 1)

    def test_16_ids_invalidos_fallan_antes_del_reloj_y_la_conexion(self):
        reloj = _reloj_fecha(date(2025, 3, 15))
        with patch.object(servicio_mod, "date", reloj), \
                patch.object(servicio_mod, "conectar") as conectar:
            with self.assertRaises(ValueError):
                ServicioService.renovar_periodos([1, "id-invalido"])

        self.assertEqual(reloj.llamadas, [])
        conectar.assert_not_called()

    def test_17_tanda_vacia_y_sin_elegibles_fija_reloj_y_conserva_resultado(self):
        reloj_vacia = _reloj_fecha(date(2025, 3, 15))
        with self._parches_servicio(reloj_vacia):
            vacia = ServicioService.renovar_periodos([])
        self.assertEqual(vacia, {"renovados": [], "omitidos": 0, "errores": []})
        self.assertEqual(len(reloj_vacia.llamadas), 1)
        self.assertEqual(self.conexiones[-1].commits, 1)

        self._insertar(1, activo=0)
        self._insertar(2, renovable=0)
        reloj_sin_elegibles = _reloj_fecha(date(2025, 3, 15))
        with self._parches_servicio(reloj_sin_elegibles):
            resultado = ServicioService.renovar_periodos([99, 1, 2])
        self.assertEqual(
            resultado,
            {
                "renovados": [],
                "omitidos": 2,
                "errores": ["Servicio 99: no encontrado."],
            },
        )
        self.assertEqual(len(reloj_sin_elegibles.llamadas), 1)
        self.assertEqual(self.conexiones[-1].commits, 1)

    def test_18_historial_y_datos_comerciales_se_conservan(self):
        self._insertar(
            1,
            concepto="Servicio historico",
            descripcion="Descripcion historica",
            cantidad=3,
            importe=125.75,
            descuento=8.25,
            activo=1,
            fecha_inicio="2025-01-15",
            fecha_fin="2025-02-15",
            renovable=1,
            estado="Manual",
        )
        referencia = date(2025, 3, 15)
        reloj = _reloj_fecha(referencia)
        sello = datetime(2025, 3, 15, 10, 11, 12)
        reloj_evento = _reloj_datetime(sello)
        with self._parches_servicio(reloj, reloj_evento):
            resultado = ServicioService.renovar_periodos([1])

        self.assertEqual(len(resultado["renovados"]), 1)
        self.assertEqual(reloj.llamadas, [referencia])
        self.assertEqual(reloj_evento.llamadas, [sello])
        with closing(sqlite3.connect(self.ruta)) as conexion:
            historial = conexion.execute("""
                SELECT servicio_id, cliente_id, fecha_renovacion,
                       fecha_inicio_anterior, fecha_fin_anterior,
                       fecha_inicio_nueva, fecha_fin_nueva,
                       concepto, descripcion, cantidad, importe, descuento
                FROM servicio_renovaciones
            """).fetchone()
            servicio = conexion.execute("""
                SELECT concepto, descripcion, cantidad, importe, descuento,
                       activo, fecha_inicio, fecha_fin, renovable, estado_periodo
                FROM servicios WHERE id=1
            """).fetchone()

        self.assertEqual(
            historial,
            (
                1, 1, "2025-03-15T10:11:12",
                "2025-01-15", "2025-02-15",
                "2025-02-15", "2025-03-15",
                "Servicio historico", "Descripcion historica",
                3.0, 125.75, 8.25,
            ),
        )
        self.assertEqual(
            servicio,
            (
                "Servicio historico", "Descripcion historica",
                3.0, 125.75, 8.25, 1,
                "2025-02-15", "2025-03-15", 1, "Activo",
            ),
        )

    def test_19_timestamps_de_historial_siguen_si_do_individuales(self):
        self._insertar(1)
        self._insertar(2)
        referencia = date(2025, 3, 15)
        sellos = (
            datetime(2025, 3, 15, 10, 0, 1),
            datetime(2025, 3, 15, 10, 0, 2),
        )
        reloj = _reloj_fecha(referencia, date(2025, 3, 16))
        reloj_evento = _reloj_datetime(*sellos)
        with self._parches_servicio(reloj, reloj_evento):
            ServicioService.renovar_periodos([1, 2])

        self.assertEqual(reloj.llamadas, [referencia])
        self.assertEqual(reloj_evento.llamadas, list(sellos))
        with closing(sqlite3.connect(self.ruta)) as conexion:
            fechas = conexion.execute(
                "SELECT fecha_renovacion FROM servicio_renovaciones ORDER BY id"
            ).fetchall()
        self.assertEqual(
            fechas,
            [("2025-03-15T10:00:01",), ("2025-03-15T10:00:02",)],
        )

    def test_20_filas_ajenas_a_la_tanda_permanecen_intactas(self):
        self._insertar(1, fecha_fin="2025-02-15")
        self._insertar(2, cliente_id=2, fecha_fin="2025-02-15")
        antes = self._fila(2)
        reloj = _reloj_fecha(date(2025, 3, 15))
        with self._parches_servicio(reloj):
            resultado = ServicioService.renovar_periodos([1])

        self.assertEqual(len(resultado["renovados"]), 1)
        self.assertEqual(self._fila(2), antes)
        with closing(sqlite3.connect(self.ruta)) as conexion:
            historial = conexion.execute(
                "SELECT servicio_id FROM servicio_renovaciones"
            ).fetchall()
        self.assertEqual(historial, [(1,)])

    def test_21_fecha_historica_invalida_en_fila_posterior_revierte_la_tanda(self):
        referencia = date(2025, 3, 15)
        casos = (None, "", "fecha-malformada")
        for indice, fin_invalido in enumerate(casos):
            with self.subTest(fecha_fin=fin_invalido):
                with closing(sqlite3.connect(self.ruta)) as conexion:
                    conexion.execute("DELETE FROM servicio_renovaciones")
                    conexion.execute("DELETE FROM servicios")
                    conexion.commit()
                self.conexiones.clear()
                self._insertar(1, fecha_fin="2025-02-15")
                self._insertar(2, fecha_fin=fin_invalido)
                antes = self._snapshot()
                reloj = _reloj_fecha(referencia)
                with self._parches_servicio(reloj):
                    with self.assertRaises(ValueError):
                        ServicioService.renovar_periodos([1, 2])

                self.assertEqual(len(reloj.llamadas), 1)
                self.assertEqual(self.conexiones[0].commits, 0)
                self.assertEqual(self.conexiones[0].rollbacks, 1)
                self.assertEqual(self.conexiones[0].cierres, 1)
                self.assertEqual(self._snapshot(), antes)
                with closing(sqlite3.connect(self.ruta)) as conexion:
                    self.assertEqual(
                        conexion.execute(
                            "SELECT COUNT(*) FROM servicio_renovaciones"
                        ).fetchone(),
                        (0,),
                    )
                self.conexiones.clear()

    def test_22_flags_historicos_preservan_renovacion_y_diferencias_sql(self):
        flags = (0, 1, 2, -1, None, "texto")
        for id_, flag in enumerate(flags, 1):
            self._insertar(
                id_,
                fecha_fin="2025-01-15",
                renovable=flag,
                estado="Manual",
            )
        reloj = _reloj_fecha(date(2025, 3, 15))
        with self._parches_servicio(reloj):
            resultado = ServicioService.renovar_periodos([1, 2, 3, 4, 5, 6])

        self.assertEqual(
            [r["servicio_id"] for r in resultado["renovados"]], [2, 3, 4, 6]
        )
        self.assertEqual(resultado["omitidos"], 2)
        self.assertEqual(resultado["errores"], [])
        self.assertEqual(
            [self._fila(i, "renovable, typeof(renovable), estado_periodo") for i in range(1, 7)],
            [
                (0, "integer", "Manual"),
                (1, "integer", "Vencido"),
                (2, "integer", "Vencido"),
                (-1, "integer", "Vencido"),
                (None, "null", "Manual"),
                ("texto", "text", "Vencido"),
            ],
        )
        reloj_proyeccion = _reloj_fecha(date(2025, 3, 15))
        with self._parches_servicio(reloj_proyeccion):
            filas = ServicioService.listar_solo_lectura(1, "2025-03-15")
        proyeccion = {fila[0]: fila[12] for fila in filas}
        self.assertEqual(
            proyeccion,
            {
                1: "Finalizado",
                2: "Vencido",
                3: "Activo",
                4: "Activo",
                5: "Vencido",
                6: "Activo",
            },
        )
        self.assertEqual(
            {id_: estado for id_, estado in ((i, self._fila(i, "estado_periodo")[0]) for i in range(1, 7))},
            {
                1: "Manual",
                2: "Vencido",
                3: "Vencido",
                4: "Vencido",
                5: "Manual",
                6: "Vencido",
            },
        )

    def test_23_fechas_historicas_null_vacias_y_malformadas_siguen_regla_sql(self):
        casos = (
            (1, None, 1, "Activo"),
            (2, "", 0, "Finalizado"),
            (3, "", 1, "Vencido"),
            (4, "", 2, "Activo"),
            (5, "", None, "Vencido"),
            (6, "   ", 0, "Finalizado"),
            (7, "basura", 1, "Activo"),
            (8, "2025-02-31", 1, "Vencido"),
            (9, "2025-02-31", 0, "Finalizado"),
        )
        for id_, fin, renovable, _ in casos:
            self._insertar(
                id_,
                fecha_fin=fin,
                renovable=renovable,
                estado="Manual",
            )

        reloj = _reloj_fecha(date(2025, 3, 15))
        with self._parches_servicio(reloj):
            proyeccion = ServicioService.listar_solo_lectura(1, "2025-03-15")
        estados_esperados = {id_: estado for id_, _, _, estado in casos}
        self.assertEqual(
            {fila[0]: fila[12] for fila in proyeccion},
            estados_esperados,
        )

        with closing(sqlite3.connect(self.ruta)) as conexion:
            conexion.execute("BEGIN IMMEDIATE")
            modificadas = ServicioService.recalcular_estados(
                "2025-03-15", conexion=conexion
            )
            conexion.commit()
        self.assertEqual(modificadas, len(casos))
        self.assertEqual(
            {id_: self._fila(id_, "estado_periodo")[0] for id_, _, _, _ in casos},
            estados_esperados,
        )

    def test_24_actualizacion_normalizada_coincide_con_proyeccion_y_persistencia(self):
        referencia = date(2025, 3, 15)
        casos = (
            (1, "2025-03-14", 0, "Finalizado"),
            (2, "2025-03-14", 1, "Vencido"),
            (3, "2025-03-15", 0, "Activo"),
            (4, "2025-03-16", 1, "Activo"),
        )
        reloj = _reloj_fecha(referencia)
        for id_, fin, renovable, _ in casos:
            self._insertar(id_)
            with self._parches_servicio(reloj):
                ServicioService.actualizar(
                    self._servicio_actualizar(
                        id_, fecha_fin=fin, renovable=renovable
                    )
                )
        with self._parches_servicio(_reloj_fecha(referencia)):
            proyeccion = ServicioService.listar_solo_lectura(1, "2025-03-15")
        self.assertEqual(
            {fila[0]: fila[12] for fila in proyeccion},
            {id_: estado for id_, _, _, estado in casos},
        )
        self.assertEqual(
            {id_: self._fila(id_, "estado_periodo")[0] for id_, _, _, _ in casos},
            {id_: estado for id_, _, _, estado in casos},
        )

    def test_25_operaciones_no_disparan_recalculos_ni_coordinador(self):
        self._insertar(1, fecha_fin="2025-02-15")
        self._insertar(2, fecha_fin="2025-02-15")
        reloj = _reloj_fecha(date(2025, 3, 15))
        with self._parches_servicio(reloj), \
                patch.object(
                    ServicioService,
                    "actualizar_estados_periodo",
                    side_effect=AssertionError("recalculo legacy"),
                ), patch.object(
                    ServicioService,
                    "recalcular_estados",
                    side_effect=AssertionError("recalculo explicito"),
                ):
            ServicioService.actualizar(self._servicio_actualizar(1))
            ServicioService.renovar_periodos([2])

        arbol = ast.parse(Path(servicio_mod.__file__).read_text(encoding="utf-8"))
        metodos = {
            nodo.name: nodo
            for nodo in ast.walk(arbol)
            if isinstance(nodo, ast.FunctionDef)
        }
        prohibidos = {
            "actualizar_estados_periodo",
            "recalcular_estados",
            "coordinador",
            "notificar",
            "ActualizadorEstadosServicios",
        }
        for nombre in ("actualizar", "renovar_periodos"):
            usados = {
                nodo.attr if isinstance(nodo, ast.Attribute) else nodo.id
                for nodo in ast.walk(metodos[nombre])
                if isinstance(nodo, (ast.Attribute, ast.Name))
            }
            self.assertFalse(usados & prohibidos, (nombre, usados & prohibidos))

    def test_26_firmas_publicas_y_regla_sql_se_conservan(self):
        contratos = (
            (ServicioService.actualizar, ("servicio",)),
            (ServicioService.renovar_periodo, ("id_servicio",)),
            (ServicioService.renovar_periodos, ("servicio_ids",)),
            (ServicioService.eliminar, ("id_servicio",)),
            (ServicioService.sumar_un_mes, ("fecha",)),
            (ServicioService.recalcular_estados, ("fecha", "conexion")),
            (ServicioService.listar_solo_lectura, ("cliente_id", "fecha_referencia")),
            (ServicioService.obtener_solo_lectura, ("id_servicio", "fecha_referencia")),
        )
        for metodo, parametros in contratos:
            with self.subTest(metodo=metodo.__name__):
                self.assertEqual(
                    tuple(inspect.signature(metodo).parameters), parametros
                )
        self.assertEqual(
            servicio_mod._ESTADO_PERIODO_SQL,
            """CASE
                WHEN fecha_fin < ? AND COALESCE(renovable, 1)=1 THEN 'Vencido'
                WHEN fecha_fin < ? AND COALESCE(renovable, 1)=0 THEN 'Finalizado'
                ELSE 'Activo'
            END""",
        )

    def test_27_callbacks_individuales_conservan_mensajes_y_recargas_con_dobles(self):
        self._insertar(1)
        self._insertar(2, fecha_fin="2025-02-15")
        self._insertar(3, fecha_fin="2025-02-15", renovable=0)
        referencia = date(2025, 3, 15)

        ventana_modificar = SimpleNamespace(
            obtener_id_seleccionado=Mock(return_value=1),
            obtener_servicio_formulario=Mock(
                return_value=self._servicio_actualizar(
                    1, concepto="Actualizado desde callback"
                )
            ),
            cargar_servicios=Mock(),
            limpiar_formulario=Mock(),
        )
        reloj_modificar = _reloj_fecha(referencia)
        with self._parches_servicio(reloj_modificar), \
                patch.object(servicios_mod.messagebox, "showinfo") as info:
            servicios_mod.ServiciosWindow.modificar_servicio(ventana_modificar)
        ventana_modificar.cargar_servicios.assert_called_once_with(seleccionar_id=1)
        ventana_modificar.limpiar_formulario.assert_not_called()
        self.assertEqual(info.call_args.args[1], "Servicio modificado correctamente.")

        ventana_renovar = SimpleNamespace(
            obtener_id_seleccionado=Mock(return_value=2),
            cargar_servicios=Mock(),
            formatear_fecha=lambda valor: valor,
        )
        reloj_renovar = _reloj_fecha(referencia)
        with self._parches_servicio(reloj_renovar), \
                patch.object(servicios_mod.messagebox, "showinfo") as info:
            servicios_mod.ServiciosWindow.renovar_periodo(ventana_renovar)
        ventana_renovar.cargar_servicios.assert_called_once_with(seleccionar_id=2)
        self.assertEqual(info.call_args.args[0], "Periodo renovado")
        self.assertEqual(
            info.call_args.args[1],
            "Nuevo periodo: 2025-02-15 al 2025-03-15.",
        )

        ventana_no_renovable = SimpleNamespace(
            obtener_id_seleccionado=Mock(return_value=3),
            cargar_servicios=Mock(),
            formatear_fecha=lambda valor: valor,
        )
        with self._parches_servicio(_reloj_fecha(referencia)), \
                patch.object(servicios_mod.messagebox, "showerror") as error:
            servicios_mod.ServiciosWindow.renovar_periodo(ventana_no_renovable)
        self.assertEqual(
            error.call_args.args[:2],
            ("Renovacion", "No se pudo renovar."),
        )
        ventana_no_renovable.cargar_servicios.assert_not_called()

        ventana_inexistente = SimpleNamespace(
            obtener_id_seleccionado=Mock(return_value=99),
            cargar_servicios=Mock(),
            formatear_fecha=lambda valor: valor,
        )
        with self._parches_servicio(_reloj_fecha(referencia)), \
                patch.object(servicios_mod.messagebox, "showerror") as error:
            servicios_mod.ServiciosWindow.renovar_periodo(ventana_inexistente)
        self.assertEqual(
            error.call_args.args[:2],
            ("Renovacion", "Servicio 99: no encontrado."),
        )

    def test_28_callback_multiple_conserva_ids_conteos_y_recarga_con_doble(self):
        self._insertar(1, fecha_fin="2025-02-15")
        self._insertar(2, fecha_fin="2025-02-15")
        ventana = SimpleNamespace(
            seleccionados={2, 1},
            renovaciones_ids=set(),
            cargar_servicios=Mock(),
        )
        reloj = _reloj_fecha(date(2025, 3, 15), date(2025, 3, 16))
        with self._parches_servicio(reloj), \
                patch.object(renovaciones_mod.messagebox, "showinfo") as info:
            renovaciones_mod.RenovacionesFrame.renovar_seleccionados(ventana)

        self.assertEqual(len(ventana.renovaciones_ids), 2)
        ventana.cargar_servicios.assert_called_once_with()
        self.assertEqual(info.call_args.args[0], "Renovaciones")
        self.assertIn("Renovados: 2", info.call_args.args[1])
        self.assertIn("Omitidos: 0", info.call_args.args[1])
        self.assertIn("Errores: 0", info.call_args.args[1])
        self.assertEqual(len(reloj.llamadas), 1)

    def test_29_cierre_selecciona_con_fecha_historica_y_escribe_con_fecha_real(self):
        self._insertar(1, fecha_fin="2025-03-14", renovable=1)
        fecha_cierre = date(2025, 3, 15)
        fecha_real = date(2025, 5, 1)
        reloj = _reloj_fecha(fecha_real, date(2025, 5, 2))
        raiz_cierres = Path(self.temporal.name) / "cierres"
        with patch.object(cierre_mod, "CIERRES_DIR", raiz_cierres), \
                patch.object(cierre_mod, "conectar", self._conectar), \
                self._parches_servicio(reloj):
            cierre = cierre_mod.CierreMensualService(fecha_cierre)
            analisis = cierre.analizar_servicios()
            resultado = cierre.renovar_servicios(True)

        self.assertEqual([item["id"] for item in analisis["vencidos"]], [1])
        self.assertEqual(cierre.fecha, fecha_cierre)
        self.assertEqual(len(reloj.llamadas), 1)
        self.assertEqual(len(resultado["renovados"]), 1)
        self.assertEqual(
            self._fila(1, "fecha_fin, estado_periodo"),
            ("2025-04-14", "Vencido"),
        )

    def test_30_huella_canonica_con_esquema_completo_antes_y_despues(self):
        self._insertar(
            1,
            concepto="Modificar",
            descripcion="Descripcion original",
            cantidad=2,
            importe=25.5,
            descuento=3.5,
            activo=1,
            fecha_inicio="2025-01-01",
            fecha_fin="2025-02-15",
            renovable=1,
            estado="Manual",
        )
        self._insertar(
            2,
            concepto="Renovar",
            descripcion="Descripcion para renovar",
            cantidad=3,
            importe=125.75,
            descuento=8.25,
            activo=1,
            fecha_inicio="2025-01-15",
            fecha_fin="2025-02-15",
            renovable=1,
            estado="Manual",
        )
        referencia = date(2025, 3, 15)
        with closing(sqlite3.connect(self.ruta)) as conexion:
            originales = conexion.execute("""
                SELECT id, concepto, descripcion, cantidad, importe, descuento,
                       activo, fecha_inicio, fecha_fin, renovable, estado_periodo
                FROM servicios WHERE id IN (1, 2) ORDER BY id
            """).fetchall()
            historial_original = conexion.execute(
                "SELECT COUNT(*) FROM servicio_renovaciones"
            ).fetchone()
            antes = calcular_huella_estructural_sqlite(conexion)
        self.assertEqual(
            originales,
            [
                (
                    1, "Modificar", "Descripcion original", 2.0, 25.5, 3.5,
                    1, "2025-01-01", "2025-02-15", 1, "Manual",
                ),
                (
                    2, "Renovar", "Descripcion para renovar", 3.0, 125.75, 8.25,
                    1, "2025-01-15", "2025-02-15", 1, "Manual",
                ),
            ],
        )
        self.assertEqual(historial_original, (0,))
        self.assertTrue(antes.confiable, antes.razones)
        self.assertEqual(antes.huella, HUELLA_CANONICA)

        reloj = _reloj_fecha(referencia, date(2025, 3, 16))
        with self._parches_servicio(reloj):
            ServicioService.actualizar(
                self._servicio_actualizar(
                    1,
                    fecha_inicio="2025-03-01",
                    fecha_fin="2025-03-20",
                    concepto="Modificado",
                    descripcion="Descripcion editada",
                    cantidad=4,
                    importe=80.0,
                    descuento=7.5,
                    activo=0,
                    renovable=1,
                )
            )
            renovacion = ServicioService.renovar_periodos([2])

        self.assertEqual(len(renovacion["renovados"]), 1)
        self.assertEqual(len(reloj.llamadas), 2)
        with closing(sqlite3.connect(self.ruta)) as conexion:
            servicios_persistidos = conexion.execute("""
                SELECT id, concepto, descripcion, cantidad, importe, descuento,
                       activo, fecha_inicio, fecha_fin, renovable, estado_periodo
                FROM servicios WHERE id IN (1, 2) ORDER BY id
            """).fetchall()
            renovacion_id = renovacion["renovados"][0]["renovacion_id"]
            historial_persistido = conexion.execute("""
                SELECT id, servicio_id, cliente_id, fecha_inicio_anterior,
                       fecha_fin_anterior, fecha_inicio_nueva, fecha_fin_nueva,
                       concepto, descripcion, cantidad, importe, descuento
                FROM servicio_renovaciones WHERE id=?
            """, (renovacion_id,)).fetchone()
            despues = calcular_huella_estructural_sqlite(conexion)
            integridad = conexion.execute("PRAGMA integrity_check").fetchall()
            claves_foraneas = conexion.execute("PRAGMA foreign_key_check").fetchall()
        self.assertEqual(
            servicios_persistidos,
            [
                (
                    1, "Modificado", "Descripcion editada", 4, 80.0, 7.5,
                    0, "2025-03-01", "2025-03-20", 1, "Activo",
                ),
                (
                    2, "Renovar", "Descripcion para renovar", 3, 125.75, 8.25,
                    1, "2025-02-15", "2025-03-15", 1, "Vencido",
                ),
            ],
        )
        self.assertNotEqual(servicios_persistidos[0], originales[0])
        self.assertNotEqual(servicios_persistidos[1], originales[1])
        self.assertEqual(
            historial_persistido,
            (
                renovacion_id, 2, 1, "2025-01-15", "2025-02-15",
                "2025-02-15", "2025-03-15", "Renovar",
                "Descripcion para renovar", 3.0, 125.75, 8.25,
            ),
        )
        self.assertEqual(
            (
                historial_persistido[1],
                historial_persistido[5],
                historial_persistido[6],
                historial_persistido[7:],
            ),
            (
                2, servicios_persistidos[1][7], servicios_persistidos[1][8],
                servicios_persistidos[1][1:6],
            ),
        )
        self.assertTrue(despues.confiable, despues.razones)
        self.assertEqual(despues.huella, antes.huella)
        self.assertEqual(despues.huella, HUELLA_CANONICA)
        self.assertEqual(integridad, [("ok",)])
        self.assertEqual(claves_foraneas, [])
        self.assertEqual(self.conexiones[0].commits, 1)
        self.assertEqual(self.conexiones[1].commits, 1)
        self._assert_conexiones_cerradas()


if __name__ == "__main__":
    unittest.main()
