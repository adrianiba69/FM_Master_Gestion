"""Etapa 3D.4C.5D.7B.3C.1C.2A: Prioridades consulta servicios sin recalculos implicitos.

Solo bases SQLite ficticias en archivos temporales.

ALCANCE REAL DE LA COHERENCIA TEMPORAL (limitado a proposito)
  Coherente con UNA fecha capturada por recomendacion: el recorrido de todos los clientes, la
  proyeccion de estados de servicios, los calculos propios de Prioridades, la referencia transmitida al
  Dashboard y los calculos temporales propios del Dashboard (incluida ResumenService.contar_clientes_pendientes).

  Desde 2C.1 la referencia es un datetime (obtener_recomendacion(ahora=None)) y tambien se transmite a
  TareaService.listar("Vencidas", ahora=...) y a los resumen_dashboard de Tarea, Contacto, Oportunidad y
  Notificacion (ver DependenciasPendientesTest). La coherencia conjunta de la pantalla Inicio sigue pendiente (2C.2).
"""
import ast
import inspect
import shutil
import sqlite3
import unittest
from contextlib import ExitStack, contextmanager
from datetime import date, datetime, time
from pathlib import Path
from unittest.mock import Mock, patch

import database as database_real
import services.cliente_service as cliente_mod
import services.cobro_service as cobro_mod
import services.contacto_service as contacto_mod
import services.dashboard_service as dashboard_mod
import services.notificacion_service as notificacion_mod
import services.oportunidad_service as oportunidad_mod
import services.prioridad_service as prioridad_mod
import services.resumen_service as resumen_mod
import services.servicio_service as servicio_mod
import services.tarea_service as tarea_mod
import tests.test_dashboard_renovaciones_solo_lectura_3d4c5d7b3c1b2 as dash
import tests.test_diagnostico_recalculo_servicios_3d4c5d7a as diag
import tests.test_informes_solo_lectura_3d4c5d7b3c1b1 as inf
from services.actualizacion_estados_servicios import ActualizadorEstadosServicios
from services.contacto_service import ContactoService
from services.dashboard_service import DashboardService
from services.notificacion_service import NotificacionService
from services.oportunidad_service import OportunidadService
from services.prioridad_service import PrioridadService
from services.servicio_service import ServicioService
from services.tarea_service import TareaService
from tests.test_consultas_servicios_solo_lectura_3d4c5d7b3c1a import PERMITIDAS, Estricto, _hash

RAIZ = Path(__file__).resolve().parents[1]
D1, D2 = diag.D1, diag.D2
REFERENCIAS = dash.REFERENCIAS
_resultado = dash._resultado
_tipos_ext = dash._tipos_ext
RELOJES = (database_real, servicio_mod, dashboard_mod, notificacion_mod, prioridad_mod, tarea_mod,
           contacto_mod, oportunidad_mod, resumen_mod)
MODULOS_CONEXION = (cliente_mod, cobro_mod, servicio_mod) + dash.MODULOS_DASHBOARD


def _baja(*ids):
    marcas = ",".join(str(i) for i in ids)
    return f"UPDATE clientes SET estado='Baja' WHERE id IN ({marcas})"


def _tarea(con, cliente, fecha, estado="Pendiente"):
    con.execute("INSERT INTO tareas(cliente_id, fecha, hora, tipo, titulo, estado) VALUES (?,?,?,?,?,?)",
                (cliente, fecha, "09:00", "Llamada", "Tarea ficticia", estado))


def _contacto(con, cliente, proximo):
    con.execute("INSERT INTO contactos(cliente_id, fecha, hora, tipo, resultado, proximo_contacto)"
                " VALUES (?,?,?,?,?,?)", (cliente, "2020-01-01", "09:00", "Llamada", "Pendiente", proximo))


def _esc_base(con):
    pass


def _esc_manuales(con):
    con.execute("UPDATE servicios SET estado_periodo='Basura'")
    con.execute("UPDATE servicios SET estado_periodo=NULL WHERE id IN (3, 21)")


def _esc_empate(con):
    con.execute(_baja(1, 2, 3))


def _esc_resumenes(con):
    con.execute(_baja(1, 2, 3))
    con.execute("UPDATE resumenes SET fecha_vencimiento='2020-01-01' WHERE cliente_id=5")


