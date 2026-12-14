"""Consumidores de renovaciones ante el contrato transaccional.

Solo dobles de prueba: sin Tk real, sin SQLite, sin backups ni PDF reales.
"""

import ast
import re
import sqlite3
import unittest
from contextlib import ExitStack, contextmanager
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import services.cierre_mensual_service as cierre_mod
import views.cierre_mensual as vista_mod
import views.renovaciones as renovaciones_mod
import views.servicios as servicios_mod
from services.cierre_mensual_service import (
    ESTADO_RENOVACION_NO_COMPLETADA,
    ESTADO_RENOVACION_NORMAL,
    ESTADO_RENOVACION_RECHAZADA_CONCURRENCIA,
    ESTADO_RENOVACION_REQUIERE_VERIFICACION,
    CierreMensualService,
    RenovacionCierreBloqueadaError,
)
from services.servicio_service import (
    ErrorTransaccionalRenovacion,
    EstadoConfirmacion,
    EstadoRecursos,
    EstadoRollback,
    RenovacionConcurrenteError,
    RenovacionConfirmadaNoEntregadaError,
    RenovacionConfirmadaRecursosError,
    RenovacionInciertaError,
    RenovacionesBloqueadasError,
)

RAIZ = Path(__file__).resolve().parents[1]
ARCHIVOS = (
    RAIZ / "views" / "servicios.py",
    RAIZ / "views" / "renovaciones.py",
    RAIZ / "services" / "cierre_mensual_service.py",
    RAIZ / "views" / "cierre_mensual.py",
)
DETALLE_TECNICO = "SELECT * FROM servicios C:\\datos\\fm.db"

LEGADO = {
    "renovados": [
        {"renovacion_id": 10, "servicio_id": 5, "cliente_id": 1,
         "fecha_inicio_nueva": "2025-02-15", "fecha_fin_nueva": "2025-03-15"},
        {"renovacion_id": 11, "servicio_id": 6, "cliente_id": 1,
         "fecha_inicio_nueva": "2025-02-15", "fecha_fin_nueva": "2025-03-15"},
    ],
    "omitidos": 1,
    "errores": ["Servicio 7: no encontrado."],
}

C = EstadoConfirmacion
R = EstadoRecursos


def _error(clase, confirmacion, recursos, legado=None):
    return clase(
        DETALLE_TECNICO, operacion="renovar_periodos", fase="commit",
        confirmacion=confirmacion, rollback=EstadoRollback.NO_REALIZADO,
        recursos=recursos, resultado_legado=legado,
    )


def _bloqueada():
    bloqueo = SimpleNamespace(
        operacion="renovar_periodos", motivo="resultado_requiere_verificacion",
        confirmacion=C.INCIERTA, rollback=EstadoRollback.NO_REALIZADO,
        recursos=R.NO_VERIFICADOS,
    )
    return RenovacionesBloqueadasError("renovar_periodos", bloqueo)


# nombre -> (fabrica, confirmada, recursos_no_verificados)
ESCENARIOS = {
    "incierta_liberados": (lambda: _error(RenovacionInciertaError, C.INCIERTA, R.LIBERADOS), False),
    "incierta_no_verificados": (lambda: _error(RenovacionInciertaError, C.INCIERTA, R.NO_VERIFICADOS), False),
    "confirmada_recursos": (lambda: _error(RenovacionConfirmadaRecursosError, C.CONFIRMADA, R.NO_VERIFICADOS, LEGADO), True),
    "confirmada_no_entregada": (lambda: _error(RenovacionConfirmadaNoEntregadaError, C.CONFIRMADA, R.LIBERADOS, LEGADO), True),
    "recursos_no_verificados": (lambda: _error(ErrorTransaccionalRenovacion, C.REVERTIDA, R.NO_VERIFICADOS), False),
    "bloqueada": (_bloqueada, False),
}


PASO6 = vista_mod.CierreMensualFrame.mostrar_paso_6
INCOMPLETO = vista_mod.CierreMensualFrame.mostrar_cierre_incompleto


class Boton:
    def __init__(self, estado="normal"):
        self.estado = estado

    def configure(self, **opciones):
        self.estado = opciones.get("state", self.estado)

    def cget(self, _opcion):
        return self.estado


def _textos(mock):
    return " ".join(str(a) for llamada in mock.call_args_list for a in llamada.args)


class BaseSinRecursosReales(unittest.TestCase):
    """Barrera: cualquier acceso real a SQLite, backups o PDF se contabiliza."""

    def setUp(self):
        pila = ExitStack()
        self.addCleanup(pila.close)
        self.accesos = [
            pila.enter_context(patch.object(sqlite3, "connect", Mock(side_effect=BaseException))),
            pila.enter_context(patch.object(cierre_mod, "conectar", Mock(side_effect=BaseException))),
            pila.enter_context(patch.object(cierre_mod.BackupService, "crear_backup", Mock())),
            pila.enter_context(patch.object(cierre_mod.ResumenPDF, "generar", Mock())),
            pila.enter_context(patch.object(renovaciones_mod.ResumenPDF, "generar", Mock())),
            pila.enter_context(patch.object(renovaciones_mod.ResumenService, "generar_desde_renovaciones", Mock())),
        ]

    def tearDown(self):
        for acceso in self.accesos:
            acceso.assert_not_called()

    @contextmanager
    def mensajes(self, modulo):
        with patch.object(modulo.messagebox, "showinfo") as info, \
                patch.object(modulo.messagebox, "showwarning") as aviso, \
                patch.object(modulo.messagebox, "showerror") as error:
            yield SimpleNamespace(info=info, warning=aviso, error=error)


def _verificar_mensaje_seguro(caso, texto):
    caso.assertNotIn("SELECT", texto)
    caso.assertNotIn("C:\\", texto)
    caso.assertIsNone(re.search(r"reinici", texto, re.IGNORECASE))


