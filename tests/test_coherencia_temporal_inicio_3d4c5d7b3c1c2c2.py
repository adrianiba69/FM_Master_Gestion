"""Coherencia temporal conjunta de Inicio.

La fecha del encabezado es informativa: se captura al crear la interfaz y puede quedar
desactualizada respecto de los indicadores. Las pruebas no inician Tk ni abren ventanas reales.
"""
import ast
import inspect
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack, closing
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import services.dashboard_service as dashboard_mod
import services.prioridad_service as prioridad_mod
import services.servicio_service as servicio_mod
import services.tarea_service as tarea_mod
import tests.test_dashboard_renovaciones_solo_lectura_3d4c5d7b3c1b2 as dash
import tests.test_diagnostico_recalculo_servicios_3d4c5d7a as diag
import tests.test_informes_solo_lectura_3d4c5d7b3c1b1 as inf
import tests.test_prioridades_solo_lectura_3d4c5d7b3c1c2 as pri
import views.inicio as inicio_mod
from services.actualizacion_estados_servicios import ActualizadorEstadosServicios
from services.dashboard_service import DashboardService
from services.prioridad_service import PrioridadService
from services.sqlite_huella_estructural import calcular_huella_estructural_sqlite
from services.tarea_service import TareaService
from tests.test_consultas_servicios_solo_lectura_3d4c5d7b3c1a import Estricto, PERMITIDAS, _hash

RAIZ = Path(__file__).resolve().parents[1]
REFERENCIA = datetime(2025, 3, 15, 9, 30)
CLAVES_INDICADORES = (
    "clientes_activos", "total_clientes", "resumenes_mes", "facturado_mes", "cobrado_mes",
    "saldo_pendiente", "resumenes_vencidos", "proximos_vencimientos", "resumenes_pendientes",
    "clientes_con_deuda", "total_cobrado_hoy", "tareas_hoy",
)


class RelojProhibido(datetime):
    @classmethod
    def now(cls, tz=None):
        raise AssertionError("una dependencia consulto el reloj con una referencia explicita")


def _reloj(*instantes):
    llamadas = []

    class Reloj(datetime):
        @classmethod
        def now(cls, tz=None):
            llamadas.append(1)
            return instantes[min(len(llamadas), len(instantes)) - 1]

    return Reloj, llamadas


class WidgetFalso:
    def __init__(self):
        self.configuracion = {}
        self.visible = True

    def configure(self, **opciones):
        self.configuracion.update(opciones)

    def grid(self, *args, **kwargs):
        self.visible = True

    def grid_remove(self):
        self.visible = False


class TablaFalsa:
    def __init__(self):
        self.filas = {}
        self.siguiente = 0

    def get_children(self):
        return list(self.filas)

    def delete(self, item):
        del self.filas[item]

    def insert(self, parent, index, values):
        item = self.siguiente
        self.siguiente += 1
        self.filas[item] = values
        return item


def _datos_dashboard():
    return {
        **{clave: 0 for clave in CLAVES_INDICADORES},
        "renovaciones_hoy": 0,
        "renovaciones_semana": 0,
        "renovaciones_vencidas": 0,
        "renovados_hoy": 0,
        "agenda": {
            "pendientes_hoy": 0, "vencidas": 0, "completadas_hoy": 0, "proxima": "Sin tareas",
        },
        "seguimientos": {"hoy": 0, "atrasados": 0, "semana": 0},
        "oportunidades": {"nuevas": 0, "negociacion": 0, "ganadas_mes": 0, "importe_estimado": 0},
        "alertas": {"urgentes": 0, "pendientes": 0, "vencidas": 0},
        "servicios_vencidos": 0,
    }


def _frame_falso():
    frame = object.__new__(inicio_mod.InicioFrame)
    frame.indicadores = {clave: WidgetFalso() for clave in CLAVES_INDICADORES}
    frame.importes_reales = {}
    frame.importes_visibles = {
        clave: True for clave in ("facturado_mes", "cobrado_mes", "saldo_pendiente", "total_cobrado_hoy")
    }
    frame.botones_visibilidad = {}
    frame.indicadores_renovacion = {
        clave: WidgetFalso() for clave in ("hoy", "semana", "vencidos", "renovados")
    }
    frame.indicadores_agenda = {
        clave: WidgetFalso() for clave in ("pendientes", "vencidas", "completadas", "proxima")
    }
    frame.indicadores_seguimientos = {
        clave: WidgetFalso() for clave in ("hoy", "atrasados", "semana")
    }
    frame.indicadores_oportunidades = {
        clave: WidgetFalso() for clave in ("nuevas", "negociacion", "ganadas_mes", "importe_estimado")
    }
    frame.indicadores_alertas = {
        clave: WidgetFalso() for clave in ("urgentes", "pendientes", "vencidas")
    }
    frame.tarjeta_alertas = WidgetFalso()
    frame.alertas_prioritarias = {
        clave: WidgetFalso() for clave in (
            "resumenes_vencidos", "servicios_vencidos", "tareas_vencidas",
            "seguimientos_atrasados", "clientes_con_deuda",
        )
    }
    frame.bloque_prioridad = {
        "titulo": WidgetFalso(),
        "mensaje": WidgetFalso(),
        "prioridad": WidgetFalso(),
        "motivos": WidgetFalso(),
        "contenedor_acciones": WidgetFalso(),
        "boton_abrir_ficha": None,
        "boton_registrar_cobro": None,
        "boton_nuevo_resumen": None,
        "boton_nueva_tarea": None,
    }
    frame.tabla_agenda = TablaFalsa()
    frame.tabla_vencimientos = TablaFalsa()
    return frame