def _esc_tareas_contactos(con):
    con.execute(_baja(1, 2, 4, 5))
    _tarea(con, 3, "2020-01-01")
    _tarea(con, 3, "2020-01-02", "Completada")
    _contacto(con, 3, "2020-01-05")


def _esc_sin_servicios(con):
    con.execute("DELETE FROM servicios")


def _esc_fallback(con):
    con.execute(_baja(1, 2, 3, 4, 5))


def _esc_al_dia(con):
    con.execute(_baja(1, 2, 3, 4, 5))
    con.execute("UPDATE servicios SET activo=0")
    con.execute("DELETE FROM resumenes")


ESCENARIOS = {
    "base": _esc_base, "manuales": _esc_manuales, "empate": _esc_empate, "resumenes": _esc_resumenes,
    "tareas_contactos": _esc_tareas_contactos, "sin_servicios": _esc_sin_servicios,
    "fallback": _esc_fallback, "al_dia": _esc_al_dia,
}


def _reloj(*instantes):
    """Clase datetime cuyo now() entrega instantes sucesivos (repite el ultimo) y cuenta las llamadas.

    Cada instante puede ser un datetime o un date (se combina con 12:00).
    """
    llamadas = []
    fijos = [i if isinstance(i, datetime) else datetime.combine(i, time(12, 0)) for i in instantes]

    class Reloj(datetime):
        @classmethod
        def now(cls, tz=None):
            llamadas.append(1)
            return fijos[min(len(llamadas), len(fijos)) - 1]

    return Reloj, llamadas


class PBase(dash.Base):
    def setUp(self):
        super().setUp()
        con = sqlite3.connect(self.ruta)
        for id_ in (3, 4, 5):
            con.execute("INSERT INTO clientes(id, codigo, razon_social) VALUES (?,?,?)",
                        (id_, f"C{id_}", f"Cliente {id_}"))
        for numero, cliente in ((9001, 4), (9002, 5)):
            con.execute("INSERT INTO resumenes(numero, cliente_id, fecha, fecha_vencimiento, total, saldo, estado)"
                        " VALUES (?,?,?,?,?,?,?)", (numero, cliente, "2025-03-01", "2099-01-01", 100, 100, "Pendiente"))
        con.commit()
        con.close()

    def _escenario(self, nombre):
        ruta = self._copia(f"esc_{nombre}")
        con = sqlite3.connect(ruta)
        ESCENARIOS[nombre](con)
        con.commit()
        con.close()
        return ruta

    def _recalc_de(self, ruta, ref):
        """Copia con estados correctamente recalculados para ref (comportamiento anterior)."""
        copia = self._copia(f"recalc_{Path(ruta).stem}_{ref.isoformat()}")
        shutil.copy(ruta, copia)
        with patch.object(servicio_mod, "conectar", diag.Instrumento(copia)):
            ServicioService.actualizar_estados_periodo(ref)
        return copia

    @contextmanager
    def _ctx(self, ruta, ref=None, conectar=None, legacy=False):
        b1, b2 = self._backups()
        # servicio_mod valida la referencia con su propio date: solo la consulta legacy necesita su reloj.
        relojes = RELOJES if legacy else tuple(m for m in RELOJES if m is not servicio_mod)
        with ExitStack() as pila:
            pila.enter_context(patch.object(database_real, "DB_NAME", ruta))
            if ref is not None:
                pila.enter_context(dash.instante_del_sistema(ref, *relojes))
            pila.enter_context(b1)
            pila.enter_context(b2)
            if conectar is not None:
                for modulo in MODULOS_CONEXION:
                    pila.enter_context(patch.object(modulo, "conectar", conectar))
            yield

    def _legacy(self, ruta, ref):
        """Prioridades con la consulta legacy sobre una base recalculada (referencia independiente)."""
        recalculada = self._recalc_de(ruta, ref)

        def consulta_legacy(cliente_id, _referencia):
            with patch.object(servicio_mod, "conectar", diag.Instrumento(recalculada)):
                return ServicioService.listar(cliente_id)

        with self._ctx(recalculada, ref, legacy=True), patch.object(ServicioService, "listar_solo_lectura", consulta_legacy):
            return _resultado(PrioridadService.obtener_recomendacion)

    def _nuevo(self, ruta, ref, acceso="ro"):
        with self._ctx(ruta, ref, Estricto(ruta, acceso)):
            return _resultado(PrioridadService.obtener_recomendacion)


