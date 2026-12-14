"""Seguridad transaccional de renovaciones comerciales con SQLite ficticia."""

import dataclasses
import inspect
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

import database
import services.servicio_service as servicio_mod
from services.servicio_service import (
    ErrorTransaccionalRenovacion,
    EstadoConfirmacion,
    EstadoRecursos,
    EstadoRollback,
    RenovacionConfirmadaRecursosError,
    RenovacionConcurrenteError,
    RenovacionInciertaError,
    RenovacionesBloqueadasError,
    ServicioService,
    consumir_senal_recalculo,
)
from services.sqlite_huella_estructural import calcular_huella_estructural_sqlite


HUELLA_CANONICA = "650cc300b59db14e5621f922cd77a55d08739ec843729bdb61ccf6e33e4b7fa3"
REFERENCIA = date(2025, 3, 15)
SELLO = datetime(2025, 3, 15, 10, 11, 12)


class PlanFallos:
    def __init__(self):
        self.eventos = []
        self.fallos = {}
        self.conexiones = []
        self.esperas = {}

    def fallar(self, punto, excepcion, llamada=1):
        self.fallos.setdefault(punto, {})[llamada] = excepcion

    def disparar(self, punto):
        self.eventos.append(punto)
        llamada = sum(1 for evento in self.eventos if evento == punto)
        excepcion = self.fallos.get(punto, {}).get(llamada)
        espera = self.esperas.get(punto)
        if espera is not None:
            entrada, continuar = espera
            entrada.set()
            if not continuar.wait(5):
                raise TimeoutError("Espera controlada agotada")
        if excepcion is not None:
            raise excepcion

    def fabrica(self):
        plan = self

        class Cursor(sqlite3.Cursor):
            def execute(self, sql, parameters=()):
                normalizada = sql.lstrip().split(None, 1)[0].upper()
                accion = {
                    "SELECT": "consulta",
                    "INSERT": "insertar",
                    "UPDATE": "actualizar",
                }.get(normalizada, "sql")
                plan.disparar(accion + "_antes")
                resultado = super().execute(sql, parameters)
                plan.disparar(accion + "_despues")
                return resultado

            def fetchone(self):
                plan.disparar("fetchone")
                return super().fetchone()

            def close(self):
                plan.disparar("cursor_close_antes")
                resultado = super().close()
                plan.disparar("cursor_close_despues")
                return resultado

        class Conexion(sqlite3.Connection):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.cursor_registrado = None
                plan.conexiones.append(self)

            def cursor(self, factory=Cursor):
                plan.disparar("cursor")
                cursor = super().cursor(factory=factory)
                self.cursor_registrado = cursor
                return cursor

            def commit(self):
                plan.disparar("commit_antes")
                resultado = super().commit()
                plan.disparar("commit_despues")
                return resultado

            def rollback(self):
                plan.disparar("rollback_antes")
                resultado = super().rollback()
                plan.disparar("rollback_despues")
                return resultado

            def close(self):
                plan.disparar("close_antes")
                resultado = super().close()
                plan.disparar("close_despues")
                return resultado

        return Conexion


class FechaFija(date):
    llamadas = 0
    valor = REFERENCIA

    @classmethod
    def today(cls):
        cls.llamadas += 1
        return cls.valor


class HoraFija(datetime):
    llamadas = 0
    valores = (SELLO, SELLO.replace(second=13))

    @classmethod
    def now(cls, tz=None):
        indice = min(cls.llamadas, len(cls.valores) - 1)
        cls.llamadas += 1
        return cls.valores[indice].replace(tzinfo=tz)


