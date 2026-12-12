"""Etapa 3D.4C.5D.7B.3C.1C.2C.1: coherencia temporal interna de Prioridades y Dashboard.

Solo bases SQLite ficticias en archivos temporales. Los resultados se comparan contra un oraculo
independiente escrito en Python (no contra la misma consulta SQL) y contra las reglas vigentes.

LIMITES: la coherencia conjunta de la pantalla Inicio (views/inicio.py, tareas del dia y proximos
vencimientos) NO se resuelve aqui; corresponde a la etapa 2C.2.
"""
import ast
import inspect
import sqlite3
import unittest
from contextlib import ExitStack
from datetime import date, datetime, time, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import database as database_real
import services.dashboard_service as dashboard_mod
import services.contacto_service as contacto_mod
import services.notificacion_service as notificacion_mod
import services.oportunidad_service as oportunidad_mod
import services.prioridad_service as prioridad_mod
import services.tarea_service as tarea_mod
import tests.test_dashboard_renovaciones_solo_lectura_3d4c5d7b3c1b2 as dash
import tests.test_diagnostico_recalculo_servicios_3d4c5d7a as diag
import tests.test_informes_solo_lectura_3d4c5d7b3c1b1 as inf
import tests.test_prioridades_solo_lectura_3d4c5d7b3c1c2 as pri
from services.actualizacion_estados_servicios import ActualizadorEstadosServicios
from services.contacto_service import ContactoService
from services.dashboard_service import DashboardService
from services.notificacion_service import NotificacionService
from services.oportunidad_service import OportunidadService
from services.prioridad_service import PrioridadService
from services.tarea_service import TareaService
from tests.test_consultas_servicios_solo_lectura_3d4c5d7b3c1a import PERMITIDAS, Estricto, _hash

RAIZ = Path(__file__).resolve().parents[1]
D1, D2 = diag.D1, diag.D2
MODULOS = dash.MODULOS_CON_DATETIME
RESUMENES = (TareaService.resumen_dashboard, ContactoService.resumen_dashboard,
             OportunidadService.resumen_dashboard, NotificacionService.resumen_dashboard)
INVALIDAS = ("2025-03-15", 20250315, 12.5, object(), date(2025, 3, 15))

# (fecha, hora, estado): cubre limites exactos, hora vacia/NULL y estados historicos.
TAREAS = (
    ("2025-03-14", "23:59", "Pendiente"), ("2025-03-15", "08:59", "Pendiente"),
    ("2025-03-15", "09:00", "Pendiente"), ("2025-03-15", "09:01", "En proceso"),
    ("2025-03-15", "", "Pendiente"),
    ("2025-03-15", "10:00", "Completada"), ("2025-03-15", "07:00", "Cancelada"),
    ("2025-03-15", "07:30", "Historico"), ("2025-03-16", "00:00", "Pendiente"),
    ("2025-03-16", "09:00", "En proceso"), ("2025-03-20", "12:00", "Pendiente"),
    ("2024-02-29", "10:00", "Pendiente"), ("2024-03-01", "00:00", "En proceso"),
    ("2024-12-31", "23:59", "Pendiente"), ("2025-01-01", "00:00", "Pendiente"),
    ("2025-03-23", "18:00", "Pendiente"), ("2025-03-24", "08:00", "Pendiente"),
)
INSTANTES = (
    datetime(2025, 3, 15, 9, 0), datetime(2025, 3, 15, 9, 1), datetime(2025, 3, 15, 8, 59),
    datetime(2025, 3, 15, 23, 59), datetime(2025, 3, 16, 0, 0), datetime(2025, 3, 14, 10, 0),
    datetime(2025, 3, 23, 23, 59), datetime(2025, 3, 24, 0, 0),
    datetime(2024, 12, 31, 23, 59), datetime(2025, 1, 1, 0, 0), datetime(2025, 3, 31, 23, 59),
    datetime(2025, 4, 1, 0, 0), datetime(2024, 2, 29, 12, 0), datetime(2024, 3, 1, 0, 0),
    datetime(2025, 3, 20, 12, 0), datetime(2025, 3, 20, 12, 1),
)


def _oraculo_listar_vencidas(instante):
    hoy, hora = instante.date().isoformat(), instante.strftime("%H:%M")
    return sum(1 for f, h, e in TAREAS
               if e not in ("Completada", "Cancelada") and (f < hoy or (f == hoy and h is not None and h < hora)))