class EquivalenciaFuncionalTest(PBase):
    def test_recomendaciones_identicas_en_todos_los_escenarios_y_fechas(self):
        for nombre in ESCENARIOS:
            ruta = self._escenario(nombre)
            for ref in REFERENCIAS:
                with self.subTest(escenario=nombre, ref=ref):
                    esperado = self._legacy(ruta, ref)
                    self.assertEqual(esperado[0], "ok")
                    self.assertEqual(self._nuevo(ruta, ref), esperado)

    def test_estados_persistidos_vigentes_tambien_equivalen(self):
        ruta = self._recalc_de(self._escenario("base"), D2)
        self.assertEqual(self._nuevo(ruta, D2), self._legacy(ruta, D2))

    def test_los_escenarios_ejercitan_cada_camino_de_decision(self):
        r = {n: self._nuevo(self._escenario(n), D2)[1] for n in ESCENARIOS}
        self.assertEqual(r["empate"]["cliente_id"], (4, "int"))  # empate: gana el primero listado
        self.assertEqual(r["empate"]["puntaje"], (3, "int"))
        self.assertEqual(r["resumenes"]["cliente_id"], (5, "int"))
        self.assertEqual(r["tareas_contactos"]["cliente_id"], (3, "int"))
        motivos = [m[0] for m in r["tareas_contactos"]["motivos"]]
        self.assertTrue(any("tarea vencida" in m for m in motivos))
        self.assertTrue(any("seguimiento atrasado" in m for m in motivos))
        self.assertTrue(any("servicio" in m[0] for m in r["base"]["motivos"]))
        self.assertEqual(r["fallback"]["cliente_id"], (None, "NoneType"))
        self.assertEqual(r["fallback"]["titulo"], ("Prioridad operativa general", "str"))
        self.assertEqual(r["al_dia"]["titulo"], ("Sistema al dia", "str"))

    def test_dashboard_con_fecha_explicita_equivale_al_reloj(self):
        for ref in REFERENCIAS:
            with self.subTest(ref=ref), self._ctx(self.ruta, ref):
                esperado = _resultado(DashboardService.obtener_indicadores)
                self.assertEqual(esperado[0], "ok")
                self.assertEqual(_resultado(lambda: DashboardService.obtener_indicadores(ref)), esperado)
                self.assertEqual(_resultado(lambda: DashboardService.obtener_indicadores(fecha_referencia=ref)), esperado)
                self.assertEqual(
                    _resultado(lambda: DashboardService.obtener_indicadores(datetime.combine(ref, time(23, 59)))),
                    esperado)

    def test_dashboard_usa_la_referencia_y_no_su_reloj(self):
        with self._ctx(self.ruta, D2):
            esperado = DashboardService.obtener_indicadores()
        with self._ctx(self.ruta, D1):
            obtenido = DashboardService.obtener_indicadores(D2)
        for clave in esperado:
            self.assertEqual(_tipos_ext(obtenido[clave]), _tipos_ext(esperado[clave]), clave)

    def test_dashboard_rechaza_referencias_no_fecha_antes_de_abrir_la_base(self):
        conexion = Mock()
        with patch.object(dashboard_mod, "conectar", conexion):
            for invalida in ("2025-03-15", 20250315, object()):
                with self.subTest(invalida), self.assertRaises(TypeError):
                    DashboardService.obtener_indicadores(invalida)
        conexion.assert_not_called()

    def test_dashboard_sin_argumentos_captura_su_reloj_una_sola_vez(self):
        reloj, llamadas = _reloj(D1, D2, D2)
        with self._ctx(self.ruta), patch.object(dashboard_mod, "datetime", reloj):
            DashboardService.obtener_indicadores()
        self.assertEqual(len(llamadas), 1)

    def test_firmas_publicas(self):
        parametros_recomendacion = inspect.signature(PrioridadService.obtener_recomendacion).parameters
        self.assertEqual(list(parametros_recomendacion), ["ahora"])
        self.assertIsNone(parametros_recomendacion["ahora"].default)
        parametros = inspect.signature(DashboardService.obtener_indicadores).parameters
        self.assertEqual(list(parametros), ["fecha_referencia"])
        self.assertIsNone(parametros["fecha_referencia"].default)
        self.assertEqual(list(inspect.signature(PrioridadService._obtener_cliente_prioritario).parameters),
                         ["ahora"])


