"""Etapa 3D.4C.5D.7B.3A: coordinador de actualizacion de estados de servicios."""

import ast
import inspect
import sqlite3
import threading
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import services.servicio_service as servicio_mod
import tests.test_diagnostico_recalculo_servicios_3d4c5d7a as diag
from services import actualizacion_estados_servicios as motor
from services.actualizacion_estados_servicios import (
    ActualizadorEstadosServicios,     EstadoActualizacion as E, ResultadoInvalidoError)
from services.servicio_service import ConfirmacionIncierta

D1, D2, D3 = date(2025, 3, 15), date(2025, 3, 16), date(2025, 3, 14)


class Reloj:
    def __init__(self, fecha):
        self.fecha = fecha

    def __call__(self):
        return self.fecha


def crear(reloj=None, recalcular=None, contexto="base-a"):
    return ActualizadorEstadosServicios(
        contexto, proveedor_fecha=reloj or Reloj(D1),
        recalcular=recalcular or MagicMock(return_value=2))


class CoordinacionTest(unittest.TestCase):
    def test_instanciar_no_ejecuta_nada(self):
        rec, reloj = MagicMock(), MagicMock()
        a = ActualizadorEstadosServicios("x", proveedor_fecha=reloj, recalcular=rec)
        rec.assert_not_called()
        reloj.assert_not_called()
        self.assertIsNone(a.fecha_vigente)
        self.assertIsNone(a.ultima_fecha_confirmada)
        self.assertIsNone(a.incertidumbre)
        self.assertIsNone(a.ultimo_resultado)

    def test_validaciones_de_construccion(self):
        for ctx in ("", "  ", None, 3):
            with self.assertRaises(ValueError):
                ActualizadorEstadosServicios(ctx)
        with self.assertRaises(TypeError):
            ActualizadorEstadosServicios("x", proveedor_fecha=5)
        with self.assertRaises(TypeError):
            ActualizadorEstadosServicios("x", recalcular="no")

    def test_api_sin_conexion(self):
        for nombre in ("actualizar_si_corresponde", "forzar"):
            self.assertEqual(
                list(inspect.signature(getattr(ActualizadorEstadosServicios, nombre)).parameters), ["self"])
        a = crear()
        with self.assertRaises(TypeError):
            a.forzar(object())

    def test_ejecuta_una_vez_y_omite_el_mismo_dia(self):
        rec = MagicMock(return_value=3)
        a = crear(recalcular=rec)
        r = a.actualizar_si_corresponde()
        self.assertEqual((r.estado, r.fecha, r.filas_modificadas, r.confirmada), (E.EJECUTADA, D1, 3, True))
        rec.assert_called_once_with(D1)
        r2 = a.actualizar_si_corresponde()
        self.assertEqual((r2.estado, r2.confirmada), (E.OMITIDA_VIGENTE, True))
        self.assertEqual(rec.call_count, 1)
        self.assertEqual((a.fecha_vigente, a.ultima_fecha_confirmada), (D1, D1))
        self.assertIs(a.ultimo_resultado, r2)

    def test_cero_filas_es_confirmacion_valida(self):
        a = crear(recalcular=MagicMock(return_value=0))
        r = a.actualizar_si_corresponde()
        self.assertEqual((r.estado, r.filas_modificadas, r.confirmada), (E.EJECUTADA, 0, True))
        self.assertEqual(a.fecha_vigente, D1)

    def test_saltos_de_fecha(self):
        casos = [(date(2025, 1, 31), date(2025, 2, 1)), (date(2025, 12, 31), date(2026, 1, 1)),
                 (date(2024, 2, 28), date(2024, 2, 29)), (date(2024, 2, 29), date(2024, 3, 1)),
                 (date(2025, 3, 1), date(2025, 3, 9)), (D1, D3), (D1, date(2030, 1, 1))]
        for antes, despues in casos:
            with self.subTest(antes=antes, despues=despues):
                reloj, rec = Reloj(antes), MagicMock(return_value=0)
                a = crear(reloj, rec)
                a.actualizar_si_corresponde()
                reloj.fecha = despues
                self.assertEqual(a.actualizar_si_corresponde().estado, E.EJECUTADA)
                self.assertEqual([c.args[0] for c in rec.call_args_list], [antes, despues])
                self.assertEqual((a.fecha_vigente, a.ultima_fecha_confirmada), (despues, despues))

    def test_fecha_capturada_una_sola_vez_por_operacion(self):
        reloj = MagicMock(side_effect=[D1, D2, D2])
        rec = MagicMock(return_value=0)
        a = crear(reloj, rec)
        a.forzar()
        self.assertEqual(reloj.call_count, 1)
        rec.assert_called_once_with(D1)
        self.assertEqual(a.fecha_vigente, D1)

    def test_datetime_del_proveedor_se_reduce_a_fecha(self):
        self.assertEqual(crear(Reloj(datetime(2025, 3, 15, 23, 59))).actualizar_si_corresponde().fecha, D1)

    def test_proveedor_invalido_no_recalcula_ni_escribe(self):
        for valor in ("2025-03-15", None, 5):
            rec = MagicMock()
            a = crear(Reloj(valor), rec)
            r = a.actualizar_si_corresponde()
            self.assertEqual(r.estado, E.ERROR)
            self.assertIsInstance(r.error, TypeError)
            rec.assert_not_called()
            self.assertIsNone(a.fecha_vigente)

    def test_error_del_proveedor_de_fecha(self):
        reloj = MagicMock(side_effect=[D1, RuntimeError("reloj"), D1])
        rec = MagicMock(return_value=0)
        a = crear(reloj, rec)
        a.actualizar_si_corresponde()
        r = a.forzar()
        self.assertEqual(r.estado, E.ERROR)
        self.assertEqual(str(r.error), "reloj")
        self.assertIsNone(a.fecha_vigente)  # forzada fallida: no se presenta como vigente
        self.assertEqual(a.ultima_fecha_confirmada, D1)

    def test_instancias_independientes(self):
        a, b = crear(contexto="a"), crear(contexto="b")
        a.actualizar_si_corresponde()
        self.assertEqual(b.actualizar_si_corresponde().estado, E.EJECUTADA)
        self.assertEqual((a.contexto, b.contexto), ("a", "b"))

    def test_sin_ui_hilos_ni_efectos_al_importar(self):
        fuente = Path(motor.__file__).read_text(encoding="utf-8")
        modulos = set()
        for n in ast.walk(ast.parse(fuente)):
            if isinstance(n, ast.Import):
                modulos.update(a.name.split(".")[0] for a in n.names)
            elif isinstance(n, ast.ImportFrom):
                modulos.add(n.module.split(".")[0])
        self.assertFalse(modulos & {"tkinter", "customtkinter", "sqlite3", "database", "views"})
        for prohibido in ("Thread(", "Timer(", ".after(", "conectar(", "CREATE TABLE"):
            self.assertNotIn(prohibido, fuente)

    def test_importar_en_copia_aislada_y_crear_no_abren_conexiones(self):
        import importlib.util
        especificacion = importlib.util.spec_from_file_location("copia_motor_aislada", motor.__file__)
        copia = importlib.util.module_from_spec(especificacion)
        with patch.object(sqlite3, "connect") as conectar, patch.object(servicio_mod, "conectar") as propia:
            especificacion.loader.exec_module(copia)
            copia.ActualizadorEstadosServicios("x")
        conectar.assert_not_called()
        propia.assert_not_called()