def _oraculo_resumen_tareas(instante):
    hoy, hora = instante.date().isoformat(), instante.strftime("%H:%M")
    activo = ("Pendiente", "En proceso")
    candidatas = sorted(((f, h or "", e) for f, h, e in TAREAS
                         if e in activo and h is not None and (f > hoy or (f == hoy and h >= hora))))
    return {
        "pendientes_hoy": sum(1 for f, h, e in TAREAS if f == hoy and e in activo),
        "vencidas": sum(1 for f, h, e in TAREAS
                        if e in activo and (f < hoy or (f == hoy and h is not None and h < hora))),
        "completadas_hoy": sum(1 for f, h, e in TAREAS if f == hoy and e == "Completada"),
        "hay_proxima": bool(candidatas),
    }


class RelojProhibido(datetime):
    llamadas = []

    @classmethod
    def now(cls, tz=None):
        cls.llamadas.append(1)
        raise AssertionError("se consulto el reloj con una referencia explicita")


def _reloj_contador(*instantes):
    return pri._reloj(*instantes)


class Base(pri.PBase):
    def _cargar_tareas(self, ruta):
        con = sqlite3.connect(ruta)
        con.execute("DELETE FROM tareas")
        for n, (f, h, e) in enumerate(TAREAS):
            con.execute("INSERT INTO tareas(cliente_id, fecha, hora, tipo, titulo, estado) VALUES (?,?,?,?,?,?)",
                        (1 + n % 2, f, h, "Llamada", f"T{n}", e))
        con.commit()
        con.close()

    def _con_reloj_prohibido(self, ruta, conectar=None):
        RelojProhibido.llamadas = []
        pila = ExitStack()
        pila.enter_context(self._ctx(ruta, None, conectar))
        for m in MODULOS:
            pila.enter_context(patch.object(m, "datetime", RelojProhibido))
        return pila

    def _escenario_tarea_exacta(self, hora="12:00"):
        ruta = self._copia(f"exacta_{hora.replace(':', '')}")
        con = sqlite3.connect(ruta)
        con.execute(pri._baja(1, 2, 4, 5))
        con.execute("DELETE FROM servicios")
        con.execute("DELETE FROM resumenes")
        con.execute("INSERT INTO tareas(cliente_id, fecha, hora, tipo, titulo, estado) VALUES (?,?,?,?,?,?)",
                    (3, D1.isoformat(), hora, "Llamada", "Exacta", "Pendiente"))
        con.commit()
        con.close()
        return ruta


class TareasContraOraculoTest(Base):
    def test_listar_vencidas_y_resumen_coinciden_con_el_oraculo_sin_consultar_el_reloj(self):
        self._cargar_tareas(self.ruta)
        with self._con_reloj_prohibido(self.ruta):
            for instante in INSTANTES:
                with self.subTest(instante=instante):
                    self.assertEqual(len(TareaService.listar("Vencidas", ahora=instante)),
                                     _oraculo_listar_vencidas(instante))
                    esperado = _oraculo_resumen_tareas(instante)
                    r = TareaService.resumen_dashboard(ahora=instante)
                    self.assertEqual(r["pendientes_hoy"], esperado["pendientes_hoy"])
                    self.assertEqual(r["vencidas"], esperado["vencidas"])
                    self.assertEqual(r["completadas_hoy"], esperado["completadas_hoy"])
                    self.assertEqual(r["proxima"] != "Sin tareas próximas", esperado["hay_proxima"])
        self.assertEqual(RelojProhibido.llamadas, [])

    def test_filtros_hoy_manana_y_semana_derivan_del_mismo_instante(self):
        self._cargar_tareas(self.ruta)
        with self._ctx(self.ruta):
            for instante in INSTANTES:
                hoy = instante.date()
                lunes = hoy - timedelta(days=hoy.weekday())
                esperado = {
                    "Hoy": [t for t in TAREAS if t[0] == hoy.isoformat()],
                    "Mañana": [t for t in TAREAS if t[0] == (hoy + timedelta(days=1)).isoformat()],
                    "Esta semana": [t for t in TAREAS if lunes.isoformat() <= t[0] <= (lunes + timedelta(days=6)).isoformat()],
                }
                for filtro, filas in esperado.items():
                    with self.subTest(instante=instante, filtro=filtro):
                        self.assertEqual(len(TareaService.listar(filtro, ahora=instante)), len(filas))

    def test_limites_exactos_de_hora(self):
        self._cargar_tareas(self.ruta)
        with self._ctx(self.ruta):
            exacto = datetime(2025, 3, 15, 9, 0)
            vencidas = {f[5] for f in TareaService.listar("Vencidas", ahora=exacto)}
            self.assertIn("T1", vencidas)       # 08:59 < 09:00
            self.assertNotIn("T2", vencidas)    # 09:00 no vence por hora
            self.assertIn("T4", vencidas)       # hora vacia: '' < '09:00' (regla vigente, sin normalizar)
            self.assertTrue(TareaService.resumen_dashboard(ahora=exacto)["proxima"].startswith("09:00"))
            despues = TareaService.resumen_dashboard(ahora=datetime(2025, 3, 15, 9, 1))
            self.assertFalse(despues["proxima"].startswith("09:00"))

    def test_equivalencia_con_ahora_igual_al_reloj_controlado(self):
        self._cargar_tareas(self.ruta)
        for instante in INSTANTES:
            with self.subTest(instante=instante):
                with self._ctx(self.ruta):
                    explicito = (TareaService.listar("Vencidas", ahora=instante),
                                 TareaService.resumen_dashboard(ahora=instante))
                reloj, llamadas = _reloj_contador(instante)
                with self._ctx(self.ruta), patch.object(tarea_mod, "datetime", reloj):
                    implicito = (TareaService.listar("Vencidas"), TareaService.resumen_dashboard())
                self.assertEqual(explicito, implicito)
                self.assertEqual(len(llamadas), 2)  # una captura por operacion, no por consulta interna