class CoherenciaTemporalTest(PBase):
    def _espiar(self, ruta, relojes, acceso="ro"):
        """Ejecuta una recomendacion con el reloj de Prioridades controlado; el resto, intacto."""
        reloj, llamadas = _reloj(*relojes)
        with self._ctx(ruta, None, Estricto(ruta, acceso)), patch.object(prioridad_mod, "datetime", reloj), \
                patch.object(ServicioService, "listar_solo_lectura",
                             wraps=ServicioService.listar_solo_lectura) as consulta, \
                patch.object(DashboardService, "obtener_indicadores",
                             wraps=DashboardService.obtener_indicadores) as indicadores:
            resultado = PrioridadService.obtener_recomendacion()
        return resultado, llamadas, consulta, indicadores

    def test_una_unica_fecha_para_todos_los_clientes_aunque_el_dia_cambie(self):
        resultado, llamadas, consulta, _ = self._espiar(self._escenario("base"), (D1, D2, D2, D2))
        self.assertEqual(len(llamadas), 1)
        self.assertGreaterEqual(consulta.call_count, 5)  # recorre los cinco clientes activos
        self.assertEqual({c.args[1] for c in consulta.call_args_list}, {D1})
        self.assertEqual(sorted(c.args[0] for c in consulta.call_args_list), [1, 2, 3, 4, 5])
        self.assertIsNotNone(resultado["cliente_id"])

    def test_cambio_de_dia_no_altera_el_resultado_respecto_de_la_fecha_capturada(self):
        ruta = self._escenario("base")
        capturada, *_ = self._espiar(ruta, (D1, D2, D2, D2))
        fija, *_ = self._espiar(ruta, (D1,))
        self.assertEqual(_tipos_ext(capturada), _tipos_ext(fija))

    def test_cambios_de_mes_y_anio_y_retroceso_de_fecha(self):
        ruta = self._escenario("base")
        for secuencia in ((date(2025, 3, 31), date(2025, 4, 1)), (date(2024, 12, 31), date(2025, 1, 1)),
                          (D2, D1), (D1, D1)):
            with self.subTest(secuencia):
                _, llamadas, consulta, _ = self._espiar(ruta, secuencia)
                self.assertEqual(len(llamadas), 1)
                self.assertEqual({c.args[1] for c in consulta.call_args_list}, {secuencia[0]})

    def test_cada_recomendacion_toma_una_referencia_nueva(self):
        ruta = self._escenario("base")
        reloj, llamadas = _reloj(D1, D2)
        with self._ctx(ruta, None, Estricto(ruta, "ro")), patch.object(prioridad_mod, "datetime", reloj), \
                patch.object(ServicioService, "listar_solo_lectura",
                             wraps=ServicioService.listar_solo_lectura) as consulta:
            PrioridadService.obtener_recomendacion()
            primera = consulta.call_count
            PrioridadService.obtener_recomendacion()
        self.assertEqual(len(llamadas), 2)
        self.assertEqual({c.args[1] for c in consulta.call_args_list[:primera]}, {D1})
        self.assertEqual({c.args[1] for c in consulta.call_args_list[primera:]}, {D2})

    def test_el_fallback_recibe_la_misma_referencia_capturada(self):
        ruta = self._escenario("fallback")
        resultado, llamadas, _, indicadores = self._espiar(ruta, (D1, D2, D2, D2))
        self.assertEqual(len(llamadas), 1)
        indicadores.assert_called_once_with(datetime.combine(D1, time(12, 0)))
        with self._ctx(ruta, D1):
            vencidos_d1 = DashboardService.obtener_indicadores(D1)["servicios_vencidos"]
            vencidos_d2 = DashboardService.obtener_indicadores(D2)["servicios_vencidos"]
        self.assertNotEqual(vencidos_d1, vencidos_d2)  # la prueba distingue ambas fechas
        self.assertIn(f"Servicios vencidos: {vencidos_d1}", resultado["motivos"])

    def test_la_referencia_no_se_conserva_como_estado_permanente(self):
        antes = {k: v for k, v in vars(PrioridadService).items() if not callable(v) and not k.startswith("__")}
        self._espiar(self._escenario("base"), (D1,))
        despues = {k: v for k, v in vars(PrioridadService).items() if not callable(v) and not k.startswith("__")}
        self.assertEqual(antes, despues)
        self.assertEqual(antes, {})
        self.assertFalse([n for n in vars(prioridad_mod) if "referencia" in n.lower()])