class ServiciosTest(BaseSinRecursosReales):
    def ventana(self, estado_boton="normal"):
        return SimpleNamespace(
            obtener_id_seleccionado=Mock(return_value=5),
            cargar_servicios=Mock(),
            formatear_fecha=lambda valor: valor,
            boton_renovar=Boton(estado_boton),
        )

    def renovar(self, ventana, servicio):
        with patch.object(servicios_mod.ServicioService, "renovar_periodo", servicio):
            servicios_mod.ServiciosWindow.renovar_periodo(ventana)

    def test_01_exito_historico(self):
        ventana, servicio = self.ventana(), Mock(return_value=("2025-02-15", "2025-03-15"))
        with self.mensajes(servicios_mod) as m:
            self.renovar(ventana, servicio)
        ventana.cargar_servicios.assert_called_once_with(seleccionar_id=5)
        self.assertEqual(m.info.call_args.args, ("Periodo renovado", "Nuevo periodo: 2025-02-15 al 2025-03-15."))
        self.assertEqual(ventana.boton_renovar.estado, "normal")
        m.warning.assert_not_called()
        m.error.assert_not_called()

    def test_02_value_error_historico(self):
        ventana = self.ventana()
        with self.mensajes(servicios_mod) as m:
            self.renovar(ventana, Mock(side_effect=ValueError("No se pudo renovar.")))
        self.assertEqual(m.error.call_args.args[:2], ("Renovacion", "No se pudo renovar."))
        ventana.cargar_servicios.assert_not_called()
        self.assertFalse(getattr(ventana, "_renovacion_bloqueada", False))
        self.assertEqual(ventana.boton_renovar.estado, "normal")

    def test_03_excepcion_ordinaria(self):
        ventana, servicio = self.ventana(), Mock(side_effect=RuntimeError(DETALLE_TECNICO))
        with self.mensajes(servicios_mod) as m:
            self.renovar(ventana, servicio)
        self.assertEqual(m.error.call_args.args[1], "La renovación no pudo completarse.")
        _verificar_mensaje_seguro(self, _textos(m.error))
        ventana.cargar_servicios.assert_not_called()
        self.assertFalse(getattr(ventana, "_renovacion_bloqueada", False))
        servicio.assert_called_once()

    def _escenario(self, nombre):
        ventana = self.ventana()
        servicio = Mock(side_effect=ESCENARIOS[nombre][0]())
        with self.mensajes(servicios_mod) as m:
            self.renovar(ventana, servicio)
        servicio.assert_called_once()
        m.info.assert_not_called()
        m.error.assert_not_called()
        _verificar_mensaje_seguro(self, _textos(m.warning))
        self.assertTrue(ventana._renovacion_bloqueada)
        self.assertEqual(ventana.boton_renovar.estado, "disabled")
        return ventana, servicio, m

    def test_04_recursos_no_verificados_sin_confirmacion(self):
        ventana, _, m = self._escenario("recursos_no_verificados")
        texto = _textos(m.warning)
        self.assertIn("La renovación fue revertida.", texto)
        self.assertIn("No se pudo verificar la liberación de los recursos", texto)
        ventana.cargar_servicios.assert_not_called()

    def test_05_incierta_con_recursos_liberados(self):
        ventana, _, m = self._escenario("incierta_liberados")
        self.assertIn("No se pudo determinar si la renovación quedó confirmada. No repita la operación.", _textos(m.warning))
        ventana.cargar_servicios.assert_not_called()

    def test_06_incierta_con_recursos_no_verificados(self):
        ventana, _, m = self._escenario("incierta_no_verificados")
        self.assertIn("Se requiere una verificación antes de continuar.", _textos(m.warning))
        ventana.cargar_servicios.assert_not_called()

    def test_07_confirmada_con_recursos_no_verificados(self):
        ventana, _, m = self._escenario("confirmada_recursos")
        texto = _textos(m.warning)
        self.assertIn("La renovación quedó confirmada, pero no se pudo verificar la liberación de los recursos.", texto)
        self.assertIn("Nuevo periodo: 2025-02-15 al 2025-03-15.", texto)
        ventana.cargar_servicios.assert_not_called()

    def test_08_confirmada_no_entregada(self):
        ventana, _, m = self._escenario("confirmada_no_entregada")
        texto = _textos(m.warning)
        self.assertIn("La renovación quedó confirmada, aunque no pudo completarse la entrega de su resultado.", texto)
        self.assertIn("Nuevo periodo: 2025-02-15 al 2025-03-15.", texto)
        ventana.cargar_servicios.assert_called_once_with(seleccionar_id=5)

    def test_09_bloqueo_preventivo(self):
        ventana, _, m = self._escenario("bloqueada")
        self.assertIn("operación anterior pendiente de verificación", _textos(m.warning))
        self.assertIn("no se ejecutó", _textos(m.warning))
        ventana.cargar_servicios.assert_not_called()

    def test_10_concurrencia_rechazada(self):
        ventana = self.ventana()
        servicio = Mock(side_effect=RenovacionConcurrenteError("otra"))
        with self.mensajes(servicios_mod) as m:
            self.renovar(ventana, servicio)
        self.assertIn("Existe otra renovación en curso. La nueva solicitud no se ejecutó.", _textos(m.warning))
        self.assertNotIn("segur", _textos(m.warning))
        ventana.cargar_servicios.assert_not_called()
        self.assertFalse(getattr(ventana, "_renovacion_bloqueada", False))
        self.assertEqual(ventana.boton_renovar.estado, "normal")
        servicio.assert_called_once()

    def test_11_base_exception_propagada(self):
        ventana = self.ventana()
        with self.mensajes(servicios_mod) as m:
            with self.assertRaises(KeyboardInterrupt):
                self.renovar(ventana, Mock(side_effect=KeyboardInterrupt()))
        self.assertTrue(ventana._renovacion_bloqueada)
        self.assertFalse(ventana._renovacion_en_curso)
        self.assertEqual(ventana.boton_renovar.estado, "disabled")
        m.error.assert_not_called()

    def test_12_reentrada_durante_la_llamada_al_servicio(self):
        ventana = self.ventana()
        estados = []

        def servicio(_id):
            estados.append(ventana.boton_renovar.estado)
            servicios_mod.ServiciosWindow.renovar_periodo(ventana)
            return ("2025-02-15", "2025-03-15")

        mock = Mock(side_effect=servicio)
        with self.mensajes(servicios_mod):
            self.renovar(ventana, mock)
        mock.assert_called_once()
        self.assertEqual(estados, ["disabled"])

    def test_13_reentrada_durante_un_mensaje_modal(self):
        ventana, mock = self.ventana(), Mock(return_value=("2025-02-15", "2025-03-15"))
        with self.mensajes(servicios_mod) as m:
            m.info.side_effect = lambda *a, **k: servicios_mod.ServiciosWindow.renovar_periodo(ventana)
            self.renovar(ventana, mock)
        mock.assert_called_once()
        self.assertEqual(m.info.call_count, 1)

    def test_14_fallo_de_recarga_posterior_a_la_confirmacion(self):
        ventana = self.ventana()
        ventana.cargar_servicios.side_effect = RuntimeError(DETALLE_TECNICO)
        mock = Mock(return_value=("2025-02-15", "2025-03-15"))
        with self.mensajes(servicios_mod) as m:
            self.renovar(ventana, mock)
        m.error.assert_not_called()
        self.assertIn("La renovación quedó confirmada.", _textos(m.warning))
        _verificar_mensaje_seguro(self, _textos(m.warning))
        self.assertTrue(ventana._renovacion_bloqueada)

    def test_15_estado_bloqueado_impide_nuevas_solicitudes(self):
        ventana = self.ventana()
        self._bloquear = ESCENARIOS["incierta_liberados"][0]
        with self.mensajes(servicios_mod):
            self.renovar(ventana, Mock(side_effect=self._bloquear()))
            nuevo = Mock(return_value=("a", "b"))
            self.renovar(ventana, nuevo)
        nuevo.assert_not_called()
        self.assertEqual(ventana.boton_renovar.estado, "disabled")


