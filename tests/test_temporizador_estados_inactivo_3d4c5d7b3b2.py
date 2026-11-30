"""Etapa 3D.4C.5D.7B.3B.2: infraestructura inactiva del coordinador y temporizador en FMMasterApp.

Sin Tk real, sin esperas y sin bases: after/after_cancel y el coordinador son simulados.
"""

import inspect
import unittest
from unittest.mock import patch

import customtkinter as ctk

import main
import services.servicio_service as servicio_mod
from services.actualizacion_estados_servicios import (
    ActualizadorEstadosServicios, EstadoActualizacion as E, ResultadoActualizacion)


class RelojFalso:
    """after/after_cancel simulados: las tareas se ejecutan a mano."""

    def __init__(self):
        self.tareas = {}
        self.cancelaciones = []
        self.programaciones = []
        self._n = 0
        self.fallar_cancelacion = False

    def after(self, ms, funcion):
        self._n += 1
        identificador = f"t{self._n}"
        self.tareas[identificador] = funcion
        self.programaciones.append((identificador, ms))
        return identificador

    def after_cancel(self, identificador):
        self.cancelaciones.append(identificador)
        if self.fallar_cancelacion:
            raise RuntimeError("cancelacion")
        self.tareas.pop(identificador, None)

    def disparar(self, identificador):
        self.tareas.pop(identificador)()


class CoordinadorFalso:
    def __init__(self, *estados):
        self.estados = list(estados)
        self.llamadas = 0

    def actualizar_si_corresponde(self):
        self.llamadas += 1
        estado = self.estados.pop(0) if len(self.estados) > 1 else self.estados[0]
        if isinstance(estado, BaseException):
            raise estado
        return ResultadoActualizacion(estado)


def programador(reloj, coordinador, habilitado=True):
    return main.ProgramadorEstadosServicios(reloj.after, reloj.after_cancel, coordinador, habilitado)