class DependenciasPendientesTest(PBase):
    """Documenta la propagacion de la referencia a los servicios dependientes (2C.1)."""

    def test_servicios_dependientes_reciben_la_referencia_por_palabra_clave(self):
        for metodo in (TareaService.resumen_dashboard, ContactoService.resumen_dashboard,
                       OportunidadService.resumen_dashboard, NotificacionService.resumen_dashboard):
            with self.subTest(metodo.__qualname__):
                parametros = inspect.signature(metodo).parameters
                self.assertEqual(list(parametros), ["ahora"])
                self.assertEqual(parametros["ahora"].kind, inspect.Parameter.KEYWORD_ONLY)
                self.assertIsNone(parametros["ahora"].default)
        parametros = inspect.signature(TareaService.listar).parameters
        self.assertEqual(list(parametros), ["filtro", "cliente_id", "texto", "ahora"])
        self.assertEqual(parametros["ahora"].kind, inspect.Parameter.KEYWORD_ONLY)
        self.assertIsNone(parametros["ahora"].default)

    def test_contacto_listar_no_usa_reloj(self):
        self.assertNotRegex(inspect.getsource(ContactoService.listar), r"today\(|now\(")

    def test_tareas_vencidas_siguen_la_referencia_de_prioridades_y_no_el_reloj_de_tareas(self):
        con = sqlite3.connect(self.ruta)
        con.execute(_baja(1, 2, 4, 5))
        _tarea(con, 3, "2025-03-20")  # no vencida el D1, vencida el D2
        con.commit()
        con.close()
        resultados = {}
        for reloj_tareas in (D1, D2):
            reloj, llamadas = _reloj(reloj_tareas)
            prioridad, _ = _reloj(D1)
            with self._ctx(self.ruta, None, Estricto(self.ruta, "ro")), \
                    patch.object(prioridad_mod, "datetime", prioridad), patch.object(tarea_mod, "datetime", reloj):
                resultados[reloj_tareas] = PrioridadService.obtener_recomendacion()
            self.assertEqual(llamadas, [])  # Tareas no consulta su reloj: recibe la referencia
        self.assertEqual(resultados[D1], resultados[D2])
        self.assertIsNone(resultados[D1]["cliente_id"])  # referencia D1: la tarea no esta vencida

    def test_agenda_del_dashboard_sigue_la_referencia_y_no_el_reloj_de_tareas(self):
        con = sqlite3.connect(self.ruta)
        _tarea(con, 1, "2025-03-20")
        con.commit()
        con.close()
        reloj, llamadas = _reloj(date(2025, 3, 20))
        with self._ctx(self.ruta), patch.object(tarea_mod, "datetime", reloj):
            datos = DashboardService.obtener_indicadores(datetime.combine(D1, time(12, 0)))
        self.assertEqual(llamadas, [])
        self.assertEqual(datos["tareas_hoy"], 0)
        self.assertEqual(datos["agenda"]["pendientes_hoy"], 0)  # ahora coherente con la referencia


