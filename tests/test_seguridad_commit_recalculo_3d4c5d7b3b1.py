"""Etapa 3D.4C.5D.7B.3B.1: seguridad de recalcular_estados() ante fallos e interrupciones del commit."""

import sqlite3
import threading
import traceback
import unittest
from contextlib import contextmanager
from datetime import date
from unittest.mock import patch

import services.servicio_service as servicio_mod
import tests.test_diagnostico_recalculo_servicios_3d4c5d7a as diag
from services.actualizacion_estados_servicios import (
    ActualizadorEstadosServicios, EstadoActualizacion as E)
from services.servicio_service import (
    ConfirmacionIncierta, ServicioService, SenalRecalculo, consumir_senal_recalculo)

D1, D2 = date(2025, 3, 15), date(2025, 3, 16)
INTERRUPCIONES = (KeyboardInterrupt, SystemExit)


class Reloj:
    def __init__(self, fecha):
        self.fecha = fecha

    def __call__(self):
        return self.fecha


def fabrica(**hooks):
    """Clase de conexion que inyecta fallos.

    Ganchos: execute, rollback (antes del rollback real), antes_commit, despues_commit,
    cierre_previo (antes del cierre real: si falla, la conexion queda abierta) y cierre (tras el cierre real).
    """
    eventos = []
    instancias = []

    class Conexion(sqlite3.Connection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            instancias.append(self)

        def execute(self, sql, *args):
            if "execute" in hooks:
                hooks["execute"]()
            resultado = super().execute(sql, *args)
            if "tras_execute" in hooks:
                hooks["tras_execute"]()
            return resultado

        def rollback(self):
            eventos.append("rollback")
            if "rollback" in hooks:
                hooks["rollback"]()
            return super().rollback()

        def commit(self):
            eventos.append("commit")
            if "antes_commit" in hooks:
                hooks["antes_commit"]()
            super().commit()
            if "despues_commit" in hooks:
                hooks["despues_commit"]()

        def close(self):
            eventos.append("close")
            if "cierre_previo" in hooks:
                hooks["cierre_previo"]()
            super().close()
            if "cierre" in hooks:
                hooks["cierre"]()

    Conexion.eventos = eventos
    Conexion.instancias = instancias
    return Conexion


def lanzar(excepcion, *args):
    def _lanzar():
        raise excepcion(*args)
    return _lanzar


def lanzar_veces(veces, excepcion, *args):
    """Falla las primeras ``veces`` invocaciones con una excepcion nueva en cada una."""
    contador = [0]

    def _lanzar():
        contador[0] += 1
        if contador[0] <= veces:
            raise excepcion(*args)
    return _lanzar


class SeguridadCommitTest(diag.BaseTemporal):
    def setUp(self):
        super().setUp()
        self.poblar_actual()
        self.conexiones = 0

    def _coordinador(self, fecha=D1):
        self.reloj = Reloj(fecha)
        return ActualizadorEstadosServicios("temporal", proveedor_fecha=self.reloj)

    @contextmanager
    def _con(self, clase):
        def conectar():
            self.conexiones += 1
            return sqlite3.connect(self.ruta, factory=clase)

        with patch.object(servicio_mod, "conectar", conectar):
            yield

    def _correr(self, a, clase, metodo="actualizar_si_corresponde"):
        with self._con(clase):
            return getattr(a, metodo)()

    def _integridad(self):
        con = sqlite3.connect(self.ruta)
        try:
            self.assertEqual(con.execute("PRAGMA quick_check").fetchall(), [("ok",)])
            self.assertEqual(con.execute("PRAGMA foreign_key_check").fetchall(), [])
        finally:
            con.close()

    def _assert_locks_libres(self, a):
        for cerrojo in (a._ejecucion, a._estado):
            self.assertTrue(cerrojo.acquire(blocking=False))
            cerrojo.release()

    def _assert_bloqueado(self, a, ultima):
        """El bloqueo sobrevive a forzar(), a invalidar() y al cambio de fecha, sin abrir conexiones."""
        conexiones = self.conexiones
        with self._con(fabrica()):
            for fecha in (D1, D2, date(2031, 1, 1)):
                self.reloj.fecha = fecha
                for solicitud in (a.actualizar_si_corresponde, a.forzar):
                    self.assertEqual(solicitud().estado, E.BLOQUEADA_INCIERTA)
                a.invalidar()
        self.assertEqual(self.conexiones, conexiones)
        self.assertIsNotNone(a.incertidumbre)
        self.assertIsNone(a.fecha_vigente)
        self.assertEqual(a.ultima_fecha_confirmada, ultima)
        self._assert_locks_libres(a)

    def test_commit_exitoso(self):
        a = self._coordinador()
        clase = fabrica()
        r = self._correr(a, clase)
        self.assertEqual((r.estado, r.confirmada), (E.EJECUTADA, True))
        self.assertGreater(r.filas_modificadas, 0)
        self.assertEqual(clase.eventos, ["commit", "close"])
        self.assertEqual((a.fecha_vigente, a.ultima_fecha_confirmada, a.incertidumbre), (D1, D1, None))
        estados = diag._estados(self.ruta)
        self.assertEqual((estados[2], estados[3]), ("Vencido", "Finalizado"))
        self._integridad()

    def test_errores_ordinarios_previos_al_commit_revierten_sin_incertidumbre(self):
        antes = diag._snapshot(self.ruta)
        for excepcion in (sqlite3.OperationalError, RuntimeError):
            with self.subTest(excepcion):
                a = self._coordinador()
                clase = fabrica(execute=lanzar(excepcion, "falla"))
                r = self._correr(a, clase)
                self.assertEqual(r.estado, E.ERROR)
                self.assertIsInstance(r.error, excepcion)
                self.assertNotIsInstance(r.error, ConfirmacionIncierta)
                self.assertEqual(r.rollback, "confirmado")
                self.assertEqual(clase.eventos, ["rollback", "close"])
                self.assertEqual(diag._snapshot(self.ruta), antes)
                self.assertEqual((a.incertidumbre, a.ultima_fecha_confirmada, a.fecha_vigente), (None, None, None))
                self.assertEqual(self._correr(a, fabrica()).estado, E.EJECUTADA)  # sin bloqueo ni reintento previo
                con = sqlite3.connect(self.ruta)
                con.execute("UPDATE servicios SET estado_periodo='Activo'")
                con.commit()
                con.close()
                antes = diag._snapshot(self.ruta)

    def test_interrupcion_antes_del_commit_se_propaga_sin_incertidumbre(self):
        antes = diag._snapshot(self.ruta)
        for excepcion in INTERRUPCIONES:
            with self.subTest(excepcion):
                a = self._coordinador()
                clase = fabrica(execute=lanzar(excepcion))
                with self.assertRaises(excepcion):
                    self._correr(a, clase)
                self.assertEqual(clase.eventos, ["rollback", "close"])
                self.assertEqual(diag._snapshot(self.ruta), antes)
                self.assertIsNone(a.incertidumbre)
                self.assertIsNone(a.fecha_vigente)
                self._assert_locks_libres(a)
                self.assertEqual(self._correr(a, fabrica()).estado, E.EJECUTADA)
                con = sqlite3.connect(self.ruta)
                con.execute("UPDATE servicios SET estado_periodo='Activo'")
                con.commit()
                con.close()
                antes = diag._snapshot(self.ruta)

    def test_error_durante_el_commit_es_incierto_y_no_persiste(self):
        antes = diag._snapshot(self.ruta)
        for excepcion in (sqlite3.OperationalError, sqlite3.DatabaseError, RuntimeError):
            with self.subTest(excepcion):
                a = self._coordinador()
                r = self._correr(a, fabrica(antes_commit=lanzar(excepcion, "disco")))
                self.assertEqual((r.estado, r.confirmada, r.filas_modificadas), (E.INCIERTA, False, None))
                self.assertIsInstance(r.error, ConfirmacionIncierta)
                self.assertIsInstance(r.error.__cause__, excepcion)
                self.assertEqual(diag._snapshot(self.ruta), antes)  # evidencia externa, no afirmacion del coordinador
                self._assert_bloqueado(a, None)

    def test_interrupcion_durante_el_commit_registra_incertidumbre_y_se_propaga(self):
        for excepcion in INTERRUPCIONES:
            with self.subTest(excepcion):
                a = self._coordinador()
                clase = fabrica(antes_commit=lanzar(excepcion))
                with self.assertRaises(excepcion) as contexto:
                    self._correr(a, clase)
                self.assertIs(a.incertidumbre.error, contexto.exception)
                self.assertEqual(clase.eventos, ["commit", "close"])  # sin rollback ni segundo commit
                self._assert_bloqueado(a, None)

    def test_persistencia_seguida_de_error_no_se_afirma_ni_se_desbloquea(self):
        casos = ((sqlite3.OperationalError, False), (KeyboardInterrupt, True), (SystemExit, True))
        for excepcion, es_interrupcion in casos:
            with self.subTest(excepcion):
                con = sqlite3.connect(self.ruta)
                con.execute("UPDATE servicios SET estado_periodo='Activo'")
                con.commit()
                con.close()
                a = self._coordinador()
                clase = fabrica(despues_commit=lanzar(excepcion))
                if es_interrupcion:
                    with self.assertRaises(excepcion):
                        self._correr(a, clase)
                else:
                    r = self._correr(a, clase)
                    self.assertEqual((r.estado, r.confirmada), (E.INCIERTA, False))
                estados = diag._estados(self.ruta)
                self.assertEqual((estados[2], estados[3]), ("Vencido", "Finalizado"))  # si persistio
                self.assertIsNone(a.ultima_fecha_confirmada)  # pero el coordinador no lo afirma
                self._assert_bloqueado(a, None)

    def test_fallo_de_cierre_tras_commit_confirmado_no_cambia_el_resultado(self):
        a = self._coordinador()
        r = self._correr(a, fabrica(cierre=lanzar(sqlite3.OperationalError, "cierre")))
        self.assertEqual((r.estado, r.confirmada), (E.EJECUTADA, True))
        self.assertGreater(r.filas_modificadas, 0)
        self.assertEqual((a.ultima_fecha_confirmada, a.fecha_vigente, a.incertidumbre), (D1, D1, None))
        self.assertEqual(diag._estados(self.ruta)[2], "Vencido")

    def test_fallo_de_cierre_no_enmascara_un_error_previo_al_commit(self):
        a = self._coordinador()
        clase = fabrica(execute=lanzar(sqlite3.OperationalError, "original"),
                        cierre=lanzar(RuntimeError, "cierre"))
        r = self._correr(a, clase)
        self.assertEqual(r.estado, E.ERROR)
        self.assertEqual(str(r.error), "original")
        self.assertIsNone(a.incertidumbre)

    def test_fallo_de_cierre_no_enmascara_la_incertidumbre(self):
        a = self._coordinador()
        clase = fabrica(antes_commit=lanzar(sqlite3.OperationalError, "disco"),
                        cierre=lanzar(RuntimeError, "cierre"))
        self.assertEqual(self._correr(a, clase).estado, E.INCIERTA)
        self._assert_bloqueado(a, None)

    def test_interrupcion_en_el_cierre_tras_commit_confirmado_no_bloquea(self):
        for excepcion in INTERRUPCIONES:
            with self.subTest(excepcion):
                con = sqlite3.connect(self.ruta)
                con.execute("UPDATE servicios SET estado_periodo='Activo'")
                con.commit()
                con.close()
                a = self._coordinador()
                with self.assertRaises(excepcion):
                    self._correr(a, fabrica(cierre=lanzar(excepcion)))
                self.assertEqual(diag._estados(self.ruta)[2], "Vencido")  # el commit si ocurrio
                self.assertIsNone(a.incertidumbre)
                self.assertIsNone(a.fecha_vigente)
                self.assertIsNone(a.ultima_fecha_confirmada)  # sin registro: conservador
                self.assertEqual(self._correr(a, fabrica()).estado, E.EJECUTADA)

    def test_interrupcion_en_el_cierre_durante_commit_desconocido_conserva_la_marca(self):
        for excepcion in INTERRUPCIONES:
            with self.subTest(excepcion):
                a = self._coordinador()
                clase = fabrica(despues_commit=lanzar(RuntimeError, "tras commit"), cierre=lanzar(excepcion))
                with self.assertRaises(excepcion):
                    self._correr(a, clase)
                self.assertIsNotNone(a.incertidumbre)
                self._assert_bloqueado(a, None)

    def test_interrupcion_ordinaria_durante_commit_no_se_convierte_en_error_ordinario(self):
        a = self._coordinador()
        with self.assertRaises(KeyboardInterrupt):
            self._correr(a, fabrica(antes_commit=lanzar(KeyboardInterrupt)))
        self.assertIsNone(a.ultimo_resultado)  # la interrupcion no se presenta como un resultado
        self.assertIsInstance(a.incertidumbre.error, KeyboardInterrupt)

    def test_conserva_ultima_fecha_confirmada_como_dato_historico(self):
        a = self._coordinador(D1)
        self.assertEqual(self._correr(a, fabrica()).estado, E.EJECUTADA)
        self.reloj.fecha = D2
        with self.assertRaises(KeyboardInterrupt):
            self._correr(a, fabrica(antes_commit=lanzar(KeyboardInterrupt)))
        incertidumbre = a.incertidumbre
        self.assertEqual((incertidumbre.fecha, incertidumbre.ultima_fecha_confirmada_previa), (D2, D1))
        self.assertEqual(a.ultima_fecha_confirmada, D1)
        self.assertIsNone(a.fecha_vigente)
        self._assert_bloqueado(a, D1)

    def test_segunda_interrupcion_no_reemplaza_la_primera_incertidumbre(self):
        a = self._coordinador()
        with self.assertRaises(KeyboardInterrupt):
            self._correr(a, fabrica(antes_commit=lanzar(KeyboardInterrupt)))
        primera = a.incertidumbre
        self.assertEqual(self._correr(a, fabrica()).estado, E.BLOQUEADA_INCIERTA)
        self.assertIs(a.incertidumbre, primera)

    def test_base_integra_tras_fallos_antes_del_commit(self):
        a = self._coordinador()
        self._correr(a, fabrica(antes_commit=lanzar(sqlite3.OperationalError, "x")))
        self._integridad()


class ContratoConexionExternaTest(diag.BaseTemporal):
    def setUp(self):
        super().setUp()
        self.poblar_actual()

    def test_externa_no_confirma_no_revierte_ni_cierra(self):
        eventos = []

        class Vigilada(sqlite3.Connection):
            def commit(self):
                eventos.append("commit")
                super().commit()

            def rollback(self):
                eventos.append("rollback")
                super().rollback()

            def close(self):
                eventos.append("close")
                super().close()

        con = sqlite3.connect(self.ruta, factory=Vigilada)
        try:
            con.execute("BEGIN")
            filas = ServicioService.recalcular_estados(D1, con)
            self.assertGreater(filas, 0)
            self.assertEqual(eventos, [])
            self.assertTrue(con.in_transaction)
            self.assertEqual(con.execute("SELECT 1").fetchone(), (1,))  # sigue abierta
            self.assertEqual(diag._estados(self.ruta)[2], "Activo")  # nada confirmado
        finally:
            con.rollback()
            con.close()

    def test_externa_sin_transaccion_o_de_tipo_invalido_se_rechaza(self):
        con = sqlite3.connect(self.ruta)
        try:
            with self.assertRaises(RuntimeError):
                ServicioService.recalcular_estados(D1, con)
            for invalida in (object(), "x"):
                with self.assertRaises(TypeError):
                    ServicioService.recalcular_estados(D1, invalida)
        finally:
            con.close()


class RecursosYRollbackTest(diag.BaseTemporal):
    """D1 (rollback no verificado) y D2 (liberacion de recursos)."""

    def setUp(self):
        super().setUp()
        self.poblar_actual()
        self.conexiones = 0
        self.reloj = Reloj(D1)
        self.a = ActualizadorEstadosServicios("temporal", proveedor_fecha=self.reloj)
        self.clases = []

    def _correr(self, clase, metodo="actualizar_si_corresponde"):
        self.clases.append(clase)
        self.addCleanup(self._cerrar_retenidas, clase)

        def conectar():
            self.conexiones += 1
            return sqlite3.connect(self.ruta, factory=clase)

        with patch.object(servicio_mod, "conectar", conectar):
            return getattr(self.a, metodo)()

    @staticmethod
    def _cerrar_retenidas(clase):
        for conexion in clase.instancias:
            try:
                sqlite3.Connection.close(conexion)
            except Exception:
                pass

    def _escritor_bloqueado(self):
        con = sqlite3.connect(self.ruta, timeout=0.05)
        try:
            con.execute("BEGIN IMMEDIATE")
            con.rollback()
            return False
        except sqlite3.OperationalError as error:
            self.assertIn("locked", str(error))
            return True
        finally:
            con.close()

    def _assert_recursos_bloqueado(self):
        conexiones = self.conexiones
        for fecha in (D1, D2):
            self.reloj.fecha = fecha
            self.a.invalidar()
            for solicitud in (self.a.actualizar_si_corresponde, self.a.forzar):
                r = self._correr(fabrica(), solicitud.__name__)
                self.assertIn(r.estado, (E.BLOQUEADA_RECURSOS, E.BLOQUEADA_INCIERTA))
                self.assertTrue(r.recursos_sin_liberar)
        self.assertEqual(self.conexiones, conexiones)  # no se abrieron conexiones nuevas
        self.assertIsNotNone(self.a.bloqueo_recursos)
        self.assertIsNone(self.a.fecha_vigente)

    def test_rollback_fallido_con_cierre_correcto_queda_no_verificado_sin_bloqueo(self):
        antes = diag._snapshot(self.ruta)
        clase = fabrica(tras_execute=lanzar(sqlite3.OperationalError, "original"),
                        rollback=lanzar(sqlite3.OperationalError, "rollback"))
        r = self._correr(clase)
        self.assertEqual((r.estado, r.rollback, r.recursos_sin_liberar), (E.ERROR, "no_verificado", False))
        self.assertEqual(str(r.error), "original")  # el error original no se pierde
        self.assertIsNone(self.a.incertidumbre)
        self.assertIsNone(self.a.bloqueo_recursos)
        self.assertNotIn("commit", clase.eventos)
        self.assertEqual(diag._snapshot(self.ruta), antes)
        self.assertFalse(self._escritor_bloqueado())
        self.assertEqual(self._correr(fabrica()).estado, E.EJECUTADA)

    def test_rollback_y_cierre_fallidos_sin_liberar_bloquean_recursos(self):
        clase = fabrica(tras_execute=lanzar(sqlite3.OperationalError, "original"),
                        rollback=lanzar(sqlite3.OperationalError, "rollback"),
                        cierre_previo=lanzar(sqlite3.OperationalError, "cierre"))
        r = self._correr(clase)
        self.assertEqual((r.estado, r.rollback, r.recursos_sin_liberar), (E.ERROR, "no_verificado", True))
        self.assertEqual(str(r.error), "original")
        self.assertEqual(clase.eventos.count("close"), 2)  # limpieza acotada
        self.assertNotIn("commit", clase.eventos)
        self.assertIsNone(self.a.incertidumbre)  # bloqueo distinto del de incertidumbre
        self.assertIsNotNone(self.a.bloqueo_recursos)
        self.assertEqual(self.a.ultimo_resultado.estado, E.ERROR)
        self.assertTrue(self._escritor_bloqueado())  # la conexion retiene el bloqueo de escritura
        self._assert_recursos_bloqueado()
        self.assertEqual(clase.eventos.count("commit"), 0)

    def test_cierre_recuperado_en_la_segunda_ronda_libera_los_recursos(self):
        clase = fabrica(execute=lanzar(sqlite3.OperationalError, "original"),
                        rollback=lanzar_veces(1, sqlite3.OperationalError, "rollback"),
                        cierre_previo=lanzar_veces(1, sqlite3.OperationalError, "cierre"))
        r = self._correr(clase)
        self.assertEqual((r.estado, r.rollback, r.recursos_sin_liberar), (E.ERROR, "confirmado", False))
        self.assertEqual(clase.eventos, ["rollback", "close", "rollback", "close"])
        self.assertIsNone(self.a.bloqueo_recursos)
        self.assertFalse(self._escritor_bloqueado())

    def test_commit_confirmado_con_cierre_fallido_informa_y_bloquea_nuevos_recalculos(self):
        clase = fabrica(cierre_previo=lanzar(sqlite3.OperationalError, "cierre"))
        r = self._correr(clase)
        self.assertEqual((r.estado, r.confirmada, r.recursos_sin_liberar), (E.EJECUTADA, True, True))
        self.assertIsNone(r.rollback)
        self.assertEqual(clase.eventos, ["commit", "close", "close"])  # sin rollback ni segundo commit
        self.assertEqual((self.a.ultima_fecha_confirmada, self.a.incertidumbre), (D1, None))
        self.assertIsNotNone(self.a.bloqueo_recursos)
        self.assertEqual(diag._estados(self.ruta)[2], "Vencido")
        self.assertFalse(self._escritor_bloqueado())  # tras el commit no queda escritura pendiente
        self._assert_recursos_bloqueado()

    def test_commit_confirmado_con_cierre_recuperado_no_bloquea(self):
        r = self._correr(fabrica(cierre_previo=lanzar_veces(1, sqlite3.OperationalError, "cierre")))
        self.assertEqual((r.estado, r.recursos_sin_liberar), (E.EJECUTADA, False))
        self.assertIsNone(self.a.bloqueo_recursos)

    def test_commit_incierto_con_cierre_fallido_registra_ambos_bloqueos_sin_rollback(self):
        clase = fabrica(antes_commit=lanzar(sqlite3.OperationalError, "disco"),
                        cierre_previo=lanzar(sqlite3.OperationalError, "cierre"))
        r = self._correr(clase)
        self.assertEqual((r.estado, r.recursos_sin_liberar, r.rollback), (E.INCIERTA, True, None))
        self.assertEqual(clase.eventos, ["commit", "close", "close"])  # un rollback no probaria nada
        self.assertIsNotNone(self.a.incertidumbre)
        self.assertIsNotNone(self.a.bloqueo_recursos)
        self.assertEqual(self._correr(fabrica()).estado, E.BLOQUEADA_INCIERTA)  # prevalece la incertidumbre
        self._assert_recursos_bloqueado()

    def test_interrupcion_durante_rollback_previo_cierra_y_se_propaga_sin_incertidumbre(self):
        for excepcion in INTERRUPCIONES:
            with self.subTest(excepcion=excepcion):
                a = ActualizadorEstadosServicios("temporal", proveedor_fecha=self.reloj)
                self.a = a
                clase = fabrica(execute=lanzar(RuntimeError, "original"), rollback=lanzar(excepcion))
                with self.assertRaises(excepcion):
                    self._correr(clase)
                self.assertEqual(clase.eventos, ["rollback", "close"])
                self.assertIsNone(a.incertidumbre)
                self.assertIsNone(a.bloqueo_recursos)  # el cierre se verifico
                self.assertFalse(self._escritor_bloqueado())

    def test_interrupcion_en_cierre_sin_cerrar_bloquea_recursos_y_se_propaga(self):
        for excepcion in INTERRUPCIONES:
            with self.subTest(excepcion=excepcion):
                a = ActualizadorEstadosServicios("temporal", proveedor_fecha=self.reloj)
                self.a = a
                clase = fabrica(execute=lanzar(RuntimeError, "original"), cierre_previo=lanzar(excepcion))
                with self.assertRaises(excepcion):
                    self._correr(clase)
                self.assertIsNone(a.incertidumbre)
                self.assertIsNotNone(a.bloqueo_recursos)
                self.assertEqual(clase.eventos.count("commit"), 0)

    def test_interrupcion_en_cierre_durante_commit_desconocido_registra_incertidumbre(self):
        clase = fabrica(antes_commit=lanzar(RuntimeError, "disco"), cierre_previo=lanzar(KeyboardInterrupt))
        with self.assertRaises(KeyboardInterrupt):
            self._correr(clase)
        self.assertIsNotNone(self.a.incertidumbre)
        self.assertIsNotNone(self.a.bloqueo_recursos)
        self.assertEqual(clase.eventos.count("commit"), 1)

    def test_las_trazas_guardadas_no_retienen_la_conexion(self):
        clase = fabrica(antes_commit=lanzar(sqlite3.OperationalError, "disco"),
                        cierre_previo=lanzar(sqlite3.OperationalError, "cierre"))
        self._correr(clase)
        pendientes = [self.a.incertidumbre.error, self.a.bloqueo_recursos.error,
                      self.a.ultimo_resultado.error]
        for error in pendientes:
            visto = set()
            while error is not None and id(error) not in visto:
                visto.add(id(error))
                for marco, _ in traceback.walk_tb(error.__traceback__):
                    for valor in marco.f_locals.values():
                        self.assertNotIsInstance(valor, sqlite3.Connection)
                        self.assertNotIsInstance(valor, sqlite3.Cursor)
                error = error.__cause__ or error.__context__


class SenalFueraDeBandaTest(diag.BaseTemporal):
    """D3: la incertidumbre no depende de mutar ni leer atributos de la excepcion."""

    def setUp(self):
        super().setUp()
        self.poblar_actual()
        self.reloj = Reloj(D1)
        self.a = ActualizadorEstadosServicios("temporal", proveedor_fecha=self.reloj)

    def _correr(self, clase):
        with patch.object(servicio_mod, "conectar", lambda: sqlite3.connect(self.ruta, factory=clase)):
            return self.a.actualizar_si_corresponde()

    def test_excepciones_que_rechazan_atributos_siguen_generando_incertidumbre(self):
        class Rechaza(Exception):
            def __setattr__(self, nombre, valor):
                raise AttributeError("inmutable")

        class RechazaInterrupcion(KeyboardInterrupt):
            fm_confirmacion_desconocida = property(lambda self: False)

            def __setattr__(self, nombre, valor):
                raise AttributeError("inmutable")

        r = self._correr(fabrica(antes_commit=lanzar(Rechaza)))
        self.assertEqual(r.estado, E.INCIERTA)
        self.assertEqual(self.a.forzar().estado, E.BLOQUEADA_INCIERTA)
        self.a = ActualizadorEstadosServicios("temporal", proveedor_fecha=self.reloj)
        with self.assertRaises(RechazaInterrupcion):
            self._correr(fabrica(antes_commit=lanzar(RechazaInterrupcion)))
        self.assertIsInstance(self.a.incertidumbre.error, RechazaInterrupcion)
        self.assertEqual(self.a.forzar().estado, E.BLOQUEADA_INCIERTA)

    def test_getattr_hostil_no_enmascara_el_error_original(self):
        class Hostil(Exception):
            def __getattr__(self, nombre):
                raise RuntimeError("hostil: " + nombre)

        r = self._correr(fabrica(execute=lanzar(Hostil, "original")))
        self.assertEqual(r.estado, E.ERROR)
        self.assertIsInstance(r.error, Hostil)
        self.assertEqual(self.a.forzar().estado, E.EJECUTADA)

        a = ActualizadorEstadosServicios("temporal", proveedor_fecha=self.reloj)
        self.a = a
        self.assertEqual(self._correr(fabrica(antes_commit=lanzar(Hostil))).estado, E.INCIERTA)
        self.assertEqual(a.forzar().estado, E.BLOQUEADA_INCIERTA)

    def test_no_quedan_senales_residuales_tras_cada_operacion(self):
        for clase in (fabrica(), fabrica(execute=lanzar(RuntimeError, "x")),
                      fabrica(antes_commit=lanzar(RuntimeError, "x"))):
            a = ActualizadorEstadosServicios("temporal", proveedor_fecha=self.reloj)
            self.a = a
            self._correr(clase)
            self.assertIsNone(consumir_senal_recalculo())

    def test_una_senal_residual_no_contamina_la_operacion_siguiente(self):
        residual = SenalRecalculo()
        residual.confirmacion_desconocida = True
        residual.recursos_sin_liberar = True
        servicio_mod._local.senal = residual
        a = ActualizadorEstadosServicios("otro", proveedor_fecha=self.reloj, recalcular=lambda fecha: 0)
        r = a.actualizar_si_corresponde()
        self.assertEqual((r.estado, r.recursos_sin_liberar), (E.EJECUTADA, False))
        self.assertIsNone(a.incertidumbre)
        self.assertIsNone(a.bloqueo_recursos)
        self.assertIsNone(consumir_senal_recalculo())

    def test_las_senales_estan_aisladas_entre_hilos(self):
        en_commit, continuar = threading.Event(), threading.Event()

        def esperar():
            en_commit.set()
            self.assertTrue(continuar.wait(10))
            raise sqlite3.OperationalError("disco")

        resultado = []
        hilo = threading.Thread(
            target=lambda: resultado.append(self._correr(fabrica(antes_commit=esperar))))
        hilo.start()
        try:
            self.assertTrue(en_commit.wait(10))
            self.assertIsNone(consumir_senal_recalculo())  # la senal del otro hilo no es visible
            b = ActualizadorEstadosServicios("b", proveedor_fecha=self.reloj, recalcular=lambda fecha: 0)
            self.assertEqual(b.actualizar_si_corresponde().estado, E.EJECUTADA)
            self.assertIsNone(b.incertidumbre)
        finally:
            continuar.set()
            hilo.join(10)
        self.assertFalse(hilo.is_alive())
        self.assertEqual(resultado[0].estado, E.INCIERTA)
        self.assertIsNotNone(self.a.incertidumbre)
        self.assertIsNone(consumir_senal_recalculo())

    def test_sin_reintentos_de_commit_ni_rollback_tras_incertidumbre(self):
        clase = fabrica(antes_commit=lanzar(sqlite3.OperationalError, "disco"))
        self.assertEqual(self._correr(clase).estado, E.INCIERTA)
        for _ in range(3):
            self.assertEqual(self._correr(fabrica()).estado, E.BLOQUEADA_INCIERTA)
            self.a.invalidar()
        self.assertEqual(clase.eventos, ["commit", "close"])


if __name__ == "__main__":
    unittest.main()