class RenovacionesTest(BaseSinRecursosReales):
    def frame(self, seleccionados=(1, 2), ids=(9,)):
        return SimpleNamespace(
            seleccionados=set(seleccionados),
            renovaciones_ids=set(ids),
            cargar_servicios=Mock(),
            deseleccionar_todos=Mock(),
            boton_renovar=Boton(),
            boton_generar=Boton(),
        )

    def renovar(self, frame, servicio):
        with patch.object(renovaciones_mod.ServicioService, "renovar_periodos", servicio):
            renovaciones_mod.RenovacionesFrame.renovar_seleccionados(frame)

    def test_01_exito_multiple_historico(self):
        frame = self.frame()
        resultado = {"renovados": [{"renovacion_id": 20}, {"renovacion_id": 21}], "omitidos": 0, "errores": []}
        servicio = Mock(return_value=resultado)
        with self.mensajes(renovaciones_mod) as m:
            self.renovar(frame, servicio)
        servicio.assert_called_once_with([1, 2])
        self.assertEqual(frame.renovaciones_ids, {9, 20, 21})
        frame.cargar_servicios.assert_called_once_with()
        self.assertEqual(m.info.call_args.args[0], "Renovaciones")
        self.assertEqual(frame.boton_renovar.estado, "normal")
        self.assertEqual(frame.boton_generar.estado, "normal")

    def test_02_conserva_renovados_omitidos_y_errores(self):
        frame = self.frame()
        resultado = {"renovados": [{"renovacion_id": 20}], "omitidos": 3, "errores": ["a", "b"]}
        with self.mensajes(renovaciones_mod) as m:
            self.renovar(frame, Mock(return_value=resultado))
        self.assertEqual(m.info.call_args.args[1], "Renovados: 1\nOmitidos: 3\nErrores: 2")

    def test_03_excepcion_ordinaria(self):
        frame = self.frame()
        with self.mensajes(renovaciones_mod) as m:
            self.renovar(frame, Mock(side_effect=RuntimeError(DETALLE_TECNICO)))
        self.assertEqual(m.error.call_args.args[1], "La renovación no pudo completarse.")
        _verificar_mensaje_seguro(self, _textos(m.error))
        frame.cargar_servicios.assert_not_called()
        self.assertEqual(frame.seleccionados, {1, 2})
        self.assertFalse(getattr(frame, "_renovacion_bloqueada", False))
        self.assertEqual(frame.renovaciones_ids, {9})

    def _escenario(self, nombre):
        frame = self.frame()
        servicio = Mock(side_effect=ESCENARIOS[nombre][0]())
        with self.mensajes(renovaciones_mod) as m:
            self.renovar(frame, servicio)
        servicio.assert_called_once()
        m.info.assert_not_called()
        m.error.assert_not_called()
        _verificar_mensaje_seguro(self, _textos(m.warning))
        self.assertTrue(frame._renovacion_bloqueada)
        self.assertEqual(frame.seleccionados, set())
        self.assertEqual(frame.boton_renovar.estado, "disabled")
        self.assertEqual(frame.boton_generar.estado, "disabled")
        return frame, m

    def test_04_recursos_no_verificados_sin_confirmacion(self):
        frame, m = self._escenario("recursos_no_verificados")
        self.assertIn("La renovación fue revertida.", _textos(m.warning))
        frame.cargar_servicios.assert_not_called()

    def test_05_incierta_con_recursos_liberados(self):
        frame, m = self._escenario("incierta_liberados")
        frame.cargar_servicios.assert_not_called()
        self.assertEqual(frame.renovaciones_ids, {9})

    def test_06_incierta_con_recursos_no_verificados(self):
        frame, m = self._escenario("incierta_no_verificados")
        frame.cargar_servicios.assert_not_called()

    def test_07_confirmada_con_recursos_no_verificados(self):
        frame, m = self._escenario("confirmada_recursos")
        self.assertIn("quedó confirmada, pero no se pudo verificar la liberación", _textos(m.warning))
        self.assertIn("Renovados: 2", _textos(m.warning))
        self.assertEqual(frame.renovaciones_ids, {9, 10, 11})
        frame.cargar_servicios.assert_not_called()

    def test_08_confirmada_no_entregada(self):
        frame, m = self._escenario("confirmada_no_entregada")
        self.assertIn("aunque no pudo completarse la entrega", _textos(m.warning))
        self.assertEqual(frame.renovaciones_ids, {9, 10, 11})
        frame.cargar_servicios.assert_called_once_with()

    def test_09_conserva_identificadores_anteriores(self):
        frame = self.frame(ids=(3, 4))
        with self.mensajes(renovaciones_mod):
            self.renovar(frame, Mock(side_effect=ESCENARIOS["confirmada_recursos"][0]()))
        self.assertTrue({3, 4} <= frame.renovaciones_ids)

    def test_10_incorpora_sin_duplicados(self):
        frame = self.frame(ids=(10,))
        legado = {"renovados": LEGADO["renovados"] + LEGADO["renovados"], "omitidos": 0, "errores": []}
        error = _error(RenovacionConfirmadaNoEntregadaError, C.CONFIRMADA, R.LIBERADOS, legado)
        with self.mensajes(renovaciones_mod):
            self.renovar(frame, Mock(side_effect=error))
        self.assertEqual(sorted(frame.renovaciones_ids), [10, 11])

    def test_11_no_incorpora_identificadores_inciertos(self):
        for nombre in ("incierta_liberados", "incierta_no_verificados", "recursos_no_verificados", "bloqueada"):
            with self.subTest(nombre):
                frame = self.frame(ids=(9,))
                with self.mensajes(renovaciones_mod):
                    self.renovar(frame, Mock(side_effect=ESCENARIOS[nombre][0]()))
                self.assertEqual(frame.renovaciones_ids, {9})

    def test_12_bloqueo_preventivo(self):
        frame, m = self._escenario("bloqueada")
        self.assertIn("operación anterior pendiente de verificación", _textos(m.warning))
        frame.cargar_servicios.assert_not_called()

    def test_13_concurrencia_rechazada(self):
        frame = self.frame()
        with self.mensajes(renovaciones_mod) as m:
            self.renovar(frame, Mock(side_effect=RenovacionConcurrenteError("otra")))
        self.assertIn("Existe otra renovación en curso. La nueva solicitud no se ejecutó.", _textos(m.warning))
        frame.cargar_servicios.assert_not_called()
        self.assertEqual(frame.seleccionados, {1, 2})
        self.assertFalse(getattr(frame, "_renovacion_bloqueada", False))
        self.assertEqual(frame.boton_renovar.estado, "normal")

    def test_14_base_exception_propagada(self):
        frame = self.frame()
        with self.mensajes(renovaciones_mod):
            with self.assertRaises(KeyboardInterrupt):
                self.renovar(frame, Mock(side_effect=KeyboardInterrupt()))
        self.assertTrue(frame._renovacion_bloqueada)
        self.assertFalse(frame._renovacion_en_curso)
        self.assertEqual(frame.seleccionados, set())
        self.assertEqual(frame.boton_renovar.estado, "disabled")

    def test_15_reentrada_durante_la_ejecucion(self):
        frame = self.frame()
        resultado = {"renovados": [{"renovacion_id": 20}], "omitidos": 0, "errores": []}

        def servicio(_ids):
            renovaciones_mod.RenovacionesFrame.renovar_seleccionados(frame)
            return resultado

        mock = Mock(side_effect=servicio)
        with self.mensajes(renovaciones_mod):
            self.renovar(frame, mock)
        mock.assert_called_once()

    def test_16_reentrada_durante_un_mensaje_modal(self):
        frame = self.frame()
        resultado = {"renovados": [], "omitidos": 0, "errores": []}
        mock = Mock(return_value=resultado)
        with self.mensajes(renovaciones_mod) as m:
            m.info.side_effect = lambda *a, **k: renovaciones_mod.RenovacionesFrame.renovar_seleccionados(frame)
            self.renovar(frame, mock)
        mock.assert_called_once()

    def test_17_fallo_de_recarga_posterior_a_la_confirmacion(self):
        frame = self.frame()
        frame.cargar_servicios.side_effect = RuntimeError(DETALLE_TECNICO)
        resultado = {"renovados": [{"renovacion_id": 20}], "omitidos": 0, "errores": []}
        with self.mensajes(renovaciones_mod) as m:
            self.renovar(frame, Mock(return_value=resultado))
        m.error.assert_not_called()
        self.assertEqual(frame.renovaciones_ids, {9, 20})
        self.assertIn("Renovados: 1", _textos(m.info))
        self.assertIn("No se pudo actualizar la lista de servicios.", _textos(m.info))
        self.assertEqual(frame.seleccionados, set())
        _verificar_mensaje_seguro(self, _textos(m.info))

    def test_18_limpieza_de_seleccion_sin_consultas(self):
        for nombre in ("incierta_no_verificados", "confirmada_recursos", "recursos_no_verificados"):
            with self.subTest(nombre):
                frame = self.frame()
                with self.mensajes(renovaciones_mod):
                    self.renovar(frame, Mock(side_effect=ESCENARIOS[nombre][0]()))
                frame.cargar_servicios.assert_not_called()
                self.assertEqual(frame.seleccionados, set())
                frame.deseleccionar_todos.assert_called()

    def test_19_generacion_de_resumenes_impedida(self):
        for nombre in ESCENARIOS:
            with self.subTest(nombre):
                frame = self.frame()
                with self.mensajes(renovaciones_mod) as m:
                    self.renovar(frame, Mock(side_effect=ESCENARIOS[nombre][0]()))
                    m.warning.reset_mock()
                    renovaciones_mod.RenovacionesFrame.generar_resumenes_renovados(frame)
                self.assertIn("inhabilitada hasta que se verifique", _textos(m.warning))
                self.accesos[-1].assert_not_called()
                if ESCENARIOS[nombre][1]:
                    self.assertEqual(frame.renovaciones_ids, {9, 10, 11})