class SeguridadSqliteTest(PBase):
    def _correr(self, ruta, conectar, ref=D2):
        with self._ctx(ruta, ref, conectar):
            return PrioridadService.obtener_recomendacion()

    def test_autorizador_estricto_sin_escrituras_ni_commits_en_ambos_caminos(self):
        for nombre in ("base", "fallback"):
            with self.subTest(nombre):
                ruta = self._escenario(nombre)
                estricto = Estricto(ruta, "rw")
                self._correr(ruta, estricto)
                self.assertTrue(estricto.conexiones)
                self.assertEqual(estricto.commits, 0)
                self.assertTrue(set(estricto.acciones) <= PERMITIDAS, set(estricto.acciones) - PERMITIDAS)
                self.assertTrue(all(inf.SeguridadSqliteTest._cerrada(c) for c in estricto.conexiones))

    def test_control_negativo_del_autorizador(self):
        con = Estricto(self.ruta)()
        with self.assertRaises(sqlite3.DatabaseError):
            con.execute("UPDATE servicios SET estado_periodo='X'")
        con.close()
        self.assertNotIn("X", set(diag._estados(self.ruta).values()))

    def test_instrumento_no_registra_escrituras_ni_commits(self):
        for nombre in ("base", "fallback"):
            with self.subTest(nombre):
                ruta = self._escenario(nombre)
                instrumento = diag.Instrumento(ruta)
                self._correr(ruta, instrumento)
                self.assertTrue(instrumento.conexiones)
                self.assertEqual(instrumento.escrituras, set())
                self.assertEqual(instrumento.commits, [])

    def test_sin_llamadas_a_actualizar_ni_recalcular(self):
        recalcular = Mock()
        with patch.object(ServicioService, "actualizar_estados_periodo", recalcular), \
                patch.object(ServicioService, "recalcular_estados", recalcular):
            for nombre in ("base", "fallback"):
                ruta = self._escenario(nombre)
                self._correr(ruta, Estricto(ruta, "ro"))
        recalcular.assert_not_called()

    def test_mode_ro_conserva_archivo_datos_secuencias_relaciones_y_huella(self):
        for nombre in ("base", "fallback"):
            with self.subTest(nombre):
                ruta = self._escenario(nombre)
                antes_hash, antes, contexto = _hash(ruta), diag._snapshot(ruta), diag._contexto(ruta)
                estricto = Estricto(ruta, "ro")
                self._correr(ruta, estricto)
                self.assertEqual(_hash(ruta), antes_hash)
                self.assertEqual(diag._snapshot(ruta), antes)
                self.assertEqual(diag._contexto(ruta), contexto)
                self.assertEqual(contexto["huella"], diag.HUELLA_ACTUAL)
                self.assertTrue(all(inf.SeguridadSqliteTest._cerrada(c) for c in estricto.conexiones))


class ConcurrenciaTest(PBase):
    _base = inf.ConcurrenciaTest._base
    _escritor = inf.ConcurrenciaTest._escritor
    _cerrar = staticmethod(inf.ConcurrenciaTest._cerrar)

    def test_begin_immediate_en_delete_y_wal_lee_solo_datos_confirmados(self):
        esperado = self._legacy(self.ruta, D2)
        self.assertEqual(esperado[1]["cliente_id"], (1, "int"))  # el escritor ensucia al cliente ganador
        for modo in ("DELETE", "WAL"):
            for acceso in ("rw", "ro"):
                with self.subTest(modo=modo, acceso=acceso):
                    ruta = self._base(modo)
                    escritor = self._escritor(ruta)
                    estricto = Estricto(ruta, acceso)
                    with self._ctx(ruta, D2, estricto):
                        obtenido = _resultado(PrioridadService.obtener_recomendacion)
                    self.assertEqual(obtenido, esperado)  # sin lectura sucia (servicio 500 sin confirmar)
                    self.assertEqual(estricto.commits, 0)
                    self.assertTrue(escritor.in_transaction)
                    escritor.execute("ROLLBACK")
                    escritor.close()

    def test_limitacion_documentada_delete_exclusivo_bloquea_y_wal_no(self):
        ruta = self._base("DELETE")
        self._escritor(ruta, "BEGIN EXCLUSIVE")
        with self._ctx(ruta, D2, Estricto(ruta, timeout=0.2)):
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                PrioridadService.obtener_recomendacion()
        ruta = self._base("WAL")
        self._escritor(ruta, "BEGIN EXCLUSIVE")
        with self._ctx(ruta, D2, Estricto(ruta, timeout=0.2)):
            self.assertIn("titulo", PrioridadService.obtener_recomendacion())

    def test_no_retiene_bloqueos(self):
        for modo in ("DELETE", "WAL"):
            for nombre in ("base", "fallback"):
                ruta = self._base(modo)
                con = sqlite3.connect(ruta)
                if nombre == "fallback":
                    con.execute(_baja(1, 2, 3, 4, 5))
                    con.commit()
                con.close()
                with self._ctx(ruta, D1, Estricto(ruta)):
                    PrioridadService.obtener_recomendacion()
                con = sqlite3.connect(ruta, isolation_level=None, timeout=0.2)
                con.execute("BEGIN IMMEDIATE")
                con.execute("COMMIT")
                con.close()