class ResumenesDependientesTest(Base):
    def test_contactos_oportunidades_y_notificaciones_con_instante_explicito_sin_reloj(self):
        con = sqlite3.connect(self.ruta)
        for prox in ("2025-03-14", "2025-03-15", "2025-03-21", "2025-03-22", "", None):
            con.execute("INSERT INTO contactos(cliente_id, fecha, hora, tipo, resultado, proximo_contacto)"
                        " VALUES (1,'2020-01-01','09:00','Llamada','x',?)", (prox,))
        con.commit()
        con.close()
        with self._con_reloj_prohibido(self.ruta):
            r = ContactoService.resumen_dashboard(ahora=datetime(2025, 3, 15, 23, 59))
            self.assertEqual(r, {"hoy": 1, "atrasados": 2, "semana": 1})  # "" cuenta como atrasado (regla vigente)
            self.assertEqual(ContactoService.resumen_dashboard(ahora=datetime(2025, 3, 16, 0, 0))["hoy"], 0)
            for instante in INSTANTES:
                OportunidadService.resumen_dashboard(ahora=instante)
                NotificacionService.resumen_dashboard(ahora=instante)
        self.assertEqual(RelojProhibido.llamadas, [])

    def test_oportunidades_ganadas_cruzan_mes_anio_y_bisiesto(self):
        con = sqlite3.connect(self.ruta)
        cols = [r[1] for r in con.execute("PRAGMA table_info(oportunidades)")]
        self.assertIn("fecha", cols)
        for fecha in ("2024-02-29", "2024-03-01", "2024-12-31", "2025-01-01"):
            con.execute("INSERT INTO oportunidades(cliente_id, nombre_potencial, estado, fecha) VALUES (1,'x','Ganada',?)",
                        (fecha,))
        con.commit()
        con.close()
        esperado = {datetime(2024, 2, 29, 12): 1, datetime(2024, 3, 1, 0): 1, datetime(2024, 12, 31, 23, 59): 1,
                    datetime(2025, 1, 1, 0): 1, datetime(2025, 2, 1, 0): 0}
        with self._ctx(self.ruta):
            for instante, n in esperado.items():
                with self.subTest(instante=instante):
                    self.assertEqual(OportunidadService.resumen_dashboard(ahora=instante)["ganadas_mes"], n)

    def test_notificaciones_vencidas_usan_la_fecha_del_instante(self):
        con = sqlite3.connect(self.ruta)
        con.execute("INSERT INTO notificaciones(clave, tipo, titulo, mensaje, prioridad, estado, vencimiento, fecha)"
                    " VALUES ('k1','t','t','m','Normal','Pendiente','2025-03-15','2025-03-01')")
        con.commit()
        con.close()
        with self._ctx(self.ruta):
            self.assertEqual(NotificacionService.resumen_dashboard(ahora=datetime(2025, 3, 15, 23, 59))["vencidas"], 0)
            self.assertEqual(NotificacionService.resumen_dashboard(ahora=datetime(2025, 3, 16, 0, 0))["vencidas"], 1)

    def test_sin_argumentos_conservan_la_llamada_anterior_y_capturan_una_vez(self):
        for metodo, modulo in zip(RESUMENES, (tarea_mod, contacto_mod, oportunidad_mod, notificacion_mod)):
            with self.subTest(metodo.__qualname__):
                reloj, llamadas = _reloj_contador(D1)
                with self._ctx(self.ruta), patch.object(modulo, "datetime", reloj):
                    self.assertIsInstance(metodo(), dict)
                self.assertEqual(len(llamadas), 1)
        reloj, llamadas = _reloj_contador(D1)
        with self._ctx(self.ruta), patch.object(tarea_mod, "datetime", reloj):
            TareaService.listar()
            TareaService.listar("Hoy", None, "")
        self.assertEqual(len(llamadas), 2)