class ErroresYResultadosTest(unittest.TestCase):
    def test_error_ordinario_conserva_ultima_fecha_confirmada(self):
        reloj = Reloj(D1)
        a = crear(reloj, MagicMock(side_effect=[0, sqlite3.OperationalError("locked"), 4]))
        a.actualizar_si_corresponde()
        reloj.fecha = D2
        r = a.actualizar_si_corresponde()
        self.assertEqual(r.estado, E.ERROR)
        self.assertFalse(r.confirmada)
        self.assertEqual(a.ultima_fecha_confirmada, D1)
        self.assertEqual(a.actualizar_si_corresponde().filas_modificadas, 4)
        self.assertEqual(a.fecha_vigente, D2)

    def test_forzada_fallida_pierde_vigencia(self):
        a = crear(recalcular=MagicMock(side_effect=[0, ValueError("x"), 0]))
        a.actualizar_si_corresponde()
        self.assertEqual(a.forzar().estado, E.ERROR)
        self.assertIsNone(a.fecha_vigente)
        self.assertEqual(a.ultima_fecha_confirmada, D1)
        self.assertEqual(a.actualizar_si_corresponde().estado, E.EJECUTADA)

    def test_resultados_invalidos_no_son_exito(self):
        for valor in (None, True, -1, 1.0, "3", [1]):
            with self.subTest(valor=valor):
                a = crear(recalcular=MagicMock(return_value=valor))
                r = a.actualizar_si_corresponde()
                self.assertEqual(r.estado, E.ERROR)
                self.assertIsInstance(r.error, ResultadoInvalidoError)
                self.assertFalse(r.confirmada)
                self.assertIsNone(a.fecha_vigente)
                self.assertIsNone(a.ultima_fecha_confirmada)

    def test_interrupciones_se_propagan_y_liberan_sincronizacion(self):
        for excepcion in (KeyboardInterrupt, SystemExit):
            with self.subTest(excepcion):
                a = crear(recalcular=MagicMock(side_effect=[excepcion, 1]))
                with self.assertRaises(excepcion):
                    a.forzar()
                self.assertEqual(a.actualizar_si_corresponde().estado, E.EJECUTADA)
                a.invalidar()  # no queda ningun cerrojo retenido

    def test_interrupcion_en_proveedor_libera_sincronizacion(self):
        a = crear(MagicMock(side_effect=[KeyboardInterrupt, D1]))
        with self.assertRaises(KeyboardInterrupt):
            a.actualizar_si_corresponde()
        self.assertEqual(a.actualizar_si_corresponde().estado, E.EJECUTADA)