class CoordinadorIndependienteTest(PBase):
    @staticmethod
    def _estado(a):
        return (a.ultima_fecha_confirmada, a.fecha_vigente, a.incertidumbre, a.bloqueo_recursos,
                a.ultimo_resultado)

    def _correr(self):
        for nombre in ("base", "fallback"):
            ruta = self._escenario(nombre)
            with self._ctx(ruta, D2, Estricto(ruta, "ro")):
                PrioridadService.obtener_recomendacion()

    def test_coordinador_deshabilitado(self):
        recalcular = Mock()
        a = ActualizadorEstadosServicios("temporal", proveedor_fecha=lambda: D2, recalcular=recalcular)
        self._correr()
        self.assertEqual(self._estado(a), (None, None, None, None, None))
        recalcular.assert_not_called()

    def test_conserva_incertidumbre_y_bloqueo_de_recursos(self):
        for registrar, indice in (("_registrar_incertidumbre", 2), ("_registrar_bloqueo_recursos", 3)):
            with self.subTest(registrar):
                recalcular = Mock()
                a = ActualizadorEstadosServicios("temporal", proveedor_fecha=lambda: D2, recalcular=recalcular)
                getattr(a, registrar)(D1, RuntimeError("x"))
                antes = self._estado(a)
                self._correr()
                self.assertEqual(self._estado(a), antes)
                self.assertIs(self._estado(a)[indice], antes[indice])
                recalcular.assert_not_called()


class CantidadDeOperacionesTest(PBase):
    def test_recorrer_multiples_clientes_ya_no_recalcula_y_antes_recalculaba_por_cliente(self):
        ruta = self._escenario("base")
        recalculada = self._recalc_de(ruta, D2)

        def consulta_legacy(cliente_id, _referencia):
            with patch.object(servicio_mod, "conectar", diag.Instrumento(recalculada)):
                return ServicioService.listar(cliente_id)

        with patch.object(ServicioService, "actualizar_estados_periodo",
                          wraps=ServicioService.actualizar_estados_periodo) as antes_recalculos, \
                self._ctx(recalculada, D2), patch.object(ServicioService, "listar_solo_lectura", consulta_legacy):
            PrioridadService.obtener_recomendacion()
        self.assertEqual(antes_recalculos.call_count, 5)  # uno por cliente recorrido

        with patch.object(ServicioService, "actualizar_estados_periodo") as ahora, \
                patch.object(ServicioService, "recalcular_estados") as ahora2, \
                patch.object(ServicioService, "listar_solo_lectura",
                             wraps=ServicioService.listar_solo_lectura) as consultas:
            self._nuevo(ruta, D2)
        self.assertEqual(consultas.call_count, 5)
        self.assertEqual(ahora.call_count, 0)
        self.assertEqual(ahora2.call_count, 0)


