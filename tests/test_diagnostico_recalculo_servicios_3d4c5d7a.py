"""Etapa 3D.4C.5D.7A: diagnostico del recalculo comercial de servicios (solo diagnostico).

Documenta con bases ficticias en archivos temporales el comportamiento ACTUAL, sin presentarlo
como el objetivo definitivo:

* ``crear_base()`` reescribe fechas, ``renovable`` y ``estado_periodo`` de TODOS los servicios
  usando ``date.today()``;
* ``ServicioService.listar``/``obtener``/``listar_para_renovacion`` ejecutan un UPDATE implicito
  con commit propio sobre una conexion propia;
* Dashboard y Cierre mensual tambien lo disparan; Notificaciones e Informes (filtro por estado)
  leen lo persistido.

No se modifica ningun componente existente ni se accede a bases reales.
"""

import ast
import re
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack, contextmanager
from datetime import date, datetime, time
from pathlib import Path
from unittest.mock import MagicMock, patch

import database as database_real
import services.dashboard_service as dashboard_mod
import services.notificacion_service as notificacion_mod
import services.servicio_service as servicio_mod
from services.dashboard_service import DashboardService
from services.informes_service import InformesService
from services.notificacion_service import NotificacionService
from services.servicio_service import ServicioService
from services.sqlite_huella_estructural import calcular_huella_estructural_sqlite
from tests.test_compatibilidad_esquemas_historicos_3d4c5c2 import ESQUEMAS_HISTORICOS

RAIZ = Path(__file__).resolve().parents[1]
RUTA_REAL = database_real.DB_NAME
HUELLA_ACTUAL = "650cc300b59db14e5621f922cd77a55d08739ec843729bdb61ccf6e33e4b7fa3"
D1 = date(2025, 3, 15)
D2 = date(2025, 4, 20)
COLUMNAS = (
    "id", "cliente_id", "concepto", "descripcion", "cantidad", "importe", "descuento", "activo",
    "fecha_inicio", "fecha_fin", "renovable", "estado_periodo",
)
COLUMNAS_COMERCIALES = ("fecha_inicio", "fecha_fin", "renovable", "estado_periodo")


@contextmanager
def fecha_del_sistema(hoy, *modulos):
    """Fija date.today() en los modulos indicados (solo en memoria)."""

    class FechaFija(date):
        @classmethod
        def today(cls):
            return hoy

    with ExitStack() as pila:
        for modulo in modulos or (database_real, servicio_mod):
            pila.enter_context(patch.object(modulo, "date", FechaFija))
        yield


def hoy_en(hoy):
    return fecha_del_sistema(hoy, database_real, servicio_mod, dashboard_mod, notificacion_mod)


