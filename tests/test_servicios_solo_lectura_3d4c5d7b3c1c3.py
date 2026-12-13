"""Consultas de Servicios sin recalculos implicitos en la interfaz."""

import ast
import hashlib
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import services.servicio_service as servicio_mod
import views.servicios as servicios_mod
from models.servicio import Servicio
from services.actualizacion_estados_servicios import ActualizadorEstadosServicios
from services.servicio_service import ServicioService
from services.sqlite_huella_estructural import calcular_huella_estructural_sqlite
from tests.test_consultas_servicios_solo_lectura_3d4c5d7b3c1a import Estricto, PERMITIDAS

RAIZ = Path(__file__).resolve().parents[1]
REFERENCIA = datetime(2025, 3, 15, 12, 0)
ESCRITURAS = {
    sqlite3.SQLITE_INSERT,
    sqlite3.SQLITE_UPDATE,
    sqlite3.SQLITE_DELETE,
    sqlite3.SQLITE_CREATE_TABLE,
    sqlite3.SQLITE_DROP_TABLE,
}


def _reloj(*referencias):
    llamadas = []

    class Reloj(datetime):
        @classmethod
        def now(cls, tz=None):
            llamadas.append(1)
            return referencias[min(len(llamadas) - 1, len(referencias) - 1)]

    return Reloj, llamadas


class WidgetFalso:
    def __init__(self):
        self.configuracion = {}

    def configure(self, **opciones):
        self.configuracion.update(opciones)


class EntradaFalsa(WidgetFalso):
    def __init__(self):
        super().__init__()
        self.valor = ""

    def cget(self, opcion):
        return self.configuracion.get(opcion, "normal")

    def delete(self, inicio, fin):
        self.valor = ""

    def insert(self, indice, valor):
        self.valor = valor

    def get(self):
        return self.valor


class VariableFalsa:
    def __init__(self):
        self.valor = None

    def set(self, valor):
        self.valor = valor


class TablaFalsa:
    def __init__(self):
        self.filas = {}
        self.siguiente = 0
        self.seleccion = []
        self.enfoque = None
        self.visible = None

    def get_children(self):
        return list(self.filas)

    def delete(self, item):
        del self.filas[item]

    def insert(self, padre, indice, values, tags=()):
        item = f"fila-{self.siguiente}"
        self.siguiente += 1
        self.filas[item] = {"values": tuple(values), "tags": tuple(tags)}
        return item

    def selection_set(self, item):
        self.seleccion = [item]

    def selection(self):
        return tuple(self.seleccion)

    def selection_remove(self, items):
        self.seleccion = []

    def focus(self, item):
        self.enfoque = item

    def see(self, item):
        self.visible = item

    def item(self, item, opcion):
        return self.filas[item].get(opcion)


def _ventana_falsa(cliente_id=1):
    ventana = object.__new__(servicios_mod.ServiciosWindow)
    ventana.cliente_id = cliente_id
    ventana.tabla = TablaFalsa()
    ventana.total_label = WidgetFalso()
    ventana.campos_formulario = {
        nombre: EntradaFalsa()
        for nombre in (
            "concepto", "descripcion", "cantidad", "importe", "descuento",
            "fecha_inicio", "fecha_fin",
        )
    }
    ventana.activo_var = VariableFalsa()
    ventana.renovable_var = VariableFalsa()
    ventana.boton_renovar = WidgetFalso()
    ventana._fecha_fin_editada_manual = True
    ventana.obtener_id_seleccionado = Mock(return_value=None)
    ventana.limpiar_formulario = Mock()
    return ventana


def _fila_servicio(
    id_,
    cliente_id,
    concepto,
    descripcion,
    cantidad,
    importe,
    descuento,
    activo,
    fecha_inicio,
    fecha_fin,
    renovable,
    estado,
):
    return (
        id_, cliente_id, concepto, descripcion, cantidad, importe, descuento, activo,
        (cantidad * importe) - descuento if cantidad is not None and importe is not None else None,
        fecha_inicio, fecha_fin, renovable, estado,
    )