class ConfirmacionInciertaTest(unittest.TestCase):
    def _incierta(self):
        reloj = Reloj(D1)
        rec = MagicMock(side_effect=[0, ConfirmacionIncierta("?"), 9, 9, 9, 9])
        a = crear(reloj, rec)
        a.actualizar_si_corresponde()
        reloj.fecha = D2
        r = a.actualizar_si_corresponde()
        return a, reloj, rec, r

    def test_estado_tras_incertidumbre(self):
        a, _, rec, r = self._incierta()
        self.assertEqual((r.estado, r.confirmada, r.filas_modificadas), (E.INCIERTA, False, None))
        self.assertIsInstance(r.error, ConfirmacionIncierta)
        inc = a.incertidumbre
        self.assertEqual((inc.fecha, inc.ultima_fecha_confirmada_previa), (D2, D1))
        self.assertEqual(a.ultima_fecha_confirmada, D1)  # historico, no vigencia
        self.assertIsNone(a.fecha_vigente)
        self.assertEqual(rec.call_count, 2)

    def test_bloquea_ordinarias_forzadas_cambio_de_fecha_e_invalidar(self):
        a, reloj, rec, _ = self._incierta()
        for fecha in (D2, D3, date(2031, 1, 1)):
            reloj.fecha = fecha
            for solicitud in (a.actualizar_si_corresponde, a.forzar):
                r = solicitud()
                self.assertEqual((r.estado, r.confirmada), (E.BLOQUEADA_INCIERTA, False))
                self.assertIsInstance(r.error, ConfirmacionIncierta)
            a.invalidar()
        self.assertEqual(rec.call_count, 2)  # sin reintentos
        self.assertIsNotNone(a.incertidumbre)
        self.assertEqual(a.ultima_fecha_confirmada, D1)

    def test_no_consulta_el_reloj_mientras_esta_bloqueado(self):
        a, reloj, _, _ = self._incierta()
        a._proveedor_fecha = MagicMock()
        a.forzar()
        a._proveedor_fecha.assert_not_called()

    def test_no_existe_mecanismo_operativo_de_desbloqueo(self):
        a, _, rec, _ = self._incierta()
        self.assertFalse(hasattr(a, "resolver_incertidumbre"))
        self.assertFalse(hasattr(motor, "ResolucionIncertidumbre"))
        for _ in range(3):
            self.assertEqual(a.forzar().estado, E.BLOQUEADA_INCIERTA)
        self.assertIsNotNone(a.incertidumbre)
        self.assertEqual(rec.call_count, 2)

    def test_invalidar_y_reinicio_de_vigencia_no_resuelven(self):
        a, _, _, _ = self._incierta()
        a.invalidar()
        self.assertIsNotNone(a.incertidumbre)
        self.assertEqual(a.forzar().estado, E.BLOQUEADA_INCIERTA)