class CierreServicioTest(BaseSinRecursosReales):
    def servicio(self):
        servicio = object.__new__(CierreMensualService)
        servicio.fecha = date(2025, 3, 15)
        servicio.periodo = "2025-03"
        servicio.errores = ["Previo: error anterior"]
        servicio.resumenes_generados = [{"id": 1}]
        servicio.renovaciones = [{"renovacion_id": 1, "servicio_id": 1}]
        servicio.backup_path = None
        servicio.analizar_servicios = Mock(return_value={
            "vencidos": [{"id": 5, "renovable": True}, {"id": 6, "renovable": False}],
            "hoy": [], "proximos": [],
        })
        return servicio

    def renovar(self, servicio, mock, renovar=True):
        with patch.object(cierre_mod.ServicioService, "renovar_periodos", mock):
            return servicio.renovar_servicios(renovar)

    def test_01_exito_y_contrato_historico(self):
        servicio = self.servicio()
        resultado = {"renovados": [{"renovacion_id": 2, "servicio_id": 5}], "omitidos": 0, "errores": ["e"]}
        mock = Mock(return_value=resultado)
        self.assertIs(self.renovar(servicio, mock), resultado)
        mock.assert_called_once_with([5])
        self.assertEqual([r["renovacion_id"] for r in servicio.renovaciones], [1, 2])
        self.assertEqual(servicio.errores, ["Previo: error anterior", "e"])
        self.assertEqual(servicio.estado_renovacion, ESTADO_RENOVACION_NORMAL)
        self.assertFalse(servicio.requiere_verificacion)
        self.assertEqual(self.renovar(self.servicio(), Mock(), False), {"renovados": [], "omitidos": 0, "errores": []})

    def test_02_conserva_resultados_confirmados_ante_excepcion(self):
        for nombre in ("confirmada_recursos", "confirmada_no_entregada"):
            with self.subTest(nombre):
                servicio, error = self.servicio(), ESCENARIOS[nombre][0]()
                with self.assertRaises(type(error)) as capturado:
                    self.renovar(servicio, Mock(side_effect=error))
                self.assertIs(capturado.exception, error)
                self.assertIs(error.resultado_legado, LEGADO)
                self.assertEqual([r["renovacion_id"] for r in servicio.renovaciones], [1, 10, 11])
                self.assertEqual(servicio.errores, ["Previo: error anterior", "Servicio 7: no encontrado."])
                self.assertEqual(servicio.renovaciones_omitidas, 1)
                self.assertTrue(servicio.requiere_verificacion)

    def test_02b_no_duplica_registros_confirmados(self):
        servicio = self.servicio()
        servicio.renovaciones.append(dict(LEGADO["renovados"][0]))
        with self.assertRaises(RenovacionConfirmadaNoEntregadaError):
            self.renovar(servicio, Mock(side_effect=ESCENARIOS["confirmada_no_entregada"][0]()))
        self.assertEqual([r["renovacion_id"] for r in servicio.renovaciones], [1, 10, 11])

    def test_03_incierta_sin_resultados_hipoteticos(self):
        for nombre in ("incierta_liberados", "incierta_no_verificados"):
            with self.subTest(nombre):
                servicio = self.servicio()
                antes = list(servicio.renovaciones)
                error = ESCENARIOS[nombre][0]()
                error.resultado_legado = LEGADO
                with self.assertRaises(RenovacionInciertaError):
                    self.renovar(servicio, Mock(side_effect=error))
                self.assertEqual(servicio.renovaciones, antes)
                self.assertTrue(servicio.requiere_verificacion)

    def test_04_recursos_no_verificados(self):
        servicio = self.servicio()
        with self.assertRaises(ErrorTransaccionalRenovacion):
            self.renovar(servicio, Mock(side_effect=ESCENARIOS["recursos_no_verificados"][0]()))
        self.assertEqual(servicio.estado_renovacion, ESTADO_RENOVACION_REQUIERE_VERIFICACION)

    def test_05_confirmacion_no_entregada(self):
        servicio = self.servicio()
        with self.assertRaises(RenovacionConfirmadaNoEntregadaError):
            self.renovar(servicio, Mock(side_effect=ESCENARIOS["confirmada_no_entregada"][0]()))
        self.assertEqual(servicio.estado_renovacion, ESTADO_RENOVACION_REQUIERE_VERIFICACION)

    def test_06_bloqueo_preventivo(self):
        servicio = self.servicio()
        with self.assertRaises(RenovacionesBloqueadasError):
            self.renovar(servicio, Mock(side_effect=_bloqueada()))
        self.assertEqual(servicio.estado_renovacion, ESTADO_RENOVACION_REQUIERE_VERIFICACION)

    def test_07_concurrencia_rechazada(self):
        servicio = self.servicio()
        with self.assertRaises(RenovacionConcurrenteError):
            self.renovar(servicio, Mock(side_effect=RenovacionConcurrenteError("otra")))
        self.assertEqual(servicio.estado_renovacion, ESTADO_RENOVACION_RECHAZADA_CONCURRENCIA)
        self.assertFalse(servicio.requiere_verificacion)

    def test_08_excepcion_ordinaria(self):
        servicio = self.servicio()
        with self.assertRaises(RuntimeError):
            self.renovar(servicio, Mock(side_effect=RuntimeError("fallo")))
        self.assertEqual(servicio.estado_renovacion, ESTADO_RENOVACION_NO_COMPLETADA)
        self.assertFalse(servicio.requiere_verificacion)

    def test_09_conserva_resultados_anteriores(self):
        servicio = self.servicio()
        for error in (RuntimeError("x"), RenovacionConcurrenteError("x"), _error(RenovacionInciertaError, C.INCIERTA, R.LIBERADOS)):
            with self.assertRaises(type(error)):
                self.renovar(servicio, Mock(side_effect=error))
            self.assertEqual(servicio.renovaciones, [{"renovacion_id": 1, "servicio_id": 1}])
            self.assertEqual(servicio.errores, ["Previo: error anterior"])
            self.assertEqual(servicio.resumenes_generados, [{"id": 1}])
            servicio.estado_renovacion = ESTADO_RENOVACION_NORMAL

    def test_10_el_estado_de_verificacion_no_se_elimina_por_una_nueva_llamada(self):
        servicio = self.servicio()
        with self.assertRaises(RenovacionInciertaError):
            self.renovar(servicio, Mock(side_effect=ESCENARIOS["incierta_liberados"][0]()))
        nuevo = Mock(return_value={"renovados": [], "omitidos": 0, "errores": []})
        with self.assertRaises(RenovacionCierreBloqueadaError):
            self.renovar(servicio, nuevo)
        nuevo.assert_not_called()
        self.assertTrue(servicio.requiere_verificacion)
        self.renovar(servicio, nuevo, False)
        self.assertTrue(servicio.requiere_verificacion)
        self.assertFalse(any(
            nombre for nombre in dir(CierreMensualService)
            if re.search(r"desbloque|reiniciar_estado|limpiar_verificacion", nombre)
        ))

    def test_11_base_exception_propagada(self):
        servicio = self.servicio()
        with self.assertRaises(KeyboardInterrupt):
            self.renovar(servicio, Mock(side_effect=KeyboardInterrupt()))
        self.assertTrue(servicio.requiere_verificacion)

    def test_12_fallo_del_analisis_no_requiere_verificacion(self):
        servicio = self.servicio()
        servicio.analizar_servicios.side_effect = RuntimeError("x")
        mock = Mock()
        with self.assertRaises(RuntimeError):
            self.renovar(servicio, mock)
        mock.assert_not_called()
        self.assertEqual(servicio.estado_renovacion, ESTADO_RENOVACION_NO_COMPLETADA)