class ConexionInstrumentada(sqlite3.Connection):
    """Registra escrituras autorizadas por SQLite y los commits (con total_changes previo)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.escrituras = set()
        self.commits = []
        self.set_authorizer(self._autorizar)

    def _autorizar(self, accion, arg1, arg2, base, origen):
        if accion == sqlite3.SQLITE_UPDATE:
            self.escrituras.add(("UPDATE", arg1, arg2))
        elif accion == sqlite3.SQLITE_INSERT:
            self.escrituras.add(("INSERT", arg1, None))
        elif accion == sqlite3.SQLITE_DELETE:
            self.escrituras.add(("DELETE", arg1, None))
        return sqlite3.SQLITE_OK

    def commit(self):
        self.commits.append(self.total_changes)
        super().commit()


ABIERTAS = []


class Instrumento:
    def __init__(self, ruta, *, solo_lectura=False, timeout=0.2):
        self.ruta, self.solo_lectura, self.timeout = ruta, solo_lectura, timeout
        self.conexiones = []

    def __call__(self):
        modo = "ro" if self.solo_lectura else "rw"
        con = sqlite3.connect(
            Path(self.ruta).resolve().as_uri() + f"?mode={modo}", uri=True,
            factory=ConexionInstrumentada, timeout=self.timeout,
        )
        self.conexiones.append(con)
        ABIERTAS.append(con)
        return con

    @property
    def escrituras(self):
        return set().union(*(c.escrituras for c in self.conexiones)) if self.conexiones else set()

    @property
    def commits(self):
        return [t for c in self.conexiones for t in c.commits]


def _abrir(ruta):
    return sqlite3.connect(ruta)


def _snapshot(ruta):
    con = _abrir(ruta)
    try:
        seleccion = ",".join(f'"{c}", typeof("{c}")' for c in COLUMNAS)
        return con.execute(f"SELECT {seleccion} FROM servicios ORDER BY id").fetchall()
    finally:
        con.close()


def _comercial(ruta):
    """id -> (fecha_inicio, fecha_fin, renovable, estado_periodo) sin tipos."""
    con = _abrir(ruta)
    try:
        return {
            f[0]: f[1:] for f in con.execute(
                "SELECT id, fecha_inicio, fecha_fin, renovable, estado_periodo FROM servicios ORDER BY id"
            )
        }
    finally:
        con.close()


def _estados(ruta):
    return {k: v[3] for k, v in _comercial(ruta).items()}


def _contexto(ruta):
    con = _abrir(ruta)
    try:
        return {
            "tablas": {t: con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for (t,) in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")},
            "secuencias": dict(con.execute("SELECT name, seq FROM sqlite_sequence")),
            "integridad": con.execute("PRAGMA integrity_check").fetchall(),
            "fk": con.execute("PRAGMA foreign_key_check").fetchall(),
            "huella": calcular_huella_estructural_sqlite(con).huella,
        }
    finally:
        con.close()


def _crear_base(ruta, hoy):
    with patch.object(database_real, "DB_NAME", ruta), fecha_del_sistema(hoy, database_real):
        database_real.crear_base()


def _servicio(con, id_, fi, ff, ren, activo=1, estado="Activo", cliente=1):
    con.execute(
        "INSERT INTO servicios(id, cliente_id, concepto, descripcion, cantidad, importe, descuento, activo,"
        " fecha_inicio, fecha_fin, renovable, estado_periodo) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (id_, cliente, f"Servicio {id_}", None, 1, 100.5, 0.5, activo, fi, ff, ren, estado),
    )


# id -> (inicio, fin, renovable, activo, estado guardado) sobre el esquema actual.
FILAS_ACTUALES = {
    1: ("2025-03-01", "2025-03-31", 1, 1, "Activo"),
    2: ("2025-01-01", "2025-02-01", 1, 1, "Activo"),
    3: ("2025-01-01", "2025-02-01", 0, 1, "Activo"),
    4: (None, None, None, 0, "Cancelado"),
    5: ("basura", "2025-03-15", 2, 1, "Activo"),
    6: ("2024-01-31", "x", 0, 1, "Activo"),
    7: ("2023-01-31", "", 1, 1, "Activo"),
    8: ("2024-12-31", None, 1, 1, "Activo"),
    9: ("2025-03-15 10:00", "2025/04/01", 1, 1, "Activo"),
}
# Resultado de crear_base() con date.today()==D1.
ESPERADO_D1 = {
    1: ("2025-03-01", "2025-03-31", 1, "Activo"),
    2: ("2025-01-01", "2025-02-01", 1, "Vencido"),
    3: ("2025-01-01", "2025-02-01", 0, "Finalizado"),
    4: ("2025-03-15", "2025-04-15", 1, "Activo"),
    5: ("2025-03-15", "2025-03-15", 1, "Activo"),
    6: ("2024-01-31", "2024-02-29", 0, "Finalizado"),
    7: ("2023-01-31", "2023-02-28", 1, "Vencido"),
    8: ("2024-12-31", "2025-01-31", 1, "Vencido"),
    9: ("2025-03-15", "2025-04-15", 1, "Activo"),
}


class BaseTemporal(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directorio = tempfile.TemporaryDirectory()
        cls.raiz = Path(cls.directorio.name)
        # Cualquier acceso accidental a DATABASE_PATH real queda desviado a un archivo inexistente.
        cls.bloqueo = patch.object(database_real, "DB_NAME", str(cls.raiz / "bloqueada.db"))
        cls.bloqueo.start()
        cls.plantilla = cls.raiz / "plantilla.db"
        cls.plantilla.touch()
        _crear_base(str(cls.plantilla), D1)
        con = _abrir(cls.plantilla)
        con.execute("INSERT INTO clientes(id, codigo, razon_social) VALUES (1, 'C1', 'Cliente Ficticio')")
        con.execute("INSERT INTO clientes(id, codigo, razon_social) VALUES (2, 'C2', 'Otro Ficticio')")
        con.commit()
        con.close()

    @classmethod
    def tearDownClass(cls):
        while ABIERTAS:
            ABIERTAS.pop().close()
        cls.bloqueo.stop()
        cls.directorio.cleanup()

    def setUp(self):
        self.assertNotEqual(str(database_real.DB_NAME), str(RUTA_REAL))
        self.ruta = str(self.raiz / f"{self.id().split('.')[-1]}.db")
        shutil.copy(self.plantilla, self.ruta)
        patcher = patch.object(database_real, "DB_NAME", self.ruta)
        patcher.start()
        self.addCleanup(patcher.stop)

    def poblar_actual(self):
        con = _abrir(self.ruta)
        for id_, (fi, ff, ren, activo, estado) in FILAS_ACTUALES.items():
            _servicio(con, id_, fi, ff, ren, activo, estado, cliente=1 if id_ % 2 else 2)
        con.execute("INSERT INTO servicios(id, cliente_id, concepto, importe) VALUES (99, 1, 'tmp', 1)")
        con.execute("DELETE FROM servicios WHERE id=99")
        con.commit()
        con.close()


class InventarioEstaticoTest(unittest.TestCase):
    def _llamadas(self, archivo, nombre_llamada):
        arbol = ast.parse((RAIZ / archivo).read_text(encoding="utf-8"))
        hallazgos = set()
        for clase_o_funcion in ast.walk(arbol):
            if isinstance(clase_o_funcion, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for nodo in ast.walk(clase_o_funcion):
                    if isinstance(nodo, ast.Call):
                        f = nodo.func
                        nombre = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)
                        if nombre == nombre_llamada:
                            hallazgos.add(clase_o_funcion.name)
        return hallazgos

    def test_unicos_disparadores_de_actualizar_estados_periodo(self):
        encontrados = set()
        for ruta in sorted((RAIZ / "services").glob("*.py")):
            for funcion in self._llamadas(f"services/{ruta.name}", "actualizar_estados_periodo"):
                encontrados.add((ruta.name, funcion))
        for ruta in sorted((RAIZ / "views").glob("*.py")):
            for funcion in self._llamadas(f"views/{ruta.name}", "actualizar_estados_periodo"):
                encontrados.add((ruta.name, funcion))
        self.assertEqual(encontrados, {
            ("servicio_service.py", "listar"),
            ("servicio_service.py", "obtener"),
            ("cierre_mensual_service.py", "analizar_servicios"),
        })

    def test_las_operaciones_de_escritura_y_totales_no_recalculan(self):
        for metodo in ("guardar", "actualizar", "eliminar", "total_cliente", "renovar_periodos", "renovar_periodo"):
            self.assertNotIn(metodo, self._llamadas("services/servicio_service.py", "actualizar_estados_periodo"))

    def test_crear_base_no_llama_a_servicio_service_y_tiene_un_solo_uso_de_la_fecha(self):
        fuente = (RAIZ / "database.py").read_text(encoding="utf-8")
        self.assertNotIn("ServicioService", fuente)
        self.assertEqual(len(re.findall(r"date\.today\(\)", fuente)), 1)
        for prohibido in ("datetime.now", "CURRENT_DATE", "CURRENT_TIMESTAMP", "date('now", "datetime('now"):
            self.assertNotIn(prohibido, fuente)

    def test_fecha_de_referencia_inyectable_solo_en_algunos_metodos(self):
        import inspect
        firmas = {
            n: list(inspect.signature(getattr(ServicioService, n)).parameters)
            for n in ("actualizar_estados_periodo", "listar", "obtener", "listar_para_renovacion", "total_cliente")
        }
        self.assertEqual(firmas["actualizar_estados_periodo"], ["fecha_referencia"])
        self.assertEqual(firmas["listar_para_renovacion"], ["fecha_referencia"])
        self.assertEqual(firmas["total_cliente"], ["cliente_id", "fecha_referencia"])
        self.assertEqual(firmas["listar"], ["cliente_id"])
        self.assertEqual(firmas["obtener"], ["id_servicio"])


class ReglasDeEstadoTest(BaseTemporal):
    """Reglas de actualizar_estados_periodo(referencia) tal como estan implementadas hoy."""

    CASOS = (
        # (fin, renovable, activo, referencia, estado esperado, descripcion)
        ("2025-03-14", 1, 1, "2025-03-15", "Vencido", "renovable vencido el dia anterior"),
        ("2025-03-14", 0, 1, "2025-03-15", "Finalizado", "no renovable finalizado"),
        ("2025-03-15", 1, 1, "2025-03-15", "Activo", "fin == hoy sigue Activo"),
        ("2025-03-15", 0, 1, "2025-03-15", "Activo", "fin == hoy no renovable sigue Activo"),
        ("2025-03-16", 1, 1, "2025-03-15", "Activo", "futuro"),
        ("2025-03-14", None, 1, "2025-03-15", "Vencido", "renovable NULL se trata como 1"),
        ("2025-03-14", 1, 0, "2025-03-15", "Vencido", "activo=0 tambien se recalcula"),
        (None, 1, 1, "2025-03-15", "Activo", "fecha_fin NULL queda Activo"),
        ("", 1, 1, "2025-03-15", "Vencido", "fecha_fin vacia (texto) compara menor: Vencido"),
        ("", 0, 1, "2025-03-15", "Finalizado", "fecha_fin vacia no renovable: Finalizado"),
        ("abc", 1, 1, "2025-03-15", "Activo", "texto invalido compara mayor que una fecha ISO"),
        ("2025/01/01", 1, 1, "2025-03-15", "Activo", "formato no ISO ('2' < '/'?) se compara como texto"),
        ("2025-02-28", 1, 1, "2025-03-01", "Vencido", "cambio de mes (anio no bisiesto)"),
        ("2024-02-29", 1, 1, "2024-02-29", "Activo", "bisiesto: vence hoy"),
        ("2024-02-29", 1, 1, "2024-03-01", "Vencido", "bisiesto: dia siguiente"),
        ("2024-12-31", 1, 1, "2025-01-01", "Vencido", "cambio de anio"),
        ("2024-12-31", 1, 1, "2024-12-31", "Activo", "ultimo dia del anio"),
    )

    def test_matriz_de_reglas(self):
        for i, (fin, ren, activo, ref, esperado, descripcion) in enumerate(self.CASOS, 1):
            with self.subTest(descripcion):
                con = _abrir(self.ruta)
                con.execute("DELETE FROM servicios")
                _servicio(con, 1, "2025-01-01", fin, ren, activo, "Manual")
                con.commit()
                con.close()
                ServicioService.actualizar_estados_periodo(ref)
                self.assertEqual(_estados(self.ruta)[1], esperado)

    def test_la_regla_es_idempotente_para_una_misma_fecha_y_acepta_texto_o_date(self):
        self.poblar_actual()
        ServicioService.actualizar_estados_periodo("2025-03-15")
        primero = _snapshot(self.ruta)
        ServicioService.actualizar_estados_periodo(date(2025, 3, 15))
        self.assertEqual(_snapshot(self.ruta), primero)

    def test_no_existen_estados_cancelado_ni_suspendido_y_los_manuales_se_sobrescriben(self):
        self.poblar_actual()
        ServicioService.actualizar_estados_periodo("2025-03-15")
        self.assertEqual(_estados(self.ruta)[4], "Activo")  # 'Cancelado' manual, fin NULL
        fuente = (RAIZ / "services" / "servicio_service.py").read_text(encoding="utf-8")
        self.assertNotRegex(fuente, r"Cancelado|Suspendido")

    def test_actualizar_estados_no_toca_fechas_renovable_ni_activo(self):
        self.poblar_actual()
        antes = _snapshot(self.ruta)
        ServicioService.actualizar_estados_periodo("2030-01-01")
        despues = _snapshot(self.ruta)
        indice = {c: i for i, c in enumerate(COLUMNAS)}
        for a, d in zip(antes, despues):
            for columna in COLUMNAS:
                if columna != "estado_periodo":
                    self.assertEqual(a[indice[columna] * 2:indice[columna] * 2 + 2],
                                     d[indice[columna] * 2:indice[columna] * 2 + 2], columna)

    def test_sumar_un_mes_bisiesto_y_cambio_de_anio(self):
        self.assertEqual(ServicioService.sumar_un_mes("2024-01-31"), date(2024, 2, 29))
        self.assertEqual(ServicioService.sumar_un_mes("2023-01-31"), date(2023, 2, 28))
        self.assertEqual(ServicioService.sumar_un_mes("2024-12-31"), date(2025, 1, 31))
        self.assertEqual(database_real.sumar_un_mes(date(2024, 1, 31)), date(2024, 2, 29))


class CrearBaseSobreEsquemaActualTest(BaseTemporal):
    def test_crear_base_reescribe_servicios_con_la_fecha_del_sistema(self):
        self.poblar_actual()
        _crear_base(self.ruta, D1)
        self.assertEqual(_comercial(self.ruta), ESPERADO_D1)
        con = _abrir(self.ruta)
        tipos = con.execute(
            "SELECT DISTINCT typeof(fecha_inicio), typeof(fecha_fin), typeof(renovable), typeof(estado_periodo)"
            " FROM servicios").fetchall()
        con.close()
        self.assertEqual(tipos, [("text", "text", "integer", "text")])

    def test_segunda_ejecucion_en_la_misma_fecha_no_cambia_nada(self):
        self.poblar_actual()
        _crear_base(self.ruta, D1)
        snap, ctx = _snapshot(self.ruta), _contexto(self.ruta)
        _crear_base(self.ruta, D1)
        self.assertEqual(_snapshot(self.ruta), snap)
        self.assertEqual(_contexto(self.ruta), ctx)
        self.assertEqual(ctx["huella"], HUELLA_ACTUAL)
        self.assertEqual(ctx["integridad"], [("ok",)])
        self.assertEqual(ctx["fk"], [])
        self.assertEqual(ctx["secuencias"]["servicios"], 99)

    def test_segunda_ejecucion_en_otra_fecha_solo_cambia_estado_periodo(self):
        self.poblar_actual()
        _crear_base(self.ruta, D1)
        antes, ctx = _comercial(self.ruta), _contexto(self.ruta)
        _crear_base(self.ruta, D2)
        despues = _comercial(self.ruta)
        for id_ in antes:
            self.assertEqual(antes[id_][:3], despues[id_][:3], id_)
        self.assertNotEqual(_estados(self.ruta), {k: v[3] for k, v in antes.items()})
        self.assertEqual(
            _estados(self.ruta),
            {1: "Vencido", 2: "Vencido", 3: "Finalizado", 4: "Vencido", 5: "Vencido",
             6: "Finalizado", 7: "Vencido", 8: "Vencido", 9: "Vencido"},
        )
        ctx2 = _contexto(self.ruta)
        self.assertEqual(ctx2, ctx)  # conteos, secuencias, integridad, fk y huella intactos

    def test_primera_normalizacion_depende_de_la_fecha_del_sistema(self):
        a, b = Path(self.ruta), Path(self.raiz / "copia_d2.db")
        self.poblar_actual()
        shutil.copy(a, b)
        _crear_base(str(a), D1)
        _crear_base(str(b), D2)
        d1, d2 = _comercial(str(a)), _comercial(str(b))
        # filas con fechas invalidas/NULL: inicio=hoy y fin=hoy+1 mes -> no reproducibles
        for id_ in (4, 5, 9):
            self.assertEqual(d1[id_][0], "2025-03-15")
            self.assertEqual(d2[id_][0], "2025-04-20")
        # filas con inicio valido y fin invalido derivan fin de inicio: reproducibles
        for id_ in (6, 7, 8):
            self.assertEqual(d1[id_][:3], d2[id_][:3])

    def test_renovable_nulo_pasa_a_1_y_valores_distintos_de_cero_a_1(self):
        self.poblar_actual()
        _crear_base(self.ruta, D1)
        comercial = _comercial(self.ruta)
        self.assertEqual(comercial[4][2], 1)  # NULL -> 1
        self.assertEqual(comercial[5][2], 1)  # 2 -> 1
        self.assertEqual(comercial[3][2], 0)

    def test_el_estado_manual_y_activo_cero_tambien_se_sobrescriben(self):
        self.poblar_actual()
        _crear_base(self.ruta, D1)
        con = _abrir(self.ruta)
        fila = con.execute("SELECT activo, estado_periodo FROM servicios WHERE id=4").fetchone()
        con.close()
        self.assertEqual(fila, (0, "Activo"))  # 'Cancelado' reemplazado, activo preservado

    def test_authorizer_muestra_updates_sobre_todas_las_filas_aunque_no_cambien_valores(self):
        self.poblar_actual()
        _crear_base(self.ruta, D1)
        estable = _snapshot(self.ruta)
        instrumento = Instrumento(self.ruta)
        with patch.object(database_real, "conectar", instrumento):
            with fecha_del_sistema(D1, database_real):
                database_real.crear_base()
        self.assertEqual(_snapshot(self.ruta), estable)  # sin modificacion efectiva
        for columna in COLUMNAS_COMERCIALES:
            self.assertIn(("UPDATE", "servicios", columna), instrumento.escrituras)  # escritura ejecutada
        self.assertTrue(instrumento.commits)  # y confirmada
        con = _abrir(self.ruta)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM servicios").fetchone()[0], len(FILAS_ACTUALES))
        con.close()

    def test_otras_escrituras_de_crear_base_sobre_servicios_no_dependen_de_la_fecha(self):
        fuente = (RAIZ / "database.py").read_text(encoding="utf-8")
        bloque = fuente[fuente.index("hoy = date.today()"):fuente.index("HISTORIAL DE RENOVACIONES")]
        self.assertEqual(len(re.findall(r"UPDATE servicios", bloque)), 1)
        self.assertNotIn("INSERT", bloque)
        self.assertNotIn("DELETE", bloque)


class CrearBaseSobreEsquemasHistoricosTest(BaseTemporal):
    NOMBRES = tuple(n for n in ESQUEMAS_HISTORICOS if ESQUEMAS_HISTORICOS[n][2] and n != "build_0_2_2_9b6a850")

    def _crear_historica(self, nombre):
        ruta = self.raiz / f"hist_{nombre}.db"
        con = sqlite3.connect(ruta)
        for _, _, _, sql in ESQUEMAS_HISTORICOS[nombre][2]:
            con.execute(sql)
        columnas = [f[1] for f in con.execute("PRAGMA table_info(servicios)")]
        con.execute("INSERT INTO clientes(id) VALUES (1)")
        filas = [
            (1, "2025-03-01", "2025-03-31", 1),
            (2, "2025-01-01", "2025-02-01", 0),
            (3, None, None, None),
        ]
        for id_, fi, ff, ren in filas:
            datos = {"id": id_, "cliente_id": 1, "concepto": f"S{id_}", "importe": 10.5}
            if "fecha_inicio" in columnas:
                datos.update(fecha_inicio=fi, fecha_fin=ff, renovable=ren, estado_periodo="Activo")
            con.execute(
                f'INSERT INTO servicios({",".join(datos)}) VALUES ({",".join("?" * len(datos))})',
                tuple(datos.values()),
            )
        con.execute("INSERT INTO servicios(id, cliente_id, concepto, importe) VALUES (99, 1, 't', 1)")
        con.execute("DELETE FROM servicios WHERE id=99")
        con.commit()
        con.close()
        return ruta, "fecha_inicio" in columnas

    def test_historicos_con_servicios_pobladas(self):
        for nombre in self.NOMBRES:
            with self.subTest(nombre):
                ruta, tiene_fechas = self._crear_historica(nombre)
                copia = self.raiz / f"hist_{nombre}_d2.db"
                shutil.copy(ruta, copia)
                _crear_base(str(ruta), D1)
                _crear_base(str(copia), D2)
                d1, d2 = _comercial(str(ruta)), _comercial(str(copia))
                self.assertEqual(sorted(d1), [1, 2, 3])
                # filas sin fechas (columnas nuevas o NULL): dependen del dia de la migracion
                self.assertEqual(d1[3][:2], ("2025-03-15", "2025-04-15"))
                self.assertEqual(d2[3][:2], ("2025-04-20", "2025-05-20"))
                self.assertEqual(d1[3][2:], (1, "Activo"))
                self.assertEqual(d2[3][2:], (1, "Activo"))
                if tiene_fechas:
                    self.assertEqual(d1[1], ("2025-03-01", "2025-03-31", 1, "Activo"))
                    self.assertEqual(d2[1], ("2025-03-01", "2025-03-31", 1, "Vencido"))
                    self.assertEqual(d1[2], ("2025-01-01", "2025-02-01", 0, "Finalizado"))
                else:
                    for resultado, hoy in ((d1, "2025-03-15"), (d2, "2025-04-20")):
                        for id_ in (1, 2):
                            self.assertEqual(resultado[id_][0], hoy)
                            self.assertEqual(resultado[id_][2], 1)
                for r in (ruta, copia):
                    ctx = _contexto(str(r))
                    self.assertEqual(ctx["integridad"], [("ok",)])
                    self.assertEqual(ctx["fk"], [])
                    self.assertEqual(ctx["secuencias"]["servicios"], 99)
                    self.assertEqual(ctx["tablas"]["servicios"], 3)
                # segunda ejecucion en la misma fecha: sin cambios
                antes = _snapshot(str(ruta))
                _crear_base(str(ruta), D1)
                self.assertEqual(_snapshot(str(ruta)), antes)

    def test_9b6a850_crea_servicios_vacia_sin_recalculo_observable(self):
        ruta = self.raiz / "hist_9b.db"
        con = sqlite3.connect(ruta)
        for _, _, _, sql in ESQUEMAS_HISTORICOS["build_0_2_2_9b6a850"][2]:
            con.execute(sql)
        con.commit()
        con.close()
        _crear_base(str(ruta), D1)
        self.assertEqual(_snapshot(str(ruta)), [])

    def test_esquema_actual_poblado_conserva_la_huella_oficial(self):
        self.poblar_actual()
        _crear_base(self.ruta, D2)
        self.assertEqual(_contexto(self.ruta)["huella"], HUELLA_ACTUAL)


class ServicioServiceEscriturasImplicitasTest(BaseTemporal):
    def setUp(self):
        super().setUp()
        self.poblar_actual()
        _crear_base(self.ruta, D1)

    def _con_hoy(self, hoy=D1):
        return fecha_del_sistema(hoy, servicio_mod)

    def test_actualizar_estados_periodo_abre_su_conexion_escribe_y_hace_commit(self):
        instrumento = Instrumento(self.ruta)
        estable = _snapshot(self.ruta)
        with patch.object(servicio_mod, "conectar", instrumento):
            ServicioService.actualizar_estados_periodo(D1)
        self.assertEqual(len(instrumento.conexiones), 1)  # conexion propia
        self.assertEqual(instrumento.escrituras, {("UPDATE", "servicios", "estado_periodo")})
        self.assertEqual(len(instrumento.commits), 1)  # commit interno
        self.assertEqual(instrumento.commits[0], len(estable))  # una escritura por fila
        self.assertEqual(_snapshot(self.ruta), estable)  # sin modificacion efectiva

    def test_listar_y_obtener_escriben_aunque_no_cambie_nada_y_listar_para_renovacion_ya_no(self):
        with self.subTest("listar_para_renovacion"):
            instrumento = Instrumento(self.ruta)
            estable = _snapshot(self.ruta)
            with patch.object(servicio_mod, "conectar", instrumento), self._con_hoy():
                ServicioService.listar_para_renovacion(D1)
            self.assertEqual(instrumento.escrituras, set())
            self.assertEqual(instrumento.commits, [])
            self.assertEqual(_snapshot(self.ruta), estable)
        for nombre, llamada in (
            ("listar", lambda: ServicioService.listar(1)),
            ("obtener", lambda: ServicioService.obtener(1)),
        ):
            with self.subTest(nombre):
                instrumento = Instrumento(self.ruta)
                estable = _snapshot(self.ruta)
                with patch.object(servicio_mod, "conectar", instrumento), self._con_hoy():
                    llamada()
                self.assertIn(("UPDATE", "servicios", "estado_periodo"), instrumento.escrituras)
                self.assertTrue(instrumento.commits)
                self.assertEqual(_snapshot(self.ruta), estable)

    def test_listar_persiste_el_cambio_de_dia_y_obtener_lee_lo_recalculado(self):
        self.assertEqual(_estados(self.ruta)[1], "Activo")
        with self._con_hoy(D2):
            filas = ServicioService.listar(1)
        estados = {f[0]: f[12] for f in filas}
        self.assertEqual(estados[1], "Vencido")
        self.assertEqual(_estados(self.ruta)[1], "Vencido")  # persistido por una lectura
        self.assertEqual(ServicioService.obtener(3)[11], "Finalizado")

    def test_lecturas_legacy_no_funcionan_en_solo_lectura_y_listar_para_renovacion_si(self):
        with patch.object(servicio_mod, "conectar", Instrumento(self.ruta, solo_lectura=True)):
            self.assertIsInstance(ServicioService.listar_para_renovacion(D1), list)
        for nombre, llamada in (
            ("listar", lambda: ServicioService.listar(1)),
            ("obtener", lambda: ServicioService.obtener(1)),
            ("actualizar_estados_periodo", lambda: ServicioService.actualizar_estados_periodo(D1)),
        ):
            with self.subTest(nombre):
                with patch.object(servicio_mod, "conectar", Instrumento(self.ruta, solo_lectura=True)):
                    with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                        llamada()
        with patch.object(servicio_mod, "conectar", Instrumento(self.ruta, solo_lectura=True)):
            self.assertIsInstance(ServicioService.total_cliente(1, D1), float)  # lectura pura

    def test_no_participa_en_transaccion_externa_y_choca_con_otro_escritor_en_delete_y_wal(self):
        for modo in ("DELETE", "WAL"):
            with self.subTest(modo):
                ruta = str(self.raiz / f"bloqueo_{modo}.db")
                shutil.copy(self.plantilla, ruta)
                con = sqlite3.connect(ruta, isolation_level=None)
                con.execute(f"PRAGMA journal_mode={modo}")
                con.execute("BEGIN IMMEDIATE")
                con.execute("INSERT INTO servicios(id, cliente_id, concepto, importe, fecha_inicio, fecha_fin)"
                            " VALUES (1, 1, 'x', 1, '2025-01-01', '2025-01-02')")
                try:
                    instrumento = Instrumento(ruta)
                    with patch.object(servicio_mod, "conectar", instrumento), self._con_hoy():
                        for llamada in (
                            lambda: ServicioService.actualizar_estados_periodo(D1),
                            lambda: ServicioService.listar(1),
                            lambda: ServicioService.obtener(1),
                        ):
                            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                                llamada()
                        # una lectura pura sigue funcionando
                        self.assertEqual(ServicioService.total_cliente(1, D1), 0)
                    self.assertTrue(all(not c.commits for c in instrumento.conexiones))
                finally:
                    con.execute("ROLLBACK")
                    con.close()
                con2 = _abrir(ruta)
                self.assertEqual(con2.execute("SELECT COUNT(*) FROM servicios").fetchone()[0], 0)
                con2.close()

    def test_guardar_actualizar_y_renovar_calculan_estado_con_la_fecha_del_sistema(self):
        from models.servicio import Servicio
        with self._con_hoy():
            nuevo = Servicio(
                cliente_id=1, concepto="Nuevo", descripcion="", cantidad=1, importe=1.0,
                descuento=0.0, activo=1, fecha_inicio="2025-01-01", fecha_fin="2025-02-01", renovable=1,
            )
            id_ = ServicioService.guardar(nuevo)
            self.assertEqual(_estados(self.ruta)[id_], "Activo")  # guardar fija 'Activo' sin evaluar
            nuevo.id = id_
            ServicioService.actualizar(nuevo)
            self.assertEqual(_estados(self.ruta)[id_], "Vencido")  # actualizar evalua con date.today()


class ConsumidoresDelEstadoTest(BaseTemporal):
    def setUp(self):
        super().setUp()
        self.poblar_actual()
        _crear_base(self.ruta, D1)
        con = _abrir(self.ruta)
        con.execute("UPDATE servicios SET estado_periodo='Activo'")  # obsoleto a proposito
        con.commit()
        con.close()

    def _informe(self, estado):
        _, filas = InformesService._servicios_vencer("2020-01-01", "2030-01-01", None, estado)
        return sorted(f[1] for f in filas)

    def test_informes_con_filtro_de_estado_proyectan_estados_sin_recalculo(self):
        from services import informes_service as informes_mod

        # Con referencia D1 (ESPERADO_D1, activos y con fecha_fin en el rango 2020-2030):
        # Vencido = renovables con fecha_fin < D1: 2 (2025-02-01), 7 (2023-02-28), 8 (2025-01-31).
        # Finalizado = no renovables con fecha_fin < D1: 3 (2025-02-01), 6 (2024-02-29).
        # Activo = fecha_fin >= D1: 1 (2025-03-31), 5 (2025-03-15, igual a la referencia), 9 (2025-04-15).
        # El 4 esta inactivo y queda fuera de todos los informes.
        esperado = {
            "Vencido": ["Servicio 2", "Servicio 7", "Servicio 8"],
            "Finalizado": ["Servicio 3", "Servicio 6"],
            "Activo": ["Servicio 1", "Servicio 5", "Servicio 9"],
        }
        antes = _snapshot(self.ruta)
        self.assertTrue(all(fila[-2] == "Activo" or fila[0] == 4 for fila in antes))  # persistido obsoleto
        with fecha_del_sistema(D1, informes_mod), \
                patch.object(ServicioService, "actualizar_estados_periodo") as actualizar, \
                patch.object(ServicioService, "recalcular_estados") as recalcular:
            proyectado = {estado: self._informe(estado) for estado in esperado}
            _, filas = InformesService._servicios_vencer("2020-01-01", "2030-01-01", None, None)
        self.assertEqual(proyectado, esperado)
        self.assertEqual({f[1]: f[6] for f in filas}["Servicio 2"], "Vencido")
        actualizar.assert_not_called()
        recalcular.assert_not_called()
        self.assertEqual(_snapshot(self.ruta), antes)  # nada persistido cambio
        # Tras un recalculo real para la misma fecha, el resultado es identico al proyectado.
        ServicioService.actualizar_estados_periodo(D1)
        with fecha_del_sistema(D1, informes_mod):
            self.assertEqual({estado: self._informe(estado) for estado in esperado}, esperado)

    def test_notificaciones_dashboard_y_renovaciones_leen_fecha_fin_no_estado_periodo(self):
        mock_backup = MagicMock()
        mock_backup.existe_backup_del_dia.return_value = True
        with hoy_en(D1), patch.object(notificacion_mod, "BackupService", mock_backup):
            NotificacionService.generar_automaticas()
            self.assertEqual(_estados(self.ruta)[2], "Activo")  # no recalcula
            renovaciones = ServicioService.listar_para_renovacion(D1)
        con = _abrir(self.ruta)
        vencidos = con.execute(
            "SELECT COUNT(*) FROM servicios WHERE activo=1 AND fecha_fin<?", (D1.isoformat(),)).fetchone()[0]
        con.close()
        self.assertGreater(vencidos, 0)
        ids = {r["id"] for r in renovaciones}
        self.assertTrue({2, 7, 8}.issubset(ids))  # vencidos renovables aparecen por fecha_fin

    def test_dashboard_obtiene_resultados_sin_recalcular_ni_modificar_estados_persistidos(self):
        mock_backup = MagicMock()
        mock_backup.existe_backup_del_dia.return_value = True
        antes = _snapshot(self.ruta)
        self.assertEqual(_estados(self.ruta)[2], "Activo")
        instante_d1 = datetime.combine(D1, time(12, 0))

        class AhoraFijo(datetime):
            # Dashboard captura datetime.now() una sola vez y lo transmite a sus dependencias.
            @classmethod
            def now(cls, tz=None):
                return instante_d1

        with hoy_en(D1), patch.object(dashboard_mod, "datetime", AhoraFijo), \
                patch.object(dashboard_mod, "BackupService", mock_backup), \
                patch.object(notificacion_mod, "BackupService", mock_backup), \
                patch.object(ServicioService, "actualizar_estados_periodo") as actualizar, \
                patch.object(ServicioService, "recalcular_estados") as recalcular:
            datos = DashboardService.obtener_indicadores()
        actualizar.assert_not_called()
        recalcular.assert_not_called()
        self.assertEqual(_snapshot(self.ruta), antes)  # estado_periodo sigue obsoleto
        self.assertEqual(_estados(self.ruta)[2], "Activo")
        con = _abrir(self.ruta)
        vencidos = con.execute(
            "SELECT COUNT(*) FROM servicios WHERE activo=1 AND fecha_fin<?", (D1.isoformat(),)).fetchone()[0]
        con.close()
        self.assertGreater(vencidos, 0)
        self.assertEqual(datos["servicios_vencidos"], vencidos)  # calculado por fecha_fin

    def test_el_recalculo_con_otra_fecha_cambia_estados_persistidos_que_leen_los_informes(self):
        ServicioService.actualizar_estados_periodo(D2)
        self.assertIn("Servicio 1", self._informe("Vencido"))


if __name__ == "__main__":
    unittest.main()