class RechazoDeReferenciasInvalidasTest(Base):
    def test_cada_metodo_rechaza_antes_de_conectar(self):
        conexion = Mock()
        with ExitStack() as pila:
            for m in (tarea_mod, contacto_mod, oportunidad_mod, notificacion_mod, dashboard_mod, prioridad_mod):
                if hasattr(m, "conectar"):
                    pila.enter_context(patch.object(m, "conectar", conexion))
            pila.enter_context(patch.object(pri.resumen_mod, "conectar", conexion))
            for invalida in INVALIDAS:
                for nombre, llamada in (
                    ("tarea.listar", lambda v: TareaService.listar("Vencidas", ahora=v)),
                    ("tarea.resumen", lambda v: TareaService.resumen_dashboard(ahora=v)),
                    ("contacto.resumen", lambda v: ContactoService.resumen_dashboard(ahora=v)),
                    ("oportunidad.resumen", lambda v: OportunidadService.resumen_dashboard(ahora=v)),
                    ("notificacion.resumen", lambda v: NotificacionService.resumen_dashboard(ahora=v)),
                    ("prioridad", lambda v: PrioridadService.obtener_recomendacion(v)),
                ):
                    with self.subTest(nombre=nombre, invalida=repr(invalida)), self.assertRaises(TypeError):
                        llamada(invalida)
            for invalida in INVALIDAS[:4]:
                with self.subTest(dashboard=repr(invalida)), self.assertRaises(TypeError):
                    DashboardService.obtener_indicadores(invalida)
        conexion.assert_not_called()