class CierreVistaTest(BaseSinRecursosReales):
    def crear(self, renovar_servicios=None, servicio=None):
        frame = object.__new__(vista_mod.CierreMensualFrame)
        frame.servicio = servicio or SimpleNamespace(
            periodo="2025-03", errores=[], renovaciones=[], resumenes_generados=[{"id": 1}],
            renovar_servicios=renovar_servicios or Mock(
                return_value={"renovados": [], "omitidos": 0, "errores": []}
            ),
            crear_backup=Mock(return_value="backup-ficticio"),
            exportar_informes=Mock(return_value={"pdf": "a.pdf", "excel": "a.xlsx"}),
        )
        frame.resultado_generacion = {"generados": 2, "omitidos": 0, "importe_total": 10, "errores": []}
        frame.boton_renovar_si, frame.boton_renovar_no = Boton(), Boton()
        return frame

    @contextmanager
    def entorno(self, **reemplazos):
        with ExitStack() as pila:
            clase = vista_mod.CierreMensualFrame
            marco = Mock()
            marco.winfo_children.return_value = []
            mocks = {
                "_preparar_paso": Mock(), "_panel_centrado": Mock(return_value=marco),
                "mostrar_cierre_incompleto": Mock(), "mostrar_paso_6": Mock(),
                "volver_inicio": Mock(), "_boton_continuar": Mock(),
                **reemplazos,
            }
            for nombre, valor in mocks.items():
                pila.enter_context(patch.object(clase, nombre, valor))
            pila.enter_context(patch.object(clase, "update_idletasks", lambda self: None, create=True))
            pila.enter_context(patch.object(vista_mod.ctk, "CTkButton", Mock()))
            pila.enter_context(patch.object(vista_mod.ctk, "CTkLabel", Mock()))
            m = pila.enter_context(self.mensajes(vista_mod))
            m.mocks = SimpleNamespace(**mocks)
            yield m

    def test_01_flujo_exitoso_historico(self):
        frame = self.crear()
        with self.entorno(mostrar_paso_6=Mock()) as m:
            frame.procesar_renovacion(True)
        frame.servicio.renovar_servicios.assert_called_once_with(True)
        self.assertEqual(m.info.call_args.args[1], "Renovados: 0\nOmitidos: 0\nErrores: 0")
        m.mocks.mostrar_paso_6.assert_called_once_with()
        m.mocks.mostrar_cierre_incompleto.assert_not_called()

    def _detenido(self, error, nombre):
        frame = self.crear(Mock(side_effect=error))
        with self.entorno(mostrar_paso_6=PASO6) as m:
            frame.procesar_renovacion(True)
            frame.mostrar_paso_6()
            frame.mostrar_paso_7()
        frame.servicio.renovar_servicios.assert_called_once_with(True)
        m.mocks.mostrar_cierre_incompleto.assert_called_once_with()
        frame.servicio.crear_backup.assert_not_called()
        frame.servicio.exportar_informes.assert_not_called()
        m.info.assert_not_called()
        m.error.assert_not_called()
        texto = _textos(m.warning)
        self.assertIn("El cierre quedó incompleto", texto)
        self.assertIn("No repita la renovación desde este cierre", texto)
        _verificar_mensaje_seguro(self, texto)
        self.assertNotIn("finalizado correctamente", texto.lower())
        self.assertEqual(frame.resultado_generacion["generados"], 2)
        self.assertEqual(frame.servicio.resumenes_generados, [{"id": 1}])
        self.assertEqual(len(frame.servicio.errores), 1)
        self.assertEqual(frame.boton_renovar_si.estado, "disabled")
        self.assertEqual(frame.boton_renovar_no.estado, "disabled")
        return frame

    def test_02_detencion_ante_confirmacion_incierta(self):
        self._detenido(ESCENARIOS["incierta_liberados"][0](), "incierta")

    def test_03_detencion_ante_recursos_no_verificados(self):
        self._detenido(ESCENARIOS["recursos_no_verificados"][0](), "recursos")
        self._detenido(ESCENARIOS["confirmada_recursos"][0](), "confirmada_recursos")

    def test_04_detencion_ante_confirmacion_no_entregada(self):
        self._detenido(ESCENARIOS["confirmada_no_entregada"][0](), "no_entregada")

    def test_05_detencion_ante_bloqueo_preventivo(self):
        self._detenido(_bloqueada(), "bloqueada")
        self._detenido(RenovacionCierreBloqueadaError("x"), "bloqueo_local")

    def test_06_detencion_ante_concurrencia(self):
        frame = self._detenido(RenovacionConcurrenteError("otra"), "concurrencia")
        self.assertIn("Existe otra renovación en curso", frame.servicio.errores[0])

    def test_07_a_09_ausencia_de_backup_informes_y_exito(self):
        # Cubiertos por _detenido: backup, informes, mensaje de éxito y resúmenes previos.
        self.test_02_detencion_ante_confirmacion_incierta()

    def test_10_conserva_renovaciones_confirmadas_con_el_servicio_real(self):
        servicio = object.__new__(CierreMensualService)
        servicio.fecha, servicio.periodo = date(2025, 3, 15), "2025-03"
        servicio.errores, servicio.resumenes_generados = [], [{"id": 1}]
        servicio.renovaciones, servicio.backup_path = [], None
        servicio.analizar_servicios = Mock(return_value={
            "vencidos": [{"id": 5, "renovable": True}], "hoy": [], "proximos": [],
        })
        frame = self.crear(servicio=servicio)
        error = ESCENARIOS["confirmada_no_entregada"][0]()
        incompleto = INCOMPLETO
        with patch.object(cierre_mod.ServicioService, "renovar_periodos", Mock(side_effect=error)):
            with self.entorno(mostrar_cierre_incompleto=incompleto) as m:
                frame.procesar_renovacion(True)
                detalle = m.mocks._panel_centrado.call_args.args[1]
        self.assertEqual([r["renovacion_id"] for r in servicio.renovaciones], [10, 11])
        self.assertIn("Renovaciones confirmadas: 2", detalle)
        self.assertIn("Resúmenes generados: 2", detalle)

    def test_11_continuacion_historica_ante_error_ordinario_con_advertencia(self):
        frame = self.crear(Mock(side_effect=RuntimeError(DETALLE_TECNICO)))
        with self.entorno(mostrar_paso_6=Mock()) as m:
            frame.procesar_renovacion(True)
        m.mocks.mostrar_paso_6.assert_called_once_with()
        m.mocks.mostrar_cierre_incompleto.assert_not_called()
        self.assertEqual(m.error.call_count, 1)
        _verificar_mensaje_seguro(self, _textos(m.error))
        self.assertEqual(frame.servicio.errores, ["Renovación: La renovación no pudo completarse."])
        self.assertFalse(frame._cierre_incompleto)

    def test_12_mensaje_final_con_incidencias_o_correcto(self):
        for errores, esperado in (([], "info"), (["Renovación: x"], "warning")):
            with self.subTest(errores=errores):
                frame = self.crear()
                frame.servicio.errores = list(errores)
                with self.entorno() as m:
                    frame.mostrar_paso_7()
                frame.servicio.exportar_informes.assert_called_once_with()
                usado, otro = (m.info, m.warning) if esperado == "info" else (m.warning, m.info)
                usado.assert_called_once()
                otro.assert_not_called()
                if esperado == "warning":
                    self.assertIn("con incidencias", usado.call_args.args[1])
                else:
                    self.assertEqual(usado.call_args.args[1], "Cierre mensual finalizado correctamente")

    def test_13_reentrada_durante_la_renovacion(self):
        frame = self.crear()
        frame.servicio.renovar_servicios.side_effect = lambda renovar: (
            frame.procesar_renovacion(True),
            {"renovados": [], "omitidos": 0, "errores": []},
        )[1]
        with self.entorno(mostrar_paso_6=Mock()):
            frame.procesar_renovacion(True)
        frame.servicio.renovar_servicios.assert_called_once()

    def test_14_reentrada_durante_un_mensaje_modal(self):
        frame = self.crear()
        with self.entorno(mostrar_paso_6=Mock()) as m:
            m.info.side_effect = lambda *a, **k: frame.procesar_renovacion(True)
            frame.procesar_renovacion(True)
        frame.servicio.renovar_servicios.assert_called_once()
        m.mocks.mostrar_paso_6.assert_called_once()

    def test_15_prevencion_de_ejecucion_duplicada_de_pasos_posteriores(self):
        frame = self.crear()
        with self.entorno(mostrar_paso_6=PASO6):
            frame.mostrar_paso_6()
            frame.mostrar_paso_6()
            frame.mostrar_paso_7()
            frame.mostrar_paso_7()
        frame.servicio.crear_backup.assert_called_once_with()
        frame.servicio.exportar_informes.assert_called_once_with()
        frame = self.crear()
        with self.entorno(mostrar_paso_6=Mock()):
            frame.procesar_renovacion(False)
            frame.procesar_renovacion(True)
        frame.servicio.renovar_servicios.assert_called_once_with(False)

    def test_16_base_exception_propagada(self):
        frame = self.crear(Mock(side_effect=KeyboardInterrupt()))
        with self.entorno(mostrar_paso_6=PASO6):
            with self.assertRaises(KeyboardInterrupt):
                frame.procesar_renovacion(True)
            frame.mostrar_paso_6()
            frame.mostrar_paso_7()
        self.assertTrue(frame._cierre_incompleto)
        self.assertFalse(frame._renovacion_en_curso)
        frame.servicio.crear_backup.assert_not_called()
        frame.servicio.exportar_informes.assert_not_called()


