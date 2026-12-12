"""Cierre mensual: consulta temporalmente coherente y sin recálculo persistente."""

import ast
import hashlib
import inspect
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import services.cierre_mensual_service as cierre_mod
import services.resumen_service as resumen_mod
import services.servicio_service as servicio_mod
import views.cierre_mensual as vista_cierre_mod
from services.actualizacion_estados_servicios import (
    ActualizadorEstadosServicios,
    EstadoActualizacion,
)
from services.cierre_mensual_service import CierreMensualService
from services.servicio_service import ServicioService
from services.sqlite_huella_estructural import calcular_huella_estructural_sqlite


RAIZ = Path(__file__).resolve().parents[1]
REFERENCIA = date(2025, 3, 15)
ESQUEMA = """
CREATE TABLE clientes(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    codigo TEXT,
    razon_social TEXT,
    nombre TEXT NOT NULL DEFAULT '',
    nombre_comercial TEXT,
    responsable TEXT,
    direccion TEXT,
    localidad TEXT,
    telefono TEXT,
    whatsapp TEXT,
    email TEXT,
    cuit TEXT,
    iva TEXT,
    vencimiento INTEGER,
    estado TEXT,
    observaciones TEXT,
    fecha_alta TEXT,
    fecha_modificacion TEXT,
    monotributo_facturacion TEXT DEFAULT 'No aplica',
    modalidad_comprobante TEXT DEFAULT 'No aplica',
    emisor_habitual TEXT
);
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
CREATE TABLE resumenes(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    numero INTEGER NOT NULL UNIQUE,
    cliente_id INTEGER NOT NULL,
    emisor_fiscal_id INTEGER,
    fecha TEXT NOT NULL,
    fecha_vencimiento TEXT NOT NULL,
    tipo_factura TEXT,
    punto_venta TEXT,
    total REAL NOT NULL DEFAULT 0,
    saldo REAL NOT NULL DEFAULT 0,
    estado TEXT NOT NULL DEFAULT 'Pendiente',
    estado_facturacion TEXT NOT NULL DEFAULT 'Pendiente',
    fecha_facturacion TEXT,
    cae TEXT,
    vencimiento_cae TEXT,
    numero_factura TEXT,
    pdf_path TEXT,
    fecha_creacion TEXT,
    FOREIGN KEY(cliente_id) REFERENCES clientes(id)
);
CREATE TABLE resumen_conceptos(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    resumen_id INTEGER NOT NULL,
    servicio_id INTEGER,
    concepto TEXT NOT NULL,
    descripcion TEXT,
    cantidad REAL NOT NULL DEFAULT 1,
    importe REAL NOT NULL DEFAULT 0,
    descuento REAL NOT NULL DEFAULT 0,
    total REAL NOT NULL DEFAULT 0,
    fecha_inicio TEXT,
    fecha_fin TEXT,
    FOREIGN KEY(resumen_id) REFERENCES resumenes(id) ON DELETE CASCADE,
    FOREIGN KEY(servicio_id) REFERENCES servicios(id)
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
CREATE INDEX idx_resumen_conceptos_periodo
ON resumen_conceptos(servicio_id, fecha_inicio, fecha_fin);
"""

ESCRITURAS_SQLITE = {
    sqlite3.SQLITE_INSERT,
    sqlite3.SQLITE_UPDATE,
    sqlite3.SQLITE_DELETE,
    sqlite3.SQLITE_CREATE_TABLE,
    sqlite3.SQLITE_DROP_TABLE,
    sqlite3.SQLITE_CREATE_INDEX,
    sqlite3.SQLITE_DROP_INDEX,
}