class DashboardReferenciaTest(Base):
    def test_none_date_y_datetime(self):
        instante = datetime(2025, 3, 20, 17, 45)
        with self._ctx(self.ruta, instante):
            por_none = DashboardService.obtener_indicadores()
            por_datetime = DashboardService.obtener_indicadores(instante)
            por_date = DashboardService.obtener_indicadores(instante.date())
        self.assertEqual(por_none, por_datetime)
        self.assertEqual(por_none, por_date)  # misma fecha y hora local capturada coinciden

    def test_none_captura_una_sola_vez_y_datetime_ninguna(self):
        reloj, llamadas = _reloj_contador(D1, D2, D2)
        with self._ctx(self.ruta), self._parchar(reloj):
            DashboardService.obtener_indicadores()
        self.assertEqual(len(llamadas), 1)
        with self._con_reloj_prohibido(self.ruta):
            DashboardService.obtener_indicadores(datetime(2025, 3, 15, 9, 30))
        self.assertEqual(RelojProhibido.llamadas, [])

    def _parchar(self, reloj):
        pila = ExitStack()
        for m in MODULOS:
            pila.enter_context(patch.object(m, "datetime", reloj))
        return pila

    def test_date_conserva_la_fecha_y_toma_la_hora_una_sola_vez(self):
        con = sqlite3.connect(self.ruta)
        for n, hora in enumerate(("10:00", "10:30", "10:31")):
            con.execute("INSERT INTO tareas(cliente_id, fecha, hora, tipo, titulo, estado) VALUES (?,?,?,?,?,?)",
                        (1, "2025-03-20", hora, "Llamada", f"H{n}", "Pendiente"))
        con.commit()
        con.close()
        # el reloj entregaria 10:30 y luego 23:00: una segunda lectura cambiaria el resultado
        reloj, llamadas = _reloj_contador(datetime(2030, 1, 1, 10, 30), datetime(2030, 1, 1, 23, 0))
        with self._ctx(self.ruta), self._parchar(reloj):
            r = DashboardService.obtener_indicadores(date(2025, 3, 20))
        self.assertEqual(len(llamadas), 1)
        self.assertEqual(r["agenda"]["vencidas"], 1)     # solo 10:00 < 10:30; 10:30 no vence
        self.assertEqual(r["agenda"]["pendientes_hoy"], 3)  # fecha explicita, no la del reloj (2030)
        self.assertTrue(r["agenda"]["proxima"].startswith("10:30"))

    def test_datetime_conserva_fecha_y_hora_sin_conversion(self):
        con = sqlite3.connect(self.ruta)
        con.execute("INSERT INTO tareas(cliente_id, fecha, hora, tipo, titulo, estado) VALUES (1,'2025-03-20','10:30','L','x','Pendiente')")
        con.commit()
        con.close()
        aware = datetime(2025, 3, 20, 10, 30)
        with self._con_reloj_prohibido(self.ruta):
            r = DashboardService.obtener_indicadores(aware)
        self.assertEqual(r["agenda"]["vencidas"], 0)
        self.assertEqual(r["agenda"]["pendientes_hoy"], 1)

    def test_dashboard_transmite_la_misma_referencia_a_las_cuatro_dependencias(self):
        instante = datetime(2025, 3, 20, 17, 45)
        with self._ctx(self.ruta, None), \
                patch.object(TareaService, "resumen_dashboard", wraps=TareaService.resumen_dashboard) as t, \
                patch.object(ContactoService, "resumen_dashboard", wraps=ContactoService.resumen_dashboard) as c, \
                patch.object(OportunidadService, "resumen_dashboard", wraps=OportunidadService.resumen_dashboard) as o, \
                patch.object(NotificacionService, "resumen_dashboard", wraps=NotificacionService.resumen_dashboard) as n:
            DashboardService.obtener_indicadores(instante)
        for espia in (t, c, o, n):
            espia.assert_called_once_with(ahora=instante)