class RefuerzoServiciosTest(BaseSinRecursosReales):
    ventana = ServiciosTest.ventana
    renovar = ServiciosTest.renovar

    def test_01_exito_seguido_de_fallo_del_mensaje_modal(self):
        ventana, servicio = self.ventana(), Mock(return_value=("2025-02-15", "2025-03-15"))
        with self.mensajes(servicios_mod) as m:
            m.info.side_effect = RuntimeError(DETALLE_TECNICO)
            self.renovar(ventana, servicio)
            m.warning.reset_mock()
            self.renovar(ventana, servicio)
        self.assertEqual(servicio.call_count, 1)
        self.assertTrue(ventana._renovacion_bloqueada)
        self.assertFalse(ventana._renovacion_en_curso)
        self.assertEqual(ventana.boton_renovar.estado, "disabled")
        m.error.assert_not_called()
        self.assertIn("operación anterior", _textos(m.warning))
        ventana.cargar_servicios.assert_called_once_with(seleccionar_id=5)

    def test_02_exito_normal_conserva_el_comportamiento_historico(self):
        ventana, servicio = self.ventana(), Mock(return_value=("2025-02-15", "2025-03-15"))
        with self.mensajes(servicios_mod):
            self.renovar(ventana, servicio)
            self.renovar(ventana, servicio)
        self.assertFalse(ventana._renovacion_bloqueada)
        self.assertEqual(servicio.call_count, 2)
        self.assertEqual(ventana.boton_renovar.estado, "normal")

    def test_03_confirmada_no_entregada_liberados_con_fallo_de_recarga(self):
        ventana = self.ventana()
        ventana.cargar_servicios.side_effect = RuntimeError(DETALLE_TECNICO)
        servicio = Mock(side_effect=ESCENARIOS["confirmada_no_entregada"][0]())
        with self.mensajes(servicios_mod) as m:
            self.renovar(ventana, servicio)
            self.renovar(ventana, servicio)
        self.assertEqual(servicio.call_count, 1)
        texto = _textos(m.warning)
        self.assertIn("La renovación quedó confirmada", texto)
        self.assertIn("No se pudo actualizar la lista de servicios.", texto)
        self.assertIn("Nuevo periodo: 2025-02-15 al 2025-03-15.", texto)
        self.assertNotIn(DETALLE_TECNICO, texto)
        m.error.assert_not_called()
        self.assertTrue(ventana._renovacion_bloqueada)
        self.assertEqual(ventana.boton_renovar.estado, "disabled")
        ventana.cargar_servicios.assert_called_once_with(seleccionar_id=5)

    def test_04_fallo_de_recarga_y_de_aviso_no_habilitan_repeticion(self):
        ventana = self.ventana()
        ventana.cargar_servicios.side_effect = RuntimeError("x")
        servicio = Mock(return_value=("2025-02-15", "2025-03-15"))
        with self.mensajes(servicios_mod) as m:
            m.warning.side_effect = RuntimeError("modal")
            self.renovar(ventana, servicio)
            m.warning.side_effect = None
            self.renovar(ventana, servicio)
        self.assertEqual(servicio.call_count, 1)
        self.assertTrue(ventana._renovacion_bloqueada)

    def test_05_base_exception_en_el_mensaje_conserva_el_bloqueo(self):
        ventana, servicio = self.ventana(), Mock(return_value=("a", "b"))
        with self.mensajes(servicios_mod) as m:
            m.info.side_effect = KeyboardInterrupt()
            with self.assertRaises(KeyboardInterrupt):
                self.renovar(ventana, servicio)
        self.assertTrue(ventana._renovacion_bloqueada)
        self.assertFalse(ventana._renovacion_en_curso)
        self.assertEqual(ventana.boton_renovar.estado, "disabled")

    def test_06_recursos_no_verificados_sin_recargas(self):
        for nombre in ("incierta_no_verificados", "confirmada_recursos", "recursos_no_verificados"):
            with self.subTest(nombre):
                ventana = self.ventana()
                with self.mensajes(servicios_mod):
                    self.renovar(ventana, Mock(side_effect=ESCENARIOS[nombre][0]()))
                ventana.cargar_servicios.assert_not_called()