def _contiene_identidad(valor, objetivo, visitados=None):
    if valor is objetivo:
        return True
    if visitados is None:
        visitados = set()
    identidad = id(valor)
    if identidad in visitados:
        return False
    visitados.add(identidad)
    if isinstance(valor, dict):
        return any(
            _contiene_identidad(clave, objetivo, visitados)
            or _contiene_identidad(elemento, objetivo, visitados)
            for clave, elemento in valor.items()
        )
    if isinstance(valor, (tuple, list, set, frozenset)):
        return any(_contiene_identidad(elemento, objetivo, visitados) for elemento in valor)
    try:
        atributos = vars(valor)
    except TypeError:
        return False
    return _contiene_identidad(atributos, objetivo, visitados)


def _huella_ro(ruta):
    conexion = sqlite3.connect(Path(ruta).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        resultado = calcular_huella_estructural_sqlite(conexion)
    finally:
        conexion.close()
    return resultado, conexion


def _snapshot_ro(ruta):
    conexion = sqlite3.connect(Path(ruta).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        tablas = [
            fila[0] for fila in conexion.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        filas = []
        for tabla in tablas:
            identificador = tabla.replace('"', '""')
            filas.append((tabla, tuple(conexion.execute(f'SELECT * FROM "{identificador}"').fetchall())))
        filas = tuple(filas)
        secuencia = tuple(conexion.execute("SELECT name, seq FROM sqlite_sequence ORDER BY name").fetchall())
    finally:
        conexion.close()
    return (filas, secuencia), conexion


class ActualizacionesConDoblesDeInterfazTest(unittest.TestCase):
    def test_dashboard_captura_una_vez_y_propaga_el_mismo_objeto(self):
        referencia = datetime(2025, 3, 15, 9, 30)
        reloj, llamadas = _reloj(referencia)
        frame = _frame_falso()
        with patch.object(inicio_mod, "datetime", reloj), \
                patch.object(DashboardService, "obtener_indicadores", return_value=_datos_dashboard()) as indicadores, \
                patch.object(PrioridadService, "obtener_recomendacion", return_value={
                    "titulo": "Sistema al dia", "mensaje": "Sin prioridades", "prioridad": "Baja",
                }) as prioridad, \
                patch.object(TareaService, "listar", return_value=[]) as tareas, \
                patch.object(DashboardService, "listar_proximos_vencimientos", return_value=[]) as vencimientos:
            frame.actualizar_dashboard()

        self.assertEqual(len(llamadas), 1)
        self.assertIs(indicadores.call_args.kwargs["fecha_referencia"], referencia)
        prioridad.assert_called_once()
        self.assertIs(prioridad.call_args.kwargs["ahora"], referencia)
        self.assertEqual(tareas.call_args.args, ("Hoy",))
        self.assertIs(tareas.call_args.kwargs["ahora"], referencia)
        self.assertIs(vencimientos.call_args.kwargs["ahora"], referencia)
        self.assertFalse(hasattr(frame, "ahora"))

    def test_dashboard_no_retiene_referencias_temporales_en_estado_del_frame(self):
        referencias = (datetime(2025, 3, 15, 9, 30), datetime(2025, 3, 15, 9, 31))
        reloj, llamadas = _reloj(*referencias)
        frame = _frame_falso()
        atributos_antes = vars(frame).copy()
        atributos_estables = (
            "indicadores", "importes_reales", "importes_visibles", "indicadores_renovacion",
            "indicadores_agenda", "indicadores_seguimientos", "indicadores_oportunidades",
            "indicadores_alertas", "alertas_prioritarias", "bloque_prioridad",
            "tabla_agenda", "tabla_vencimientos",
        )
        identidades_antes = {nombre: id(getattr(frame, nombre)) for nombre in atributos_estables}

        with patch.object(inicio_mod, "datetime", reloj), \
                patch.object(DashboardService, "obtener_indicadores", return_value=_datos_dashboard()) as indicadores, \
                patch.object(PrioridadService, "obtener_recomendacion", return_value={
                    "titulo": "Sistema al dia", "mensaje": "Sin prioridades", "prioridad": "Baja",
                }) as prioridad, \
                patch.object(TareaService, "listar", return_value=[]) as tareas, \
                patch.object(DashboardService, "listar_proximos_vencimientos", return_value=[]) as vencimientos:
            for referencia in referencias:
                frame.actualizar_dashboard()
                self.assertEqual(set(vars(frame)), set(atributos_antes))
                self.assertEqual(
                    {nombre: id(getattr(frame, nombre)) for nombre in atributos_estables},
                    identidades_antes,
                )
                self.assertFalse(any(
                    _contiene_identidad(valor, referencia)
                    for valor in vars(frame).values()
                ))

        self.assertEqual(len(llamadas), len(referencias))
        self.assertEqual(indicadores.call_count, len(referencias))
        self.assertEqual(prioridad.call_count, len(referencias))
        self.assertEqual(tareas.call_count, len(referencias))
        self.assertEqual(vencimientos.call_count, len(referencias))
        for indice, referencia in enumerate(referencias):
            self.assertIs(indicadores.call_args_list[indice].kwargs["fecha_referencia"], referencia)
            self.assertIs(prioridad.call_args_list[indice].kwargs["ahora"], referencia)
            self.assertIs(tareas.call_args_list[indice].kwargs["ahora"], referencia)
            self.assertIs(vencimientos.call_args_list[indice].kwargs["ahora"], referencia)

        arbol = ast.parse((RAIZ / "views" / "inicio.py").read_text(encoding="utf-8"))
        clase = next(
            nodo for nodo in arbol.body
            if isinstance(nodo, ast.ClassDef) and nodo.name == "InicioFrame"
        )
        metodos = {
            nodo.name: nodo for nodo in clase.body
            if isinstance(nodo, (ast.FunctionDef, ast.AsyncFunctionDef))
            and nodo.name in {"actualizar_dashboard", "actualizar_recomendacion"}
        }
        self.assertEqual(set(metodos), {"actualizar_dashboard", "actualizar_recomendacion"})
        for metodo in metodos.values():
            self.assertFalse(any(isinstance(nodo, (ast.Global, ast.Nonlocal)) for nodo in ast.walk(metodo)))
            for nodo in ast.walk(metodo):
                if isinstance(nodo, ast.Call):
                    self.assertFalse(
                        isinstance(nodo.func, ast.Name) and nodo.func.id in {"globals", "setattr"}
                    )
                if isinstance(nodo, ast.Attribute) and isinstance(nodo.ctx, ast.Store):
                    destino = nodo.value
                    while isinstance(destino, (ast.Attribute, ast.Subscript)):
                        destino = destino.value
                    self.assertFalse(isinstance(destino, ast.Name) and destino.id == "self")

    def test_recomendacion_independiente_captura_un_instante_nuevo_por_invocacion(self):
        referencias = (
            datetime(2025, 3, 15, 9, 59),
            datetime(2025, 3, 15, 10, 0),
            datetime(2025, 3, 31, 23, 59),
            datetime(2025, 4, 1, 0, 0),
            datetime(2024, 12, 31, 23, 59),
            datetime(2025, 1, 1, 0, 0),
            datetime(2025, 3, 20, 12, 0),
            datetime(2025, 2, 1, 8, 0),
        )
        reloj, llamadas = _reloj(*referencias)
        frame = _frame_falso()
        resultado = {"titulo": "Sistema al dia", "mensaje": "Sin prioridades", "prioridad": "Baja"}
        with patch.object(inicio_mod, "datetime", reloj), \
                patch.object(PrioridadService, "obtener_recomendacion", return_value=resultado) as prioridad:
            for _ in referencias:
                frame.actualizar_recomendacion()

        self.assertEqual(len(llamadas), len(referencias))
        self.assertEqual(prioridad.call_count, len(referencias))
        for llamada, referencia in zip(prioridad.call_args_list, referencias):
            self.assertIs(llamada.kwargs["ahora"], referencia)

    def test_recomendacion_explicitamente_temporal_no_consulta_el_reloj(self):
        frame = _frame_falso()
        resultado = {"titulo": "Sistema al dia", "mensaje": "Sin prioridades", "prioridad": "Baja"}
        with patch.object(inicio_mod, "datetime", RelojProhibido), \
                patch.object(PrioridadService, "obtener_recomendacion", return_value=resultado) as prioridad:
            frame.actualizar_recomendacion(ahora=REFERENCIA)
        prioridad.assert_called_once()
        self.assertIs(prioridad.call_args.kwargs["ahora"], REFERENCIA)

    def test_recomendacion_rechaza_referencias_invalidas_antes_de_consultar(self):
        frame = _frame_falso()
        with patch.object(inicio_mod, "datetime", RelojProhibido), \
                patch.object(PrioridadService, "obtener_recomendacion") as prioridad:
            for referencia in (date(2025, 3, 15), "2025-03-15", object()):
                with self.subTest(referencia=type(referencia).__name__):
                    with self.assertRaises(TypeError):
                        frame.actualizar_recomendacion(ahora=referencia)
        prioridad.assert_not_called()

    def test_callbacks_de_resumenes_cobros_y_tareas_siguen_siendo_independientes(self):
        frame = _frame_falso()
        frame.actualizar_recomendacion = Mock()
        frame.actualizar_dashboard = Mock()

        class Panel:
            def __init__(self, children):
                self.children = children

            def winfo_children(self):
                return self.children

        class App:
            def __init__(self):
                self.panel = Panel([])
                self.resumenes = None

            def mostrar_resumenes(self, **kwargs):
                self.resumenes = kwargs

            def mostrar_cobros(self, **kwargs):
                pass

            def mostrar_agenda(self, **kwargs):
                pass

        class AgendaFalsa:
            def __init__(self):
                self.guardado = False

            def guardar_formulario(self, ventana, tarea_original=None):
                self.guardado = True

            def abrir_nueva_tarea(self):
                pass

        class VentanaFalsa:
            @staticmethod
            def winfo_exists():
                return False

        app = App()
        frame.winfo_toplevel = lambda: app
        frame.abrir_resumenes_cliente_desde_dashboard(1)
        self.assertIs(app.resumenes["on_cambio"], frame.actualizar_recomendacion)
        app.resumenes["on_cambio"]()

        cobro = Mock()
        cobro.on_cambio = None
        cobro.guardar_formulario = Mock()
        app.panel = Panel([cobro])
        frame.abrir_cobros_cliente_desde_dashboard(1)
        self.assertIs(cobro.on_cambio, frame.actualizar_recomendacion)
        cobro.on_cambio()

        agenda = AgendaFalsa()
        app.panel = Panel([agenda])
        frame.abrir_nueva_tarea_cliente_desde_dashboard(1)
        agenda.guardar_formulario(VentanaFalsa())
        self.assertTrue(agenda.guardado)
        self.assertEqual(frame.actualizar_recomendacion.call_count, 3)
        frame.actualizar_dashboard.assert_not_called()

    def test_contacto_desde_inicio_conserva_el_callback_de_actualizacion_conjunta(self):
        frame = _frame_falso()
        referencias = (datetime(2025, 3, 15, 9, 30), datetime(2025, 3, 15, 9, 31))
        reloj, llamadas = _reloj(*referencias)
        formulario_creado = {}

        class FormularioFalso:
            def __init__(self, parent, al_guardar):
                self.parent = parent
                self.al_guardar = al_guardar
                self.guardado = False

            def guardar(self):
                self.guardado = True
                self.al_guardar()

        def crear_formulario(parent, al_guardar):
            formulario_creado["formulario"] = FormularioFalso(parent, al_guardar)
            return formulario_creado["formulario"]

        with patch.object(inicio_mod, "datetime", reloj), \
                patch.object(DashboardService, "obtener_indicadores", return_value=_datos_dashboard()) as indicadores, \
                patch.object(PrioridadService, "obtener_recomendacion", return_value={
                    "titulo": "Sistema al dia", "mensaje": "Sin prioridades", "prioridad": "Baja",
                }) as prioridad, \
                patch.object(TareaService, "listar", return_value=[]) as tareas, \
                patch.object(DashboardService, "listar_proximos_vencimientos", return_value=[]) as vencimientos, \
                patch.object(inicio_mod, "ContactoFormWindow", side_effect=crear_formulario) as formulario:
            frame.actualizar_dashboard()
            frame.registrar_contacto()
            form = formulario_creado["formulario"]
            callback_instalado = form.al_guardar
            self.assertIs(callback_instalado.__self__, frame)
            self.assertIs(callback_instalado.__func__, inicio_mod.InicioFrame.actualizar_dashboard)
            form.guardar()

        self.assertTrue(form.guardado)
        formulario.assert_called_once()
        self.assertEqual(len(llamadas), 2)
        self.assertIsNot(referencias[0], referencias[1])
        self.assertEqual(indicadores.call_count, 2)
        self.assertEqual(prioridad.call_count, 2)
        self.assertEqual(tareas.call_count, 2)
        self.assertEqual(vencimientos.call_count, 2)
        for indice, referencia in enumerate(referencias):
            self.assertIs(indicadores.call_args_list[indice].kwargs["fecha_referencia"], referencia)
            self.assertIs(prioridad.call_args_list[indice].kwargs["ahora"], referencia)
            self.assertIs(tareas.call_args_list[indice].kwargs["ahora"], referencia)
            self.assertIs(vencimientos.call_args_list[indice].kwargs["ahora"], referencia)
        self.assertIs(indicadores.call_args_list[1].kwargs["fecha_referencia"], referencias[1])
        self.assertIsNot(indicadores.call_args_list[1].kwargs["fecha_referencia"], referencias[0])

    def test_encabezado_informativo_sin_reloj_ni_temporizador_nuevo(self):
        fuente = (RAIZ / "views" / "inicio.py").read_text(encoding="utf-8")
        self.assertIn('text=datetime.now().strftime("%d/%m/%Y")', fuente)
        self.assertIn("Fecha informativa al crear la interfaz", fuente)
        self.assertNotIn(".after(", fuente)
        self.assertNotIn("services.arca", fuente)


class ProximosVencimientosSQLiteTest(unittest.TestCase):
    def setUp(self):
        self.directorio = tempfile.TemporaryDirectory()
        self.ruta = Path(self.directorio.name) / "dashboard_ficticio.sqlite"
        with closing(sqlite3.connect(self.ruta)) as con:
            con.execute("""
                CREATE TABLE clientes(
                    id INTEGER PRIMARY KEY,
                    razon_social TEXT,
                    nombre TEXT
                )
            """)
            con.execute("""
                CREATE TABLE resumenes(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    numero INTEGER NOT NULL,
                    cliente_id INTEGER NOT NULL,
                    fecha_vencimiento TEXT NOT NULL,
                    total REAL,
                    saldo REAL,
                    estado TEXT
                )
            """)
            con.execute("INSERT INTO clientes VALUES (1, 'Cliente Ficticio', 'Nombre')")
            con.commit()
        self.estricto = Estricto(self.ruta, "ro")

    def tearDown(self):
        self.directorio.cleanup()

    def insertar(self, numero, fecha, saldo=25, estado="Pendiente", total=100):
        with closing(sqlite3.connect(self.ruta)) as con:
            cursor = con.execute(
                "INSERT INTO resumenes(numero, cliente_id, fecha_vencimiento, total, saldo, estado)"
                " VALUES (?, 1, ?, ?, ?, ?)",
                (numero, fecha, total, saldo, estado),
            )
            con.commit()
            return cursor.lastrowid

    def consultar(self, *args, **kwargs):
        with patch.object(dashboard_mod, "conectar", self.estricto):
            return DashboardService.listar_proximos_vencimientos(*args, **kwargs)

    def test_limites_inclusivos_fechas_invalidas_filtros_orden_y_tipos(self):
        self.insertar(300, "2025-03-14")
        id_min = self.insertar(300, "2025-03-15", total=100)
        id_empate_mayor = self.insertar(202, "2025-03-20", estado="PENDIENTE")
        id_empate_menor = self.insertar(201, "2025-03-20", estado="Pendiente")
        id_malformada_en_rango = self.insertar(500, "2025-03-20 invalida")
        id_max = self.insertar(301, "2025-04-14")
        self.insertar(300, "2025-04-15")
        self.insertar(400, "2025-03-21", saldo=0)
        self.insertar(401, "2025-03-21", saldo=-1)
        self.insertar(402, "2025-03-21", estado="pagado")
        self.insertar(403, "2025-03-21", estado="PAGADO")
        self.insertar(404, "2025-03-21", estado="Pagado")
        id_estado_con_espacio = self.insertar(405, "2025-03-21", estado="Pagado ")
        self.insertar(406, "")
        self.insertar(407, "no-es-una-fecha")

        filas = self.consultar(ahora=REFERENCIA)
        self.assertEqual(
            filas,
            [
                (id_min, 300, "2025-03-15", "Cliente Ficticio", 100.0, 25.0, "Pendiente"),
                (id_empate_menor, 201, "2025-03-20", "Cliente Ficticio", 100.0, 25.0, "Pendiente"),
                (id_empate_mayor, 202, "2025-03-20", "Cliente Ficticio", 100.0, 25.0, "PENDIENTE"),
                (id_malformada_en_rango, 500, "2025-03-20 invalida", "Cliente Ficticio", 100.0, 25.0, "Pendiente"),
                (id_estado_con_espacio, 405, "2025-03-21", "Cliente Ficticio", 100.0, 25.0, "Pagado "),
                (id_max, 301, "2025-04-14", "Cliente Ficticio", 100.0, 25.0, "Pendiente"),
            ],
        )
        self.assertTrue(all(type(fila[0]) is int and type(fila[1]) is int for fila in filas))
        self.assertTrue(all(type(fila[2]) is str and type(fila[3]) is str for fila in filas))
        self.assertTrue(all(type(fila[4]) is float and type(fila[5]) is float for fila in filas))
        self.assertTrue(all(type(fila[6]) is str for fila in filas))

    def test_llamadas_anteriores_default_posicional_y_dias_cero_o_negativo(self):
        id_hoy = self.insertar(10, "2025-03-15")
        id_manana = self.insertar(11, "2025-03-16")
        reloj, llamadas = _reloj(REFERENCIA)
        with patch.object(dashboard_mod, "datetime", reloj):
            por_defecto = self.consultar()
        self.assertEqual(len(llamadas), 1)
        self.assertIn(id_hoy, [fila[0] for fila in por_defecto])
        self.assertIn(id_manana, [fila[0] for fila in por_defecto])

        self.assertEqual([fila[0] for fila in self.consultar(0, ahora=REFERENCIA)], [id_hoy])
        self.assertEqual([fila[0] for fila in self.consultar(1, ahora=REFERENCIA)], [id_hoy, id_manana])
        self.assertEqual([fila[0] for fila in self.consultar(dias=1, ahora=REFERENCIA)], [id_hoy, id_manana])
        self.assertEqual(self.consultar(-1, ahora=REFERENCIA), [])

    def test_referencias_invalidas_y_datetime_explicito_antes_de_conectar(self):
        for referencia in (date(2025, 3, 15), "2025-03-15", 20250315, object()):
            with self.subTest(referencia=type(referencia).__name__), \
                    patch.object(dashboard_mod, "conectar") as conectar, \
                    patch.object(dashboard_mod, "datetime", RelojProhibido):
                with self.assertRaises(TypeError):
                    DashboardService.listar_proximos_vencimientos(ahora=referencia)
                conectar.assert_not_called()

        with patch.object(dashboard_mod, "datetime", RelojProhibido):
            self.assertEqual(self.consultar(ahora=REFERENCIA), [])

    def test_ventanas_con_relojes_que_avanzan_o_retroceden_equivalen_a_la_regla_previa(self):
        fechas = (
            "2024-12-31", "2025-01-01", "2025-01-02", "2025-03-14", "2025-03-15",
            "2025-03-16", "2025-03-31", "2025-04-01", "2025-04-14", "2025-04-15",
            "2025-03-01", "2024-12-30",
        )
        for numero, fecha in enumerate(fechas, start=1):
            self.insertar(numero, fecha, total=numero * 10, saldo=numero)

        referencias = (
            datetime(2024, 12, 31, 23, 59), datetime(2025, 1, 1, 0, 0),
            datetime(2025, 3, 31, 23, 59), datetime(2025, 4, 1, 0, 0),
            datetime(2025, 3, 15, 9, 59), datetime(2025, 3, 15, 10, 0),
            datetime(2025, 4, 20, 12, 0), datetime(2025, 2, 1, 8, 0),
        )
        for referencia in referencias:
            with self.subTest(referencia=referencia):
                actual = self.consultar(2, ahora=referencia)
                esperado = self._oraculo_anterior(2, referencia.date())
                self.assertEqual(actual, esperado)
                self.assertEqual(
                    [[type(valor) for valor in fila] for fila in actual],
                    [[type(valor) for valor in fila] for fila in esperado],
                )

    def _oraculo_anterior(self, dias, hoy):
        inicio = hoy.isoformat()
        limite = (hoy + timedelta(days=dias)).isoformat()
        with closing(sqlite3.connect(self.ruta)) as con:
            datos = con.execute("""
                SELECT r.id, r.numero, r.fecha_vencimiento,
                       COALESCE(NULLIF(c.razon_social, ''), c.nombre),
                       r.total, r.saldo, r.estado
                FROM resumenes r JOIN clientes c ON c.id=r.cliente_id
            """).fetchall()
        elegibles = [
            fila for fila in datos
            if fila[2] >= inicio and fila[2] <= limite
            and fila[5] > 0
            and (fila[6] or "").lower() != "pagado"
        ]
        return sorted(elegibles, key=lambda fila: (fila[2], fila[1]))

    def test_esquemas_actuales_historicos_y_fixture_impiden_fecha_null(self):
        with closing(sqlite3.connect(self.ruta)) as con:
            columnas = {fila[1]: fila for fila in con.execute("PRAGMA table_info(resumenes)")}
            self.assertEqual(columnas["fecha_vencimiento"][3], 1)
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute(
                    "INSERT INTO resumenes(numero, cliente_id, fecha_vencimiento) VALUES (1, 1, NULL)"
                )
            con.rollback()
        self.insertar(1, "")
        self.insertar(2, "malformada")
        self.assertEqual(self.consultar(ahora=REFERENCIA), [])

        database_source = (RAIZ / "database.py").read_text(encoding="utf-8")
        inicio_ddl = database_source.index("CREATE TABLE IF NOT EXISTS resumenes(")
        inicio_migraciones = database_source.index("columnas_resumenes = {", inicio_ddl)
        ddl_actual = database_source[inicio_ddl:inicio_migraciones]
        self.assertIn("fecha_vencimiento TEXT NOT NULL,", ddl_actual)
        fin_migraciones = database_source.index("for columna, definicion in columnas_resumenes.items()", inicio_migraciones)
        columnas_migradas = database_source[inicio_migraciones:fin_migraciones]
        self.assertNotIn('"fecha_vencimiento"', columnas_migradas)

        historico_source = (RAIZ / "tests" / "test_compatibilidad_esquemas_historicos_3d4c5c2.py")
        historico_ast = ast.parse(historico_source.read_text(encoding="utf-8"))
        definicion_historica = next(
            nodo.value for nodo in historico_ast.body
            if isinstance(nodo, ast.Assign)
            and any(isinstance(destino, ast.Name) and destino.id == "ESQUEMAS_HISTORICOS"
                    for destino in nodo.targets)
        )
        esquemas_historicos = ast.literal_eval(definicion_historica)
        ddl_historicos = [
            (nombre_esquema, sql)
            for nombre_esquema, (_commit, _descripcion, objetos) in esquemas_historicos.items()
            for tipo, nombre, _tabla, sql in objetos
            if tipo == "table" and nombre == "resumenes"
        ]
        self.assertEqual(len(ddl_historicos), 6)
        for nombre_esquema, ddl in ddl_historicos:
            with self.subTest(esquema=nombre_esquema):
                self.assertTrue(any(
                    linea.strip() == "fecha_vencimiento TEXT NOT NULL,"
                    for linea in ddl.splitlines()
                ))

    def test_solo_lectura_autorizador_negativo_huella_datos_secuencia_y_cierre(self):
        self.insertar(20, "2025-03-15")
        antes = _hash(self.ruta)
        snapshot_antes, conexion_snapshot_antes = _snapshot_ro(self.ruta)
        huella_antes, conexion_huella_antes = _huella_ro(self.ruta)
        self.assertTrue(huella_antes.confiable, huella_antes.razones)
        self.assertIsNotNone(huella_antes.huella)
        resultado = self.consultar(ahora=REFERENCIA)
        huella_despues, conexion_huella_despues = _huella_ro(self.ruta)
        snapshot_despues, conexion_snapshot_despues = _snapshot_ro(self.ruta)

        self.assertEqual(len(resultado), 1)
        self.assertTrue(self.estricto.conexiones)
        self.assertEqual(self.estricto.commits, 0)
        self.assertTrue(set(self.estricto.acciones) <= PERMITIDAS)
        self.assertEqual(_hash(self.ruta), antes)
        self.assertTrue(huella_despues.confiable, huella_despues.razones)
        self.assertIsNotNone(huella_despues.huella)
        self.assertEqual(huella_despues.huella, huella_antes.huella)
        self.assertEqual(snapshot_despues, snapshot_antes)
        for conexion in (
            conexion_snapshot_antes, conexion_huella_antes,
            conexion_huella_despues, conexion_snapshot_despues,
        ):
            with self.assertRaises(sqlite3.ProgrammingError):
                conexion.execute("SELECT 1")
        for conexion in self.estricto.conexiones:
            with self.assertRaises(sqlite3.ProgrammingError):
                conexion.execute("SELECT 1")

        estricto_rw = Estricto(self.ruta, "rw")
        conexion = estricto_rw()
        with self.assertRaises(sqlite3.DatabaseError):
            conexion.execute("UPDATE resumenes SET estado='X'")
        conexion.close()
        self.assertIn(sqlite3.SQLITE_UPDATE, estricto_rw.acciones)
        self.assertEqual(_hash(self.ruta), antes)

    def test_firma_publica_y_captura_unica_por_defecto(self):
        parametros = inspect.signature(DashboardService.listar_proximos_vencimientos).parameters
        self.assertEqual(list(parametros), ["dias", "ahora"])
        self.assertEqual((parametros["dias"].default, parametros["ahora"].default), (30, None))
        self.assertEqual(parametros["ahora"].kind, inspect.Parameter.KEYWORD_ONLY)

        self.insertar(30, "2025-03-15")
        reloj, llamadas = _reloj(REFERENCIA)
        with patch.object(dashboard_mod, "datetime", reloj):
            resultado = self.consultar()
        self.assertEqual(len(llamadas), 1)
        self.assertEqual(len(resultado), 1)


class ServiciosRealesConSQLiteFicticiaTest(pri.PBase):
    def test_actualizacion_conjunta_real_y_fallback_comparten_referencia_sin_capturas_extra(self):
        ruta = self._escenario("fallback")
        conector = Estricto(ruta, "ro")
        referencia = datetime(2025, 3, 31, 23, 59)
        reloj, llamadas = _reloj(referencia)
        frame = _frame_falso()
        antes = _hash(ruta)
        snapshot_antes, conexion_snapshot_antes = _snapshot_ro(ruta)
        huella_antes, conexion_huella_antes = _huella_ro(ruta)
        self.assertTrue(huella_antes.confiable, huella_antes.razones)
        self.assertIsNotNone(huella_antes.huella)
        indicador_original = DashboardService.obtener_indicadores
        prioridad_original = PrioridadService.obtener_recomendacion
        tareas_original = TareaService.listar
        vencimientos_original = DashboardService.listar_proximos_vencimientos

        with self._ctx(ruta, None, conector), ExitStack() as pila:
            for modulo in dash.MODULOS_CON_DATETIME:
                pila.enter_context(patch.object(modulo, "datetime", RelojProhibido))
            pila.enter_context(patch.object(inicio_mod, "datetime", reloj))
            indicadores = pila.enter_context(patch.object(
                DashboardService, "obtener_indicadores", wraps=indicador_original
            ))
            recomendaciones = pila.enter_context(patch.object(
                PrioridadService, "obtener_recomendacion", wraps=prioridad_original
            ))
            tareas = pila.enter_context(patch.object(TareaService, "listar", wraps=tareas_original))
            vencimientos = pila.enter_context(patch.object(
                DashboardService, "listar_proximos_vencimientos", wraps=vencimientos_original
            ))
            actualizaciones = pila.enter_context(patch.object(
                servicio_mod.ServicioService, "actualizar_estados_periodo"
            ))
            recalculos = pila.enter_context(patch.object(
                servicio_mod.ServicioService, "recalcular_estados"
            ))
            frame.actualizar_dashboard()

        huella_despues, conexion_huella_despues = _huella_ro(ruta)
        snapshot_despues, conexion_snapshot_despues = _snapshot_ro(ruta)
        self.assertEqual(len(llamadas), 1)
        self.assertEqual(indicadores.call_count, 2)
        self.assertIs(indicadores.call_args_list[0].kwargs["fecha_referencia"], referencia)
        self.assertIs(indicadores.call_args_list[1].args[0], referencia)
        recomendaciones.assert_called_once()
        self.assertIs(recomendaciones.call_args.kwargs["ahora"], referencia)
        tareas.assert_called_once_with("Hoy", ahora=referencia)
        vencimientos.assert_called_once_with(ahora=referencia)
        actualizaciones.assert_not_called()
        recalculos.assert_not_called()
        self.assertEqual(conector.commits, 0)
        self.assertTrue(set(conector.acciones) <= PERMITIDAS)
        self.assertEqual(_hash(ruta), antes)
        self.assertTrue(huella_despues.confiable, huella_despues.razones)
        self.assertIsNotNone(huella_despues.huella)
        self.assertEqual(huella_despues.huella, huella_antes.huella)
        self.assertEqual(snapshot_despues, snapshot_antes)
        for conexion in (
            conexion_snapshot_antes, conexion_huella_antes,
            conexion_huella_despues, conexion_snapshot_despues,
        ):
            with self.assertRaises(sqlite3.ProgrammingError):
                conexion.execute("SELECT 1")
        self.assertTrue(all(inf.SeguridadSqliteTest._cerrada(c) for c in conector.conexiones))

    def test_recomendaciones_reales_independientes_capturan_instantes_nuevos(self):
        ruta = self._escenario("fallback")
        conector = Estricto(ruta, "ro")
        referencias = (
            datetime(2025, 3, 15, 9, 59), datetime(2025, 3, 15, 10, 0),
            datetime(2025, 3, 31, 23, 59), datetime(2025, 4, 1, 0, 0),
            datetime(2024, 12, 31, 23, 59), datetime(2025, 1, 1, 0, 0),
            datetime(2025, 3, 20, 12, 0), datetime(2025, 2, 1, 8, 0),
        )
        reloj, llamadas = _reloj(*referencias)
        frame = _frame_falso()
        with self._ctx(ruta, None, conector), ExitStack() as pila:
            for modulo in dash.MODULOS_CON_DATETIME:
                pila.enter_context(patch.object(modulo, "datetime", RelojProhibido))
            pila.enter_context(patch.object(inicio_mod, "datetime", reloj))
            original = PrioridadService.obtener_recomendacion
            prioridad = pila.enter_context(patch.object(
                PrioridadService, "obtener_recomendacion", wraps=original
            ))
            for _ in referencias:
                frame.actualizar_recomendacion()

        self.assertEqual(len(llamadas), len(referencias))
        self.assertEqual(prioridad.call_count, len(referencias))
        for llamada, referencia in zip(prioridad.call_args_list, referencias):
            self.assertIs(llamada.kwargs["ahora"], referencia)
        self.assertEqual(conector.commits, 0)
        self.assertTrue(all(inf.SeguridadSqliteTest._cerrada(c) for c in conector.conexiones))

    def test_actualizacion_no_altera_estados_de_incertidumbre_ni_bloqueo_de_recursos(self):
        for registrar in ("_registrar_incertidumbre", "_registrar_bloqueo_recursos"):
            with self.subTest(registrar=registrar):
                ruta = self._escenario("fallback")
                conector = Estricto(ruta, "ro")
                reloj, llamadas = _reloj(REFERENCIA)
                frame = _frame_falso()
                recalcular = Mock()
                coordinador = ActualizadorEstadosServicios(
                    "temporal", proveedor_fecha=lambda: REFERENCIA.date(), recalcular=recalcular
                )
                getattr(coordinador, registrar)(REFERENCIA.date(), RuntimeError("ficticio"))
                antes = (
                    coordinador.ultima_fecha_confirmada, coordinador.fecha_vigente,
                    coordinador.incertidumbre, coordinador.bloqueo_recursos,
                    coordinador.ultimo_resultado,
                )
                with self._ctx(ruta, None, conector), ExitStack() as pila:
                    for modulo in dash.MODULOS_CON_DATETIME:
                        pila.enter_context(patch.object(modulo, "datetime", RelojProhibido))
                    pila.enter_context(patch.object(inicio_mod, "datetime", reloj))
                    frame.actualizar_dashboard()

                despues = (
                    coordinador.ultima_fecha_confirmada, coordinador.fecha_vigente,
                    coordinador.incertidumbre, coordinador.bloqueo_recursos,
                    coordinador.ultimo_resultado,
                )
                self.assertEqual(len(llamadas), 1)
                self.assertEqual(despues, antes)
                recalcular.assert_not_called()
                self.assertEqual(conector.commits, 0)