def _crear_base(ruta, filas=True):
    with closing(sqlite3.connect(ruta)) as conexion:
        conexion.executescript("""
            CREATE TABLE clientes(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                codigo TEXT,
                razon_social TEXT,
                nombre TEXT
            );
            CREATE TABLE resumenes(id INTEGER PRIMARY KEY AUTOINCREMENT);
            CREATE TABLE servicios(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cliente_id INTEGER NOT NULL,
                concepto TEXT NOT NULL,
                descripcion TEXT,
                cantidad REAL DEFAULT 1,
                importe REAL NOT NULL,
                descuento REAL DEFAULT 0,
                activo INTEGER DEFAULT 1,
                fecha_inicio TEXT,
                fecha_fin TEXT,
                renovable INTEGER DEFAULT 1,
                estado_periodo TEXT DEFAULT 'Activo',
                FOREIGN KEY(cliente_id) REFERENCES clientes(id)
            );
            CREATE TABLE servicio_renovaciones(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                servicio_id INTEGER NOT NULL,
                cliente_id INTEGER NOT NULL,
                fecha_renovacion TEXT NOT NULL,
                fecha_inicio_anterior TEXT NOT NULL,
                fecha_fin_anterior TEXT NOT NULL,
                fecha_inicio_nueva TEXT NOT NULL,
                fecha_fin_nueva TEXT NOT NULL,
                concepto TEXT,
                descripcion TEXT,
                cantidad REAL DEFAULT 1,
                importe REAL DEFAULT 0,
                descuento REAL DEFAULT 0,
                resumen_id INTEGER,
                FOREIGN KEY(servicio_id) REFERENCES servicios(id),
                FOREIGN KEY(cliente_id) REFERENCES clientes(id),
                FOREIGN KEY(resumen_id) REFERENCES resumenes(id)
            );
            CREATE INDEX idx_renovaciones_servicio
                ON servicio_renovaciones(servicio_id, fecha_renovacion);
        """)
        conexion.executemany(
            "INSERT INTO clientes(id, codigo, razon_social, nombre) VALUES (?, ?, ?, ?)",
            [(1, "C1", "Cliente Uno", "Uno"), (2, "C2", "Cliente Dos", "Dos")],
        )
        if filas:
            conexion.executemany("""
                INSERT INTO servicios(
                    id, cliente_id, concepto, descripcion, cantidad, importe, descuento,
                    activo, fecha_inicio, fecha_fin, renovable, estado_periodo
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, [
                (1, 1, "A vencido", "Renovable", 1.0, 100.0, 0.0, 1,
                 "2025-03-01", "2025-03-14", 1, "Manual antiguo"),
                (2, 1, "B finalizado", "No renovable", 1.0, 80.0, 0.0, 1,
                 "2025-03-01", "2025-03-14", 0, "Activo"),
                (3, 1, "C inactivo nulo", None, 1.0, 10.0, 0.0, 0,
                 None, None, None, None),
                (4, 1, "D vigente", "Limites inclusivos", 2.0, 50.0, 5.0, 1,
                 "2025-03-15", "2025-03-15", 1, "Vencido"),
                (5, 1, "E inicio nulo", "No suma", 1.0, 20.0, 0.0, 1,
                 None, "2025-03-20", 1, "Manual"),
                (6, 1, "F fin vacio", "Texto vacio", 1.0, 30.0, 0.0, 1,
                 "2025-03-01", "", 1, "Manual"),
                (7, 1, "G fin malformado", "Comparacion textual", 1.0, 10.0, 0.0, 1,
                 "2025-03-01", "zz-malformada", 1, "Manual"),
                (8, 1, "H inicio futuro", "Fuera del total", 1.0, 40.0, 0.0, 1,
                 "2025-03-16", "2025-03-20", 1, "Activo"),
                (9, 2, "Otro cliente", "No alterar", 1.0, 500.0, 0.0, 1,
                 "2025-03-01", "2025-03-30", 1, "Manual"),
            ])
        conexion.commit()


def _snapshot(ruta):
    with closing(sqlite3.connect(Path(ruta).resolve().as_uri() + "?mode=ro", uri=True)) as conexion:
        tablas = [
            fila[0] for fila in conexion.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        filas = []
        for tabla in tablas:
            identificador = tabla.replace('"', '""')
            filas.append((
                tabla,
                tuple(conexion.execute(f'SELECT * FROM "{identificador}" ORDER BY rowid').fetchall()),
            ))
        secuencia = tuple(
            conexion.execute("SELECT name, seq FROM sqlite_sequence ORDER BY name").fetchall()
        )
    return tuple(filas), secuencia


def _hash_archivo(ruta):
    return hashlib.sha256(Path(ruta).read_bytes()).hexdigest()


def _huella(ruta):
    conexion = sqlite3.connect(Path(ruta).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        resultado = calcular_huella_estructural_sqlite(conexion)
    finally:
        conexion.close()
    return resultado, conexion


def _tipos(filas):
    return tuple(tuple(type(valor) for valor in fila) for fila in filas)


class InterfazConDoblesTest(unittest.TestCase):
    def test_columnas_nombres_encabezados_y_orden_coinciden_con_head_1302b94(self):
        arbol = ast.parse((RAIZ / "views" / "servicios.py").read_text(encoding="utf-8"))
        clase = next(nodo for nodo in arbol.body if isinstance(nodo, ast.ClassDef)
                     and nodo.name == "ServiciosWindow")
        metodo = next(nodo for nodo in clase.body if isinstance(nodo, ast.FunctionDef)
                      and nodo.name == "crear_interfaz")
        asignaciones = {
            destino.id: nodo.value
            for nodo in ast.walk(metodo)
            if isinstance(nodo, ast.Assign)
            for destino in nodo.targets
            if isinstance(destino, ast.Name)
        }
        columnas = ast.literal_eval(asignaciones["columnas"])
        encabezados = ast.literal_eval(asignaciones["encabezados"])

        self.assertEqual(
            columnas,
            ("id", "concepto", "cantidad", "total", "inicio", "fin",
             "renovable", "estado_periodo", "activo"),
        )
        self.assertEqual(
            tuple(encabezados.items()),
            (
                ("id", ("ID", 48)),
                ("concepto", ("Concepto", 210)),
                ("cantidad", ("Cantidad", 75)),
                ("total", ("Total", 105)),
                ("inicio", ("Inicio", 95)),
                ("fin", ("Fin", 95)),
                ("renovable", ("Renovable", 80)),
                ("estado_periodo", ("Periodo", 90)),
                ("activo", ("Activo", 60)),
            ),
        )
        self.assertEqual(tuple(encabezados), columnas)

    def test_tag_vencido_configura_color_y_se_aplica_solo_a_estados_vencidos(self):
        arbol = ast.parse((RAIZ / "views" / "servicios.py").read_text(encoding="utf-8"))
        clase = next(nodo for nodo in arbol.body if isinstance(nodo, ast.ClassDef)
                     and nodo.name == "ServiciosWindow")
        metodo = next(nodo for nodo in clase.body if isinstance(nodo, ast.FunctionDef)
                      and nodo.name == "crear_interfaz")
        llamadas_tag = [
            nodo for nodo in ast.walk(metodo)
            if isinstance(nodo, ast.Call)
            and ast.unparse(nodo.func) == "self.tabla.tag_configure"
        ]
        self.assertEqual(len(llamadas_tag), 1)
        self.assertEqual(ast.literal_eval(llamadas_tag[0].args[0]), "vencido")
        self.assertEqual(
            {kw.arg: ast.literal_eval(kw.value) for kw in llamadas_tag[0].keywords},
            {"foreground": "#C00000"},
        )

        filas = [
            _fila_servicio(1, 1, "Vencido", "", 1, 10, 0, 1, "2025-01-01", "2025-01-02", 1, "Vencido"),
            _fila_servicio(2, 1, "Finalizado", "", 1, 10, 0, 1, "2025-01-01", "2025-01-02", 0, "Finalizado"),
            _fila_servicio(3, 1, "Activo", "", 1, 10, 0, 1, "2025-01-01", "2025-12-31", 1, "Activo"),
            _fila_servicio(4, 1, "Manual", "", 1, 10, 0, 1, "2025-01-01", "2025-12-31", 1, "Manual"),
        ]
        reloj, _ = _reloj(REFERENCIA)
        ventana = _ventana_falsa()
        with patch.object(servicios_mod, "datetime", reloj), \
                patch.object(ServicioService, "listar_solo_lectura", return_value=filas), \
                patch.object(ServicioService, "total_cliente", return_value=0):
            ventana.cargar_servicios()

        tags_por_estado = {
            datos["values"][7]: datos["tags"]
            for datos in ventana.tabla.filas.values()
        }
        self.assertEqual(tags_por_estado, {
            "Vencido": ("vencido",),
            "Finalizado": ("vencido",),
            "Activo": (),
            "Manual": (),
        })

    def test_la_vista_completa_conserva_solo_lecturas_y_escrituras_comerciales(self):
        arbol = ast.parse((RAIZ / "views" / "servicios.py").read_text(encoding="utf-8"))
        llamadas = {
            nodo.func.attr
            for nodo in ast.walk(arbol)
            if isinstance(nodo, ast.Call)
            and isinstance(nodo.func, ast.Attribute)
            and isinstance(nodo.func.value, ast.Name)
            and nodo.func.value.id == "ServicioService"
        }
        prohibidas = {"listar", "obtener", "actualizar_estados_periodo"}
        self.assertFalse(llamadas & prohibidas, llamadas & prohibidas)
        self.assertTrue(
            {"guardar", "actualizar", "renovar_periodo", "eliminar"} <= llamadas,
            llamadas,
        )

    def test_grilla_total_y_referencia_unica_conservan_formato_y_seleccion(self):
        filas = [
            _fila_servicio(3, 1, "Alfa", "Descripcion", 2.0, 25.0, 5.0, 1,
                           "2025-03-01", "2025-03-31", 1, "Activo"),
            _fila_servicio(4, 1, "Beta", None, 1.0, 10.0, 0.0, 0,
                           None, None, 0, "Finalizado"),
        ]
        referencia = datetime(2025, 3, 15, 10, 0)
        reloj, llamadas = _reloj(referencia)
        ventana = _ventana_falsa()
        ventana.tabla.insert("", "end", values=("viejo",))

        with patch.object(servicios_mod, "datetime", reloj), \
                patch.object(ServicioService, "listar_solo_lectura", return_value=filas) as listar, \
                patch.object(ServicioService, "total_cliente", return_value=45.0) as total:
            ventana.cargar_servicios(seleccionar_id=4)

        self.assertEqual(len(llamadas), 1)
        listar.assert_called_once()
        total.assert_called_once()
        self.assertEqual(listar.call_args.args[0], 1)
        self.assertIs(listar.call_args.args[1], referencia)
        self.assertEqual(total.call_args.args[0], 1)
        self.assertIs(total.call_args.args[1], referencia)
        self.assertEqual(
            [fila["values"] for fila in ventana.tabla.filas.values()],
            [
                (3, "Alfa", "2.00", "$ 45,00", "01/03/2025", "31/03/2025", "Si", "Activo", "Si"),
                (4, "Beta", "1.00", "$ 10,00", "", "", "No", "Finalizado", "No"),
            ],
        )
        self.assertEqual(
            [fila["tags"] for fila in ventana.tabla.filas.values()],
            [(), ("vencido",)],
        )
        self.assertEqual(ventana.total_label.configuracion, {"text": "Total activo: $ 45,00"})
        self.assertEqual(ventana.tabla.seleccion, ["fila-2"])
        self.assertEqual(ventana.tabla.enfoque, "fila-2")
        self.assertEqual(ventana.tabla.visible, "fila-2")
        self.assertNotIn("ahora", vars(ventana))
        self.assertFalse(any(valor is referencia for valor in vars(ventana).values()))

    def test_actualizaciones_sucesivas_y_seleccion_capturan_referencias_independientes(self):
        referencias = (
            datetime(2024, 12, 31, 23, 59),
            datetime(2025, 1, 1, 0, 0),
            datetime(2025, 3, 15, 10, 0),
            datetime(2025, 3, 15, 10, 1),
        )
        reloj, llamadas = _reloj(*referencias)
        ventana = _ventana_falsa()
        fila = (1, 1, "Servicio", "Descripcion", 2.0, 10.0, 1.0, 1,
                "2025-01-01", "2025-12-31", 1, "Activo")

        with patch.object(servicios_mod, "datetime", reloj), \
                patch.object(ServicioService, "listar_solo_lectura", return_value=[_fila_servicio(*fila)]) as listar, \
                patch.object(ServicioService, "total_cliente", return_value=19.0) as total, \
                patch.object(
                    ServicioService, "obtener_solo_lectura",
                    side_effect=(fila, fila[:10] + (0, "Finalizado")),
                ) as obtener:
            ventana.cargar_servicios()
            ventana.cargar_servicios()
            ventana.obtener_id_seleccionado.return_value = 1
            ventana.cargar_seleccion_en_formulario()
            self.assertEqual(ventana.renovable_var.valor, 1)
            self.assertEqual(ventana.boton_renovar.configuracion["state"], "normal")
            ventana.cargar_seleccion_en_formulario()

        self.assertEqual(len(llamadas), 4)
        self.assertIs(listar.call_args_list[0].args[1], referencias[0])
        self.assertIs(total.call_args_list[0].args[1], referencias[0])
        self.assertIs(listar.call_args_list[1].args[1], referencias[1])
        self.assertIs(total.call_args_list[1].args[1], referencias[1])
        self.assertIs(obtener.call_args_list[0].args[1], referencias[2])
        self.assertIs(obtener.call_args_list[1].args[1], referencias[3])
        self.assertIsNot(referencias[0], referencias[1])
        self.assertIsNot(referencias[1], referencias[2])
        self.assertEqual(ventana.renovable_var.valor, 0)
        self.assertEqual(ventana.boton_renovar.configuracion["state"], "disabled")
        self.assertEqual(
            {clave: campo.get() for clave, campo in ventana.campos_formulario.items()},
            {
                "concepto": "Servicio",
                "descripcion": "Descripcion",
                "cantidad": "2.00",
                "importe": "10.00",
                "descuento": "1.00",
                "fecha_inicio": "01/01/2025",
                "fecha_fin": "31/12/2025",
            },
        )
        self.assertEqual(ventana.activo_var.valor, 1)
        self.assertFalse(ventana._fecha_fin_editada_manual)
        self.assertFalse(any(valor in referencias for valor in vars(ventana).values()))

    def test_seleccion_sin_servicio_no_guarda_el_boton_renovar_y_no_seleccion_no_consulta(self):
        ventana = _ventana_falsa()
        ventana.obtener_id_seleccionado.return_value = None
        with patch.object(servicios_mod, "datetime", side_effect=AssertionError("captura sin seleccion")), \
                patch.object(ServicioService, "obtener_solo_lectura") as obtener, \
                patch.object(ServicioService, "listar_solo_lectura") as listar:
            ventana.cargar_seleccion_en_formulario()
        obtener.assert_not_called()
        listar.assert_not_called()

        referencia = datetime(2025, 3, 15, 10, 0)
        referencia_fallback = datetime(2025, 3, 15, 10, 1)
        reloj, llamadas = _reloj(referencia, referencia_fallback)
        ventana.obtener_id_seleccionado.return_value = 999
        with patch.object(servicios_mod, "datetime", reloj), \
                patch.object(ServicioService, "obtener_solo_lectura", return_value=None) as obtener, \
                patch.object(ServicioService, "listar_solo_lectura", return_value=[]) as listar, \
                patch.object(ServicioService, "total_cliente", return_value=0) as total:
            ventana.cargar_seleccion_en_formulario()
        self.assertEqual(len(llamadas), 2)
        self.assertIs(obtener.call_args.args[1], referencia)
        self.assertIs(listar.call_args.args[1], referencia_fallback)
        self.assertIs(total.call_args.args[1], listar.call_args.args[1])

    def test_error_de_lectura_no_recurre_a_api_legacy(self):
        ventana = _ventana_falsa()
        with patch.object(ServicioService, "listar_solo_lectura", side_effect=sqlite3.OperationalError("locked")), \
                patch.object(ServicioService, "total_cliente") as total, \
                patch.object(ServicioService, "listar") as legacy:
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                ventana.cargar_servicios()
        total.assert_not_called()
        legacy.assert_not_called()

        ventana.obtener_id_seleccionado.return_value = 1
        with patch.object(ServicioService, "obtener_solo_lectura", side_effect=sqlite3.OperationalError("locked")), \
                patch.object(ServicioService, "obtener") as legacy_obtener:
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                ventana.cargar_seleccion_en_formulario()
        legacy_obtener.assert_not_called()

    def test_codigo_de_vista_no_retiene_referencias_ni_llama_a_api_legacy(self):
        arbol = ast.parse((RAIZ / "views" / "servicios.py").read_text(encoding="utf-8"))
        clase = next(nodo for nodo in arbol.body if isinstance(nodo, ast.ClassDef)
                     and nodo.name == "ServiciosWindow")
        metodos = {
            nodo.name: nodo for nodo in clase.body
            if isinstance(nodo, ast.FunctionDef)
            and nodo.name in {"cargar_servicios", "cargar_seleccion_en_formulario"}
        }
        llamadas = [
            nodo.func.attr for metodo in metodos.values() for nodo in ast.walk(metodo)
            if isinstance(nodo, ast.Call) and isinstance(nodo.func, ast.Attribute)
            and isinstance(nodo.func.value, ast.Name) and nodo.func.value.id == "ServicioService"
        ]
        self.assertNotIn("listar", llamadas)
        self.assertNotIn("obtener", llamadas)
        self.assertEqual(
            set(llamadas),
            {"listar_solo_lectura", "total_cliente", "obtener_solo_lectura"},
        )
        self.assertEqual(set(metodos), {"cargar_servicios", "cargar_seleccion_en_formulario"})
        for metodo in metodos.values():
            self.assertFalse(any(isinstance(nodo, (ast.Global, ast.Nonlocal)) for nodo in ast.walk(metodo)))
            referencias_temporales = {
                destino.id
                for nodo in ast.walk(metodo)
                if isinstance(nodo, (ast.Assign, ast.AnnAssign))
                and isinstance(nodo.value, ast.Call)
                and isinstance(nodo.value.func, ast.Attribute)
                and nodo.value.func.attr == "now"
                for destino in (
                    nodo.targets if isinstance(nodo, ast.Assign) else [nodo.target]
                )
                if isinstance(destino, ast.Name)
            }
            self.assertFalse(any(
                isinstance(nodo, (ast.Assign, ast.AnnAssign))
                and isinstance(nodo.value, ast.Name)
                and nodo.value.id in referencias_temporales
                and any(
                    isinstance(destino, ast.Attribute)
                    and isinstance(destino.ctx, ast.Store)
                    and isinstance(destino.value, ast.Name)
                    and destino.value.id == "self"
                    for destino in (
                        nodo.targets if isinstance(nodo, ast.Assign) else [nodo.target]
                    )
                )
                for nodo in ast.walk(metodo)
            ))


class BaseSQLiteServiciosTest(unittest.TestCase):
    def setUp(self):
        self.temporal = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporal.cleanup)
        self.ruta = Path(self.temporal.name) / "servicios.sqlite"
        _crear_base(self.ruta)

    def insertar(self, *args):
        with closing(sqlite3.connect(self.ruta)) as conexion:
            conexion.execute("""
                INSERT INTO servicios(
                    cliente_id, concepto, descripcion, cantidad, importe, descuento,
                    activo, fecha_inicio, fecha_fin, renovable, estado_periodo
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, args)
            conexion.commit()


class EquivalenciaSQLiteTest(BaseSQLiteServiciosTest):
    def test_lecturas_reales_equivalen_a_legacy_con_recalculo_controlado(self):
        referencia = datetime(2025, 3, 15, 12, 0)
        copia_legacy = Path(self.temporal.name) / "legacy.sqlite"
        shutil.copyfile(self.ruta, copia_legacy)
        estricto = Estricto(self.ruta, "ro")
        original_recalcular = ServicioService.actualizar_estados_periodo

        def recalcular_controlado(_fecha_referencia=None):
            with patch.object(servicio_mod, "conectar", lambda: sqlite3.connect(copia_legacy)):
                return original_recalcular(referencia.date())

        with patch.object(servicio_mod, "conectar", estricto):
            filas_nuevas = ServicioService.listar_solo_lectura(1, referencia)
            obtener_nuevas = {
                id_: ServicioService.obtener_solo_lectura(id_, referencia)
                for id_ in (*range(1, 10), 99)
            }
            total = ServicioService.total_cliente(1, referencia)

        with patch.object(servicio_mod, "conectar", lambda: sqlite3.connect(copia_legacy)), \
                patch.object(
                    ServicioService, "actualizar_estados_periodo",
                    side_effect=recalcular_controlado,
                ):
            filas_legacy = ServicioService.listar(1)
            obtener_legacy = {
                id_: ServicioService.obtener(id_)
                for id_ in (*range(1, 10), 99)
            }

        self.assertEqual(filas_nuevas, filas_legacy)
        self.assertEqual(_tipos(filas_nuevas), _tipos(filas_legacy))
        self.assertEqual([fila[2] for fila in filas_nuevas], sorted(fila[2] for fila in filas_nuevas))
        self.assertEqual(obtener_nuevas, obtener_legacy)
        self.assertEqual(
            {id_: type(fila[0]) for id_, fila in obtener_nuevas.items() if fila is not None},
            {id_: type(fila[0]) for id_, fila in obtener_legacy.items() if fila is not None},
        )
        self.assertIsNone(obtener_nuevas[99])
        self.assertEqual(total, 105.0)
        with closing(sqlite3.connect(self.ruta)) as conexion:
            estados = dict(conexion.execute("SELECT id, estado_periodo FROM servicios"))
        self.assertEqual(estados[1], "Manual antiguo")
        self.assertEqual(estados[2], "Activo")
        self.assertIsNone(estados[3])
        self.assertEqual(estricto.commits, 0)
        self.assertTrue(set(estricto.acciones) <= PERMITIDAS)
        for conexion in estricto.conexiones:
            with self.assertRaises(sqlite3.ProgrammingError):
                conexion.execute("SELECT 1")

    def test_fecha_fin_null_activa_se_lista_no_se_suma_y_no_se_persiste_cambio(self):
        referencia = datetime(2025, 3, 15, 12, 0)
        with closing(sqlite3.connect(self.ruta)) as conexion:
            conexion.execute(
                "INSERT INTO servicios(cliente_id, concepto, descripcion, cantidad, importe, "
                "descuento, activo, fecha_inicio, fecha_fin, renovable, estado_periodo) "
                "VALUES (1, 'Fin NULL activo', 'Debe excluirse del total', 1, 73, 0, 1, "
                "'2025-03-01', NULL, 1, 'Manual fin NULL')"
            )
            conexion.commit()
        copia_legacy = Path(self.temporal.name) / "legacy_fin_null.sqlite"
        shutil.copyfile(self.ruta, copia_legacy)
        snapshot_antes = _snapshot(self.ruta)
        estricto = Estricto(self.ruta, "ro")
        original_recalcular = ServicioService.actualizar_estados_periodo

        with patch.object(servicio_mod, "conectar", estricto):
            filas_nuevas = ServicioService.listar_solo_lectura(1, referencia)
            total = ServicioService.total_cliente(1, referencia)

        def recalcular_controlado(_fecha_referencia=None):
            return original_recalcular(referencia.date())

        with patch.object(
            servicio_mod, "conectar", lambda: sqlite3.connect(copia_legacy)
        ), patch.object(
            ServicioService, "actualizar_estados_periodo",
            side_effect=recalcular_controlado,
        ):
            filas_legacy = ServicioService.listar(1)

        fila_nueva = next(fila for fila in filas_nuevas if fila[2] == "Fin NULL activo")
        fila_legacy = next(fila for fila in filas_legacy if fila[2] == "Fin NULL activo")
        self.assertEqual(filas_nuevas, filas_legacy)
        self.assertEqual(_tipos(filas_nuevas), _tipos(filas_legacy))
        self.assertEqual(fila_nueva[7], 1)
        self.assertEqual(fila_nueva[9], "2025-03-01")
        self.assertIsNone(fila_nueva[10])
        self.assertEqual(fila_nueva[12], fila_legacy[12])
        self.assertEqual(fila_nueva[12], "Activo")
        self.assertEqual(total, 105.0)
        self.assertEqual(_snapshot(self.ruta), snapshot_antes)
        self.assertEqual(estricto.commits, 0)
        self.assertTrue(set(estricto.acciones) <= PERMITIDAS)
        for conexion in estricto.conexiones:
            with self.assertRaises(sqlite3.ProgrammingError):
                conexion.execute("SELECT 1")

    def test_flags_atipicos_equivalen_a_legacy_y_conservan_reglas_sql_e_interfaz(self):
        ruta = Path(self.temporal.name) / "flags_atipicos.sqlite"
        _crear_base(ruta, filas=False)
        servicios = (
            (1, 1, "A activo 2", "activo fuera de rango", 1, 101, 0, 2,
             "2025-03-14", "2025-03-15", 1, "Manual"),
            (2, 1, "B activo -1", "activo negativo", 1, 103, 0, -1,
             "2025-03-14", "2025-03-15", 0, "Manual"),
            (3, 1, "C renovable 2", "renovable fuera de rango", 1, 107, 0, 1,
             "2025-03-14", "2025-03-15", 2, "Manual"),
            (4, 1, "D renovable -1", "renovable negativo", 1, 109, 0, 1,
             "2025-03-14", "2025-03-15", -1, "Manual"),
            (5, 1, "E normal", "control normal", 1, 5, 0, 1,
             "2025-03-14", "2025-03-15", 1, "Manual"),
        )
        with closing(sqlite3.connect(ruta)) as conexion:
            conexion.executemany(
                "INSERT INTO servicios(id, cliente_id, concepto, descripcion, cantidad, importe, "
                "descuento, activo, fecha_inicio, fecha_fin, renovable, estado_periodo) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                servicios,
            )
            conexion.commit()

        snapshot_inicial = _snapshot(ruta)
        escenarios = (
            (
                datetime(2025, 3, 14, 12, 0),
                {1: "Activo", 2: "Activo", 3: "Activo", 4: "Activo", 5: "Activo"},
                221,
            ),
            (
                datetime(2025, 3, 15, 23, 59),
                {1: "Activo", 2: "Activo", 3: "Activo", 4: "Activo", 5: "Activo"},
                221,
            ),
            (
                datetime(2025, 3, 16, 0, 0),
                {1: "Vencido", 2: "Finalizado", 3: "Activo", 4: "Activo", 5: "Vencido"},
                0,
            ),
        )
        original_recalcular = ServicioService.actualizar_estados_periodo

        for indice, (referencia, estados_esperados, total_esperado) in enumerate(escenarios):
            with self.subTest(referencia=referencia):
                ruta_ro = Path(self.temporal.name) / f"flags_ro_{indice}.sqlite"
                ruta_legacy = Path(self.temporal.name) / f"flags_legacy_{indice}.sqlite"
                shutil.copyfile(ruta, ruta_ro)
                shutil.copyfile(ruta, ruta_legacy)
                estricto = Estricto(ruta_ro, "ro")

                with patch.object(servicio_mod, "conectar", estricto):
                    filas_nuevas = ServicioService.listar_solo_lectura(1, referencia)
                    total = ServicioService.total_cliente(1, referencia)

                def recalcular_controlado(_fecha_referencia=None):
                    return original_recalcular(referencia.date())

                with patch.object(
                    servicio_mod, "conectar",
                    lambda: sqlite3.connect(ruta_legacy),
                ), patch.object(
                    ServicioService, "actualizar_estados_periodo",
                    side_effect=recalcular_controlado,
                ):
                    filas_legacy = ServicioService.listar(1)

                self.assertEqual(filas_nuevas, filas_legacy)
                self.assertEqual(_tipos(filas_nuevas), _tipos(filas_legacy))
                self.assertEqual(
                    [fila[2] for fila in filas_nuevas],
                    sorted(fila[2] for fila in filas_nuevas),
                )
                por_id = {fila[0]: fila for fila in filas_nuevas}
                self.assertEqual(
                    {id_: (fila[7], fila[11]) for id_, fila in por_id.items()},
                    {1: (2, 1), 2: (-1, 0), 3: (1, 2), 4: (1, -1), 5: (1, 1)},
                )
                self.assertEqual(
                    {id_: fila[12] for id_, fila in por_id.items()},
                    estados_esperados,
                )
                self.assertEqual(total, total_esperado)
                self.assertEqual(_snapshot(ruta_ro), snapshot_inicial)
                self.assertEqual(estricto.commits, 0)
                self.assertTrue(set(estricto.acciones) <= PERMITIDAS)
                for conexion in estricto.conexiones:
                    with self.assertRaises(sqlite3.ProgrammingError):
                        conexion.execute("SELECT 1")

        referencia_interfaz = escenarios[-1][0]
        ventana = _ventana_falsa()
        reloj, llamadas_reloj = _reloj(referencia_interfaz)
        estricto_interfaz = Estricto(ruta, "ro")
        snapshot_antes_interfaz = _snapshot(ruta)
        estados_boton = []
        with patch.object(servicios_mod, "datetime", reloj), \
                patch.object(servicio_mod, "conectar", estricto_interfaz):
            ventana.cargar_servicios()
            for id_servicio in range(1, 6):
                ventana.obtener_id_seleccionado.return_value = id_servicio
                ventana.cargar_seleccion_en_formulario()
                estados_boton.append(
                    ventana.boton_renovar.configuracion["state"]
                )

        filas_ui = {
            valores[0]: valores
            for valores in (
                datos["values"] for datos in ventana.tabla.filas.values()
            )
        }
        self.assertEqual(
            {id_: (fila[6], fila[7], fila[8]) for id_, fila in filas_ui.items()},
            {
                1: ("Si", "Vencido", "Si"),
                2: ("No", "Finalizado", "Si"),
                3: ("Si", "Activo", "Si"),
                4: ("Si", "Activo", "Si"),
                5: ("Si", "Vencido", "Si"),
            },
        )
        self.assertEqual(
            estados_boton,
            ["normal", "disabled", "normal", "normal", "normal"],
        )
        self.assertEqual(len(llamadas_reloj), 6)
        self.assertEqual(_snapshot(ruta), snapshot_antes_interfaz)
        self.assertEqual(estricto_interfaz.commits, 0)
        self.assertTrue(set(estricto_interfaz.acciones) <= PERMITIDAS)
        for conexion in estricto_interfaz.conexiones:
            with self.assertRaises(sqlite3.ProgrammingError):
                conexion.execute("SELECT 1")

    def test_limites_temporales_y_retroceso_no_dependen_de_estado_persistido(self):
        with closing(sqlite3.connect(self.ruta)) as conexion:
            conexion.execute(
                "INSERT INTO servicios(cliente_id, concepto, importe, fecha_inicio, fecha_fin, "
                "renovable, estado_periodo) VALUES (1, 'Fin ano', 1, '2024-01-01', "
                "'2024-12-31', 1, 'Manual')"
            )
            conexion.execute(
                "INSERT INTO servicios(cliente_id, concepto, importe, fecha_inicio, fecha_fin, "
                "renovable, estado_periodo) VALUES (1, 'Fin mes', 1, '2025-01-01', "
                "'2025-03-31', 1, 'Manual')"
            )
            conexion.commit()

        with patch.object(servicio_mod, "conectar", Estricto(self.ruta, "ro")):
            estados = []
            for referencia in (
                datetime(2024, 12, 31, 23, 59),
                datetime(2025, 1, 1, 0, 0),
                datetime(2025, 3, 31, 23, 59),
                datetime(2025, 4, 1, 0, 0),
                datetime(2025, 1, 1, 0, 0),
            ):
                filas = ServicioService.listar_solo_lectura(1, referencia)
                por_concepto = {fila[2]: fila[12] for fila in filas}
                estados.append((por_concepto["Fin ano"], por_concepto["Fin mes"]))

        self.assertEqual(
            estados,
            [
                ("Activo", "Activo"),
                ("Vencido", "Activo"),
                ("Vencido", "Activo"),
                ("Vencido", "Vencido"),
                ("Vencido", "Activo"),
            ],
        )

    def test_lectura_real_en_interfaz_es_ro_y_preserva_huella_datos_y_secuencias(self):
        ventana = _ventana_falsa()
        clock, llamadas = _reloj(REFERENCIA)
        before_snapshot = _snapshot(self.ruta)
        before_hash = _hash_archivo(self.ruta)
        before_huella, before_connection = _huella(self.ruta)
        self.assertTrue(before_huella.confiable, before_huella.razones)
        strict = Estricto(self.ruta, "ro")

        with patch.object(servicios_mod, "datetime", clock), \
                patch.object(servicio_mod, "conectar", strict), \
                patch.object(ServicioService, "actualizar_estados_periodo") as legacy_recalc, \
                patch.object(ServicioService, "recalcular_estados") as recalc:
            ventana.cargar_servicios()
            ventana.obtener_id_seleccionado.return_value = 1
            ventana.cargar_seleccion_en_formulario()

        after_huella, after_connection = _huella(self.ruta)
        after_snapshot = _snapshot(self.ruta)
        self.assertEqual(len(llamadas), 2)
        self.assertEqual(before_snapshot, after_snapshot)
        self.assertEqual(before_hash, _hash_archivo(self.ruta))
        self.assertTrue(after_huella.confiable, after_huella.razones)
        self.assertEqual(before_huella.huella, after_huella.huella)
        self.assertEqual(strict.commits, 0)
        self.assertTrue(set(strict.acciones) <= PERMITIDAS)
        legacy_recalc.assert_not_called()
        recalc.assert_not_called()
        for conexion in strict.conexiones:
            with self.assertRaises(sqlite3.ProgrammingError):
                conexion.execute("SELECT 1")
        for conexion in (before_connection, after_connection):
            with self.assertRaises(sqlite3.ProgrammingError):
                conexion.execute("SELECT 1")

    def test_autorizador_deniega_control_negativo_de_escritura(self):
        antes = _hash_archivo(self.ruta)
        strict = Estricto(self.ruta, "rw")
        conexion = strict()
        with self.assertRaises(sqlite3.DatabaseError):
            conexion.execute("UPDATE servicios SET estado_periodo='Prohibido' WHERE id=1")
        conexion.close()
        self.assertIn(sqlite3.SQLITE_UPDATE, strict.acciones)
        self.assertEqual(_hash_archivo(self.ruta), antes)

    def test_bloqueos_del_coordinador_no_cambian_al_consultar(self):
        for registrar in ("_registrar_incertidumbre", "_registrar_bloqueo_recursos"):
            with self.subTest(registrar=registrar):
                coordinador = ActualizadorEstadosServicios(
                    "ficticio", proveedor_fecha=lambda: REFERENCIA.date(), recalcular=Mock()
                )
                getattr(coordinador, registrar)(
                    REFERENCIA.date(), RuntimeError("error ficticio")
                )
                antes = (
                    coordinador.ultima_fecha_confirmada,
                    coordinador.fecha_vigente,
                    coordinador.incertidumbre,
                    coordinador.bloqueo_recursos,
                    coordinador.ultimo_resultado,
                )
                with patch.object(servicio_mod, "conectar", Estricto(self.ruta, "ro")):
                    ServicioService.listar_solo_lectura(1, REFERENCIA)
                    ServicioService.total_cliente(1, REFERENCIA)
                despues = (
                    coordinador.ultima_fecha_confirmada,
                    coordinador.fecha_vigente,
                    coordinador.incertidumbre,
                    coordinador.bloqueo_recursos,
                    coordinador.ultimo_resultado,
                )
                self.assertEqual(despues, antes)
                coordinador._recalcular.assert_not_called()


class ConexionRegistrada(sqlite3.Connection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.acciones = []
        self.commits = 0
        self.set_authorizer(self._autorizar)

    def _autorizar(self, accion, arg1, arg2, base, origen):
        self.acciones.append(accion)
        return sqlite3.SQLITE_OK

    def commit(self):
        self.commits += 1
        super().commit()


class ConectorRegistrado:
    def __init__(self, ruta):
        self.ruta = ruta
        self.conexiones = []

    def __call__(self):
        conexion = sqlite3.connect(self.ruta, factory=ConexionRegistrada)
        self.conexiones.append(conexion)
        return conexion


class OperacionesComercialesTest(BaseSQLiteServiciosTest):
    def _ejecutar_operacion_y_recarga(self, operacion, renovable_guardado=1):
        ventana = _ventana_falsa()
        connector = ConectorRegistrado(self.ruta)
        with closing(sqlite3.connect(self.ruta)) as conexion:
            conexion.execute(
                "INSERT INTO servicios(cliente_id, concepto, descripcion, cantidad, importe, descuento, "
                "activo, fecha_inicio, fecha_fin, renovable, estado_periodo) "
                "VALUES (1, 'Base', 'Original', 1, 25, 0, 1, '2020-01-01', '2020-02-01', 1, 'Manual')"
            )
            conexion.execute(
                "INSERT INTO servicios(cliente_id, concepto, descripcion, cantidad, importe, descuento, "
                "activo, fecha_inicio, fecha_fin, renovable, estado_periodo) "
                "VALUES (2, 'Otro', 'Intacto', 1, 500, 0, 1, '2020-01-01', '2030-01-01', 1, 'Manual')"
            )
            conexion.commit()
        with closing(sqlite3.connect(self.ruta)) as conexion:
            filas_antes = tuple(conexion.execute("SELECT * FROM servicios ORDER BY id").fetchall())
            otro_antes = conexion.execute(
                "SELECT * FROM servicios WHERE cliente_id=2"
            ).fetchone()

        if operacion == "guardar":
            ventana.obtener_servicio_formulario = Mock(return_value=Servicio(
                cliente_id=1, concepto="Guardado expirado", descripcion="Nuevo",
                cantidad=1, importe=12, descuento=2, activo=1,
                fecha_inicio="2020-01-01", fecha_fin="2020-02-01",
                renovable=renovable_guardado,
            ))
        else:
            ventana.obtener_id_seleccionado.return_value = 1
            ventana.obtener_servicio_formulario = Mock(return_value=Servicio(
                id=1, cliente_id=1, concepto="Modificado", descripcion="Editado",
                cantidad=2, importe=20, descuento=5, activo=1,
                fecha_inicio="2020-01-01", fecha_fin="2020-02-01", renovable=1,
            ))
        if operacion == "eliminar":
            ventana.tabla.filas["seleccion"] = {
                "values": (1, "Base", "1.00", "$ 25,00", "01/01/2020", "01/02/2020", "Si", "Vencido", "Si"),
                "tags": (),
            }
            ventana.tabla.seleccion = ["seleccion"]

        with patch.object(servicio_mod, "conectar", connector), \
                patch.object(ServicioService, "actualizar_estados_periodo",
                             side_effect=AssertionError("consulta disparo recalculo")), \
                patch.object(ServicioService, "recalcular_estados",
                             side_effect=AssertionError("consulta disparo recalculo")), \
                patch.object(servicios_mod.messagebox, "showinfo"), \
                patch.object(servicios_mod.messagebox, "showwarning"), \
                patch.object(servicios_mod.messagebox, "showerror"), \
                patch.object(servicios_mod.messagebox, "askyesno", return_value=True):
            if operacion == "guardar":
                ventana.guardar_servicio()
            elif operacion == "modificar":
                ventana.modificar_servicio()
            elif operacion == "renovar":
                ventana.renovar_periodo()
            else:
                ventana.eliminar_servicio_seleccionado()

        self.assertEqual(sum(conexion.commits for conexion in connector.conexiones), 1)
        self.assertGreaterEqual(len(connector.conexiones), 2)
        self.assertFalse(any(
            accion in ESCRITURAS
            for conexion in connector.conexiones[1:]
            for accion in conexion.acciones
        ))
        with closing(sqlite3.connect(self.ruta)) as conexion:
            filas_despues = tuple(conexion.execute("SELECT * FROM servicios ORDER BY id").fetchall())
            otro_despues = conexion.execute(
                "SELECT * FROM servicios WHERE cliente_id=2"
            ).fetchone()
        self.assertEqual(otro_despues, otro_antes)
        if operacion == "guardar":
            self.assertEqual(filas_despues[:-1], filas_antes)
        elif operacion == "eliminar":
            self.assertEqual(filas_despues, tuple(fila for fila in filas_antes if fila[0] != 1))
        else:
            self.assertEqual(
                tuple(fila for fila in filas_despues if fila[0] != 1),
                tuple(fila for fila in filas_antes if fila[0] != 1),
            )
        for conexion in connector.conexiones:
            with self.assertRaises(sqlite3.ProgrammingError):
                conexion.execute("SELECT 1")
        return ventana, connector

    def test_guardar_expirado_conserva_persistencia_y_proyecta_estado(self):
        ventana, connector = self._ejecutar_operacion_y_recarga("guardar")
        with closing(sqlite3.connect(self.ruta)) as conexion:
            persistido = conexion.execute(
                "SELECT estado_periodo, renovable, fecha_fin FROM servicios "
                "WHERE concepto='Guardado expirado'"
            ).fetchone()
        self.assertEqual(persistido, ("Vencido", 1, "2020-02-01"))
        fila = next(
            datos["values"] for datos in ventana.tabla.filas.values()
            if datos["values"][1] == "Guardado expirado"
        )
        self.assertEqual(fila[7], "Vencido")
        self.assertEqual(fila[8], "Si")
        self.assertEqual(sum(c.commits for c in connector.conexiones), 1)

        self.ruta.unlink()
        _crear_base(self.ruta, filas=False)
        ventana, connector = self._ejecutar_operacion_y_recarga("guardar", renovable_guardado=0)
        with closing(sqlite3.connect(self.ruta)) as conexion:
            persistido = conexion.execute(
                "SELECT estado_periodo, renovable FROM servicios WHERE concepto='Guardado expirado'"
            ).fetchone()
        self.assertEqual(persistido, ("Finalizado", 0))
        fila = next(
            datos["values"] for datos in ventana.tabla.filas.values()
            if datos["values"][1] == "Guardado expirado"
        )
        self.assertEqual(fila[7], "Finalizado")
        self.assertEqual(fila[6], "No")
        self.assertEqual(fila[8], "Si")
        self.assertEqual(sum(c.commits for c in connector.conexiones), 1)

    def test_modificar_renovar_y_eliminar_conservan_escrituras_y_recargan(self):
        ventana, connector = self._ejecutar_operacion_y_recarga("modificar")
        with closing(sqlite3.connect(self.ruta)) as conexion:
            self.assertEqual(
                conexion.execute("SELECT concepto, descripcion FROM servicios WHERE id=1").fetchone(),
                ("Modificado", "Editado"),
            )
        self.assertTrue(any("Modificado" == row["values"][1] for row in ventana.tabla.filas.values()))
        self.assertEqual(sum(c.commits for c in connector.conexiones), 1)

        ventana, connector = self._ejecutar_operacion_y_recarga("renovar")
        with closing(sqlite3.connect(self.ruta)) as conexion:
            self.assertEqual(
                conexion.execute(
                    "SELECT COUNT(*) FROM servicio_renovaciones WHERE servicio_id=1"
                ).fetchone()[0],
                1,
            )
            self.assertGreater(
                conexion.execute("SELECT COUNT(*) FROM servicios WHERE id=1").fetchone()[0],
                0,
            )
        self.assertEqual(sum(c.commits for c in connector.conexiones), 1)
        self.assertTrue(any(row["values"][0] == 1 for row in ventana.tabla.filas.values()))

        self.ruta.unlink()
        _crear_base(self.ruta, filas=False)
        ventana, connector = self._ejecutar_operacion_y_recarga("eliminar")
        with closing(sqlite3.connect(self.ruta)) as conexion:
            self.assertIsNone(conexion.execute("SELECT id FROM servicios WHERE id=1").fetchone())
        self.assertEqual(sum(c.commits for c in connector.conexiones), 1)


if __name__ == "__main__":
    unittest.main()