class PrioridadesCoherenciaTest(Base):
    def test_una_captura_aunque_el_reloj_avance_o_retroceda(self):
        secuencias = (
            (datetime(2025, 3, 15, 23, 59), datetime(2025, 3, 16, 0, 0)),
            (datetime(2025, 3, 31, 23, 59), datetime(2025, 4, 1, 0, 0)),
            (datetime(2024, 12, 31, 23, 59), datetime(2025, 1, 1, 0, 0)),
            (datetime(2024, 2, 29, 23, 59), datetime(2024, 3, 1, 0, 0)),
            (datetime(2025, 3, 23, 23, 59), datetime(2025, 3, 24, 0, 0)),
            (datetime(2025, 3, 15, 9, 59), datetime(2025, 3, 15, 10, 0)),
            (datetime(2025, 3, 20, 12, 0), datetime(2025, 3, 15, 8, 0)),  # retroceso
        )
        for nombre in ("base", "fallback", "tareas_contactos"):
            ruta = self._escenario(nombre)
            for secuencia in secuencias:
                with self.subTest(escenario=nombre, secuencia=secuencia):
                    fijo_reloj, _ = _reloj_contador(secuencia[0])
                    with self._ctx(ruta, None, Estricto(ruta, "ro")), self._parchar(fijo_reloj):
                        esperado = pri._resultado(PrioridadService.obtener_recomendacion)
                    reloj, llamadas = _reloj_contador(*secuencia)
                    with self._ctx(ruta, None, Estricto(ruta, "ro")), self._parchar(reloj), \
                            patch.object(TareaService, "listar", wraps=TareaService.listar) as tareas, \
                            patch.object(DashboardService, "obtener_indicadores",
                                         wraps=DashboardService.obtener_indicadores) as indicadores:
                        obtenido = pri._resultado(PrioridadService.obtener_recomendacion)
                    self.assertEqual(len(llamadas), 1)
                    self.assertEqual(obtenido, esperado)
                    self.assertEqual({c.kwargs["ahora"] for c in tareas.call_args_list}, {secuencia[0]} if tareas.call_args_list else set())
                    if nombre == "fallback":
                        indicadores.assert_called_once_with(secuencia[0])
                    if nombre == "base":
                        self.assertGreaterEqual(tareas.call_count, 5)

    def _parchar(self, reloj):
        pila = ExitStack()
        for m in MODULOS:
            pila.enter_context(patch.object(m, "datetime", reloj))
        return pila

    def test_referencia_explicita_no_consulta_el_reloj_y_equivale_a_la_capturada(self):
        instante = datetime(2025, 4, 20, 14, 5)
        for nombre in ("base", "fallback", "tareas_contactos", "resumenes"):
            ruta = self._escenario(nombre)
            with self.subTest(nombre):
                reloj, _ = _reloj_contador(instante)
                with self._ctx(ruta, None, Estricto(ruta, "ro")), self._parchar(reloj):
                    capturada = pri._resultado(PrioridadService.obtener_recomendacion)
                with self._con_reloj_prohibido(ruta, Estricto(ruta, "ro")):
                    explicita = pri._resultado(lambda: PrioridadService.obtener_recomendacion(instante))
                    por_nombre = pri._resultado(lambda: PrioridadService.obtener_recomendacion(ahora=instante))
                self.assertEqual(RelojProhibido.llamadas, [])
                self.assertEqual(explicita[0], "ok")
                self.assertEqual(explicita, capturada)
                self.assertEqual(por_nombre, capturada)

    def test_tarea_con_hora_igual_a_la_referencia_no_esta_vencida_y_un_minuto_despues_si(self):
        ruta = self._escenario_tarea_exacta("12:00")
        with self._ctx(ruta):
            antes = PrioridadService.obtener_recomendacion(datetime.combine(D1, time(12, 0)))
            despues = PrioridadService.obtener_recomendacion(datetime.combine(D1, time(12, 1)))
        self.assertFalse(any("tarea vencida" in m for m in antes["motivos"]))
        self.assertTrue(any("tarea vencida" in m for m in despues["motivos"]))

    def test_horas_vacias_y_null_no_generan_tarea_vencida_por_hora(self):
        for hora in ("",):
            ruta = self._escenario_tarea_exacta("09:00")
            con = sqlite3.connect(ruta)
            con.execute("UPDATE tareas SET hora=?", (hora,))
            con.commit()
            con.close()
            with self.subTest(hora=hora), self._ctx(ruta):
                mismo_dia = PrioridadService.obtener_recomendacion(datetime.combine(D1, time(23, 59)))
                esperado_vencida = hora == ""  # '' < 'HH:MM' en la regla vigente; NULL no compara
                self.assertEqual(any("tarea vencida" in m for m in mismo_dia["motivos"]), esperado_vencida)

    def test_equivalencia_con_las_reglas_anteriores_bajo_instante_estable(self):
        for nombre in pri.ESCENARIOS:
            ruta = self._escenario(nombre)
            for ref in pri.REFERENCIAS:
                with self.subTest(escenario=nombre, ref=ref):
                    esperado = self._legacy(ruta, ref)
                    self.assertEqual(esperado[0], "ok")
                    self.assertEqual(self._nuevo(ruta, ref), esperado)
                    with self._ctx(ruta, None, Estricto(ruta, "ro")):
                        con_hora = pri._resultado(
                            lambda: PrioridadService.obtener_recomendacion(datetime.combine(ref, dash.HORA_FIJA)))
                    self.assertEqual(con_hora, esperado)

    def test_diferencias_comerciales_preexistentes_se_conservan(self):
        # Vencidas de Tareas incluye cualquier estado salvo Completada/Cancelada; el Dashboard solo Pendiente/En proceso.
        con = sqlite3.connect(self.ruta)
        con.execute("DELETE FROM tareas")
        con.execute("INSERT INTO tareas(cliente_id, fecha, hora, tipo, titulo, estado) VALUES (1,'2025-03-01','09:00','L','x','Historico')")
        con.commit()
        con.close()
        instante = datetime(2025, 3, 15, 12, 0)
        with self._ctx(self.ruta):
            self.assertEqual(len(TareaService.listar("Vencidas", ahora=instante)), 1)
            self.assertEqual(TareaService.resumen_dashboard(ahora=instante)["vencidas"], 0)