class RefuerzoRenovacionesTest(BaseSinRecursosReales):
    frame = RenovacionesTest.frame
    renovar = RenovacionesTest.renovar
    RESULTADO = {"renovados": [{"renovacion_id": 20}], "omitidos": 0, "errores": []}

    def test_01_confirmada_no_entregada_liberados_con_fallo_de_recarga(self):
        frame = self.frame()
        frame.cargar_servicios.side_effect = RuntimeError(DETALLE_TECNICO)
        servicio = Mock(side_effect=ESCENARIOS["confirmada_no_entregada"][0]())
        with self.mensajes(renovaciones_mod) as m:
            self.renovar(frame, servicio)
            self.renovar(frame, servicio)
            renovaciones_mod.RenovacionesFrame.generar_resumenes_renovados(frame)
        self.assertEqual(servicio.call_count, 1)
        self.assertEqual(frame.renovaciones_ids, {9, 10, 11})
        self.assertEqual(frame.seleccionados, set())
        self.assertIn("No se pudo actualizar la lista de servicios.", _textos(m.warning))
        self.assertNotIn(DETALLE_TECNICO, _textos(m.warning))
        self.assertTrue(frame._renovacion_bloqueada)
        self.assertEqual(frame.boton_renovar.estado, "disabled")
        self.assertEqual(frame.boton_generar.estado, "disabled")
        self.accesos[-1].assert_not_called()

    def test_02_exito_con_fallo_de_recarga_antes_de_limpiar_la_seleccion(self):
        frame = self.frame()
        vistos = []

        def recarga():
            vistos.append(set(frame.seleccionados))
            raise RuntimeError(DETALLE_TECNICO)

        frame.cargar_servicios.side_effect = recarga
        frame.deseleccionar_todos.side_effect = RuntimeError("tabla")
        servicio = Mock(return_value=self.RESULTADO)
        with self.mensajes(renovaciones_mod) as m:
            self.renovar(frame, servicio)
            self.renovar(frame, servicio)
        self.assertEqual(vistos, [set()])
        self.assertEqual(servicio.call_count, 1)
        self.assertEqual(frame.seleccionados, set())
        self.assertEqual(frame.renovaciones_ids, {9, 20})
        self.assertIn("Renovados: 1", _textos(m.info))
        m.error.assert_not_called()

    def test_03_exito_seguido_de_fallo_del_mensaje_modal(self):
        frame = self.frame()
        servicio = Mock(return_value=self.RESULTADO)
        with self.mensajes(renovaciones_mod) as m:
            m.info.side_effect = RuntimeError(DETALLE_TECNICO)
            self.renovar(frame, servicio)
            self.renovar(frame, servicio)
        self.assertEqual(servicio.call_count, 1)
        self.assertEqual(frame.renovaciones_ids, {9, 20})
        self.assertEqual(frame.seleccionados, set())
        self.assertFalse(frame._renovacion_en_curso)
        m.error.assert_not_called()

    def test_04_base_exception_en_el_mensaje_conserva_resultados(self):
        frame = self.frame()
        with self.mensajes(renovaciones_mod) as m:
            m.info.side_effect = KeyboardInterrupt()
            with self.assertRaises(KeyboardInterrupt):
                self.renovar(frame, Mock(return_value=self.RESULTADO))
        self.assertEqual(frame.renovaciones_ids, {9, 20})
        self.assertEqual(frame.seleccionados, set())
        self.assertFalse(frame._renovacion_en_curso)

    def test_05_fallo_del_aviso_no_rehabilita_un_estado_bloqueado(self):
        for nombre in ESCENARIOS:
            with self.subTest(nombre):
                frame = self.frame()
                servicio = Mock(side_effect=ESCENARIOS[nombre][0]())
                with self.mensajes(renovaciones_mod) as m:
                    m.warning.side_effect = RuntimeError("modal")
                    with self.assertRaises(RuntimeError):
                        self.renovar(frame, servicio)
                    m.warning.side_effect = None
                    self.renovar(frame, servicio)
                self.assertEqual(servicio.call_count, 1)
                self.assertTrue(frame._renovacion_bloqueada)
                self.assertEqual(frame.seleccionados, set())
                if ESCENARIOS[nombre][1]:
                    self.assertEqual(frame.renovaciones_ids, {9, 10, 11})
                else:
                    self.assertEqual(frame.renovaciones_ids, {9})