class InvalidacionYConcurrenciaTest(unittest.TestCase):
    def _en_hilo(self, funcion):
        hilo = threading.Thread(target=funcion)
        hilo.start()
        return hilo

    def test_invalidar_tras_confirmada_y_nueva_actualizacion_el_mismo_dia(self):
        rec = MagicMock(return_value=0)
        a = crear(recalcular=rec)
        a.actualizar_si_corresponde()
        a.invalidar()
        self.assertIsNone(a.fecha_vigente)
        self.assertEqual(a.ultima_fecha_confirmada, D1)
        self.assertEqual(a.actualizar_si_corresponde().estado, E.EJECUTADA)
        self.assertEqual(rec.call_count, 2)
        self.assertEqual(a.actualizar_si_corresponde().estado, E.OMITIDA_VIGENTE)

    def test_invalidar_durante_actualizacion_no_se_pierde_ni_bloquea(self):
        entrada, salida = threading.Event(), threading.Event()
        llamadas = []

        def rec(fecha):
            llamadas.append(fecha)
            entrada.set()
            salida.wait(5)
            return 1

        a = crear(recalcular=rec)
        hilo = self._en_hilo(a.actualizar_si_corresponde)
        self.assertTrue(entrada.wait(5))
        a.invalidar()  # no espera al recalculo en curso
        self.assertEqual(a.forzar().estado, E.EN_CURSO)
        self.assertEqual(a.actualizar_si_corresponde().estado, E.EN_CURSO)
        salida.set()
        hilo.join(5)
        self.assertEqual(llamadas, [D1])  # sin recalculos concurrentes
        self.assertIsNone(a.fecha_vigente)  # la invalidacion no se perdio
        self.assertEqual(a.ultima_fecha_confirmada, D1)
        salida.set()
        self.assertEqual(a.actualizar_si_corresponde().estado, E.EJECUTADA)

    def test_invalidar_durante_actualizacion_conserva_bloqueo_incierto(self):
        entrada, salida = threading.Event(), threading.Event()

        def rec(fecha):
            entrada.set()
            salida.wait(5)
            raise ConfirmacionIncierta("?")

        a = crear(recalcular=rec)
        hilo = self._en_hilo(a.actualizar_si_corresponde)
        self.assertTrue(entrada.wait(5))
        a.invalidar()
        salida.set()
        hilo.join(5)
        self.assertIsNotNone(a.incertidumbre)
        self.assertEqual(a.forzar().estado, E.BLOQUEADA_INCIERTA)

    def test_invalidar_durante_proveedor_impide_omitir(self):
        reloj = Reloj(D1)
        rec = MagicMock(return_value=1)
        a = crear(reloj, rec)
        a.actualizar_si_corresponde()
        entrada, salida = threading.Event(), threading.Event()

        def proveedor():
            entrada.set()
            self.assertTrue(salida.wait(5))
            return D1

        a._proveedor_fecha = proveedor
        resultados = []
        hilo = self._en_hilo(lambda: resultados.append(a.actualizar_si_corresponde()))
        self.assertTrue(entrada.wait(5))
        a.invalidar()
        salida.set()
        hilo.join(5)
        self.assertEqual(resultados[0].estado, E.EJECUTADA)
        self.assertEqual(rec.call_count, 2)

    def test_interrupcion_forzada_no_conserva_vigencia(self):
        for excepcion in (KeyboardInterrupt, SystemExit):
            for donde in ("proveedor", "recalculo"):
                with self.subTest(excepcion=excepcion, donde=donde):
                    reloj = Reloj(D1)
                    rec = MagicMock(side_effect=[3, 4, 5])
                    a = crear(reloj, rec)
                    a.actualizar_si_corresponde()
                    if donde == "proveedor":
                        a._proveedor_fecha = MagicMock(side_effect=[excepcion, D1])
                    else:
                        rec.side_effect = [excepcion, 5]
                    with self.assertRaises(excepcion):
                        a.forzar()
                    self.assertIsNone(a.fecha_vigente)
                    self.assertEqual(a.ultima_fecha_confirmada, D1)
                    self.assertEqual(a.actualizar_si_corresponde().estado, E.EJECUTADA)

    def test_operaciones_publicas_desde_el_recalculo_no_se_bloquean(self):
        visto = []

        def rec(fecha):
            a.invalidar()
            visto.append((a.fecha_vigente, a.ultima_fecha_confirmada, a.incertidumbre, a.ultimo_resultado,
                          a.actualizar_si_corresponde().estado, a.forzar().estado))
            return 0

        a = crear(recalcular=rec)
        hilo_resultado = []
        hilo = self._en_hilo(lambda: hilo_resultado.append(a.forzar()))
        hilo.join(5)
        self.assertFalse(hilo.is_alive())
        self.assertEqual(hilo_resultado[0].estado, E.EJECUTADA)
        self.assertEqual(visto, [(None, None, None, None, E.EN_CURSO, E.EN_CURSO)])
        # invalidar() durante el recalculo no se pierde: no queda vigencia
        self.assertIsNone(a.fecha_vigente)

    def test_contexto_es_solo_un_identificador_logico(self):
        rec = MagicMock(return_value=0)
        a, b = crear(recalcular=rec, contexto="x"), crear(recalcular=rec, contexto="y")
        a.forzar()
        b.forzar()
        self.assertEqual(rec.call_args_list, [unittest.mock.call(D1)] * 2)

    def test_reentrada_devuelve_en_curso(self):
        interno = []

        def rec(fecha):
            interno.append((a.actualizar_si_corresponde().estado, a.forzar().estado))
            return 0

        a = crear(recalcular=rec)
        self.assertEqual(a.actualizar_si_corresponde().estado, E.EJECUTADA)
        self.assertEqual(interno, [(E.EN_CURSO, E.EN_CURSO)])

    def test_concurrencia_intensa_un_recalculo_por_fecha(self):
        rec = MagicMock(return_value=0)
        a = crear(recalcular=rec)
        barrera = threading.Barrier(8)

        def trabajo():
            barrera.wait(5)
            a.actualizar_si_corresponde()

        hilos = [self._en_hilo(trabajo) for _ in range(8)]
        for h in hilos:
            h.join(5)
        self.assertEqual(rec.call_count, 1)
        self.assertEqual(a.fecha_vigente, D1)