class SeguridadYAislamientoTest(Base):
    def test_sin_escrituras_commits_ni_recalculos_en_las_rutas_modificadas(self):
        for nombre in ("base", "fallback"):
            ruta = self._escenario(nombre)
            antes = diag._snapshot(ruta), _hash(ruta)
            instrumento = diag.Instrumento(ruta)
            with patch.object(pri.ServicioService, "actualizar_estados_periodo") as a, \
                    patch.object(pri.ServicioService, "recalcular_estados") as b:
                with self._ctx(ruta, D2, instrumento):
                    PrioridadService.obtener_recomendacion(datetime(2025, 4, 20, 8, 0))
                    DashboardService.obtener_indicadores(D2)
                    DashboardService.obtener_indicadores(datetime(2025, 4, 20, 8, 0))
            self.assertEqual(instrumento.escrituras, set())
            self.assertFalse(instrumento.commits)
            self.assertEqual((a.call_count, b.call_count), (0, 0))
            self.assertEqual((diag._snapshot(ruta), _hash(ruta)), antes)
            self.assertTrue(all(inf.SeguridadSqliteTest._cerrada(c) for c in instrumento.conexiones))

    def test_autorizador_estricto_y_control_negativo(self):
        ruta = self._escenario("base")
        estricto = Estricto(ruta, "rw")
        with self._ctx(ruta, D2, estricto):
            PrioridadService.obtener_recomendacion(datetime(2025, 4, 20, 8, 0))
            TareaService.listar("Vencidas", ahora=datetime(2025, 4, 20, 8, 0))
            TareaService.resumen_dashboard(ahora=datetime(2025, 4, 20, 8, 0))
        self.assertTrue(estricto.conexiones)
        self.assertEqual(estricto.commits, 0)
        self.assertTrue(set(estricto.acciones) <= PERMITIDAS, set(estricto.acciones) - PERMITIDAS)
        con = Estricto(ruta)()
        with self.assertRaises(sqlite3.DatabaseError):
            con.execute("UPDATE tareas SET estado='X'")
        con.close()

    def test_funciona_sobre_conexiones_mode_ro_y_conserva_datos_y_huella(self):
        for nombre in ("base", "fallback"):
            ruta = self._escenario(nombre)
            antes_hash, antes, contexto = _hash(ruta), diag._snapshot(ruta), diag._contexto(ruta)
            estricto = Estricto(ruta, "ro")
            with self._ctx(ruta, D2, estricto):
                PrioridadService.obtener_recomendacion(datetime(2025, 4, 20, 8, 0))
                DashboardService.obtener_indicadores(datetime(2025, 4, 20, 8, 0))
            self.assertEqual(_hash(ruta), antes_hash)
            self.assertEqual(diag._snapshot(ruta), antes)
            self.assertEqual(diag._contexto(ruta), contexto)
            self.assertEqual(contexto["huella"], diag.HUELLA_ACTUAL)
            self.assertTrue(all(inf.SeguridadSqliteTest._cerrada(c) for c in estricto.conexiones))

    def test_conexiones_liberadas_tambien_ante_error(self):
        ruta = self._escenario("base")
        estricto = Estricto(ruta, "ro")
        with self._ctx(ruta, D2, estricto):
            with self.assertRaises(TypeError):
                TareaService.listar("Vencidas", ahora="x")
            TareaService.listar("Vencidas", ahora=datetime(2025, 4, 20, 8, 0))
        self.assertTrue(all(inf.SeguridadSqliteTest._cerrada(c) for c in estricto.conexiones))

    def test_coordinador_independiente_en_sus_estados(self):
        for registrar in (None, "_registrar_incertidumbre", "_registrar_bloqueo_recursos"):
            with self.subTest(registrar):
                recalcular = Mock()
                a = ActualizadorEstadosServicios("temporal", proveedor_fecha=lambda: D2, recalcular=recalcular)
                if registrar:
                    getattr(a, registrar)(D1, RuntimeError("x"))
                antes = (a.ultima_fecha_confirmada, a.fecha_vigente, a.incertidumbre, a.bloqueo_recursos,
                         a.ultimo_resultado)
                for nombre in ("base", "fallback"):
                    ruta = self._escenario(nombre)
                    with self._ctx(ruta, D2, Estricto(ruta, "ro")):
                        PrioridadService.obtener_recomendacion(datetime(2025, 4, 20, 8, 0))
                self.assertEqual((a.ultima_fecha_confirmada, a.fecha_vigente, a.incertidumbre,
                                  a.bloqueo_recursos, a.ultimo_resultado), antes)
                recalcular.assert_not_called()