class RefuerzoCierreTest(BaseSinRecursosReales):
    crear = CierreVistaTest.crear
    entorno = CierreVistaTest.entorno

    @contextmanager
    def paso5(self, **reemplazos):
        with self.entorno(**reemplazos) as m, \
                patch.object(vista_mod.ctk, "CTkFrame", Mock()):
            yield m

    def estados_botones(self):
        return [
            llamada.kwargs.get("state") for llamada in vista_mod.ctk.CTkButton.call_args_list
        ]

    def test_01_paso_5_tras_renovacion_exitosa(self):
        frame = self.crear()
        with self.paso5() as m:
            frame.procesar_renovacion(True)
            frame.mostrar_paso_5()
            self.assertEqual(self.estados_botones(), ["disabled", "disabled"])
        m.mocks.mostrar_cierre_incompleto.assert_not_called()
        self.assertEqual(frame.resultado_generacion["generados"], 2)
        self.assertEqual(frame.servicio.resumenes_generados, [{"id": 1}])

    def test_02_paso_5_tras_cierre_incompleto(self):
        frame = self.crear(Mock(side_effect=ESCENARIOS["incierta_liberados"][0]()))
        with self.paso5() as m:
            frame.procesar_renovacion(True)
            m.mocks.mostrar_cierre_incompleto.reset_mock()
            frame.mostrar_paso_5()
            m.mocks.mostrar_cierre_incompleto.assert_called_once_with()
            self.assertEqual(self.estados_botones(), [])
        self.assertEqual(frame.resultado_generacion["generados"], 2)

    def test_03_paso_5_durante_una_renovacion_en_curso(self):
        frame = self.crear()
        capturado = []

        def servicio(renovar):
            frame.mostrar_paso_5()
            capturado.extend(self.estados_botones())
            return {"renovados": [], "omitidos": 0, "errores": []}

        frame.servicio.renovar_servicios.side_effect = servicio
        with self.paso5():
            frame.procesar_renovacion(True)
        self.assertEqual(capturado, ["disabled", "disabled"])

    def test_04_callback_directo_tras_volver_al_paso_5(self):
        for error in (None, ESCENARIOS["confirmada_recursos"][0](), RenovacionConcurrenteError("otra")):
            with self.subTest(error=type(error).__name__):
                frame = self.crear(Mock(side_effect=error) if error else None)
                with self.paso5(mostrar_paso_6=PASO6) as m:
                    frame.procesar_renovacion(True)
                    vista_mod.ctk.CTkButton.reset_mock()
                    frame.mostrar_paso_5()
                    for llamada in vista_mod.ctk.CTkButton.call_args_list:
                        llamada.kwargs["command"]()
                    frame.procesar_renovacion(True)
                    frame.procesar_renovacion(False)
                self.assertEqual(frame.servicio.renovar_servicios.call_count, 1)

    def _fallo_modal(self, error):
        frame = self.crear(Mock(side_effect=error))
        with self.entorno(mostrar_paso_6=PASO6) as m:
            m.warning.side_effect = RuntimeError(DETALLE_TECNICO)
            frame.procesar_renovacion(True)
            frame.procesar_renovacion(True)
            frame.mostrar_paso_6()
            frame.mostrar_paso_7()
        self.assertEqual(frame.servicio.renovar_servicios.call_count, 1)
        m.mocks.mostrar_cierre_incompleto.assert_called_once_with()
        frame.servicio.crear_backup.assert_not_called()
        frame.servicio.exportar_informes.assert_not_called()
        m.info.assert_not_called()
        self.assertTrue(frame._cierre_incompleto)
        self.assertTrue(frame._renovacion_resuelta)
        self.assertFalse(frame._renovacion_en_curso)
        self.assertEqual(len(frame.servicio.errores), 1)
        self.assertEqual(frame.resultado_generacion["generados"], 2)
        self.assertEqual(frame.servicio.resumenes_generados, [{"id": 1}])
        return frame

    def test_05_concurrencia_con_fallo_del_mensaje_modal(self):
        self._fallo_modal(RenovacionConcurrenteError("otra"))

    def test_06_confirmacion_incierta_con_fallo_del_mensaje_modal(self):
        self._fallo_modal(ESCENARIOS["incierta_liberados"][0]())
        self._fallo_modal(ESCENARIOS["incierta_no_verificados"][0]())

    def test_07_confirmada_con_recursos_no_verificados_y_fallo_del_modal(self):
        self._fallo_modal(ESCENARIOS["confirmada_recursos"][0]())
        self._fallo_modal(ESCENARIOS["confirmada_no_entregada"][0]())
        self._fallo_modal(_bloqueada())

    def test_08_conserva_confirmados_y_resultados_previos_con_servicio_real(self):
        servicio = object.__new__(CierreMensualService)
        servicio.fecha, servicio.periodo = date(2025, 3, 15), "2025-03"
        servicio.errores, servicio.resumenes_generados = [], [{"id": 1}]
        servicio.renovaciones, servicio.backup_path = [], None
        servicio.analizar_servicios = Mock(return_value={
            "vencidos": [{"id": 5, "renovable": True}], "hoy": [], "proximos": [],
        })
        frame = self.crear(servicio=servicio)
        error = ESCENARIOS["confirmada_recursos"][0]()
        with patch.object(cierre_mod.ServicioService, "renovar_periodos", Mock(side_effect=error)) as mock:
            with self.entorno(mostrar_paso_6=PASO6) as m:
                m.warning.side_effect = RuntimeError("modal")
                frame.procesar_renovacion(True)
                frame.procesar_renovacion(True)
                frame.mostrar_paso_6()
                frame.mostrar_paso_7()
        self.assertEqual(mock.call_count, 1)
        self.assertEqual([r["renovacion_id"] for r in servicio.renovaciones], [10, 11])
        self.assertEqual(servicio.resumenes_generados, [{"id": 1}])
        self.assertEqual(frame.resultado_generacion["generados"], 2)
        self.assertEqual(servicio.estado_renovacion, ESTADO_RENOVACION_REQUIERE_VERIFICACION)

    def test_09_exito_con_fallo_del_mensaje_modal_continua_una_sola_vez(self):
        frame = self.crear()
        with self.entorno(mostrar_paso_6=Mock()) as m:
            m.info.side_effect = RuntimeError("modal")
            frame.procesar_renovacion(True)
            frame.procesar_renovacion(True)
        frame.servicio.renovar_servicios.assert_called_once_with(True)
        m.mocks.mostrar_paso_6.assert_called_once_with()

    def test_10_error_ordinario_con_fallo_del_modal_conserva_la_continuacion(self):
        frame = self.crear(Mock(side_effect=RuntimeError(DETALLE_TECNICO)))
        with self.entorno(mostrar_paso_6=Mock()) as m:
            m.error.side_effect = RuntimeError("modal")
            frame.procesar_renovacion(True)
            frame.procesar_renovacion(True)
        frame.servicio.renovar_servicios.assert_called_once_with(True)
        m.mocks.mostrar_paso_6.assert_called_once_with()
        self.assertFalse(frame._cierre_incompleto)

    def test_11_base_exception_en_el_modal_detiene_el_cierre(self):
        frame = self.crear(Mock(side_effect=RenovacionConcurrenteError("otra")))
        with self.entorno(mostrar_paso_6=PASO6) as m:
            m.warning.side_effect = KeyboardInterrupt()
            with self.assertRaises(KeyboardInterrupt):
                frame.procesar_renovacion(True)
            frame.procesar_renovacion(True)
            frame.mostrar_paso_6()
            frame.mostrar_paso_7()
        self.assertEqual(frame.servicio.renovar_servicios.call_count, 1)
        self.assertTrue(frame._cierre_incompleto)
        self.assertFalse(frame._renovacion_en_curso)
        frame.servicio.crear_backup.assert_not_called()
        frame.servicio.exportar_informes.assert_not_called()


class ControlesTransversalesTest(unittest.TestCase):
    def arboles(self):
        return {ruta.name: ast.parse(ruta.read_text(encoding="utf-8")) for ruta in ARCHIVOS}

    def test_01_ningun_reintento_automatico(self):
        for nombre, arbol in self.arboles().items():
            for nodo in ast.walk(arbol):
                if isinstance(nodo, ast.Call) and isinstance(nodo.func, ast.Attribute):
                    self.assertNotIn(nodo.func.attr, {"after", "start", "sleep"}, nombre)
                if isinstance(nodo, ast.While):
                    self.fail(f"{nombre}: bucle while inesperado")
        for nombre in ("servicios.py", "renovaciones.py"):
            fuente = (RAIZ / "views" / nombre).read_text(encoding="utf-8")
            llamadas = len(re.findall(r"ServicioService\.renovar_periodos?\(", fuente))
            self.assertEqual(llamadas, 1, nombre)

    def test_02_ningun_desbloqueo_automatico_ni_hilos(self):
        prohibidos = re.compile(
            r"_establecer_bloqueo|_limpiar_reserva|_bloqueo_renovaciones|threading|Timer|desbloque",
            re.IGNORECASE,
        )
        for ruta in ARCHIVOS:
            for nodo in ast.walk(ast.parse(ruta.read_text(encoding="utf-8"))):
                nombres = []
                if isinstance(nodo, ast.Name):
                    nombres.append(nodo.id)
                elif isinstance(nodo, ast.Attribute):
                    nombres.append(nodo.attr)
                elif isinstance(nodo, (ast.FunctionDef, ast.ClassDef)):
                    nombres.append(nodo.name)
                elif isinstance(nodo, (ast.Import, ast.ImportFrom)):
                    nombres.extend(alias.name for alias in nodo.names)
                    nombres.append(getattr(nodo, "module", None) or "")
                for nombre in nombres:
                    self.assertIsNone(prohibidos.search(nombre), f"{ruta.name}: {nombre}")

    def test_03_ninguna_recomendacion_de_reinicio(self):
        for nombre, arbol in self.arboles().items():
            for nodo in ast.walk(arbol):
                if isinstance(nodo, ast.Constant) and isinstance(nodo.value, str):
                    self.assertIsNone(re.search(r"reinici", nodo.value, re.IGNORECASE), nombre)

    def test_04_barreras_efectivas_contra_recursos_reales(self):
        # La clase base de cada prueba reemplaza SQLite, backups y PDF y verifica en tearDown
        # que no hubo accesos; aquí se confirma que lo hace para todos los casos.
        for clase in (ServiciosTest, RenovacionesTest, CierreServicioTest, CierreVistaTest):
            self.assertTrue(issubclass(clase, BaseSinRecursosReales))

    def test_05_no_hay_importaciones_ni_llamadas_al_coordinador(self):
        for nombre, arbol in self.arboles().items():
            fuente = ast.unparse(arbol)
            for prohibido in ("recalcular_estados", "actualizar_estados_periodo", "ActualizadorEstados", "temporizador"):
                self.assertNotIn(prohibido, fuente, nombre)

    def test_06_los_contratos_historicos_no_afectados_se_conservan(self):
        servicio = ast.parse(ARCHIVOS[2].read_text(encoding="utf-8"))
        clase = next(n for n in servicio.body if isinstance(n, ast.ClassDef) and n.name == "CierreMensualService")
        metodos = {n.name for n in clase.body if isinstance(n, ast.FunctionDef)}
        self.assertTrue({"analizar_servicios", "clientes_pendientes", "generar_resumenes",
                         "renovar_servicios", "crear_backup", "exportar_informes"} <= metodos)


if __name__ == "__main__":
    unittest.main()