class IntegracionTest(diag.BaseTemporal):
    def _motor(self, fecha):
        return ActualizadorEstadosServicios("temporal", proveedor_fecha=Reloj(fecha))

    def _agregar(self, id_, fi, ff, ren=1):
        con = sqlite3.connect(self.ruta)
        diag._servicio(con, id_, fi, ff, ren)
        con.commit()
        con.close()

    def _cuenta(self):
        con = sqlite3.connect(self.ruta)
        try:
            return (con.execute("PRAGMA quick_check").fetchall(), con.execute("PRAGMA foreign_key_check").fetchall())
        finally:
            con.close()

    def test_servicio_real_persistencia_y_conservacion(self):
        self.poblar_actual()
        antes_ctx, antes = diag._contexto(self.ruta), diag._snapshot(self.ruta)
        reloj = Reloj(D1)
        a = ActualizadorEstadosServicios("temporal", proveedor_fecha=reloj)
        r = a.actualizar_si_corresponde()
        self.assertEqual((r.estado, r.confirmada), (E.EJECUTADA, True))
        self.assertGreater(r.filas_modificadas, 0)
        estados = diag._estados(self.ruta)  # conexion independiente
        self.assertEqual((estados[2], estados[3]), ("Vencido", "Finalizado"))
        indices = [i for i, c in enumerate([x for c in diag.COLUMNAS for x in (c, c + "_t")])
                   if c != "estado_periodo"]
        despues = {f[0]: f for f in diag._snapshot(self.ruta)}
        for fila in antes:
            for i in indices:
                self.assertEqual(despues[fila[0]][i], fila[i])
        ctx = diag._contexto(self.ruta)
        self.assertEqual(ctx["tablas"], antes_ctx["tablas"])
        self.assertEqual(ctx["secuencias"], antes_ctx["secuencias"])
        self.assertEqual(ctx["huella"], diag.HUELLA_ACTUAL)
        self.assertEqual(self._cuenta(), ([("ok",)], []))
        reloj.fecha = date(2030, 1, 1)
        self.assertEqual(a.actualizar_si_corresponde().estado, E.EJECUTADA)
        self.assertEqual(diag._estados(self.ruta)[1], "Vencido")

    def test_omitir_no_abre_conexion_ni_escribe(self):
        self.poblar_actual()
        a = self._motor(D1)
        a.actualizar_si_corresponde()
        instrumento = diag.Instrumento(self.ruta)
        with patch.object(servicio_mod, "conectar", instrumento):
            self.assertEqual(a.actualizar_si_corresponde().estado, E.OMITIDA_VIGENTE)
        self.assertEqual(instrumento.conexiones, [])
        self.assertEqual(instrumento.escrituras, set())

    def test_actualizar_solo_escribe_estado_periodo_con_un_commit(self):
        self.poblar_actual()
        instrumento = diag.Instrumento(self.ruta)
        with patch.object(servicio_mod, "conectar", instrumento):
            self._motor(D1).actualizar_si_corresponde()
        self.assertEqual({e for e in instrumento.escrituras if e[0] == "UPDATE"},
                         {("UPDATE", "servicios", "estado_periodo")})
        self.assertEqual(len(instrumento.commits), 1)

    def test_bisiesto_mes_y_anio(self):
        self._agregar(50, "2024-01-31", "2024-02-29")
        self._agregar(51, "2024-12-01", "2024-12-31", 0)
        reloj = Reloj(date(2024, 2, 29))
        a = ActualizadorEstadosServicios("t", proveedor_fecha=reloj)
        a.actualizar_si_corresponde()
        self.assertEqual(diag._estados(self.ruta)[50], "Activo")
        for fecha, esperado50, esperado51 in ((date(2024, 3, 1), "Vencido", "Activo"),
                                              (date(2024, 12, 31), "Vencido", "Activo"),
                                              (date(2025, 1, 1), "Vencido", "Finalizado")):
            reloj.fecha = fecha
            a.actualizar_si_corresponde()
            estados = diag._estados(self.ruta)
            self.assertEqual((estados[50], estados[51]), (esperado50, esperado51), fecha)

    def test_retroceso_de_fecha_recalcula_con_la_nueva_fecha(self):
        self._agregar(50, "2025-01-01", "2025-02-01")
        reloj = Reloj(date(2025, 3, 1))
        a = ActualizadorEstadosServicios("t", proveedor_fecha=reloj)
        a.actualizar_si_corresponde()
        self.assertEqual(diag._estados(self.ruta)[50], "Vencido")
        reloj.fecha = date(2025, 1, 15)
        a.actualizar_si_corresponde()
        self.assertEqual(diag._estados(self.ruta)[50], "Activo")

    def test_error_real_no_escribe_y_conserva_estado(self):
        self.poblar_actual()
        antes = diag._snapshot(self.ruta)
        a = ActualizadorEstadosServicios("t", proveedor_fecha=Reloj(D1))
        with patch.object(servicio_mod, "conectar", side_effect=sqlite3.OperationalError("no abre")):
            r = a.actualizar_si_corresponde()
        self.assertEqual(r.estado, E.ERROR)
        self.assertIsNone(a.ultima_fecha_confirmada)
        self.assertEqual(diag._snapshot(self.ruta), antes)

    def test_confirmacion_incierta_real_bloquea(self):
        self.poblar_actual()
        a = ActualizadorEstadosServicios("t", proveedor_fecha=Reloj(D1))

        class FallaAlConfirmar(sqlite3.Connection):
            def commit(self):
                raise sqlite3.OperationalError("disco")

        with patch.object(servicio_mod, "conectar", lambda: sqlite3.connect(self.ruta, factory=FallaAlConfirmar)):
            self.assertEqual(a.actualizar_si_corresponde().estado, E.INCIERTA)
        self.assertEqual(a.forzar().estado, E.BLOQUEADA_INCIERTA)
        self.assertIsNone(a.ultima_fecha_confirmada)


if __name__ == "__main__":
    unittest.main()
