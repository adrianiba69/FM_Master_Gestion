"""Contrato del estado inicial de servicios, probado con SQLite temporal."""

import inspect
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date
from pathlib import Path
from unittest.mock import patch

import database as database_mod
import services.servicio_service as servicio_mod
from models.servicio import Servicio
from services.actualizacion_estados_servicios import ActualizadorEstadosServicios
from services.servicio_service import ServicioService
from services.sqlite_huella_estructural import calcular_huella_estructural_sqlite

HUELLA_ESTRUCTURAL_CANONICA = "650cc300b59db14e5621f922cd77a55d08739ec843729bdb61ccf6e33e4b7fa3"


def _reloj(*referencias):
    class Reloj(date):
        llamadas = 0

        @classmethod
        def today(cls):
            indice = cls.llamadas
            cls.llamadas += 1
            referencia = referencias[min(indice, len(referencias) - 1)]
            return cls(referencia.year, referencia.month, referencia.day)

    return Reloj


class _CursorRegistrado(sqlite3.Cursor):
    def execute(self, sql, parameters=()):
        self.connection.sentencias.append(sql)
        return super().execute(sql, parameters)


class _ConexionRegistrada(sqlite3.Connection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.sentencias = []
        self.commits = 0
        self.cierres = 0

    def cursor(self, factory=_CursorRegistrado):
        return super().cursor(factory=factory)

    def commit(self):
        self.commits += 1
        return super().commit()

    def close(self):
        self.cierres += 1
        return super().close()


class EstadoInicialServiciosTest(unittest.TestCase):
    def setUp(self):
        self.temporal = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporal.cleanup)
        self.ruta = Path(self.temporal.name) / "servicios.sqlite"
        self.conexiones = []
        with closing(sqlite3.connect(self.ruta)) as conexion:
            conexion.executescript("""
                CREATE TABLE clientes(
                    id INTEGER PRIMARY KEY,
                    nombre TEXT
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
                INSERT INTO clientes(id, nombre) VALUES (1, 'Cliente ficticio');
            """)
            conexion.commit()

    def _conectar(self):
        conexion = sqlite3.connect(self.ruta, factory=_ConexionRegistrada)
        self.conexiones.append(conexion)
        return conexion

    def _conectar_solo_lectura(self):
        uri = self.ruta.resolve().as_uri() + "?mode=ro"
        return sqlite3.connect(uri, uri=True)

    def _nuevo_servicio(self, **cambios):
        datos = {
            "cliente_id": 1,
            "concepto": "Servicio nuevo",
            "descripcion": "Descripcion conservada",
            "cantidad": 1,
            "importe": 10.0,
            "descuento": 0.0,
            "activo": 1,
            "fecha_inicio": "2025-03-01",
            "fecha_fin": "2025-03-16",
            "renovable": 1,
        }
        datos.update(cambios)
        return Servicio(**datos)

    def _guardar(self, referencia, **cambios):
        servicio = self._nuevo_servicio(**cambios)
        reloj = _reloj(referencia)
        with patch.object(servicio_mod, "date", reloj), \
                patch.object(servicio_mod, "conectar", self._conectar):
            servicio_id = ServicioService.guardar(servicio)
        return servicio_id, servicio, reloj

    def _fila(self, servicio_id, columnas):
        with closing(sqlite3.connect(self.ruta)) as conexion:
            return conexion.execute(
                f"SELECT {columnas} FROM servicios WHERE id=?", (servicio_id,)
            ).fetchone()

    def _huella(self):
        with closing(sqlite3.connect(self.ruta)) as conexion:
            resultado = calcular_huella_estructural_sqlite(conexion)
        self.assertTrue(resultado.confiable, resultado.razones)
        return resultado.huella

    def test_01_alta_vencida_renovable_es_vencido(self):
        servicio_id, _, _ = self._guardar(
            date(2025, 3, 15), fecha_fin="2025-03-14", renovable=True
        )
        self.assertEqual(self._fila(servicio_id, "estado_periodo"), ("Vencido",))

    def test_02_alta_vencida_no_renovable_es_finalizado(self):
        servicio_id, _, _ = self._guardar(
            date(2025, 3, 15), fecha_fin="2025-03-14", renovable=False
        )
        self.assertEqual(self._fila(servicio_id, "estado_periodo"), ("Finalizado",))

    def test_03_fin_igual_a_referencia_es_activo(self):
        servicio_id, _, _ = self._guardar(
            date(2025, 3, 15), fecha_fin="2025-03-15"
        )
        self.assertEqual(self._fila(servicio_id, "estado_periodo"), ("Activo",))

    def test_04_fin_futuro_es_activo(self):
        servicio_id, _, _ = self._guardar(
            date(2025, 3, 15), fecha_fin="2025-03-16"
        )
        self.assertEqual(self._fila(servicio_id, "estado_periodo"), ("Activo",))

    def test_05_inicio_omitido_usa_la_referencia_capturada(self):
        servicio_id, _, reloj = self._guardar(
            date(2025, 1, 31), fecha_inicio="", fecha_fin="2025-02-28"
        )
        self.assertEqual(self._fila(servicio_id, "fecha_inicio"), ("2025-01-31",))
        self.assertEqual(reloj.llamadas, 1)

    def test_06_fin_none_se_deriva_del_inicio(self):
        servicio_id, _, _ = self._guardar(
            date(2025, 3, 15), fecha_inicio="2025-03-01", fecha_fin=None
        )
        self.assertEqual(
            self._fila(servicio_id, "fecha_fin, estado_periodo"),
            ("2025-04-01", "Activo"),
        )

    def test_07_fin_vacio_se_deriva_del_inicio(self):
        servicio_id, _, _ = self._guardar(
            date(2025, 3, 15), fecha_inicio="2025-03-01", fecha_fin=""
        )
        self.assertEqual(self._fila(servicio_id, "fecha_fin"), ("2025-04-01",))

    def test_08_fin_de_espacios_se_deriva_del_inicio(self):
        servicio_id, _, _ = self._guardar(
            date(2025, 3, 15), fecha_inicio="2025-03-01", fecha_fin="   "
        )
        self.assertEqual(self._fila(servicio_id, "fecha_fin"), ("2025-04-01",))

    def test_09_fin_derivado_en_el_pasado_es_vencido(self):
        servicio_id, _, _ = self._guardar(
            date(2025, 2, 1), fecha_inicio="2024-12-15", fecha_fin=None
        )
        self.assertEqual(
            self._fila(servicio_id, "fecha_fin, estado_periodo"),
            ("2025-01-15", "Vencido"),
        )

    def test_10_fin_derivado_igual_a_referencia_es_activo(self):
        servicio_id, _, _ = self._guardar(
            date(2025, 1, 31), fecha_inicio="2024-12-31", fecha_fin=None
        )
        self.assertEqual(
            self._fila(servicio_id, "fecha_fin, estado_periodo"),
            ("2025-01-31", "Activo"),
        )

    def test_11_fin_derivado_futuro_es_activo(self):
        servicio_id, _, _ = self._guardar(
            date(2025, 2, 1), fecha_inicio="2025-01-31", fecha_fin=None
        )
        self.assertEqual(
            self._fila(servicio_id, "fecha_fin, estado_periodo"),
            ("2025-02-28", "Activo"),
        )

    def test_12_limites_de_mes_y_cambio_de_anio(self):
        casos = (
            (date(2024, 12, 1), "2024-12-31", "2025-01-31"),
            (date(2025, 8, 1), "2025-08-31", "2025-09-30"),
        )
        for referencia, inicio, fin in casos:
            with self.subTest(inicio=inicio):
                servicio_id, _, _ = self._guardar(
                    referencia, fecha_inicio=inicio, fecha_fin=None
                )
                self.assertEqual(self._fila(servicio_id, "fecha_fin"), (fin,))

    def test_13_el_fin_derivado_respeta_el_dia_bisiesto(self):
        servicio_id, _, _ = self._guardar(
            date(2024, 2, 1), fecha_inicio="2024-01-31", fecha_fin=None
        )
        self.assertEqual(self._fila(servicio_id, "fecha_fin"), ("2024-02-29",))

    def test_14_inicio_malformado_conserva_el_error(self):
        with patch.object(servicio_mod, "conectar", self._conectar), \
                patch.object(servicio_mod, "date", _reloj(date(2025, 3, 15))):
            with self.assertRaises(ValueError):
                ServicioService.guardar(
                    self._nuevo_servicio(fecha_inicio="15/03/2025")
                )
        self.assertEqual(self.conexiones, [])

    def test_15_fin_malformado_conserva_el_error(self):
        with patch.object(servicio_mod, "conectar", self._conectar), \
                patch.object(servicio_mod, "date", _reloj(date(2025, 3, 15))):
            with self.assertRaises(ValueError):
                ServicioService.guardar(
                    self._nuevo_servicio(fecha_fin="fecha incorrecta")
                )
        self.assertEqual(self.conexiones, [])

    def test_16_las_fechas_malformadas_fallan_antes_de_conectar(self):
        with patch.object(servicio_mod, "conectar") as conectar, \
                patch.object(servicio_mod, "date", _reloj(date(2025, 3, 15))):
            for cambios in (
                {"fecha_inicio": "malformada"},
                {"fecha_fin": "malformada"},
            ):
                with self.subTest(cambios=cambios):
                    with self.assertRaises(ValueError):
                        ServicioService.guardar(self._nuevo_servicio(**cambios))
        conectar.assert_not_called()

    def test_17_booleanos_renovable_se_normalizan_y_determinan_estado(self):
        casos = (
            (True, 1, "Vencido"),
            (False, 0, "Finalizado"),
        )
        for entrada, almacenado, esperado in casos:
            with self.subTest(entrada=entrada):
                servicio_id, _, _ = self._guardar(
                    date(2025, 3, 15),
                    concepto=f"Booleano {entrada}",
                    fecha_fin="2025-03-14",
                    renovable=entrada,
                )
                self.assertEqual(
                    self._fila(servicio_id, "renovable, estado_periodo"),
                    (almacenado, esperado),
                )

    def test_18_flags_atipicos_de_entrada_conservan_la_conversion_logica(self):
        casos = (
            (2, 1, "Vencido"),
            (-1, 1, "Vencido"),
            ("0", 1, "Vencido"),
            (None, 0, "Finalizado"),
        )
        for entrada, almacenado, esperado in casos:
            with self.subTest(entrada=entrada):
                servicio_id, _, _ = self._guardar(
                    date(2025, 3, 15),
                    concepto=f"Flag {entrada}",
                    fecha_fin="2025-03-14",
                    renovable=entrada,
                )
                self.assertEqual(
                    self._fila(servicio_id, "renovable, estado_periodo"),
                    (almacenado, esperado),
                )

    def test_19_activo_no_altera_la_regla_de_estado(self):
        for activo in (0, 1):
            with self.subTest(activo=activo):
                servicio_id, _, _ = self._guardar(
                    date(2025, 3, 15),
                    concepto=f"Activo {activo}",
                    activo=activo,
                    fecha_fin="2025-03-14",
                    renovable=1,
                )
                self.assertEqual(
                    self._fila(servicio_id, "activo, estado_periodo"),
                    (activo, "Vencido"),
                )

    def test_20_captura_una_vez_y_reutiliza_hoy_para_el_inicio(self):
        servicio_id, _, reloj = self._guardar(
            date(2025, 3, 15), fecha_inicio="", fecha_fin="2025-03-15"
        )
        self.assertEqual(reloj.llamadas, 1)
        self.assertEqual(
            self._fila(servicio_id, "fecha_inicio, estado_periodo"),
            ("2025-03-15", "Activo"),
        )

    def test_21_un_reloj_que_cambia_de_dia_no_cambia_la_referencia_de_la_alta(self):
        reloj = _reloj(date(2025, 1, 31), date(2025, 2, 1))
        servicio = self._nuevo_servicio(fecha_inicio="", fecha_fin="2025-01-31")
        with patch.object(servicio_mod, "date", reloj), \
                patch.object(servicio_mod, "conectar", self._conectar):
            servicio_id = ServicioService.guardar(servicio)
        self.assertEqual(reloj.llamadas, 1)
        self.assertEqual(
            self._fila(servicio_id, "fecha_inicio, estado_periodo"),
            ("2025-01-31", "Activo"),
        )

    def test_22_campos_comerciales_y_tipos_almacenados_se_conservan(self):
        servicio_id, _, _ = self._guardar(
            date(2025, 3, 15),
            concepto="Concepto comercial",
            descripcion="Descripcion comercial",
            cantidad=2.5,
            importe=100.25,
            descuento=7.5,
            activo=0,
            fecha_inicio="2025-03-01",
            fecha_fin="2025-03-15",
            renovable=False,
        )
        self.assertEqual(
            self._fila(
                servicio_id,
                "concepto, descripcion, cantidad, typeof(cantidad), importe, "
                "typeof(importe), descuento, typeof(descuento), activo, "
                "typeof(activo), fecha_inicio, fecha_fin, renovable, "
                "typeof(renovable), estado_periodo",
            ),
            (
                "Concepto comercial", "Descripcion comercial", 2.5, "real",
                100.25, "real", 7.5, "real", 0, "integer", "2025-03-01",
                "2025-03-15", 0, "integer", "Activo",
            ),
        )

    def test_23_retorna_el_identificador_generado_sin_cambiar_el_servicio(self):
        servicio_id, servicio, _ = self._guardar(date(2025, 3, 15))
        self.assertIs(type(servicio_id), int)
        self.assertEqual(self._fila(servicio_id, "id"), (servicio_id,))
        self.assertIsNone(servicio.id)

    def test_24_persiste_con_un_solo_insert(self):
        self._guardar(date(2025, 3, 15))
        conexion = self.conexiones[-1]
        inserts = [
            sql for sql in conexion.sentencias
            if sql.lstrip().upper().startswith("INSERT INTO SERVICIOS")
        ]
        self.assertEqual(len(inserts), 1)
        self.assertEqual(len(conexion.sentencias), 1)

    def test_25_no_ejecuta_update_despues_del_insert(self):
        self._guardar(date(2025, 3, 15))
        sentencias = [sql.lstrip().upper() for sql in self.conexiones[-1].sentencias]
        self.assertFalse(any(sql.startswith("UPDATE") for sql in sentencias))
        self.assertEqual(sum(sql.startswith("INSERT") for sql in sentencias), 1)

    def test_26_operacion_exitosa_hace_un_commit_y_cierra_la_conexion(self):
        self._guardar(date(2025, 3, 15))
        self.assertEqual(len(self.conexiones), 1)
        self.assertEqual(self.conexiones[0].commits, 1)
        self.assertEqual(self.conexiones[0].cierres, 1)

    def test_27_no_invoca_recalculos_legacy_ni_explicitos(self):
        with patch.object(
            ServicioService, "actualizar_estados_periodo"
        ) as legacy, patch.object(ServicioService, "recalcular_estados") as explicito:
            self._guardar(date(2025, 3, 15))
        legacy.assert_not_called()
        explicito.assert_not_called()

    def test_28_no_notifica_al_coordinador(self):
        with patch.object(
            ActualizadorEstadosServicios, "invalidar"
        ) as invalidar, patch.object(
            ActualizadorEstadosServicios, "actualizar_si_corresponde"
        ) as actualizar:
            self._guardar(date(2025, 3, 15))
        invalidar.assert_not_called()
        actualizar.assert_not_called()

    def test_29_no_modifica_filas_historicas_incorrectas_ni_flags_atipicos(self):
        with closing(sqlite3.connect(self.ruta)) as conexion:
            conexion.executemany("""
                INSERT INTO servicios(
                    id, cliente_id, concepto, descripcion, cantidad, importe,
                    descuento, activo, fecha_inicio, fecha_fin, renovable,
                    estado_periodo
                ) VALUES (?, 1, ?, 'Historico', 1, 10, 0, 1, ?, ?, ?, ?)
            """, [
                (1, "Flag dos", "2024-01-01", "2024-01-31", 2, "Incorrecto"),
                (2, "Flag negativo", "2024-01-01", "2024-01-31", -1, "Incorrecto"),
                (3, "Flag nulo", "2024-01-01", "2024-01-31", None, None),
            ])
            conexion.commit()
        with closing(sqlite3.connect(self.ruta)) as conexion:
            antes = conexion.execute("""
                SELECT id, concepto, fecha_inicio, fecha_fin, renovable,
                       typeof(renovable), estado_periodo, typeof(estado_periodo)
                FROM servicios ORDER BY id
            """).fetchall()
        self._guardar(date(2025, 3, 15))
        with closing(sqlite3.connect(self.ruta)) as conexion:
            despues = conexion.execute("""
                SELECT id, concepto, fecha_inicio, fecha_fin, renovable,
                       typeof(renovable), estado_periodo, typeof(estado_periodo)
                FROM servicios WHERE id <= 3 ORDER BY id
            """).fetchall()
        self.assertEqual(despues, antes)

    def test_30_estado_inicial_equivale_a_la_proyeccion_lectora_de_la_misma_fecha(self):
        referencia = date(2025, 3, 15)
        servicio_id, _, _ = self._guardar(
            referencia, fecha_fin="2025-03-14", renovable=False
        )
        with patch.object(
            servicio_mod, "conectar", self._conectar_solo_lectura
        ):
            filas = ServicioService.listar_solo_lectura(1, referencia)
        proyectado = next(fila[12] for fila in filas if fila[0] == servicio_id)
        persistido = self._fila(servicio_id, "estado_periodo")[0]
        self.assertEqual(proyectado, "Finalizado")
        self.assertEqual(persistido, "Finalizado")
        self.assertEqual(proyectado, persistido)

    def test_31_estado_persistido_equivale_a_la_regla_sql_existente(self):
        casos = (
            ("2025-03-14", 1, "Vencido"),
            ("2025-03-14", 0, "Finalizado"),
            ("2025-03-15", 1, "Activo"),
            ("2025-03-16", 0, "Activo"),
        )
        for fin, renovable, esperado in casos:
            with self.subTest(fin=fin, renovable=renovable):
                servicio_id, _, _ = self._guardar(
                    date(2025, 3, 15),
                    concepto=f"Regla {fin} {renovable}",
                    fecha_fin=fin,
                    renovable=renovable,
                )
                persistido = self._fila(servicio_id, "estado_periodo")[0]
                with closing(sqlite3.connect(self.ruta)) as conexion:
                    proyectado_sql = conexion.execute("""
                        SELECT CASE
                            WHEN fecha_fin < ? AND COALESCE(renovable, 1)=1
                                THEN 'Vencido'
                            WHEN fecha_fin < ? AND COALESCE(renovable, 1)=0
                                THEN 'Finalizado'
                            ELSE 'Activo'
                        END
                        FROM servicios WHERE id=?
                    """, ("2025-03-15", "2025-03-15", servicio_id)).fetchone()[0]
                self.assertEqual(persistido, esperado)
                self.assertEqual(proyectado_sql, esperado)
                self.assertEqual(persistido, proyectado_sql)

    def test_32_la_huella_estructural_no_cambia_al_insertar(self):
        antes = self._huella()
        self._guardar(date(2025, 3, 15))
        despues = self._huella()
        self.assertEqual(despues, antes)

    def test_33_se_conservan_las_firmas_publicas_de_actualizar_renovar_y_eliminar(self):
        contratos = (
            (ServicioService.actualizar, ("servicio",)),
            (ServicioService.renovar_periodo, ("id_servicio",)),
            (ServicioService.renovar_periodos, ("servicio_ids",)),
            (ServicioService.eliminar, ("id_servicio",)),
        )
        for metodo, parametros in contratos:
            with self.subTest(metodo=metodo.__name__):
                self.assertEqual(
                    tuple(inspect.signature(metodo).parameters),
                    parametros,
                )