class ConexionInstrumentada(sqlite3.Connection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.cerrada = False
        self.commits = 0
        self.rollbacks = 0
        self.cambios_al_cierre = None

    def commit(self):
        self.commits += 1
        return super().commit()

    def rollback(self):
        self.rollbacks += 1
        return super().rollback()

    def close(self):
        self.cambios_al_cierre = self.total_changes
        self.cerrada = True
        return super().close()


def _crear_db(ruta):
    conn = sqlite3.connect(ruta)
    try:
        conn.executescript(ESQUEMA)
        conn.commit()
    finally:
        conn.close()


def _cliente(conn, cliente_id, nombre):
    conn.execute(
        "INSERT INTO clientes(id, codigo, razon_social, nombre) VALUES(?,?,?,?)",
        (cliente_id, f"C{cliente_id}", nombre, nombre),
    )


def _servicio(
    conn,
    servicio_id,
    *,
    cliente_id=1,
    concepto=None,
    inicio="2025-01-01",
    fin="2025-03-15",
    activo=1,
    renovable=1,
    cantidad=1,
    importe=10,
    descuento=0,
    estado="Activo",
):
    conn.execute(
        """
        INSERT INTO servicios(
            id, cliente_id, concepto, cantidad, importe, descuento, activo,
            fecha_inicio, fecha_fin, renovable, estado_periodo
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            servicio_id,
            cliente_id,
            concepto or f"Servicio {servicio_id}",
            cantidad,
            importe,
            descuento,
            activo,
            inicio,
            fin,
            renovable,
            estado,
        ),
    )


def _analizador(fecha):
    servicio = object.__new__(CierreMensualService)
    servicio.fecha = fecha
    return servicio


def _conectar(ruta, *, modo="rw", factory=ConexionInstrumentada, autorizador=None):
    uri = Path(ruta).resolve().as_uri() + f"?mode={modo}"
    conn = sqlite3.connect(uri, uri=True, factory=factory)
    if autorizador is not None:
        conn.set_authorizer(autorizador)
    return conn


def _snapshot(ruta):
    conn = sqlite3.connect(ruta)
    try:
        tablas = [
            fila[0]
            for fila in conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        resultado = {}
        for tabla in tablas:
            columnas = [
                fila[1] for fila in conn.execute(f'PRAGMA table_info("{tabla}")')
            ]
            seleccion = ", ".join(
                parte
                for columna in columnas
                for parte in (f'"{columna}"', f'typeof("{columna}")')
            )
            resultado[tabla] = conn.execute(
                f'SELECT {seleccion} FROM "{tabla}" ORDER BY rowid'
            ).fetchall()
        resultado["sqlite_sequence"] = conn.execute(
            "SELECT name, seq FROM sqlite_sequence ORDER BY name"
        ).fetchall()
        return resultado
    finally:
        conn.close()


def _huella(ruta):
    conn = _conectar(ruta, modo="ro", factory=sqlite3.Connection)
    try:
        return calcular_huella_estructural_sqlite(conn)
    finally:
        conn.close()


def _contar(ruta, tabla):
    conn = sqlite3.connect(ruta)
    try:
        return conn.execute(f'SELECT COUNT(*) FROM "{tabla}"').fetchone()[0]
    finally:
        conn.close()


class BaseFicticiaTest(unittest.TestCase):
    def setUp(self):
        directorio = tempfile.TemporaryDirectory(prefix="cierre_solo_lectura_")
        self.addCleanup(directorio.cleanup)
        self.directorio = Path(directorio.name)

    def crear_db(self, nombre="ficticia.db"):
        ruta = self.directorio / nombre
        _crear_db(ruta)
        return ruta

    def poblar_clientes(self, ruta):
        conn = sqlite3.connect(ruta)
        try:
            _cliente(conn, 1, "Zulu")
            _cliente(conn, 2, "Alfa")
            conn.commit()
        finally:
            conn.close()


class EquivalenciaComercialTest(BaseFicticiaTest):
    def _poblar_equivalencia(self, ruta):
        self.poblar_clientes(ruta)
        conn = sqlite3.connect(ruta)
        try:
            _servicio(
                conn, 6, cliente_id=1, concepto="Vencido renovable",
                inicio="2025-01-01", fin="2025-03-13", renovable=1,
                cantidad=1, importe=2, descuento=0, estado="Cancelado",
            )
            _servicio(
                conn, 1, cliente_id=1, concepto="Vencido no renovable",
                inicio=None, fin="2025-03-14", renovable=0,
                cantidad=2, importe=10, descuento=3, estado="Manual",
            )
            _servicio(
                conn, 2, cliente_id=2, concepto="Cantidad nula",
                inicio="", fin="2025-03-15", renovable=None,
                cantidad=None, importe=5, descuento=None, estado="Vencido",
            )
            _servicio(
                conn, 13, cliente_id=2, concepto="Descuento nulo",
                inicio="inicio-malformado", fin="2025-03-15", renovable=1,
                cantidad=2, importe=10, descuento=None, estado="Finalizado",
            )
            _servicio(
                conn, 3, cliente_id=2, concepto="B",
                inicio="2025-04-15", fin="2025-03-22", renovable=2,
                cantidad=1, importe=9.5, descuento=1, estado="Finalizado",
            )
            _servicio(
                conn, 4, cliente_id=2, concepto="A",
                inicio="2025-03-30", fin="2025-03-22", renovable=-1,
                cantidad=1, importe=4, descuento=0, estado="Cancelado",
            )
            _servicio(conn, 5, fin="2025-03-23")
            _servicio(conn, 7, fin="2025-03-15", activo=0)
            _servicio(conn, 8, fin="2025-03-15", activo=2)
            _servicio(conn, 9, fin="2025-03-15", activo=-1)
            _servicio(conn, 10, fin=None)
            _servicio(conn, 11, fin="zzzz-invalid")
            conn.commit()
        finally:
            conn.close()

    def test_equivalencia_legacy_y_expectativas_independientes(self):
        anterior = self.crear_db("anterior.db")
        nuevo = self.crear_db("nuevo.db")
        self._poblar_equivalencia(anterior)
        self._poblar_equivalencia(nuevo)

        with patch.object(
            servicio_mod, "conectar",
            side_effect=lambda: _conectar(anterior),
        ):
            ServicioService.actualizar_estados_periodo(REFERENCIA)
        with patch.object(
            cierre_mod, "conectar",
            side_effect=lambda: _conectar(nuevo, modo="ro"),
        ), patch.object(
            ServicioService, "actualizar_estados_periodo",
            side_effect=AssertionError("No debe recalcular estados"),
        ) as recalculo_legacy, patch.object(
            ServicioService, "recalcular_estados",
            side_effect=AssertionError("No debe invocar el coordinador"),
        ) as recalculo_coordinado, patch.object(
            ServicioService, "listar",
            side_effect=AssertionError("No debe consultar la API legacy"),
        ), patch.object(
            ServicioService, "obtener",
            side_effect=AssertionError("No debe consultar la API legacy"),
        ):
            resultado_nuevo = _analizador(REFERENCIA).analizar_servicios()
        with patch.object(
            cierre_mod, "conectar",
            side_effect=lambda: _conectar(anterior, modo="ro"),
        ):
            resultado_anterior = _analizador(REFERENCIA).analizar_servicios()

        self.assertEqual(resultado_nuevo, resultado_anterior)
        self.assertEqual(
            set(resultado_nuevo),
            {"vencidos", "hoy", "proximos"},
        )
        self.assertEqual(
            [[item["id"] for item in resultado_nuevo[grupo]]
             for grupo in ("vencidos", "hoy", "proximos")],
            [[6, 1], [2, 13], [4, 3]],
        )
        self.assertEqual(
            [(item["cliente"], item["concepto"], item["importe"], item["renovable"])
             for grupo in resultado_nuevo.values() for item in grupo],
            [
                ("Zulu", "Vencido renovable", 2.0, True),
                ("Zulu", "Vencido no renovable", 17.0, False),
                ("Alfa", "Cantidad nula", 0.0, True),
                ("Alfa", "Descuento nulo", 20.0, True),
                ("Alfa", "A", 4.0, True),
                ("Alfa", "B", 8.5, True),
            ],
        )
        for grupo in resultado_nuevo.values():
            for item in grupo:
                self.assertEqual(
                    set(item),
                    {"id", "cliente", "concepto", "fecha_inicio", "fecha_fin",
                     "renovable", "importe"},
                )
                self.assertIs(type(item["id"]), int)
                self.assertIs(type(item["renovable"]), bool)
                self.assertIs(type(item["importe"]), float)
        self.assertTrue(all(not api.called for api in (recalculo_legacy, recalculo_coordinado)))

        self.assertEqual(
            ServicioService.listar.__name__,
            "listar",
        )
        self.assertEqual(
            ServicioService.obtener.__name__,
            "obtener",
        )

    def test_sin_servicios_devuelve_los_tres_grupos_vacios(self):
        ruta = self.crear_db()
        with patch.object(
            cierre_mod, "conectar",
            side_effect=lambda: _conectar(ruta, modo="ro"),
        ):
            resultado = _analizador(REFERENCIA).analizar_servicios()
        self.assertEqual(
            resultado,
            {"vencidos": [], "hoy": [], "proximos": []},
        )


class ReferenciaTemporalTest(BaseFicticiaTest):
    def test_referencias_actuales_historicas_futuras_y_limites_de_calendario(self):
        referencias = (
            date(2025, 3, 31),
            date(2025, 12, 31),
            date(2023, 2, 28),
            date(2024, 2, 29),
            date(2030, 1, 1),
            date(2020, 1, 1),
        )
        for indice, referencia in enumerate(referencias):
            with self.subTest(referencia=referencia):
                ruta = self.crear_db(f"fechas_{indice}.db")
                self.poblar_clientes(ruta)
                conn = sqlite3.connect(ruta)
                try:
                    for servicio_id, fin in enumerate(
                        (
                            referencia - timedelta(days=1),
                            referencia,
                            referencia + timedelta(days=7),
                            referencia + timedelta(days=8),
                        ),
                        1,
                    ):
                        _servicio(
                            conn,
                            servicio_id,
                            inicio="inicio-no-validado",
                            fin=fin.isoformat(),
                        )
                    conn.commit()
                finally:
                    conn.close()
                with patch.object(
                    cierre_mod, "conectar",
                    side_effect=lambda r=ruta: _conectar(r, modo="ro"),
                ):
                    resultado = _analizador(referencia).analizar_servicios()
                self.assertEqual(
                    [[item["id"] for item in resultado[g]]
                     for g in ("vencidos", "hoy", "proximos")],
                    [[1], [2], [3]],
                )

    def test_referencias_sucesivas_usan_las_mismas_filas_y_no_escriben(self):
        ruta = self.crear_db()
        self.poblar_clientes(ruta)
        conn = sqlite3.connect(ruta)
        try:
            _servicio(
                conn, 1, fin="2025-03-14", estado="Manual"
            )
            _servicio(
                conn, 2, fin="2025-03-15", estado="Finalizado"
            )
            _servicio(
                conn, 3, fin="2025-03-22", estado="Activo"
            )
            _servicio(
                conn, 4, fin="2025-03-23", estado="Vencido"
            )
            conn.commit()
        finally:
            conn.close()

        antes = _snapshot(ruta)
        acciones_escritura = []
        conexiones = []

        def autorizar(accion, arg1, arg2, base, origen):
            if accion in ESCRITURAS_SQLITE:
                acciones_escritura.append((accion, arg1, arg2))
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        referencias = (
            (REFERENCIA, [[1], [2], [3]]),
            (REFERENCIA + timedelta(days=1), [[1, 2], [], [3, 4]]),
            (REFERENCIA + timedelta(days=2), [[1, 2], [], [3, 4]]),
            (REFERENCIA - timedelta(days=1), [[], [1], [2]]),
            (REFERENCIA, [[1], [2], [3]]),
        )

        def conectar():
            conn = _conectar(
                ruta, modo="ro", autorizador=autorizar
            )
            conexiones.append(conn)
            return conn

        resultados = []
        with patch.object(cierre_mod, "conectar", side_effect=conectar), \
             patch.object(
                 ServicioService, "actualizar_estados_periodo",
                 side_effect=AssertionError("no debe recalcular"),
             ) as recalculo_legacy, patch.object(
                 ServicioService, "recalcular_estados",
                 side_effect=AssertionError("no debe usar el coordinador"),
             ) as recalculo_coordinado:
            for referencia, grupos_esperados in referencias:
                resultado = _analizador(referencia).analizar_servicios()
                resultados.append(resultado)
                self.assertEqual(
                    [[item["id"] for item in resultado[grupo]]
                     for grupo in ("vencidos", "hoy", "proximos")],
                    grupos_esperados,
                )

        self.assertEqual(resultados[-1], resultados[0])
        self.assertEqual(len(conexiones), len(referencias))
        self.assertTrue(all(conexion.cerrada for conexion in conexiones))
        self.assertTrue(all(conexion.commits == 0 for conexion in conexiones))
        self.assertTrue(all(conexion.rollbacks == 0 for conexion in conexiones))
        self.assertTrue(
            all(conexion.cambios_al_cierre == 0 for conexion in conexiones)
        )
        self.assertEqual(acciones_escritura, [])
        recalculo_legacy.assert_not_called()
        recalculo_coordinado.assert_not_called()
        self.assertEqual(_snapshot(ruta), antes)

    def test_constructor_captura_referencia_y_analisis_no_vuelve_a_leer_reloj(self):
        fecha_capturada = date(2026, 12, 12)

        class FechaFija(date):
            @classmethod
            def today(cls):
                return cls(2026, 12, 12)

        class RelojProhibido(date):
            @classmethod
            def today(cls):
                raise AssertionError("analizar_servicios no debe consultar el reloj")

        with patch.object(cierre_mod, "CIERRES_DIR", self.directorio / "cierres"), \
             patch.object(cierre_mod, "date", FechaFija):
            servicio_actual = CierreMensualService()
            servicio_historico = CierreMensualService(date(1999, 12, 31))
            servicio_futuro = CierreMensualService(date(2035, 1, 1))
        self.assertEqual(servicio_actual.fecha, fecha_capturada)
        self.assertEqual(servicio_actual.periodo, "2026-12")
        self.assertEqual(servicio_historico.fecha, date(1999, 12, 31))
        self.assertEqual(servicio_futuro.fecha, date(2035, 1, 1))
        self.assertTrue(servicio_actual.carpeta.exists())

        ruta = self.crear_db()
        self.poblar_clientes(ruta)
        conn = sqlite3.connect(ruta)
        try:
            _servicio(conn, 1, fin="2026-12-12")
            conn.commit()
        finally:
            conn.close()
        with patch.object(cierre_mod, "date", RelojProhibido), patch.object(
            cierre_mod, "conectar",
            side_effect=lambda: _conectar(ruta, modo="ro"),
        ):
            resultado = servicio_actual.analizar_servicios()
        self.assertEqual(servicio_actual.fecha, fecha_capturada)
        self.assertEqual([item["id"] for item in resultado["hoy"]], [1])


class DatosAnomalosTest(BaseFicticiaTest):
    def test_fechas_finales_nulas_vacias_y_malformadas_conservan_reglas(self):
        casos = (
            (None, []),
            ("zzzz-malformada", []),
            ("", "error"),
            ("2025-03-1x", "error"),
        )
        for indice, (fecha_fin, esperado) in enumerate(casos):
            with self.subTest(fecha_fin=fecha_fin):
                ruta = self.crear_db(f"fin_{indice}.db")
                self.poblar_clientes(ruta)
                conn = sqlite3.connect(ruta)
                try:
                    _servicio(conn, 1, fin=fecha_fin)
                    conn.commit()
                finally:
                    conn.close()
                conexiones = []

                def conectar():
                    conn = _conectar(ruta, modo="ro")
                    conexiones.append(conn)
                    return conn

                with patch.object(cierre_mod, "conectar", side_effect=conectar):
                    if esperado == "error":
                        with self.assertRaises(ValueError):
                            _analizador(REFERENCIA).analizar_servicios()
                    else:
                        self.assertEqual(
                            _analizador(REFERENCIA).analizar_servicios(),
                            {"vencidos": [], "hoy": [], "proximos": []},
                        )
                self.assertEqual(len(conexiones), 1)
                self.assertTrue(conexiones[0].cerrada)

    def test_esquema_impide_importe_null(self):
        ruta = self.crear_db()
        self.poblar_clientes(ruta)
        conn = sqlite3.connect(ruta)
        try:
            importe = next(
                columna
                for columna in conn.execute("PRAGMA table_info(servicios)")
                if columna[1] == "importe"
            )
            self.assertEqual(importe[2], "REAL")
            self.assertEqual(importe[3], 1)
            with self.assertRaises(sqlite3.IntegrityError):
                _servicio(conn, 1, importe=None)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM servicios").fetchone()[0],
                0,
            )
        finally:
            conn.close()


class SoloLecturaEIntegridadTest(BaseFicticiaTest):
    def test_mode_ro_autorizador_huella_datos_y_control_negativo(self):
        ruta = self.crear_db()
        self.poblar_clientes(ruta)
        conn = sqlite3.connect(ruta)
        try:
            _servicio(conn, 1, estado="Manual")
            _servicio(conn, 2, fin="2025-03-22", estado="Vencido")
            conn.commit()
        finally:
            conn.close()

        antes = _snapshot(ruta)
        sha_antes = hashlib.sha256(ruta.read_bytes()).hexdigest()
        huella_antes = _huella(ruta)
        self.assertTrue(huella_antes.confiable, huella_antes.razones)
        self.assertIsNotNone(huella_antes.huella)
        acciones = []
        conexiones = []

        def autorizar(accion, arg1, arg2, base, origen):
            if accion in ESCRITURAS_SQLITE:
                acciones.append((accion, arg1, arg2))
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        def conectar_ro():
            conexion = _conectar(
                ruta, modo="ro", autorizador=autorizar
            )
            conexiones.append(conexion)
            return conexion

        with patch.object(cierre_mod, "conectar", side_effect=conectar_ro), \
             patch.object(
                 ServicioService, "actualizar_estados_periodo",
                 side_effect=AssertionError("recálculo legacy no permitido"),
             ) as legacy, patch.object(
                 ServicioService, "recalcular_estados",
                 side_effect=AssertionError("recálculo coordinado no permitido"),
             ) as coordinado:
            resultado = _analizador(REFERENCIA).analizar_servicios()
        self.assertEqual([item["id"] for item in resultado["hoy"]], [1])
        self.assertEqual(acciones, [])
        self.assertEqual((legacy.call_count, coordinado.call_count), (0, 0))
        self.assertEqual(len(conexiones), 1)
        self.assertTrue(conexiones[0].cerrada)
        self.assertEqual(conexiones[0].commits, 0)
        self.assertEqual(conexiones[0].cambios_al_cierre, 0)
        self.assertEqual(_snapshot(ruta), antes)
        self.assertEqual(hashlib.sha256(ruta.read_bytes()).hexdigest(), sha_antes)
        huella_despues = _huella(ruta)
        self.assertTrue(huella_despues.confiable, huella_despues.razones)
        self.assertEqual(huella_despues.huella, huella_antes.huella)

        control = _conectar(ruta, autorizador=autorizar)
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                control.execute(
                    "UPDATE servicios SET estado_periodo='Bloqueado' WHERE id=1"
                )
            self.assertTrue(
                any(
                    accion == sqlite3.SQLITE_UPDATE and tabla == "servicios"
                    for accion, tabla, _ in acciones
                )
            )
        finally:
            control.close()
        self.assertEqual(_snapshot(ruta), antes)

    def test_cierre_de_conexion_en_error_y_se_preserva_la_excepcion_original(self):
        ruta = self.crear_db()
        self.poblar_clientes(ruta)
        conn = sqlite3.connect(ruta)
        try:
            _servicio(conn, 1)
            conn.commit()
        finally:
            conn.close()

        error_original = LookupError("fallo de lectura inyectado")
        error_cierre = RuntimeError("fallo de cierre inyectado")

        class CursorConFallo(sqlite3.Cursor):
            def fetchall(self):
                raise error_original

        class ConexionConFalloLectura(ConexionInstrumentada):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.intentos_cierre = 0

            def cursor(self, factory=None):
                return super().cursor(factory=CursorConFallo)

            def close(self):
                self.intentos_cierre += 1
                super().close()
                raise error_cierre

        conexiones = []

        def conectar():
            conn = _conectar(
                ruta, modo="ro", factory=ConexionConFalloLectura
            )
            conexiones.append(conn)
            return conn

        with patch.object(cierre_mod, "conectar", side_effect=conectar):
            with self.assertRaises(LookupError) as capturada:
                _analizador(REFERENCIA).analizar_servicios()
        self.assertIs(capturada.exception, error_original)
        self.assertTrue(conexiones[0].cerrada)
        self.assertEqual(conexiones[0].intentos_cierre, 1)
        self.assertTrue(
            any(
                "fallo de cierre inyectado" in nota
                and "no puede afirmarse que los recursos SQLite hayan sido liberados"
                in nota
                for nota in capturada.exception.__notes__)
        )

    def test_fallo_al_crear_cursor_cierra_y_preserva_el_error(self):
        ruta = self.crear_db()
        self.poblar_clientes(ruta)
        conn = sqlite3.connect(ruta)
        try:
            _servicio(conn, 1)
            conn.commit()
        finally:
            conn.close()

        error_original = LookupError("fallo de cursor inyectado")
        acciones_sql = []

        def autorizar(accion, arg1, arg2, base, origen):
            acciones_sql.append(accion)
            return sqlite3.SQLITE_OK

        class ConexionConFalloCursor(ConexionInstrumentada):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.intentos_cursor = 0
                self.intentos_cierre = 0

            def cursor(self, factory=None):
                self.intentos_cursor += 1
                raise error_original

            def close(self):
                self.intentos_cierre += 1
                return super().close()

        conexiones = []

        def conectar():
            conn = _conectar(
                ruta, modo="ro", factory=ConexionConFalloCursor,
                autorizador=autorizar,
            )
            conexiones.append(conn)
            return conn

        with patch.object(cierre_mod, "conectar", side_effect=conectar), \
             patch.object(
                 ServicioService, "actualizar_estados_periodo",
                 side_effect=AssertionError("no debe usar recálculo legacy"),
             ) as legacy, patch.object(
                 ServicioService, "recalcular_estados",
                 side_effect=AssertionError("no debe usar el coordinador"),
             ) as coordinado, patch.object(
                 ServicioService, "listar",
                 side_effect=AssertionError("no debe consultar la API legacy"),
             ) as listar, patch.object(
                 ServicioService, "obtener",
                 side_effect=AssertionError("no debe consultar la API legacy"),
             ) as obtener:
            with self.assertRaises(LookupError) as capturada:
                _analizador(REFERENCIA).analizar_servicios()

        self.assertIs(capturada.exception, error_original)
        self.assertEqual(len(conexiones), 1)
        self.assertEqual(conexiones[0].intentos_cursor, 1)
        self.assertEqual(conexiones[0].intentos_cierre, 1)
        self.assertTrue(conexiones[0].cerrada)
        self.assertEqual(conexiones[0].commits, 0)
        self.assertEqual(conexiones[0].rollbacks, 0)
        self.assertEqual(conexiones[0].cambios_al_cierre, 0)
        self.assertEqual(acciones_sql, [])
        for api in (legacy, coordinado, listar, obtener):
            api.assert_not_called()

    def test_fallo_de_cierre_tras_consulta_exitosa_se_propaga_sin_reintento(self):
        ruta = self.crear_db()
        self.poblar_clientes(ruta)
        conn = sqlite3.connect(ruta)
        try:
            _servicio(conn, 1)
            conn.commit()
        finally:
            conn.close()

        error_cierre = RuntimeError("fallo de cierre tras consulta exitosa")
        lecturas = []

        class CursorInstrumentado(sqlite3.Cursor):
            def fetchall(self):
                filas = super().fetchall()
                lecturas.append(filas)
                return filas

        class ConexionConFalloCierre(ConexionInstrumentada):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.intentos_cierre = 0

            def cursor(self, factory=None):
                return super().cursor(factory=CursorInstrumentado)

            def close(self):
                self.intentos_cierre += 1
                super().close()
                raise error_cierre

        conexiones = []

        def conectar():
            conn = _conectar(
                ruta, modo="ro", factory=ConexionConFalloCierre
            )
            conexiones.append(conn)
            return conn

        sin_resultado = object()
        resultado = sin_resultado
        with patch.object(cierre_mod, "conectar", side_effect=conectar):
            with self.assertRaises(RuntimeError) as capturada:
                resultado = _analizador(REFERENCIA).analizar_servicios()

        self.assertIs(capturada.exception, error_cierre)
        self.assertIs(resultado, sin_resultado)
        self.assertEqual(len(lecturas), 1)
        self.assertEqual(len(lecturas[0]), 1)
        self.assertEqual(len(conexiones), 1)
        self.assertEqual(conexiones[0].intentos_cierre, 1)
        self.assertTrue(conexiones[0].cerrada)
        self.assertEqual(conexiones[0].commits, 0)
        self.assertEqual(conexiones[0].rollbacks, 0)
        self.assertEqual(conexiones[0].cambios_al_cierre, 0)

    def test_error_sql_y_parseo_cierran_la_conexion_sin_fallback(self):
        ruta = self.crear_db()
        self.poblar_clientes(ruta)
        conn = sqlite3.connect(ruta)
        try:
            _servicio(conn, 1)
            conn.commit()
        finally:
            conn.close()

        conexiones = []

        def denegar_lectura(accion, arg1, arg2, base, origen):
            if accion == sqlite3.SQLITE_READ and arg1 == "servicios":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        def conectar_error_sql():
            conn = _conectar(ruta, modo="ro", autorizador=denegar_lectura)
            conexiones.append(conn)
            return conn

        with patch.object(cierre_mod, "conectar", side_effect=conectar_error_sql), \
             patch.object(
                 ServicioService, "actualizar_estados_periodo",
                 side_effect=AssertionError("no usar fallback legacy"),
             ) as recalculo:
            with self.assertRaises(sqlite3.DatabaseError):
                _analizador(REFERENCIA).analizar_servicios()
        self.assertTrue(conexiones[-1].cerrada)
        recalculo.assert_not_called()

        conn = sqlite3.connect(ruta)
        try:
            conn.execute("UPDATE servicios SET fecha_fin='' WHERE id=1")
            conn.commit()
        finally:
            conn.close()
        conexiones.clear()

        def conectar_parseo():
            conn = _conectar(ruta, modo="ro")
            conexiones.append(conn)
            return conn

        with patch.object(cierre_mod, "conectar", side_effect=conectar_parseo):
            with self.assertRaises(ValueError):
                _analizador(REFERENCIA).analizar_servicios()
        self.assertTrue(conexiones[-1].cerrada)

    def test_inventario_estatico_y_contratos_legacy(self):
        ruta = RAIZ / "services" / "cierre_mensual_service.py"
        arbol = ast.parse(ruta.read_text(encoding="utf-8"))
        clase = next(n for n in arbol.body if isinstance(n, ast.ClassDef)
                     and n.name == "CierreMensualService")
        metodos = {n.name: n for n in clase.body if isinstance(n, ast.FunctionDef)}
        analizar = metodos["analizar_servicios"]
        llamadas = [
            ast.unparse(n.func)
            for n in ast.walk(analizar)
            if isinstance(n, ast.Call)
        ]
        prohibidas = (
            "ServicioService.actualizar_estados_periodo",
            "ServicioService.recalcular_estados",
            "ServicioService.listar",
            "ServicioService.obtener",
        )
        for llamada in prohibidas:
            self.assertNotIn(llamada, llamadas)
        self.assertNotIn("estado_periodo", ast.get_source_segment(
            ruta.read_text(encoding="utf-8"), analizar
        ))
        self.assertIn("ServicioService.renovar_periodos",
                      [llamada for llamada in (
                          ast.unparse(n.func) for n in ast.walk(metodos["renovar_servicios"])
                          if isinstance(n, ast.Call)
                      )])

        disparadores = set()
        for carpeta in ("services", "views"):
            for archivo in sorted((RAIZ / carpeta).glob("*.py")):
                modulo = ast.parse(archivo.read_text(encoding="utf-8"))
                for funcion in ast.walk(modulo):
                    if isinstance(funcion, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        for llamada in ast.walk(funcion):
                            if not isinstance(llamada, ast.Call):
                                continue
                            nombre = (
                                llamada.func.attr
                                if isinstance(llamada.func, ast.Attribute)
                                else getattr(llamada.func, "id", None)
                            )
                            if nombre == "actualizar_estados_periodo":
                                disparadores.add((archivo.name, funcion.name))
        self.assertEqual(
            disparadores,
            {("servicio_service.py", "listar"),
             ("servicio_service.py", "obtener")},
        )
        self.assertEqual(
            list(inspect.signature(ServicioService.actualizar_estados_periodo).parameters),
            ["fecha_referencia"],
        )
        self.assertEqual(
            list(inspect.signature(ServicioService.recalcular_estados).parameters),
            ["fecha", "conexion"],
        )
        self.assertEqual(
            list(inspect.signature(ServicioService.listar).parameters),
            ["cliente_id"],
        )
        self.assertEqual(
            list(inspect.signature(ServicioService.obtener).parameters),
            ["id_servicio"],
        )
        self.assertTrue(
            {"guardar", "actualizar", "renovar_periodos", "eliminar"}
            <= set(
                n.name for n in ast.walk(
                    ast.parse((RAIZ / "services" / "servicio_service.py")
                              .read_text(encoding="utf-8"))
                )
                if isinstance(n, ast.FunctionDef)
            )
        )

    def test_analisis_independiente_de_bloqueos_del_coordinador(self):
        ruta = self.crear_db()
        self.poblar_clientes(ruta)
        conn = sqlite3.connect(ruta)
        try:
            _servicio(conn, 1)
            conn.commit()
        finally:
            conn.close()

        recalcular = Mock(side_effect=AssertionError("no debe recalcular"))
        coordinador = ActualizadorEstadosServicios(
            "ficticia", recalcular=recalcular
        )
        bloqueo_incierto = SimpleNamespace(
            fecha=REFERENCIA, error=RuntimeError("commit incierto ficticio")
        )
        bloqueo_recursos = SimpleNamespace(
            fecha=REFERENCIA, error=RuntimeError("recurso retenido ficticio")
        )
        coordinador._incertidumbre = bloqueo_incierto
        self.assertEqual(
            coordinador.actualizar_si_corresponde().estado,
            EstadoActualizacion.BLOQUEADA_INCIERTA,
        )
        coordinador._incertidumbre = None
        coordinador._bloqueo_recursos = bloqueo_recursos
        self.assertEqual(
            coordinador.actualizar_si_corresponde().estado,
            EstadoActualizacion.BLOQUEADA_RECURSOS,
        )

        with patch.object(
            cierre_mod, "conectar",
            side_effect=lambda: _conectar(ruta, modo="ro"),
        ):
            resultado = _analizador(REFERENCIA).analizar_servicios()
        self.assertEqual([item["id"] for item in resultado["hoy"]], [1])
        recalcular.assert_not_called()


class InterfazConDoblesTest(BaseFicticiaTest):
    class Widget:
        def __init__(self, *args, **kwargs):
            self.filas = []
            self.callbacks = {}

        def grid(self, *args, **kwargs):
            return None

        def grid_rowconfigure(self, *args, **kwargs):
            return None

        def grid_columnconfigure(self, *args, **kwargs):
            return None

        def heading(self, *args, **kwargs):
            return None

        def column(self, *args, **kwargs):
            return None

        def insert(self, *args, **kwargs):
            self.filas.append(kwargs.get("values"))
            return f"fila-{len(self.filas)}"

        def configure(self, *args, **kwargs):
            self.callbacks.update(kwargs)

        def yview(self, *args, **kwargs):
            return None

        def set(self, *args, **kwargs):
            return None

    def test_apertura_y_analisis_con_dobles_sin_iniciar_tk(self):
        item = {
            "id": 1,
            "cliente": "Cliente ficticio",
            "concepto": "Servicio",
            "fecha_inicio": "2025-01-01",
            "fecha_fin": "2025-03-15",
            "renovable": True,
            "importe": 10.0,
        }
        servicio = Mock()
        servicio.analizar_servicios.return_value = {
            "vencidos": [item],
            "hoy": [],
            "proximos": [],
        }
        callbacks = []
        base = vista_cierre_mod.ctk.CTkFrame

        def crear_base(frame):
            frame.contenido = self.Widget()

        frame = vista_cierre_mod.CierreMensualFrame.__new__(
            vista_cierre_mod.CierreMensualFrame
        )
        with patch.object(base, "__init__", return_value=None), \
             patch.object(vista_cierre_mod, "CierreMensualService",
                          return_value=servicio), \
             patch.object(vista_cierre_mod.CierreMensualFrame,
                          "_crear_base", crear_base), \
             patch.object(vista_cierre_mod.CierreMensualFrame,
                          "_preparar_paso", lambda *args: None), \
             patch.object(
                 vista_cierre_mod.CierreMensualFrame,
                 "_boton_continuar",
                 lambda self, callback, *args: callbacks.append(callback),
             ), patch.object(vista_cierre_mod.ctk, "CTkFrame", self.Widget), \
             patch.object(vista_cierre_mod.ctk, "CTkLabel", self.Widget), \
             patch.object(vista_cierre_mod.ttk, "Treeview", self.Widget), \
             patch.object(vista_cierre_mod.ttk, "Scrollbar", self.Widget):
            vista_cierre_mod.CierreMensualFrame.__init__(frame, None)

        servicio.analizar_servicios.assert_called_once_with()
        self.assertEqual(frame.paso, 1)
        self.assertEqual(len(callbacks), 1)
        self.assertEqual(callbacks[0].__name__, "mostrar_paso_2")

    def test_secuencia_de_pasos_y_callbacks_sigue_presente(self):
        ruta = RAIZ / "views" / "cierre_mensual.py"
        arbol = ast.parse(ruta.read_text(encoding="utf-8"))
        clase = next(n for n in arbol.body if isinstance(n, ast.ClassDef)
                     and n.name == "CierreMensualFrame")
        metodos = {n.name: n for n in clase.body if isinstance(n, ast.FunctionDef)}
        esperados = {
            "__init__": ("mostrar_paso_1",),
            "mostrar_paso_1": ("analizar_servicios", "mostrar_paso_2"),
            "mostrar_paso_2": ("clientes_pendientes", "mostrar_paso_3"),
            "mostrar_paso_3": ("generar_resumenes",),
            "generar_resumenes": ("mostrar_paso_4",),
            "mostrar_paso_4": ("mostrar_paso_5",),
            "mostrar_paso_5": ("procesar_renovacion",),
            "procesar_renovacion": ("renovar_servicios", "mostrar_paso_6"),
            "mostrar_paso_6": ("crear_backup", "mostrar_paso_7"),
            "mostrar_paso_7": ("exportar_informes", "volver_inicio"),
        }
        for metodo, referencias in esperados.items():
            atributos = {
                nodo.attr for nodo in ast.walk(metodos[metodo])
                if isinstance(nodo, ast.Attribute)
            }
            nombres = {
                nodo.id for nodo in ast.walk(metodos[metodo])
                if isinstance(nodo, ast.Name)
            }
            for referencia in referencias:
                self.assertTrue(
                    referencia in atributos or referencia in nombres,
                    f"{metodo} ya no referencia {referencia}",
                )

    def test_flujo_real_de_pasos_y_callbacks_con_servicio_y_widgets_dobles(self):
        referencia = date(2025, 3, 15)
        item = {
            "id": 1,
            "cliente": "Cliente ficticio",
            "concepto": "Servicio ficticio",
            "fecha_inicio": "2025-03-01",
            "fecha_fin": "2025-03-15",
            "renovable": True,
            "importe": 10.0,
        }
        pendiente = {
            "cliente_id": 7,
            "cliente": "Cliente ficticio",
            "servicios": [{"concepto": "Servicio ficticio"}],
            "fecha_inicio": "2025-03-01",
            "fecha_fin": "2025-03-31",
            "total": 10.0,
        }

        class Widget:
            botones = []

            def __init__(self, *args, **kwargs):
                self.opciones = dict(kwargs)
                self.filas = {}
                self.enlaces = {}
                self.seleccion = ()
                if kwargs.get("command") is not None:
                    self.botones.append(self)

            def grid(self, *args, **kwargs):
                return None

            def pack(self, *args, **kwargs):
                return None

            def place(self, *args, **kwargs):
                return None

            def grid_rowconfigure(self, *args, **kwargs):
                return None

            def grid_columnconfigure(self, *args, **kwargs):
                return None

            def grid_propagate(self, *args, **kwargs):
                return None

            def heading(self, *args, **kwargs):
                return None

            def column(self, *args, **kwargs):
                return None

            def insert(self, parent, index, iid=None, values=None, **kwargs):
                iid = iid or f"fila-{len(self.filas) + 1}"
                self.filas[iid] = list(values or ())
                return iid

            def configure(self, **kwargs):
                self.opciones.update(kwargs)

            def bind(self, evento, callback):
                self.enlaces[evento] = callback

            def selection(self):
                return self.seleccion

            def get_children(self):
                return tuple(self.filas)

            def item(self, iid, opcion=None, **kwargs):
                if "values" in kwargs:
                    self.filas[iid] = list(kwargs["values"])
                if opcion == "values":
                    return self.filas[iid]
                return {"values": self.filas.get(iid, [])}

            def yview(self, *args, **kwargs):
                return None

            def set(self, *args, **kwargs):
                return None

            def winfo_children(self):
                return []

            def grid_slaves(self, *args, **kwargs):
                return []

            def destroy(self):
                return None

        class ServicioDoble:
            def __init__(self):
                self.fecha = referencia
                self.periodo = referencia.strftime("%Y-%m")
                self.errores = []
                self.llamadas = []

            def _registrar(self, nombre, *argumentos):
                self.llamadas.append((nombre, self.fecha, argumentos))

            def analizar_servicios(self):
                self._registrar("analizar_servicios")
                return {"vencidos": [item], "hoy": [], "proximos": []}

            def clientes_pendientes(self):
                self._registrar("clientes_pendientes")
                return [pendiente]

            def generar_resumenes(self, cliente_ids):
                self._registrar("generar_resumenes", cliente_ids)
                return {
                    "generados": 1,
                    "omitidos": 0,
                    "importe_total": 10.0,
                    "errores": [],
                }

            def renovar_servicios(self, renovar):
                self._registrar("renovar_servicios", renovar)
                renovados = [{"servicio_id": 1}] if renovar else []
                return {
                    "renovados": renovados,
                    "omitidos": 0,
                    "errores": [],
                }

            def crear_backup(self):
                self._registrar("crear_backup")
                return "backup-ficticio"

            def exportar_informes(self):
                self._registrar("exportar_informes")
                return {"pdf": "informe-ficticio.pdf", "excel": "informe-ficticio.xlsx"}

        preparar_original = vista_cierre_mod.CierreMensualFrame._preparar_paso

        for renovar in (True, False):
            with self.subTest(renovar=renovar):
                Widget.botones.clear()
                servicio = ServicioDoble()
                pasos = []
                panel = SimpleNamespace(mostrar_inicio=Mock())

                def preparar(frame, numero, titulo, detalle):
                    pasos.append(numero)
                    preparar_original(frame, numero, titulo, detalle)

                frame = vista_cierre_mod.CierreMensualFrame.__new__(
                    vista_cierre_mod.CierreMensualFrame
                )

                def pulsar(texto):
                    boton = next(
                        boton for boton in reversed(Widget.botones)
                        if boton.opciones.get("text") == texto
                    )
                    boton.opciones["command"]()

                with patch.object(vista_cierre_mod.ctk.CTkFrame, "__init__",
                                  return_value=None), \
                     patch.object(vista_cierre_mod, "CierreMensualService",
                                  return_value=servicio) as crear_servicio, \
                     patch.object(vista_cierre_mod.CierreMensualFrame,
                                  "_preparar_paso", preparar), \
                     patch.object(vista_cierre_mod.CierreMensualFrame,
                                  "update_idletasks", lambda self: None), \
                     patch.object(vista_cierre_mod.CierreMensualFrame,
                                  "winfo_toplevel", lambda self: panel), \
                     patch.object(vista_cierre_mod.CierreMensualFrame,
                                  "grid", lambda *args, **kwargs: None), \
                     patch.object(vista_cierre_mod.CierreMensualFrame,
                                  "grid_rowconfigure",
                                  lambda *args, **kwargs: None), \
                     patch.object(vista_cierre_mod.CierreMensualFrame,
                                  "grid_columnconfigure",
                                  lambda *args, **kwargs: None), \
                     patch.object(vista_cierre_mod.ctk, "CTkFrame", Widget), \
                     patch.object(vista_cierre_mod.ctk, "CTkLabel", Widget), \
                     patch.object(vista_cierre_mod.ctk, "CTkButton", Widget), \
                     patch.object(vista_cierre_mod.ttk, "Treeview", Widget), \
                     patch.object(vista_cierre_mod.ttk, "Scrollbar", Widget), \
                     patch.object(
                         ServicioService, "actualizar_estados_periodo",
                         side_effect=AssertionError("la interfaz no debe recalcular"),
                     ) as legacy, patch.object(
                         ServicioService, "recalcular_estados",
                         side_effect=AssertionError("la interfaz no debe usar el coordinador"),
                     ) as coordinado, \
                     patch.object(vista_cierre_mod.messagebox, "showinfo") as info, \
                     patch.object(vista_cierre_mod.messagebox, "showerror") as error:
                    vista_cierre_mod.CierreMensualFrame.__init__(frame, None)
                    crear_servicio.assert_called_once_with()
                    self.assertEqual(pasos, [1])
                    self.assertEqual(frame.paso, 1)
                    pulsar("Continuar")
                    self.assertEqual(frame.paso, 2)

                    pulsar("☐ Ninguno")
                    self.assertEqual(frame.seleccionados, set())
                    pulsar("☑ Todos")
                    self.assertEqual(frame.seleccionados, {7})
                    frame.tabla_pendientes.seleccion = ("7",)
                    frame.tabla_pendientes.enlaces["<Double-1>"](None)
                    self.assertEqual(frame.seleccionados, set())
                    pulsar("☑ Todos")
                    self.assertEqual(frame.seleccionados, {7})

                    pulsar("Continuar")
                    self.assertEqual(frame.paso, 3)
                    pulsar("Generar todos los resúmenes PDF")
                    self.assertEqual(frame.paso, 4)
                    pulsar("Continuar")
                    self.assertEqual(frame.paso, 5)
                    pulsar("Sí, renovar" if renovar else "No renovar")
                    self.assertEqual(frame.paso, 6)
                    pulsar("Exportar informes")
                    self.assertEqual(frame.paso, 7)
                    pulsar("Volver al Panel de Control")

                self.assertEqual(pasos, [1, 2, 3, 4, 5, 6, 7])
                self.assertEqual(
                    [nombre for nombre, _, _ in servicio.llamadas],
                    [
                        "analizar_servicios",
                        "clientes_pendientes",
                        "generar_resumenes",
                        "renovar_servicios",
                        "crear_backup",
                        "exportar_informes",
                    ],
                )
                self.assertTrue(
                    all(fecha is referencia
                        for _, fecha, _ in servicio.llamadas)
                )
                self.assertEqual(
                    servicio.llamadas[2][2],
                    ([7],),
                )
                self.assertEqual(servicio.llamadas[3][2], (renovar,))
                self.assertEqual(info.call_count, 2 if renovar else 1)
                self.assertEqual(error.call_count, 0)
                legacy.assert_not_called()
                coordinado.assert_not_called()
                if renovar:
                    info.assert_any_call(
                        "Renovaciones",
                        "Renovados: 1\nOmitidos: 0\nErrores: 0",
                        parent=frame,
                    )
                else:
                    self.assertFalse(
                        any(call.args[0] == "Renovaciones"
                            for call in info.call_args_list)
                    )
                panel.mostrar_inicio.assert_called_once_with()


class OperacionesComercialesFicticiasTest(BaseFicticiaTest):
    def crear_db_comercial(self, nombre="comercial.db", referencia=REFERENCIA):
        ruta = self.crear_db(nombre)
        conn = sqlite3.connect(ruta)
        try:
            _cliente(conn, 1, "Cliente comercial")
            conn.execute(
                "UPDATE clientes SET modalidad_comprobante='No aplica', "
                "monotributo_facturacion='No aplica' WHERE id=1"
            )
            _servicio(
                conn, 1, inicio="2025-02-15",
                fin=(referencia - timedelta(days=1)).isoformat(),
                cantidad=2, importe=10, descuento=1,
            )
            conn.commit()
        finally:
            conn.close()
        return ruta

    def _servicio_cierre(self, fecha):
        servicio = _analizador(fecha)
        servicio.periodo = fecha.strftime("%Y-%m")
        servicio.errores = []
        servicio.resumenes_generados = []
        servicio.renovaciones = []
        servicio.backup_path = None
        return servicio

    def _parchear_conexiones(self, ruta, *, autorizador=None):
        conexiones = []
        def conectar():
            conn = _conectar(ruta, autorizador=autorizador)
            conexiones.append(conn)
            return conn
        parches = (
            patch.object(cierre_mod, "conectar", side_effect=conectar),
            patch.object(resumen_mod, "conectar", side_effect=conectar),
            patch.object(servicio_mod, "conectar", side_effect=conectar),
        )
        return conexiones, parches

    def test_resumen_real_fecha_referencia_y_deduplicacion_ordinaria(self):
        ruta = self.crear_db_comercial()
        servicio = self._servicio_cierre(REFERENCIA)
        servicios_antes = _snapshot(ruta)["servicios"]
        conexiones, parches = self._parchear_conexiones(ruta)
        listar_original = resumen_mod.ResumenService.listar_pendientes
        generar_original = resumen_mod.ResumenService.generar_pendiente_cliente
        listar = Mock(wraps=listar_original)
        generar = Mock(wraps=generar_original)
        with parches[0], parches[1], parches[2], patch.object(
            cierre_mod.ResumenPDF, "generar",
            return_value=str(self.directorio / "pdf-falso.pdf"),
        ) as pdf, patch.object(
            resumen_mod.ResumenService, "listar_pendientes", listar
        ), patch.object(
            resumen_mod.ResumenService, "generar_pendiente_cliente", generar
        ):
            pendientes = servicio.clientes_pendientes()
            generado = servicio.generar_resumenes([1])
            repetido = servicio.generar_resumenes([1])
        listar.assert_called_once_with(REFERENCIA)
        self.assertEqual(
            generar.call_args_list,
            [call(1, fecha=REFERENCIA), call(1, fecha=REFERENCIA)],
        )
        self.assertEqual([p["cliente_id"] for p in pendientes], [1])
        self.assertEqual(pendientes[0]["total"], 19.0)
        self.assertEqual(generado["generados"], 1)
        self.assertEqual(generado["importe_total"], 19.0)
        self.assertEqual(repetido["omitidos"], 1)
        self.assertEqual(pdf.call_count, 1)
        self.assertFalse((self.directorio / "pdf-falso.pdf").exists())
        conn = sqlite3.connect(ruta)
        try:
            resumen = conn.execute(
                "SELECT fecha, total FROM resumenes"
            ).fetchone()
            concepto = conn.execute(
                "SELECT fecha_inicio, fecha_fin, total FROM resumen_conceptos"
            ).fetchone()
            self.assertEqual(conn.execute(
                "SELECT fecha_inicio, fecha_fin FROM servicios WHERE id=1"
            ).fetchone(), ("2025-02-15", "2025-03-14"))
        finally:
            conn.close()
        self.assertEqual(resumen, (REFERENCIA.isoformat(), 19.0))
        self.assertEqual(concepto, ("2025-02-15", "2025-03-14", 19.0))
        self.assertGreaterEqual(sum(c.commits for c in conexiones), 1)
        self.assertEqual(_snapshot(ruta)["servicios"], servicios_antes)

    def test_fallo_antes_del_commit_revierte_resumen_y_conceptos(self):
        ruta = self.crear_db_comercial()
        acciones = []

        def autorizar(accion, tabla, columna, base, origen):
            if accion in ESCRITURAS_SQLITE:
                acciones.append((accion, tabla, columna))
            if accion == sqlite3.SQLITE_INSERT and tabla == "resumen_conceptos":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        conexiones, parches = self._parchear_conexiones(
            ruta, autorizador=autorizar
        )
        with parches[1]:
            with self.assertRaises(sqlite3.DatabaseError):
                resumen_mod.ResumenService.generar_pendiente_cliente(
                    1, fecha=REFERENCIA
                )
        self.assertEqual(_contar(ruta, "resumenes"), 0)
        self.assertEqual(_contar(ruta, "resumen_conceptos"), 0)
        self.assertTrue(any(
            action == sqlite3.SQLITE_INSERT and table == "resumen_conceptos"
            for action, table, _ in acciones
        ))
        self.assertEqual(len(conexiones), 1)
        self.assertEqual(conexiones[0].rollbacks, 1)
        self.assertTrue(conexiones[0].cerrada)

    def test_fallo_del_pdf_limpia_generacion_ya_confirmada(self):
        ruta = self.crear_db_comercial()
        servicio = self._servicio_cierre(REFERENCIA)
        conexiones, parches = self._parchear_conexiones(ruta)
        error_pdf = RuntimeError("fallo PDF ficticio")
        with parches[0], parches[1], patch.object(
            cierre_mod.ResumenPDF, "generar", side_effect=error_pdf
        ):
            resultado = servicio.generar_resumenes([1])
        self.assertEqual(resultado["generados"], 0)
        self.assertEqual(len(resultado["errores"]), 1)
        self.assertIn("fallo PDF ficticio", resultado["errores"][0])
        self.assertEqual(_contar(ruta, "resumenes"), 0)
        self.assertEqual(_contar(ruta, "resumen_conceptos"), 0)
        self.assertGreaterEqual(sum(c.commits for c in conexiones), 2)

    def test_renovacion_legitima_sin_recalculo_y_rechazo_sin_escrituras(self):
        hoy = date.today()
        ruta = self.crear_db_comercial("renovacion.db", hoy)
        conn = sqlite3.connect(ruta)
        try:
            _servicio(
                conn, 2, inicio="2025-01-01", fin="2099-01-01",
                activo=0, renovable=1, estado="Manual",
            )
            conn.commit()
        finally:
            conn.close()

        servicio = self._servicio_cierre(hoy)
        conexiones, parches = self._parchear_conexiones(ruta)
        conn = sqlite3.connect(ruta)
        try:
            ajeno_antes = conn.execute(
                "SELECT * FROM servicios WHERE id=2"
            ).fetchone()
        finally:
            conn.close()
        with parches[0], parches[2], patch.object(
            ServicioService, "actualizar_estados_periodo",
            side_effect=AssertionError("no debe recalcular estados"),
        ) as legacy, patch.object(
            ServicioService, "recalcular_estados",
            side_effect=AssertionError("no debe usar el coordinador"),
        ) as coordinado, patch.object(
            servicio, "analizar_servicios", wraps=servicio.analizar_servicios
        ) as analisis:
            antes = _snapshot(ruta)
            resultado = servicio.renovar_servicios(True)
        legacy.assert_not_called()
        coordinado.assert_not_called()
        analisis.assert_called_once_with()
        self.assertEqual([item["servicio_id"] for item in resultado["renovados"]], [1])
        conn = sqlite3.connect(ruta)
        try:
            renovacion = conn.execute(
                "SELECT fecha_inicio_anterior, fecha_fin_anterior, "
                "fecha_inicio_nueva, fecha_fin_nueva FROM servicio_renovaciones"
            ).fetchone()
            servicio_renovado = conn.execute(
                "SELECT fecha_inicio, fecha_fin FROM servicios WHERE id=1"
            ).fetchone()
            ajeno = conn.execute(
                "SELECT * FROM servicios WHERE id=2"
            ).fetchone()
        finally:
            conn.close()
        vencimiento_anterior = (hoy - timedelta(days=1)).isoformat()
        self.assertEqual(
            renovacion[:2], ("2025-02-15", vencimiento_anterior)
        )
        self.assertEqual(servicio_renovado[0], vencimiento_anterior)
        self.assertEqual(renovacion[2:], servicio_renovado)
        self.assertEqual(ajeno, ajeno_antes)
        self.assertNotEqual(_snapshot(ruta), antes)
        self.assertEqual(_contar(ruta, "servicio_renovaciones"), 1)
        self.assertGreaterEqual(sum(c.commits for c in conexiones), 1)

        conexiones.clear()
        with patch.object(
            cierre_mod, "conectar",
            side_effect=AssertionError("rechazar renovación no consulta SQLite"),
        ), patch.object(
            ServicioService, "actualizar_estados_periodo",
            side_effect=AssertionError("rechazar renovación no recalcula"),
        ):
            sin_renovar = servicio.renovar_servicios(False)
        self.assertEqual(
            sin_renovar,
            {"renovados": [], "omitidos": 0, "errores": []},
        )

    def test_informe_conserva_el_mes_de_referencia_y_limite_exclusivo(self):
        referencia = date(2024, 12, 15)
        ruta = self.crear_db_comercial("informe.db", referencia)
        conn = sqlite3.connect(ruta)
        try:
            for numero, fecha, total in (
                (1, "2024-12-01", 10),
                (2, "2024-12-31", 20),
                (3, "2025-01-01", 30),
                (4, "2024-11-30", 40),
            ):
                conn.execute(
                    "INSERT INTO resumenes("
                    "numero, cliente_id, fecha, fecha_vencimiento, total, saldo"
                    ") VALUES(?,1,?,'2025-01-01',?,?)",
                    (numero, fecha, total, total),
                )
            conn.commit()
        finally:
            conn.close()
        servicio = self._servicio_cierre(referencia)
        conexiones, parches = self._parchear_conexiones(ruta)
        with parches[0]:
            datos = servicio._datos_informe()
        self.assertEqual(datos["filas"], [
            (1, "2024-12-01", "Cliente comercial", 10.0, 10.0, "Pendiente"),
            (2, "2024-12-31", "Cliente comercial", 20.0, 20.0, "Pendiente"),
        ])
        self.assertEqual(datos["total"], 30.0)
        self.assertEqual(datos["titulo"], "Cierre mensual 2024-12")
        self.assertEqual(len(conexiones), 1)
        self.assertTrue(conexiones[0].cerrada)


if __name__ == "__main__":
    unittest.main()