class SeguridadTransaccionalRenovacionesTest(unittest.TestCase):
    def setUp(self):
        self.temporal = tempfile.TemporaryDirectory()
        self.addCleanup(self._limpiar_temporal)
        self.ruta = Path(self.temporal.name) / "renovaciones.sqlite"
        self.plan = PlanFallos()
        self.llamadas_conectar = 0
        self.bloqueo_anterior = servicio_mod._obtener_bloqueo_renovaciones()
        self._aislar_bloqueo()

        with closing(sqlite3.connect(self.ruta)) as conexion:
            conexion.execute("PRAGMA foreign_keys=ON")
            conexion.execute("BEGIN IMMEDIATE")
            database.crear_base(conexion=conexion)
            conexion.execute(
                "INSERT INTO clientes(id, codigo, razon_social) VALUES (1, 'C-1', 'Cliente ficticio')"
            )
            self._insertar_en(conexion, 1)
            self._insertar_en(conexion, 2)
            conexion.commit()

        self._parche_conectar = patch.object(servicio_mod, "conectar", self._conectar)
        self._parche_conectar.start()
        self.addCleanup(self._parche_conectar.stop)
        self._parche_date = patch.object(servicio_mod, "date", FechaFija)
        self._parche_date.start()
        self.addCleanup(self._parche_date.stop)
        self._parche_datetime = patch.object(servicio_mod, "datetime", HoraFija)
        self._parche_datetime.start()
        self.addCleanup(self._parche_datetime.stop)
        FechaFija.llamadas = 0
        FechaFija.valor = REFERENCIA
        HoraFija.llamadas = 0
        HoraFija.valores = (SELLO, SELLO.replace(second=13))
        self.huella_inicial = self._huella()

    def _aislar_bloqueo(self):
        with servicio_mod._bloqueo_renovaciones_lock:
            servicio_mod._bloqueo_renovaciones = None
        with servicio_mod._reservas_renovaciones_lock:
            servicio_mod._reservas_renovaciones.clear()

    @staticmethod
    def _insertar_en(conexion, servicio_id, **valores):
        fila = {
            "id": servicio_id,
            "cliente_id": 1,
            "concepto": "Servicio {}".format(servicio_id),
            "descripcion": "Descripción histórica {}".format(servicio_id),
            "cantidad": 2,
            "importe": 25.5,
            "descuento": 3.5,
            "activo": 1,
            "fecha_inicio": "2025-01-15",
            "fecha_fin": "2025-02-15",
            "renovable": 1,
            "estado_periodo": "Manual",
        }
        fila.update(valores)
        columnas = tuple(fila)
        conexion.execute(
            "INSERT INTO servicios({}) VALUES ({})".format(
                ", ".join(columnas), ", ".join("?" for _ in columnas)
            ),
            tuple(fila[columna] for columna in columnas),
        )

    def _conectar(self):
        self.llamadas_conectar += 1
        self.plan.disparar("connect")
        return sqlite3.connect(self.ruta, factory=self.plan.fabrica())

    def _limpiar_temporal(self):
        for conexion in self.plan.conexiones:
            try:
                sqlite3.Connection.close(conexion)
            except sqlite3.Error:
                pass
        with servicio_mod._bloqueo_renovaciones_lock:
            servicio_mod._bloqueo_renovaciones = self.bloqueo_anterior
        with servicio_mod._reservas_renovaciones_lock:
            servicio_mod._reservas_renovaciones.clear()
        ruta_temporal = Path(self.temporal.name)
        self.temporal.cleanup()
        self.assertFalse(ruta_temporal.exists())

    def _insertar(self, servicio_id, **valores):
        with closing(sqlite3.connect(self.ruta)) as conexion:
            self._insertar_en(conexion, servicio_id, **valores)
            conexion.commit()

    def _snapshot(self):
        with closing(sqlite3.connect(self.ruta)) as conexion:
            servicios = conexion.execute(
                "SELECT * FROM servicios ORDER BY id"
            ).fetchall()
            historial = conexion.execute(
                "SELECT * FROM servicio_renovaciones ORDER BY id"
            ).fetchall()
            return servicios, historial

    def _fila(self, servicio_id):
        with closing(sqlite3.connect(self.ruta)) as conexion:
            return conexion.execute(
                "SELECT * FROM servicios WHERE id=?", (servicio_id,)
            ).fetchone()

    def _historial(self):
        with closing(sqlite3.connect(self.ruta)) as conexion:
            return conexion.execute(
                "SELECT * FROM servicio_renovaciones ORDER BY id"
            ).fetchall()

    def _huella(self):
        with closing(sqlite3.connect(self.ruta)) as conexion:
            return calcular_huella_estructural_sqlite(conexion)

    def _bloquear_por_commit(self, ids=(1,)):
        self.plan.fallar("commit_antes", RuntimeError("commit no confirmado"))
        with self.assertRaises(RenovacionInciertaError):
            ServicioService.renovar_periodos(ids)
        self.plan.fallos.clear()

    def _assert_estado(self, error, confirmacion, rollback, recursos):
        self.assertIsInstance(error, ErrorTransaccionalRenovacion)
        self.assertEqual(error.estado_confirmacion, confirmacion)
        self.assertEqual(error.estado_rollback, rollback)
        self.assertEqual(error.estado_recursos, recursos)

    def _assert_conexiones_cerradas(self):
        self.assertTrue(self.plan.conexiones)
        for conexion in self.plan.conexiones:
            self.assertIs(servicio_mod._conexion_cerrada(conexion), True)

    def _ejecutar_hilo(self, funcion):
        resultado = []
        errores = []

        def objetivo():
            try:
                resultado.append(funcion())
            except BaseException as error:
                errores.append(error)

        hilo = threading.Thread(target=objetivo)
        hilo.start()
        return hilo, resultado, errores

    def test_01_renovacion_individual_exitosa(self):
        resultado = ServicioService.renovar_periodo(1)
        self.assertEqual(resultado, ("2025-02-15", "2025-03-15"))
        self.assertEqual(len(self._historial()), 1)
        self.assertEqual(self.plan.eventos.count("commit_antes"), 1)

    def test_02_renovacion_multiple_exitosa(self):
        resultado = ServicioService.renovar_periodos([1, 2])
        self.assertEqual(
            [fila["servicio_id"] for fila in resultado["renovados"]], [1, 2]
        )
        self.assertEqual(len(self._historial()), 2)
        self.assertEqual(self.plan.eventos.count("commit_antes"), 1)

    def test_03_retorno_legado_completo_y_timestamp_por_fila(self):
        resultado = ServicioService.renovar_periodos([1, 2])
        self.assertEqual(set(resultado), {"renovados", "omitidos", "errores"})
        self.assertEqual(
            resultado["renovados"],
            [
                {
                    "renovacion_id": 1,
                    "servicio_id": 1,
                    "cliente_id": 1,
                    "fecha_inicio_nueva": "2025-02-15",
                    "fecha_fin_nueva": "2025-03-15",
                },
                {
                    "renovacion_id": 2,
                    "servicio_id": 2,
                    "cliente_id": 1,
                    "fecha_inicio_nueva": "2025-02-15",
                    "fecha_fin_nueva": "2025-03-15",
                },
            ],
        )
        self.assertEqual(HoraFija.llamadas, 2)
        self.assertEqual(
            [fila[3] for fila in self._historial()],
            ["2025-03-15T10:11:12", "2025-03-15T10:11:13"],
        )

    def test_04_ids_invalidos_fallan_antes_de_reloj_y_conexion(self):
        with self.assertRaises(ValueError):
            ServicioService.renovar_periodos([1, "id-invalido"])
        self.assertEqual(FechaFija.llamadas, 0)
        self.assertEqual(self.llamadas_conectar, 0)

    def test_05_ids_duplicados_conservan_orden_historico(self):
        resultado = ServicioService.renovar_periodos([2, 1, 2])
        self.assertEqual(
            [fila["servicio_id"] for fila in resultado["renovados"]], [2, 1]
        )
        self.assertEqual(
            [fila[1] for fila in self._historial()], [2, 1]
        )

    def test_06_tanda_vacia_conserva_resultado_y_commit_historico(self):
        resultado = ServicioService.renovar_periodos([])
        self.assertEqual(resultado, {"renovados": [], "omitidos": 0, "errores": []})
        self.assertEqual(FechaFija.llamadas, 1)
        self.assertEqual(self.plan.eventos.count("commit_antes"), 1)

    def test_07_inexistentes_e_inelegibles_conservan_resultado(self):
        self._insertar(3, activo=0)
        resultado = ServicioService.renovar_periodos([99, 3])
        self.assertEqual(
            resultado,
            {
                "renovados": [],
                "omitidos": 1,
                "errores": ["Servicio 99: no encontrado."],
            },
        )
        self.assertEqual(self.plan.eventos.count("commit_antes"), 1)

    def test_08_fallo_de_conexion_no_inicia_ni_bloquea_si_no_hay_recursos(self):
        error = OSError("conexión ficticia fallida")
        self.plan.fallar("connect", error)
        with self.assertRaises(OSError) as contexto:
            ServicioService.renovar_periodos([1])
        self.assertIs(contexto.exception, error)
        self.assertIsNone(servicio_mod._obtener_bloqueo_renovaciones())

    def test_09_fallo_de_cursor_cierra_conexion_y_preserva_causa(self):
        error = RuntimeError("cursor ficticio fallido")
        self.plan.fallar("cursor", error)
        with self.assertRaises(RuntimeError) as contexto:
            ServicioService.renovar_periodos([1])
        self.assertIs(contexto.exception, error)
        self.assertEqual(self.plan.eventos.count("close_antes"), 1)
        self._assert_conexiones_cerradas()

    def test_10_fallos_de_consulta_y_fetchone_no_hacen_escritura(self):
        for punto in ("consulta_antes", "fetchone"):
            with self.subTest(punto=punto):
                error = sqlite3.OperationalError("lectura ficticia fallida")
                self.plan.fallos.clear()
                self.plan.fallar(punto, error)
                self.plan.eventos.clear()
                with self.assertRaises(sqlite3.OperationalError) as contexto:
                    ServicioService.renovar_periodos([1])
                self.assertIs(contexto.exception, error)
                self.assertNotIn("insertar_antes", self.plan.eventos)
                self.assertNotIn("rollback_antes", self.plan.eventos)
                self.assertIs(
                    servicio_mod._conexion_cerrada(self.plan.conexiones[-1]), True
                )

    def test_11_fallo_al_insertar_revierte_y_preserva_error_original(self):
        error = sqlite3.IntegrityError("historial ficticio")
        self.plan.fallar("insertar_despues", error)
        antes = self._snapshot()
        with self.assertRaises(sqlite3.IntegrityError) as contexto:
            ServicioService.renovar_periodos([1])
        self.assertIs(contexto.exception, error)
        self.assertEqual(self.plan.eventos.count("rollback_antes"), 1)
        self.assertEqual(self._snapshot(), antes)

    def test_12_fallo_al_actualizar_servicio_revierte_el_historial(self):
        error = sqlite3.OperationalError("actualización ficticia")
        self.plan.fallar("actualizar_despues", error)
        antes = self._snapshot()
        with self.assertRaises(sqlite3.OperationalError) as contexto:
            ServicioService.renovar_periodos([1])
        self.assertIs(contexto.exception, error)
        self.assertEqual(self.plan.eventos.count("rollback_antes"), 1)
        self.assertEqual(self._snapshot(), antes)

    def test_13_fallo_parcial_revierte_toda_la_tanda(self):
        error = RuntimeError("falla tras actualizar la segunda fila")
        self.plan.fallar("actualizar_despues", error, llamada=2)
        antes = self._snapshot()
        with self.assertRaises(RuntimeError):
            ServicioService.renovar_periodos([1, 2])
        self.assertEqual(self._snapshot(), antes)
        self.assertEqual(self.plan.eventos.count("rollback_antes"), 1)
        self.assertNotIn("commit_antes", self.plan.eventos)

    def test_14_rollback_confirmado_no_se_downgrade_por_el_cierre(self):
        conexion = self._conectar()
        conexion.execute("UPDATE servicios SET estado_periodo='Temporal' WHERE id=1")
        self.plan.fallar("close_antes", OSError("primer cierre"), llamada=1)
        antes = self._snapshot()
        limpieza = servicio_mod._limpiar_transaccion_renovacion(
            conexion, None, revertir=True
        )
        self.assertEqual(limpieza.rollback, EstadoRollback.CONFIRMADO)
        self.assertEqual(limpieza.recursos, EstadoRecursos.LIBERADOS)
        self.assertEqual(self._snapshot(), antes)
        self.assertEqual(self.plan.eventos.count("rollback_antes"), 1)
        self.assertEqual(self.plan.eventos.count("close_antes"), 2)

    def test_15_rollback_no_verificado_es_incierto_y_bloquea(self):
        self.plan.fallar("insertar_despues", RuntimeError("DML fallido"))
        self.plan.fallar("rollback_antes", OSError("rollback fallido"), llamada=1)
        self.plan.fallar("rollback_antes", OSError("rollback sigue fallando"), llamada=2)
        with self.assertRaises(RenovacionInciertaError) as contexto:
            ServicioService.renovar_periodos([1])
        self._assert_estado(
            contexto.exception,
            EstadoConfirmacion.INCIERTA,
            EstadoRollback.NO_VERIFICADO,
            EstadoRecursos.LIBERADOS,
        )
        self.assertIsNotNone(servicio_mod._obtener_bloqueo_renovaciones())

    def test_16_rollback_confirmado_y_cierre_no_verificable_conservan_ambos_estados(self):
        self.plan.fallar("insertar_despues", RuntimeError("DML fallido"))
        self.plan.fallar("close_antes", OSError("cierre"), llamada=1)
        self.plan.fallar("close_antes", OSError("cierre"), llamada=2)
        antes = self._snapshot()
        with self.assertRaises(ErrorTransaccionalRenovacion) as contexto:
            ServicioService.renovar_periodos([1])
        self._assert_estado(
            contexto.exception,
            EstadoConfirmacion.REVERTIDA,
            EstadoRollback.CONFIRMADO,
            EstadoRecursos.NO_VERIFICADOS,
        )
        self.assertEqual(self._snapshot(), antes)
        self.assertIsNotNone(servicio_mod._obtener_bloqueo_renovaciones())

    def test_17_fallo_antes_de_confirmar_commit_es_incierto_sin_rollback(self):
        self.plan.fallar("commit_antes", sqlite3.OperationalError("commit"))
        antes = self._snapshot()
        with self.assertRaises(RenovacionInciertaError) as contexto:
            ServicioService.renovar_periodos([1])
        self._assert_estado(
            contexto.exception,
            EstadoConfirmacion.INCIERTA,
            EstadoRollback.NO_REALIZADO,
            EstadoRecursos.LIBERADOS,
        )
        self.assertEqual(self._snapshot(), antes)
        self.assertNotIn("rollback_antes", self.plan.eventos)

    def test_18_commit_que_persiste_y_luego_lanza_sigue_siendo_incierto(self):
        error = OSError("respuesta perdida después del commit")
        self.plan.fallar("commit_despues", error)
        with self.assertRaises(RenovacionInciertaError) as contexto:
            ServicioService.renovar_periodos([1])
        self.assertIs(contexto.exception.__cause__, error)
        self.assertEqual(contexto.exception.resultado_legado, None)
        self.assertEqual(len(self._historial()), 1)
        self.assertNotIn("rollback_antes", self.plan.eventos)

    def test_19_no_se_repite_commit_si_el_commit_lanza(self):
        self.plan.fallar("commit_antes", RuntimeError("commit"))
        with self.assertRaises(RenovacionInciertaError):
            ServicioService.renovar_periodos([1])
        self.assertEqual(self.plan.eventos.count("commit_antes"), 1)

    def test_20_no_hay_rollback_posterior_a_commit_incierto(self):
        self.plan.fallar("commit_antes", RuntimeError("commit"))
        with self.assertRaises(RenovacionInciertaError):
            ServicioService.renovar_periodos([1])
        self.assertNotIn("rollback_antes", self.plan.eventos)
        self.assertTrue(all(evento != "rollback_despues" for evento in self.plan.eventos))

    def test_21_commit_confirmado_y_cierre_verificado_devuelven_resultado(self):
        resultado = ServicioService.renovar_periodos([1])
        self.assertEqual(len(resultado["renovados"]), 1)
        self.assertEqual(self.plan.eventos.count("commit_antes"), 1)
        self.assertEqual(self.plan.eventos.count("close_antes"), 1)
        self.assertIsNone(servicio_mod._obtener_bloqueo_renovaciones())
        self._assert_conexiones_cerradas()

    def test_22_primer_fallo_de_cierre_recuperable_no_cambia_exito(self):
        self.plan.fallar("close_antes", OSError("primer cierre"), llamada=1)
        resultado = ServicioService.renovar_periodos([1])
        self.assertEqual(len(resultado["renovados"]), 1)
        self.assertEqual(self.plan.eventos.count("close_antes"), 2)
        self.assertIsNone(servicio_mod._obtener_bloqueo_renovaciones())
        self._assert_conexiones_cerradas()

    def test_23_cierre_no_verificable_informa_commit_confirmado_y_bloquea(self):
        self.plan.fallar("close_antes", OSError("cierre"), llamada=1)
        self.plan.fallar("close_antes", OSError("cierre"), llamada=2)
        with self.assertRaises(RenovacionConfirmadaRecursosError) as contexto:
            ServicioService.renovar_periodos([1])
        self._assert_estado(
            contexto.exception,
            EstadoConfirmacion.CONFIRMADA,
            EstadoRollback.NO_REALIZADO,
            EstadoRecursos.NO_VERIFICADOS,
        )
        self.assertEqual(len(self._historial()), 1)
        self.assertIsNotNone(servicio_mod._obtener_bloqueo_renovaciones())

    def test_24_error_de_recursos_confirmados_conserva_resultado_legado(self):
        self.plan.fallar("close_antes", OSError("cierre"), llamada=1)
        self.plan.fallar("close_antes", OSError("cierre"), llamada=2)
        with self.assertRaises(RenovacionConfirmadaRecursosError) as contexto:
            ServicioService.renovar_periodos([1])
        legado = contexto.exception.resultado_legado
        self.assertEqual(len(legado["renovados"]), 1)
        self.assertEqual(legado["omitidos"], 0)
        self.assertEqual(legado["errores"], [])

    def test_25_causa_original_se_encadena_y_no_se_sustituye(self):
        error = sqlite3.OperationalError("fallo de commit original")
        self.plan.fallar("commit_antes", error)
        with self.assertRaises(RenovacionInciertaError) as contexto:
            ServicioService.renovar_periodos([1])
        self.assertIs(contexto.exception.causa_original, error)
        self.assertIs(contexto.exception.__cause__, error)

    def test_26_baseexception_previo_al_commit_se_propaga_tras_rollback(self):
        error = KeyboardInterrupt("interrupción antes del commit")
        self.plan.fallar("insertar_despues", error)
        antes = self._snapshot()
        with self.assertRaises(KeyboardInterrupt) as contexto:
            ServicioService.renovar_periodos([1])
        self.assertIs(contexto.exception, error)
        self.assertEqual(self._snapshot(), antes)
        self.assertEqual(self.plan.eventos.count("rollback_antes"), 1)
        self.assertIsNone(servicio_mod._obtener_bloqueo_renovaciones())

    def test_27_baseexception_durante_commit_se_propaga_y_bloquea(self):
        error = KeyboardInterrupt("interrupción durante commit")
        self.plan.fallar("commit_antes", error)
        with self.assertRaises(KeyboardInterrupt) as contexto:
            ServicioService.renovar_periodos([1])
        self.assertIs(contexto.exception, error)
        self.assertIsNotNone(servicio_mod._obtener_bloqueo_renovaciones())
        self.assertNotIn("rollback_antes", self.plan.eventos)

    def test_28_baseexception_despues_del_commit_bloquea_aunque_cierre_verifique(self):
        for punto in ("close_antes", "close_despues"):
            with self.subTest(punto=punto):
                self._aislar_bloqueo()
                self.plan.fallos.clear()
                self.plan.eventos.clear()
                error = KeyboardInterrupt("interrupción posterior al commit")
                self.plan.fallar(punto, error)
                with self.assertRaises(KeyboardInterrupt) as contexto:
                    ServicioService.renovar_periodos([1 if punto == "close_antes" else 2])
                self.assertIs(contexto.exception, error)
                bloqueo = servicio_mod._obtener_bloqueo_renovaciones()
                self.assertEqual(bloqueo.confirmacion, EstadoConfirmacion.CONFIRMADA)
                self.assertEqual(bloqueo.recursos, EstadoRecursos.LIBERADOS)
        self.assertEqual(len(self._historial()), 2)

    def test_29_bloqueo_se_establece_antes_de_propagar_incertidumbre(self):
        self.plan.fallar("commit_antes", RuntimeError("commit"))
        with self.assertRaises(RenovacionInciertaError):
            ServicioService.renovar_periodos([1])
        bloqueo = servicio_mod._obtener_bloqueo_renovaciones()
        self.assertIsNotNone(bloqueo)
        self.assertEqual(bloqueo.confirmacion, EstadoConfirmacion.INCIERTA)

    def test_30_bloquea_renovacion_individual(self):
        self._bloquear_por_commit()
        llamadas = self.llamadas_conectar
        with self.assertRaises(RenovacionesBloqueadasError):
            ServicioService.renovar_periodo(1)
        self.assertEqual(self.llamadas_conectar, llamadas)

    def test_31_bloquea_renovacion_multiple(self):
        self._bloquear_por_commit()
        llamadas = self.llamadas_conectar
        with self.assertRaises(RenovacionesBloqueadasError):
            ServicioService.renovar_periodos([1, 2])
        self.assertEqual(self.llamadas_conectar, llamadas)

    def test_32_bloqueo_no_depende_de_los_ids_afectados(self):
        self._bloquear_por_commit()
        llamadas = self.llamadas_conectar
        with self.assertRaises(RenovacionesBloqueadasError):
            ServicioService.renovar_periodos([987654])
        self.assertEqual(self.llamadas_conectar, llamadas)

    def test_33_solicitudes_bloqueadas_no_abren_conexiones(self):
        self._bloquear_por_commit()
        llamadas = self.llamadas_conectar
        for solicitar in (
            lambda: ServicioService.renovar_periodo(2),
            lambda: ServicioService.renovar_periodos([2]),
        ):
            with self.assertRaises(RenovacionesBloqueadasError):
                solicitar()
        self.assertEqual(self.llamadas_conectar, llamadas)

    def test_34_cambiar_fecha_no_elimina_bloqueo(self):
        self._bloquear_por_commit()
        FechaFija.valor = date(2031, 1, 1)
        with self.assertRaises(RenovacionesBloqueadasError):
            ServicioService.renovar_periodos([1])
        self.assertEqual(servicio_mod._obtener_bloqueo_renovaciones().motivo,
                         "resultado_requiere_verificacion")

    def test_35_una_consulta_no_elimina_bloqueo(self):
        self._bloquear_por_commit()
        with closing(sqlite3.connect(self.ruta)) as conexion:
            self.assertEqual(
                conexion.execute("SELECT COUNT(*) FROM servicios").fetchone(),
                (2,),
            )
        with self.assertRaises(RenovacionesBloqueadasError):
            ServicioService.renovar_periodos([1])

    def test_36_bloqueo_no_retiene_excepciones_conexiones_ni_cursores(self):
        self._bloquear_por_commit()
        bloqueo = servicio_mod._obtener_bloqueo_renovaciones()
        self.assertTrue(dataclasses.is_dataclass(bloqueo))
        for campo in dataclasses.fields(bloqueo):
            valor = getattr(bloqueo, campo.name)
            self.assertNotIsInstance(valor, BaseException)
            self.assertNotIsInstance(valor, sqlite3.Connection)
            self.assertNotIsInstance(valor, sqlite3.Cursor)

    def test_37_renovacion_exitosa_persiste_en_sqlite_ficticia(self):
        antes = self._fila(1)
        ServicioService.renovar_periodos([1])
        despues = self._fila(1)
        self.assertNotEqual(despues, antes)
        self.assertEqual(
            (despues[8], despues[9], despues[11]),
            ("2025-02-15", "2025-03-15", "Activo"),
        )
        self.assertEqual(len(self._historial()), 1)

    def test_38_reversion_real_de_tanda_parcial_no_duplica_historial(self):
        error = RuntimeError("falla en segunda actualización")
        self.plan.fallar("actualizar_despues", error, llamada=2)
        antes = self._snapshot()
        with self.assertRaises(RuntimeError):
            ServicioService.renovar_periodos([1, 2])
        self.assertEqual(self._snapshot(), antes)
        self.assertEqual(self._historial(), [])

    def test_39_commit_real_seguido_de_excepcion_permanece_incierto_y_persistido(self):
        self.plan.fallar("commit_despues", RuntimeError("respuesta perdida"))
        antes = self._fila(1)
        with self.assertRaises(RenovacionInciertaError):
            ServicioService.renovar_periodos([1])
        self.assertNotEqual(self._fila(1), antes)
        self.assertEqual(len(self._historial()), 1)
        self.assertEqual(self.plan.eventos.count("commit_antes"), 1)
        self.assertNotIn("rollback_antes", self.plan.eventos)
        bloqueo = servicio_mod._obtener_bloqueo_renovaciones()
        self.assertEqual(bloqueo.confirmacion, EstadoConfirmacion.INCIERTA)
        fila_confirmada = self._fila(1)
        historial_confirmado = self._historial()
        self.assertEqual((fila_confirmada[8], fila_confirmada[9], fila_confirmada[11]),
                         ("2025-02-15", "2025-03-15", "Activo"))
        self.assertEqual(len(historial_confirmado), 1)

    def test_40_segunda_solicitud_bloqueada_no_duplica_historial(self):
        self.plan.fallar("commit_despues", RuntimeError("respuesta perdida"))
        with self.assertRaises(RenovacionInciertaError):
            ServicioService.renovar_periodos([1])
        self.plan.fallos.clear()
        conexiones = self.llamadas_conectar
        commits = self.plan.eventos.count("commit_antes")
        with self.assertRaises(RenovacionesBloqueadasError):
            ServicioService.renovar_periodo(1)
        self.assertEqual(len(self._historial()), 1)
        self.assertEqual(self.llamadas_conectar, conexiones)
        self.assertEqual(self.plan.eventos.count("commit_antes"), commits)
        self.assertNotIn("rollback_antes", self.plan.eventos)
        fila = self._fila(1)
        self.assertEqual((fila[8], fila[9], fila[11]),
                         ("2025-02-15", "2025-03-15", "Activo"))

    def test_41_conserva_fechas_flags_y_campos_comerciales(self):
        self._insertar(
            3,
            concepto="Histórico",
            descripcion="No modificar",
            cantidad=7,
            importe=99.25,
            descuento=4.5,
            activo=2,
            renovable=-1,
        )
        ServicioService.renovar_periodos([3])
        fila = self._fila(3)
        self.assertEqual(
            (fila[2], fila[3], fila[4], fila[5], fila[6], fila[7], fila[10]),
            ("Histórico", "No modificar", 7.0, 99.25, 4.5, 2, -1),
        )
        self.assertEqual((fila[8], fila[9], fila[11]),
                         ("2025-02-15", "2025-03-15", "Activo"))
        historial = self._historial()[0]
        self.assertEqual(
            historial[8:13],
            ("Histórico", "No modificar", 7.0, 99.25, 4.5),
        )
        self.assertEqual((FechaFija.llamadas, HoraFija.llamadas), (1, 1))

    def test_42_huella_estructural_completa_se_conserva(self):
        self.assertTrue(self.huella_inicial.confiable, self.huella_inicial.razones)
        self.assertEqual(self.huella_inicial.huella, HUELLA_CANONICA)
        ServicioService.renovar_periodos([1])
        despues = self._huella()
        self.assertTrue(despues.confiable, despues.razones)
        self.assertEqual(despues.huella, self.huella_inicial.huella)
        self.assertEqual(despues.huella, HUELLA_CANONICA)

    def test_43_integridad_y_claves_foraneas_se_conservan(self):
        ServicioService.renovar_periodos([1, 2])
        with closing(sqlite3.connect(self.ruta)) as conexion:
            integridad = conexion.execute("PRAGMA integrity_check").fetchall()
            claves = conexion.execute("PRAGMA foreign_key_check").fetchall()
        self.assertEqual(integridad, [("ok",)])
        self.assertEqual(claves, [])

    def test_44_conexiones_cursores_y_archivo_temporal_se_liberan(self):
        ServicioService.renovar_periodos([1])
        self._assert_conexiones_cerradas()
        cursor = self.plan.conexiones[0].cursor_registrado
        with self.assertRaises(sqlite3.ProgrammingError):
            cursor.execute("SELECT 1")
        self.assertTrue(Path(self.temporal.name).exists())
        ruta_temporal = Path(self.temporal.name)
        self.temporal.cleanup()
        self.assertFalse(ruta_temporal.exists())

    def test_45_recalculo_y_otras_operaciones_conservan_sus_contratos(self):
        resultado = ServicioService.recalcular_estados("2025-03-15")
        senal = consumir_senal_recalculo()
        self.assertGreaterEqual(resultado, 0)
        self.assertFalse(senal.confirmacion_desconocida)
        self.assertIsNone(senal.rollback)
        self.assertFalse(senal.recursos_sin_liberar)
        self.assertIsNone(servicio_mod._obtener_bloqueo_renovaciones())
        self.assertEqual(
            {
                nombre: tuple(inspect.signature(getattr(ServicioService, nombre)).parameters)
                for nombre in ("guardar", "actualizar", "eliminar", "renovar_periodo", "renovar_periodos")
            },
            {
                "guardar": ("servicio",),
                "actualizar": ("servicio",),
                "eliminar": ("id_servicio",),
                "renovar_periodo": ("id_servicio",),
                "renovar_periodos": ("servicio_ids",),
            },
        )
        for nombre in ("guardar", "actualizar", "eliminar"):
            self.assertNotIn(
                "_limpiar_transaccion_renovacion",
                inspect.getsource(getattr(ServicioService, nombre)),
            )

    def test_46_segunda_renovacion_rechazada_antes_de_conectar(self):
        entrada, continuar = threading.Event(), threading.Event()
        self.plan.esperas["connect"] = (entrada, continuar)
        hilo, resultado, errores = self._ejecutar_hilo(
            lambda: ServicioService.renovar_periodos([1])
        )
        self.assertTrue(entrada.wait(5))
        conexiones = self.llamadas_conectar
        with self.assertRaises(RenovacionConcurrenteError):
            ServicioService.renovar_periodos([2])
        self.assertEqual(self.llamadas_conectar, conexiones)
        continuar.set()
        hilo.join(5)
        self.assertFalse(hilo.is_alive())
        self.assertEqual(errores, [])

    def test_47_segunda_renovacion_rechazada_durante_dml(self):
        entrada, continuar = threading.Event(), threading.Event()
        self.plan.esperas["consulta_antes"] = (entrada, continuar)
        hilo, _, errores = self._ejecutar_hilo(
            lambda: ServicioService.renovar_periodos([1])
        )
        self.assertTrue(entrada.wait(5))
        with self.assertRaises(RenovacionConcurrenteError):
            ServicioService.renovar_periodos([2])
        continuar.set()
        hilo.join(5)
        self.assertFalse(hilo.is_alive())
        self.assertEqual(errores, [])

    def test_48_segunda_renovacion_rechazada_durante_commit(self):
        entrada, continuar = threading.Event(), threading.Event()
        self.plan.esperas["commit_antes"] = (entrada, continuar)
        hilo, _, errores = self._ejecutar_hilo(
            lambda: ServicioService.renovar_periodos([1])
        )
        self.assertTrue(entrada.wait(5))
        with self.assertRaises(RenovacionConcurrenteError):
            ServicioService.renovar_periodos([2])
        continuar.set()
        hilo.join(5)
        self.assertFalse(hilo.is_alive())
        self.assertEqual(errores, [])

    def test_49_segunda_renovacion_rechazada_durante_cierre(self):
        entrada, continuar = threading.Event(), threading.Event()
        self.plan.esperas["close_antes"] = (entrada, continuar)
        hilo, _, errores = self._ejecutar_hilo(
            lambda: ServicioService.renovar_periodos([1])
        )
        self.assertTrue(entrada.wait(5))
        with self.assertRaises(RenovacionConcurrenteError):
            ServicioService.renovar_periodos([2])
        continuar.set()
        hilo.join(5)
        self.assertFalse(hilo.is_alive())
        self.assertEqual(errores, [])

    def test_50_renovacion_individual_frente_a_multiple(self):
        entrada, continuar = threading.Event(), threading.Event()
        self.plan.esperas["connect"] = (entrada, continuar)
        hilo, _, _ = self._ejecutar_hilo(
            lambda: ServicioService.renovar_periodo(1)
        )
        self.assertTrue(entrada.wait(5))
        with self.assertRaises(RenovacionConcurrenteError):
            ServicioService.renovar_periodos([2])
        continuar.set()
        hilo.join(5)
        self.assertFalse(hilo.is_alive())

    def test_51_renovacion_multiple_frente_a_individual(self):
        entrada, continuar = threading.Event(), threading.Event()
        self.plan.esperas["connect"] = (entrada, continuar)
        hilo, _, _ = self._ejecutar_hilo(
            lambda: ServicioService.renovar_periodos([1, 2])
        )
        self.assertTrue(entrada.wait(5))
        with self.assertRaises(RenovacionConcurrenteError):
            ServicioService.renovar_periodo(1)
        continuar.set()
        hilo.join(5)
        self.assertFalse(hilo.is_alive())

    def test_52_solicitudes_sobre_ids_diferentes_se_rechazan(self):
        entrada, continuar = threading.Event(), threading.Event()
        self.plan.esperas["connect"] = (entrada, continuar)
        hilo, _, _ = self._ejecutar_hilo(
            lambda: ServicioService.renovar_periodos([1])
        )
        self.assertTrue(entrada.wait(5))
        with self.assertRaises(RenovacionConcurrenteError):
            ServicioService.renovar_periodos([987654])
        continuar.set()
        hilo.join(5)
        self.assertFalse(hilo.is_alive())

    def test_53_solicitud_concurrente_rechazada_sin_nueva_conexion(self):
        entrada, continuar = threading.Event(), threading.Event()
        self.plan.esperas["connect"] = (entrada, continuar)
        hilo, _, _ = self._ejecutar_hilo(
            lambda: ServicioService.renovar_periodos([1])
        )
        self.assertTrue(entrada.wait(5))
        conexiones = self.llamadas_conectar
        with self.assertRaises(RenovacionConcurrenteError):
            ServicioService.renovar_periodos([2])
        self.assertEqual(self.llamadas_conectar, conexiones)
        continuar.set()
        hilo.join(5)
        self.assertFalse(hilo.is_alive())

    def test_54_operacion_exitosa_libera_exclusion_y_permite_siguiente(self):
        resultado = ServicioService.renovar_periodos([1])
        self.assertEqual(len(resultado["renovados"]), 1)
        resultado = ServicioService.renovar_periodos([1])
        self.assertEqual(len(resultado["renovados"]), 1)
        self.assertEqual(len(self._historial()), 2)

    def test_55_operacion_incierta_sigue_bloqueada_despues_de_liberar_exclusion(self):
        self._bloquear_por_commit()
        with self.assertRaises(RenovacionesBloqueadasError):
            ServicioService.renovar_periodo(1)
        self.assertFalse(servicio_mod._ejecucion_renovaciones_lock.locked())

    def test_56_recursos_no_verificados_sigue_bloqueado(self):
        self.plan.fallar("close_antes", OSError("cierre"), llamada=1)
        self.plan.fallar("close_antes", OSError("cierre"), llamada=2)
        with self.assertRaises(RenovacionConfirmadaRecursosError):
            ServicioService.renovar_periodos([1])
        with self.assertRaises(RenovacionesBloqueadasError):
            ServicioService.renovar_periodos([2])

    def test_57_reserva_nueva_no_sobrescribe_bloqueo_definitivo(self):
        definitivo = servicio_mod._establecer_bloqueo_renovaciones(
            "renovar_periodos", "commit", EstadoConfirmacion.INCIERTA,
            EstadoRollback.NO_REALIZADO, EstadoRecursos.NO_VERIFICADOS,
            "primer_bloqueo",
        )
        token = servicio_mod._nueva_reserva_renovaciones()
        servicio_mod._establecer_reserva_renovaciones(
            token, "commit", EstadoConfirmacion.CONFIRMADA,
            EstadoRollback.NO_REALIZADO, EstadoRecursos.LIBERADOS,
            "reserva",
        )
        self.assertIs(servicio_mod._obtener_bloqueo_renovaciones(), definitivo)
        servicio_mod._limpiar_reserva_renovaciones(token)
        self.assertIs(servicio_mod._obtener_bloqueo_renovaciones(), definitivo)

    def test_58_reserva_y_operacion_ajena_no_eliminan_bloqueo_definitivo(self):
        servicio_mod._establecer_bloqueo_renovaciones(
            "renovar_periodos", "commit", EstadoConfirmacion.INCIERTA,
            EstadoRollback.NO_REALIZADO, EstadoRecursos.NO_VERIFICADOS,
            "definitivo",
        )
        token = servicio_mod._nueva_reserva_renovaciones()
        servicio_mod._establecer_reserva_renovaciones(
            token, "cierre", EstadoConfirmacion.CONFIRMADA,
            EstadoRollback.NO_REALIZADO, EstadoRecursos.LIBERADOS,
            "ajena",
        )
        servicio_mod._limpiar_reserva_renovaciones(token)
        bloqueo = servicio_mod._obtener_bloqueo_renovaciones()
        self.assertEqual(bloqueo.motivo, "definitivo")

    def test_59_error_ordinario_libera_exclusion_y_permite_siguiente(self):
        self.plan.fallar("insertar_despues", RuntimeError("DML"))
        with self.assertRaises(RuntimeError):
            ServicioService.renovar_periodos([1])
        self.assertFalse(servicio_mod._ejecucion_renovaciones_lock.locked())
        resultado = ServicioService.renovar_periodos([1])
        self.assertEqual(len(resultado["renovados"]), 1)

    def test_60_baseexception_libera_exclusion_y_conserva_registro_anterior(self):
        self.plan.fallar("insertar_despues", KeyboardInterrupt("antes"))
        with self.assertRaises(KeyboardInterrupt):
            ServicioService.renovar_periodos([1])
        self.assertFalse(servicio_mod._ejecucion_renovaciones_lock.locked())
        resultado = ServicioService.renovar_periodos([1])
        self.assertEqual(len(resultado["renovados"]), 1)

    def test_61_baseexception_durante_commit_conserva_bloqueo_tras_liberar(self):
        self.plan.fallar("commit_antes", KeyboardInterrupt("commit"))
        with self.assertRaises(KeyboardInterrupt):
            ServicioService.renovar_periodos([1])
        self.assertFalse(servicio_mod._ejecucion_renovaciones_lock.locked())
        self.assertIsNotNone(servicio_mod._obtener_bloqueo_renovaciones())
        with self.assertRaises(RenovacionesBloqueadasError):
            ServicioService.renovar_periodos([2])

    def test_62_renovacion_individual_no_deja_interbloqueo(self):
        resultado = ServicioService.renovar_periodo(1)
        self.assertEqual(resultado, ("2025-02-15", "2025-03-15"))
        self.assertFalse(servicio_mod._ejecucion_renovaciones_lock.locked())

    def test_63_commit_real_excepcion_y_solicitud_concurrente_rechazada(self):
        entrada, continuar = threading.Event(), threading.Event()
        self.plan.esperas["commit_despues"] = (entrada, continuar)
        self.plan.fallar("commit_despues", RuntimeError("respuesta perdida"))
        hilo, _, errores = self._ejecutar_hilo(
            lambda: ServicioService.renovar_periodos([1])
        )
        self.assertTrue(entrada.wait(5))
        with self.assertRaises(RenovacionConcurrenteError):
            ServicioService.renovar_periodo(2)
        continuar.set()
        hilo.join(5)
        self.assertFalse(hilo.is_alive())
        self.assertEqual(len(errores), 1)
        self.assertIsInstance(errores[0], RenovacionInciertaError)
        self.assertNotIn("rollback_antes", self.plan.eventos)

    def test_64_persistencia_independiente_y_historial_sin_duplicar(self):
        self.plan.fallar("commit_despues", RuntimeError("respuesta perdida"))
        with self.assertRaises(RenovacionInciertaError):
            ServicioService.renovar_periodos([1])
        with closing(sqlite3.connect(self.ruta)) as lectura:
            fila = lectura.execute(
                "SELECT fecha_inicio, fecha_fin, estado_periodo FROM servicios WHERE id=1"
            ).fetchone()
            historial = lectura.execute(
                "SELECT fecha_inicio_anterior, fecha_fin_anterior,"
                "fecha_inicio_nueva, fecha_fin_nueva FROM servicio_renovaciones"
                " WHERE servicio_id=1"
            ).fetchall()
        self.assertEqual(fila, ("2025-02-15", "2025-03-15", "Activo"))
        self.assertEqual(historial, [("2025-01-15", "2025-02-15",
                                      "2025-02-15", "2025-03-15")])
        with self.assertRaises(RenovacionesBloqueadasError):
            ServicioService.renovar_periodo(1)
        self.assertEqual(len(self._historial()), 1)

    def test_65_exclusion_se_libera_despues_de_fallo_de_cierre(self):
        self.plan.fallar("close_antes", OSError("cierre"), llamada=1)
        self.plan.fallar("close_antes", OSError("cierre"), llamada=2)
        with self.assertRaises(RenovacionConfirmadaRecursosError):
            ServicioService.renovar_periodos([1])
        self.assertFalse(servicio_mod._ejecucion_renovaciones_lock.locked())
        self.assertIsNotNone(servicio_mod._obtener_bloqueo_renovaciones())


if __name__ == "__main__":
    unittest.main()