class HuellaEsquemaCanonicoCompletoTest(unittest.TestCase):
    def _calcular_huella(self, ruta):
        with closing(sqlite3.connect(ruta)) as conexion:
            return calcular_huella_estructural_sqlite(conexion)

    def test_34_alta_preserva_la_huella_canonica_del_esquema_completo(self):
        referencia = date(2025, 3, 15)
        with tempfile.TemporaryDirectory() as temporal:
            ruta = Path(temporal) / "esquema_completo.sqlite"
            with closing(sqlite3.connect(ruta)) as conexion:
                conexion.execute("PRAGMA foreign_keys = ON")
                conexion.execute("BEGIN IMMEDIATE")
                database_mod.crear_base(conexion=conexion)
                conexion.execute(
                    "INSERT INTO clientes(id, codigo, razon_social) VALUES (?, ?, ?)",
                    (1, "CLIENTE-FICTICIO-34", "Cliente ficticio 34"),
                )
                conexion.commit()

            huella_antes = self._calcular_huella(ruta)
            self.assertTrue(huella_antes.confiable, huella_antes.razones)
            self.assertEqual(huella_antes.huella, HUELLA_ESTRUCTURAL_CANONICA)

            servicio = Servicio(
                cliente_id=1,
                concepto="Servicio de prueba de huella",
                descripcion="Descripcion conservada",
                cantidad=2,
                importe=125.5,
                descuento=10.0,
                activo=1,
                fecha_inicio="2025-03-01",
                fecha_fin="2025-03-14",
                renovable=True,
            )
            reloj = _reloj(referencia)
            conexiones_guardar = []

            def conectar_ficticio():
                conexion = sqlite3.connect(ruta, factory=_ConexionRegistrada)
                conexion.execute("PRAGMA foreign_keys = ON")
                conexiones_guardar.append(conexion)
                return conexion

            with patch.object(servicio_mod, "date", reloj), \
                    patch.object(servicio_mod, "conectar", conectar_ficticio):
                servicio_id = ServicioService.guardar(servicio)

            self.assertEqual(servicio_id, 1)
            self.assertEqual(reloj.llamadas, 1)
            self.assertEqual(len(conexiones_guardar), 1)
            self.assertEqual(conexiones_guardar[0].commits, 1)
            self.assertEqual(conexiones_guardar[0].cierres, 1)
            with self.assertRaises(sqlite3.ProgrammingError):
                _ = conexiones_guardar[0].in_transaction

            with closing(sqlite3.connect(ruta)) as conexion:
                conexion.execute("PRAGMA foreign_keys = ON")
                fila = conexion.execute("""
                    SELECT id, cliente_id, concepto, descripcion, cantidad, importe,
                           descuento, activo, fecha_inicio, fecha_fin, renovable,
                           typeof(renovable), estado_periodo
                    FROM servicios WHERE id=?
                """, (servicio_id,)).fetchone()
                integridad = conexion.execute("PRAGMA integrity_check").fetchall()
                claves_foraneas = conexion.execute("PRAGMA foreign_key_check").fetchall()
                foreign_keys = conexion.execute("PRAGMA foreign_keys").fetchone()
                huella_despues = calcular_huella_estructural_sqlite(conexion)

            self.assertEqual(fila, (
                1, 1, "Servicio de prueba de huella", "Descripcion conservada",
                2.0, 125.5, 10.0, 1, "2025-03-01", "2025-03-14",
                1, "integer", "Vencido",
            ))
            self.assertEqual(integridad, [("ok",)])
            self.assertEqual(claves_foraneas, [])
            self.assertEqual(foreign_keys, (1,))
            self.assertTrue(huella_despues.confiable, huella_despues.razones)
            self.assertEqual(huella_despues.huella, huella_antes.huella)
            self.assertEqual(huella_despues.huella, HUELLA_ESTRUCTURAL_CANONICA)