class ProgramadorTest(unittest.TestCase):
    def setUp(self):
        self.reloj = RelojFalso()

    def test_deshabilitado_no_actualiza_ni_programa(self):
        c = CoordinadorFalso(E.EJECUTADA)
        p = programador(self.reloj, c, habilitado=False)
        self.assertFalse(p.iniciar())
        self.assertEqual((c.llamadas, self.reloj.programaciones), (0, []))

    def test_habilitado_hace_primera_comprobacion_y_un_unico_temporizador_de_60s(self):
        c = CoordinadorFalso(E.EJECUTADA)
        p = programador(self.reloj, c)
        self.assertTrue(p.iniciar())
        self.assertFalse(p.iniciar())  # sin duplicados
        self.assertEqual(c.llamadas, 1)
        self.assertEqual(len(self.reloj.programaciones), 1)
        self.assertEqual(self.reloj.programaciones[0][1], 60_000)
        self.assertEqual(len(self.reloj.tareas), 1)

    def test_cada_disparo_reprograma_un_solo_temporizador(self):
        c = CoordinadorFalso(E.OMITIDA_VIGENTE)
        p = programador(self.reloj, c)
        p.iniciar()
        for _ in range(3):
            (identificador,) = self.reloj.tareas
            self.reloj.disparar(identificador)
            self.assertEqual(len(self.reloj.tareas), 1)
        self.assertEqual(c.llamadas, 4)

    def test_detener_cancela_y_los_callbacks_tardios_no_hacen_nada(self):
        c = CoordinadorFalso(E.EJECUTADA)
        p = programador(self.reloj, c)
        p.iniciar()
        (identificador,) = self.reloj.tareas
        callback = self.reloj.tareas[identificador]
        p.detener()
        self.assertEqual(self.reloj.cancelaciones, [identificador])
        callback()  # callback tardio: ya cancelado en Tk real, aqui se fuerza
        self.assertEqual((c.llamadas, len(self.reloj.programaciones)), (1, 1))
        self.assertFalse(p.iniciar())  # no se reactiva tras el cierre
        p.detener()  # idempotente
        self.assertEqual(len(self.reloj.cancelaciones), 1)

    def test_fallo_al_cancelar_no_impide_el_cierre(self):
        p = programador(self.reloj, CoordinadorFalso(E.EJECUTADA))
        p.iniciar()
        self.reloj.fallar_cancelacion = True
        with self.assertLogs("main", "WARNING"):
            p.detener()
        self.assertTrue(p.cerrado)

    def test_bloqueos_detienen_el_temporizador_sin_reintentos_ni_recrear(self):
        for estado in (E.INCIERTA, E.BLOQUEADA_INCIERTA, E.BLOQUEADA_RECURSOS):
            with self.subTest(estado=estado):
                reloj = RelojFalso()
                c = CoordinadorFalso(estado)
                p = programador(reloj, c)
                with self.assertLogs("main", "ERROR"):
                    p.iniciar()
                self.assertEqual((reloj.tareas, c.llamadas), ({}, 1))
                self.assertTrue(p.detenido_por_bloqueo)
                self.assertFalse(p.iniciar())
                self.assertIs(p.coordinador, c)
                self.assertEqual(c.llamadas, 1)

    def test_error_ordinario_y_en_curso_siguen_comprobando(self):
        for estado in (E.ERROR, E.EN_CURSO, E.EJECUTADA, E.OMITIDA_VIGENTE):
            with self.subTest(estado=estado):
                reloj = RelojFalso()
                p = programador(reloj, CoordinadorFalso(estado))
                p.iniciar()
                self.assertEqual(len(reloj.tareas), 1)

    def test_excepcion_inesperada_se_registra_y_continua(self):
        c = CoordinadorFalso(RuntimeError("x"), E.EJECUTADA)
        p = programador(self.reloj, c)
        with self.assertLogs("main", "ERROR"):
            p.iniciar()
        self.assertEqual(len(self.reloj.tareas), 1)

    def test_interrupciones_se_propagan_sin_reprogramar(self):
        for excepcion in (KeyboardInterrupt, SystemExit):
            with self.subTest(excepcion=excepcion):
                reloj = RelojFalso()
                p = programador(reloj, CoordinadorFalso(excepcion()))
                with self.assertRaises(excepcion):
                    p.iniciar()
                self.assertEqual(reloj.tareas, {})

    def test_sin_coordinador_no_hace_nada(self):
        p = programador(self.reloj, None)
        self.assertFalse(p.iniciar())
        self.assertEqual(self.reloj.programaciones, [])

    def test_bloqueos_reales_del_coordinador_se_conservan(self):
        a = ActualizadorEstadosServicios("t", recalcular=lambda fecha: (_ for _ in ()).throw(
            servicio_mod.ConfirmacionIncierta("x")))
        p = programador(self.reloj, a)
        with self.assertLogs("main", "ERROR"):
            p.iniciar()
        self.assertEqual(self.reloj.tareas, {})
        incertidumbre = a.incertidumbre
        self.assertIsNotNone(incertidumbre)
        self.assertEqual(a.forzar().estado, E.BLOQUEADA_INCIERTA)
        self.assertIs(a.incertidumbre, incertidumbre)  # mismo coordinador, bloqueo intacto