class ControlEstaticoTest(unittest.TestCase):
    @staticmethod
    def _arbol(ruta):
        return ast.parse((RAIZ / ruta).read_text(encoding="utf-8"))

    @staticmethod
    def _llamadas_a_servicio(arbol):
        return [n for n in ast.walk(arbol) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and isinstance(n.func.value, ast.Name) and n.func.value.id == "ServicioService"]

    def test_prioridades_solo_usa_la_consulta_de_solo_lectura_con_la_misma_referencia(self):
        llamadas = self._llamadas_a_servicio(self._arbol("services/prioridad_service.py"))
        self.assertEqual([n.func.attr for n in llamadas], ["listar_solo_lectura"])
        self.assertEqual([ast.unparse(a) for a in llamadas[0].args], ["cliente_id", "referencia"])

    def test_una_sola_captura_de_fecha_y_se_transmite(self):
        arbol = self._arbol("services/prioridad_service.py")
        capturas = [n for n in ast.walk(arbol) if isinstance(n, ast.Call) and ast.unparse(n) == "datetime.now()"]
        self.assertEqual(len(capturas), 1)
        self.assertFalse([n for n in ast.walk(arbol) if isinstance(n, ast.Call) and ast.unparse(n) == "date.today()"])
        recomendacion = next(n for n in ast.walk(arbol) if isinstance(n, ast.FunctionDef)
                             and n.name == "obtener_recomendacion")
        self.assertIn(capturas[0], list(ast.walk(recomendacion)))
        textos = {ast.unparse(n) for n in ast.walk(recomendacion) if isinstance(n, ast.Call)}
        self.assertIn("PrioridadService._obtener_cliente_prioritario(ahora)", textos)
        self.assertIn("DashboardService.obtener_indicadores(ahora)", textos)
        self.assertFalse([n for n in ast.walk(arbol) if isinstance(n, (ast.Global, ast.Nonlocal))])

    def test_dashboard_captura_su_fecha_por_defecto_una_vez(self):
        arbol = self._arbol("services/dashboard_service.py")
        metodo = next(n for n in ast.walk(arbol) if isinstance(n, ast.FunctionDef)
                      and n.name == "obtener_indicadores")
        # Dos ramas excluyentes (None / date): solo una se ejecuta por llamada.
        self.assertEqual(len([n for n in ast.walk(metodo) if ast.unparse(n) == "datetime.now()"]), 2)
        self.assertFalse([n for n in ast.walk(metodo) if ast.unparse(n) == "date.today()"])
        self.assertEqual(ast.unparse(metodo.args), "fecha_referencia=None")
        self.assertFalse(self._llamadas_a_servicio(arbol))

    def test_servicios_usa_solo_lectura_y_los_demas_conservan_su_estado_aprobado(self):
        arbol_servicios = self._arbol("views/servicios.py")
        clase = next(n for n in arbol_servicios.body if isinstance(n, ast.ClassDef)
                     and n.name == "ServiciosWindow")
        metodos_consulta = [
            metodo for metodo in clase.body if isinstance(metodo, ast.FunctionDef)
            and metodo.name in {"cargar_servicios", "cargar_seleccion_en_formulario"}
        ]
        llamadas_servicios = [
            nodo for metodo in metodos_consulta for nodo in ast.walk(metodo)
            if isinstance(nodo, ast.Call) and isinstance(nodo.func, ast.Attribute)
            and isinstance(nodo.func.value, ast.Name) and nodo.func.value.id == "ServicioService"
        ]
        servicios = {n.func.attr for n in llamadas_servicios}
        self.assertEqual(
            servicios,
            {"listar_solo_lectura", "total_cliente", "obtener_solo_lectura"},
        )
        for nombre, argumentos in (
            ("listar_solo_lectura", ("self.cliente_id", "ahora")),
            ("total_cliente", ("self.cliente_id", "ahora")),
            ("obtener_solo_lectura", ("id_servicio", "ahora")),
        ):
            llamadas = [
                nodo for nodo in llamadas_servicios if nodo.func.attr == nombre
            ]
            self.assertEqual(len(llamadas), 1)
            self.assertEqual(tuple(ast.unparse(argumento) for argumento in llamadas[0].args), argumentos)
        ficha = {n.func.attr for n in self._llamadas_a_servicio(self._arbol("views/cliente_ficha.py"))}
        self.assertEqual(ficha, {"listar_solo_lectura"})
        informes = {n.func.attr for n in self._llamadas_a_servicio(self._arbol("services/informes_service.py"))}
        self.assertFalse(informes & {"listar", "obtener"})

    def test_no_hay_nuevos_disparadores_de_recalculo(self):
        encontrados = set()
        for carpeta in ("services", "views"):
            for ruta in sorted((RAIZ / carpeta).glob("*.py")):
                for funcion in ast.walk(ast.parse(ruta.read_text(encoding="utf-8"))):
                    if isinstance(funcion, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        for nodo in ast.walk(funcion):
                            if isinstance(nodo, ast.Call):
                                f = nodo.func
                                nombre = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)
                                if nombre in ("actualizar_estados_periodo", "recalcular_estados"):
                                    encontrados.add((ruta.name, funcion.name, nombre))
        for archivo, _funcion, _nombre in encontrados:
            self.assertNotIn(archivo, ("prioridad_service.py", "dashboard_service.py", "cliente_ficha.py"))


if __name__ == "__main__":
    unittest.main()