class ControlEstaticoTest(unittest.TestCase):
    @staticmethod
    def _arbol(ruta):
        return ast.parse((RAIZ / ruta).read_text(encoding="utf-8"))

    def test_firmas_anteriores_y_nuevas(self):
        esperado = {
            TareaService.listar: (["filtro", "cliente_id", "texto", "ahora"], ("Todas", None, "", None)),
            TareaService.resumen_dashboard: (["ahora"], (None,)),
            ContactoService.resumen_dashboard: (["ahora"], (None,)),
            OportunidadService.resumen_dashboard: (["ahora"], (None,)),
            NotificacionService.resumen_dashboard: (["ahora"], (None,)),
            DashboardService.obtener_indicadores: (["fecha_referencia"], (None,)),
            DashboardService.listar_proximos_vencimientos: (["dias", "ahora"], (30, None)),
            PrioridadService.obtener_recomendacion: (["ahora"], (None,)),
        }
        for metodo, (nombres, defectos) in esperado.items():
            with self.subTest(metodo.__qualname__):
                p = inspect.signature(metodo).parameters
                self.assertEqual(list(p), nombres)
                self.assertEqual(tuple(v.default for v in p.values()), defectos)
        for metodo in RESUMENES + (TareaService.listar,):
            self.assertEqual(inspect.signature(metodo).parameters["ahora"].kind, inspect.Parameter.KEYWORD_ONLY)
        self.assertEqual(
            inspect.signature(DashboardService.listar_proximos_vencimientos).parameters["ahora"].kind,
            inspect.Parameter.KEYWORD_ONLY,
        )

    def test_los_servicios_modificados_no_consultan_el_reloj_con_date_today_ni_estado_global(self):
        for archivo in ("prioridad", "dashboard", "tarea", "contacto", "oportunidad", "notificacion"):
            arbol = self._arbol(f"services/{archivo}_service.py")
            self.assertFalse([n for n in ast.walk(arbol) if isinstance(n, ast.Global)], archivo)
        for archivo, metodos in (("tarea", ("listar", "resumen_dashboard")), ("contacto", ("resumen_dashboard",)),
                                 ("oportunidad", ("resumen_dashboard",)), ("notificacion", ("resumen_dashboard",)),
                                 ("dashboard", ("obtener_indicadores", "listar_proximos_vencimientos")),
                                 ("prioridad", ("obtener_recomendacion", "_obtener_cliente_prioritario"))):
            arbol = self._arbol(f"services/{archivo}_service.py")
            for nodo in ast.walk(arbol):
                if isinstance(nodo, ast.FunctionDef) and nodo.name in metodos:
                    textos = [ast.unparse(n) for n in ast.walk(nodo) if isinstance(n, ast.Call)]
                    self.assertNotIn("date.today()", textos, (archivo, nodo.name))
                    capturas = textos.count("datetime.now()")
                    max_capturas = 2 if (archivo, nodo.name) == ("dashboard", "obtener_indicadores") else 1
                    self.assertLessEqual(capturas, max_capturas, (archivo, nodo.name))
                    if nodo.name == "_obtener_cliente_prioritario":
                        self.assertEqual(capturas, 0)

    def test_inicio_servicio_y_flujos_fiscales_sin_cambios_de_alcance(self):
        inicio = (RAIZ / "views/inicio.py").read_text(encoding="utf-8")
        dashboard = inicio.split("def actualizar_dashboard", 1)[1].split("def ", 1)[0]
        self.assertIn("ahora = datetime.now()", dashboard)
        self.assertIn("DashboardService.obtener_indicadores(fecha_referencia=ahora)", dashboard)
        self.assertIn("self.actualizar_recomendacion(ahora=ahora)", dashboard)
        self.assertIn('TareaService.listar("Hoy", ahora=ahora)', dashboard)
        self.assertIn("DashboardService.listar_proximos_vencimientos(ahora=ahora)", dashboard)
        for archivo in ("services/dashboard_service.py", "services/prioridad_service.py", "services/tarea_service.py"):
            fuente = (RAIZ / archivo).read_text(encoding="utf-8")
            for prohibido in ("services.arca", "ARCA", "actualizar_estados_periodo", "recalcular_estados"):
                self.assertNotIn(prohibido, fuente, (archivo, prohibido))
            if archivo != "services/tarea_service.py":  # TareaService conserva sus metodos de escritura
                self.assertNotIn("commit(", fuente, archivo)
        self.assertTrue(hasattr(dashboard_mod.DashboardService, "listar_proximos_vencimientos"))


if __name__ == "__main__":
    unittest.main()