class AplicacionTest(unittest.TestCase):
    """FMMasterApp sin Tk: se prueban sus metodos de preparacion sobre una instancia sin inicializar."""

    def setUp(self):
        self.reloj = RelojFalso()
        self.app = main.FMMasterApp.__new__(main.FMMasterApp)
        # Tk sin inicializar resuelve atributos ausentes mediante self.tk: se fijan todos de antemano.
        self.app.__dict__.update(after=self.reloj.after, after_cancel=self.reloj.after_cancel,
                                 programador_estados=None)
        patcher = patch.object(servicio_mod, "conectar", side_effect=AssertionError("acceso a SQLite"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_bandera_deshabilitada_por_defecto(self):
        self.assertIs(main.ACTUALIZACION_ESTADOS_HABILITADA, False)
        self.assertEqual(main.INTERVALO_ACTUALIZACION_ESTADOS_MS, 60_000)

    def test_inactivo_por_defecto_sin_escrituras_ni_temporizador(self):
        self.app.preparar_actualizacion_estados()
        self.assertIsInstance(self.app.programador_estados.coordinador, ActualizadorEstadosServicios)
        self.assertFalse(self.app.iniciar_actualizacion_estados())
        self.assertEqual(self.reloj.programaciones, [])
        self.assertIsNone(self.app.programador_estados.coordinador.ultimo_resultado)  # nada se ejecuto

    def test_instancia_unica(self):
        primero = self.app.preparar_actualizacion_estados()
        coordinador = primero.coordinador
        self.assertIs(self.app.preparar_actualizacion_estados(), primero)
        self.assertIs(self.app.programador_estados.coordinador, coordinador)

    def test_habilitado_arranca_un_unico_temporizador(self):
        with patch.object(main, "ACTUALIZACION_ESTADOS_HABILITADA", True), \
                patch.object(main, "ActualizadorEstadosServicios",
                             lambda contexto: CoordinadorFalso(E.EJECUTADA)):
            self.app.preparar_actualizacion_estados()
            self.assertTrue(self.app.iniciar_actualizacion_estados())
            self.assertFalse(self.app.iniciar_actualizacion_estados())
        self.assertEqual(len(self.reloj.tareas), 1)

    def test_fallo_al_preparar_no_impide_el_arranque_ni_programa(self):
        with patch.object(main, "ACTUALIZACION_ESTADOS_HABILITADA", True), \
                patch.object(main, "ActualizadorEstadosServicios", side_effect=RuntimeError("x")):
            with self.assertLogs("main", "ERROR"):
                self.app.preparar_actualizacion_estados()
            self.assertIsNone(self.app.programador_estados.coordinador)
            self.assertFalse(self.app.iniciar_actualizacion_estados())
        self.assertEqual(self.reloj.programaciones, [])

    def test_fallo_al_iniciar_se_registra_sin_propagar(self):
        self.app.preparar_actualizacion_estados()
        with patch.object(self.app.programador_estados, "iniciar", side_effect=RuntimeError("x")):
            with self.assertLogs("main", "ERROR"):
                self.assertFalse(self.app.iniciar_actualizacion_estados())

    def test_destroy_cancela_el_temporizador_y_destruye_la_ventana(self):
        with patch.object(main, "ACTUALIZACION_ESTADOS_HABILITADA", True), \
                patch.object(main, "ActualizadorEstadosServicios",
                             lambda contexto: CoordinadorFalso(E.EJECUTADA)):
            self.app.preparar_actualizacion_estados()
            self.app.iniciar_actualizacion_estados()
        (identificador,) = self.reloj.tareas
        with patch.object(ctk.CTk, "destroy") as destruir:
            self.app.destroy()
        destruir.assert_called_once()
        self.assertEqual(self.reloj.cancelaciones, [identificador])
        self.assertTrue(self.app.programador_estados.cerrado)

    def test_destroy_sin_preparar_funciona(self):
        with patch.object(ctk.CTk, "destroy") as destruir:
            self.app.destroy()
        destruir.assert_called_once()

    def test_orden_en_el_constructor(self):
        fuente = inspect.getsource(main.FMMasterApp.__init__)
        self.assertLess(fuente.index("preparar_actualizacion_estados"), fuente.index("mostrar_inicio"))
        self.assertLess(fuente.index("mostrar_inicio"), fuente.index("iniciar_actualizacion_estados"))
        self.assertIn('protocol("WM_DELETE_WINDOW", self.destroy)', fuente)

    def test_sin_hilos_en_la_infraestructura(self):
        for objeto in (main.ProgramadorEstadosServicios, main.FMMasterApp.preparar_actualizacion_estados,
                       main.FMMasterApp.iniciar_actualizacion_estados):
            self.assertNotIn("Thread", inspect.getsource(objeto))


if __name__ == "__main__":
    unittest.main()
