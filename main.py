import logging
import sqlite3
import sys
import tkinter as tk
import traceback

import customtkinter as ctk
from tkinter import messagebox, ttk

from config import COLOR_NEGRO, COLOR_PRINCIPAL
from database import crear_base
from runtime_paths import (
    ESTADO_BASE_AUSENTE_CON_RASTROS,
    ESTADO_BASE_EXISTENTE,
    inspeccionar_archivo_base,
    preparar_directorios,
)
from services.actualizacion_estados_servicios import ActualizadorEstadosServicios, EstadoActualizacion
from services.backup_service import BackupService
from services.notificacion_service import NotificacionService
from services.intento_emision_arca_service import IntentoEmisionArcaService
from services.usuario_service import UsuarioService
from views.agenda import AgendaFrame
from views.usuarios import UsuariosFrame
from views.ayuda import AyudaFrame
from views.clientes import ClientesFrame
from views.cobros import CobrosFrame
from views.cierre_mensual import CierreMensualFrame
from views.configuracion import ConfiguracionFrame
from views.estadisticas import EstadisticasFrame
from views.facturas_electronicas import FacturasElectronicasFrame
from views.facturacion_arca import FacturacionArcaFrame
from views.inicio import InicioFrame
from views.informes import InformesFrame
from views.notificaciones import NotificacionesFrame
from views.oportunidades import OportunidadesFrame
from views.renovaciones import RenovacionesFrame
from views.resumenes import ResumenesFrame


ctk.set_appearance_mode("light")
ctk.set_default_color_theme("blue")

# Bandera interna (sin control para el usuario). Deshabilitada: ni actualizacion inicial,
# ni temporizador, ni escrituras adicionales. Se habilitara en 7B.3C.
ACTUALIZACION_ESTADOS_HABILITADA = False
INTERVALO_ACTUALIZACION_ESTADOS_MS = 60_000
CONTEXTO_ACTUALIZACION_ESTADOS = "principal"  # identificador logico; no selecciona base de datos

_ESTADOS_QUE_DETIENEN_EL_TEMPORIZADOR = frozenset({
    EstadoActualizacion.INCIERTA,
    EstadoActualizacion.BLOQUEADA_INCIERTA,
    EstadoActualizacion.BLOQUEADA_RECURSOS,
})


class ProgramadorEstadosServicios:
    """Dueno del temporizador de comprobacion; vive en el hilo de la interfaz y no crea hilos.

    after/after_cancel se inyectan. Ante incertidumbre o bloqueo por recursos el temporizador se
    detiene y no se reintenta; el coordinador nunca se recrea para levantar un bloqueo.
    """

    def __init__(self, after, after_cancel, coordinador, habilitado,
                 intervalo_ms=INTERVALO_ACTUALIZACION_ESTADOS_MS):
        self._after = after
        self._after_cancel = after_cancel
        self.coordinador = coordinador
        self.habilitado = bool(habilitado)
        self.intervalo_ms = intervalo_ms
        self.timer_id = None
        self.cerrado = False
        self.detenido_por_bloqueo = False
        self.ultimo_resultado = None

    def iniciar(self):
        if (not self.habilitado or self.cerrado or self.detenido_por_bloqueo
                or self.coordinador is None or self.timer_id is not None):
            return False
        self._ciclo()
        return True

    def detener(self):
        self.cerrado = True
        identificador, self.timer_id = self.timer_id, None
        if identificador is not None:
            try:
                self._after_cancel(identificador)
            except Exception:
                logging.getLogger(__name__).warning("No se pudo cancelar el temporizador de estados.")

    def _programar(self):
        if self.cerrado or self.detenido_por_bloqueo or self.timer_id is not None:
            return
        self.timer_id = self._after(self.intervalo_ms, self._callback)

    def _callback(self):
        self.timer_id = None
        if self.cerrado:
            return
        self._ciclo()

    def _ciclo(self):
        try:
            resultado = self.coordinador.actualizar_si_corresponde()
        except Exception:
            logging.getLogger(__name__).exception("Fallo inesperado al actualizar estados de servicios.")
            resultado = None
        self.ultimo_resultado = resultado
        if resultado is not None and resultado.estado in _ESTADOS_QUE_DETIENEN_EL_TEMPORIZADOR:
            self.detenido_por_bloqueo = True
            logging.getLogger(__name__).error(
                "Actualizacion de estados detenida: %s. Requiere intervencion; no se reintenta.",
                resultado.estado.value)
            return
        if resultado is not None and resultado.estado == EstadoActualizacion.ERROR:
            logging.getLogger(__name__).warning("Actualizacion de estados fallida; se comprobara de nuevo.")
        self._programar()


class FMMasterApp(ctk.CTk):

    def __init__(self):
        super().__init__()

        self.title("FM Master Gestion")
        self.geometry("1280x760")
        self.minsize(1050, 680)
        self.configure(fg_color="white")

        self.configurar_estilos()

        self.grid_rowconfigure(0, weight=0)
        self.grid_rowconfigure(1, weight=1)
        self.grid_columnconfigure(0, weight=1)

        self.crear_topbar()
        self.crear_contenedor_principal()
        self.crear_menu_lateral()
        self.crear_panel_principal()
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.preparar_actualizacion_estados()
        self.mostrar_inicio()
        self.iniciar_actualizacion_estados()

    def preparar_actualizacion_estados(self):
        """Crea una unica vez el coordinador y el programador; no escribe ni programa nada."""
        if getattr(self, "programador_estados", None) is not None:
            return self.programador_estados
        coordinador = None
        try:
            coordinador = ActualizadorEstadosServicios(CONTEXTO_ACTUALIZACION_ESTADOS)
        except Exception:
            logging.getLogger(__name__).exception("No se pudo preparar la actualizacion de estados.")
        self.programador_estados = ProgramadorEstadosServicios(
            self.after, self.after_cancel, coordinador, ACTUALIZACION_ESTADOS_HABILITADA)
        return self.programador_estados

    def iniciar_actualizacion_estados(self):
        try:
            return self.programador_estados.iniciar()
        except Exception:
            logging.getLogger(__name__).exception("Fallo al iniciar la actualizacion de estados.")
            return False

    def destroy(self):
        programador = getattr(self, "programador_estados", None)
        if programador is not None:
            programador.detener()
        super().destroy()

    def configurar_estilos(self):
        estilo = ttk.Style(self)
        estilo.theme_use("clam")
        estilo.configure(
            "Treeview",
            background="#FFFFFF",
            fieldbackground="#FFFFFF",
            foreground="#222222",
            rowheight=30,
            font=("Arial", 10),
            borderwidth=0,
        )
        estilo.configure(
            "Treeview.Heading",
            background="#1B1B1B",
            foreground="#FFFFFF",
            font=("Arial", 10, "bold"),
            relief="flat",
            padding=(7, 8),
        )
        estilo.map(
            "Treeview",
            background=[("selected", "#C00000")],
            foreground=[("selected", "#FFFFFF")],
        )
        estilo.map(
            "Treeview.Heading",
            background=[("active", "#C00000")],
        )
        estilo.configure("TNotebook", background="#FFFFFF", borderwidth=0)
        estilo.configure(
            "TNotebook.Tab",
            font=("Arial", 10, "bold"),
            padding=(14, 8),
        )
        estilo.map(
            "TNotebook.Tab",
            background=[("selected", "#C00000")],
            foreground=[("selected", "#FFFFFF")],
        )

    def crear_topbar(self):
        self.topbar = ctk.CTkFrame(
            self,
            height=60,
            fg_color=COLOR_PRINCIPAL,
            corner_radius=0
        )

        self.topbar.grid(row=0, column=0, sticky="ew")
        self.topbar.grid_columnconfigure(0, weight=1)

        titulo = ctk.CTkLabel(
            self.topbar,
            text="FM MASTER GESTION",
            text_color="white",
            font=("Arial", 24, "bold")
        )

        titulo.grid(row=0, column=0, sticky="nsew", pady=12)

    def crear_contenedor_principal(self):
        self.main = ctk.CTkFrame(self, fg_color="white", corner_radius=0)
        self.main.grid(row=1, column=0, sticky="nsew")
        self.main.grid_rowconfigure(0, weight=1)
        self.main.grid_columnconfigure(0, weight=0, minsize=230)
        self.main.grid_columnconfigure(1, weight=1)

    def crear_menu_lateral(self):
        self.menu = ctk.CTkScrollableFrame(
            self.main,
            width=230,
            fg_color=COLOR_NEGRO,
            corner_radius=0,
            scrollbar_button_color="#333333",
            scrollbar_button_hover_color="#444444",
        )
        self.menu.grid(row=0, column=0, sticky="nsew")
        self.menu.grid_columnconfigure(0, weight=1)

        self.botones_menu = {}
        botones = [
            ("Inicio", self.mostrar_inicio),
            ("Clientes", self.mostrar_clientes),
            ("Agenda", self.mostrar_agenda),
            ("Resúmenes", self.mostrar_resumenes),
            ("Facturas Electrónicas", self.mostrar_facturas_electronicas),
            ("Cobros", self.mostrar_cobros),
            ("Renovaciones", self.mostrar_renovaciones),
            ("Informes", self.mostrar_informes),
            ("Usuarios", self.mostrar_usuarios),
            ("Facturación ARCA", self.mostrar_facturacion_arca),
            ("Oportunidades", self.mostrar_oportunidades),
            ("Estadísticas", self.mostrar_estadisticas),
            ("Notificaciones", self.mostrar_notificaciones),
            ("Ayuda", self.mostrar_ayuda),
            ("Configuración", self.mostrar_configuracion),
            ("Cierre del Mes", self.mostrar_cierre_mensual),
        ]

        for fila, (texto, comando) in enumerate(botones):
            boton = ctk.CTkButton(
                self.menu,
                text=texto,
                height=40,
                fg_color="#222222",
                hover_color=COLOR_PRINCIPAL,
                anchor="w",
                command=comando,
            )
            boton.grid(row=fila, column=0, sticky="ew", padx=10, pady=(8 if fila == 0 else 4, 0))
            self.botones_menu[texto] = boton

    def aplicar_permisos(self):
        # Ajusta los botones del menú según el rol del usuario actual
        user = getattr(self, "current_user", None)
        if not user:
            return
        rol = user.get("rol")
        # por defecto habilitados
        for boton in self.botones_menu.values():
            boton.configure(state="normal")
        if rol == "Administrador":
            return
        if rol == "Operador":
            permitidos = {"Clientes", "Resúmenes", "Cobros", "Renovaciones", "Agenda", "Inicio"}
            for nombre, boton in self.botones_menu.items():
                if nombre not in permitidos and nombre != "Ayuda":
                    boton.configure(state="disabled")
            return
        if rol == "Consulta":
            permitidos = {"Inicio", "Informes", "Estadísticas", "Ayuda"}
            for nombre, boton in self.botones_menu.items():
                if nombre not in permitidos:
                    boton.configure(state="disabled")
            return

    def crear_panel_principal(self):
        self.panel = ctk.CTkFrame(self.main, fg_color="white", corner_radius=0)
        self.panel.grid(row=0, column=1, sticky="nsew")
        self.panel.grid_rowconfigure(0, weight=1)
        self.panel.grid_columnconfigure(0, weight=1)

    def limpiar_panel(self):
        for widget in self.panel.winfo_children():
            try:
                widget.destroy()
            except Exception:
                pass

    def mostrar_inicio(self):
        self.limpiar_panel()
        try:
            inicio = InicioFrame(self.panel)
            inicio.grid(row=0, column=0, sticky="nsew")
        except Exception as error:
            messagebox.showerror("Error", f"No se pudo cargar Inicio.\n{error}", parent=self)
            error_label = ctk.CTkLabel(
                self.panel,
                text="Error al cargar Inicio.",
                text_color="#C00000",
                font=("Arial", 14, "bold"),
            )
            error_label.grid(row=0, column=0, sticky="nsew", padx=20, pady=20)

    def mostrar_clientes(self):
        self.limpiar_panel()
        try:
            clientes = ClientesFrame(self.panel)
            clientes.grid(row=0, column=0, sticky="nsew")
        except Exception as error:
            messagebox.showerror("Error", f"No se pudo cargar Clientes.\n{error}", parent=self)
            error_label = ctk.CTkLabel(
                self.panel,
                text="Error al cargar Clientes.",
                text_color="#C00000",
                font=("Arial", 14, "bold"),
            )
            error_label.grid(row=0, column=0, sticky="nsew", padx=20, pady=20)

    def mostrar_resumenes(self, cliente_id=None, on_cambio=None, contexto_facturacion=None, origen_creacion="main.mostrar_resumenes"):
        frame_existente = None
        if hasattr(self, "panel") and hasattr(self.panel, "winfo_children"):
            for child in self.panel.winfo_children():
                if isinstance(child, ResumenesFrame):
                    frame_existente = child
                    break

        if frame_existente is not None and cliente_id is None and contexto_facturacion is None and on_cambio is None:
            try:
                cliente_actual = frame_existente.obtener_cliente_id_actual()
            except Exception:
                cliente_actual = None
            print(
                "DIAGNOSTICO RESUMENES - reutilizando_instancia_existente "
                f"id(self)={id(frame_existente)} cliente_actual={cliente_actual} "
                f"origen={origen_creacion}"
            )
            return

        if frame_existente is not None and cliente_id is None:
            try:
                cliente_actual = frame_existente.obtener_cliente_id_actual()
            except Exception:
                cliente_actual = None
            if cliente_actual is not None:
                cliente_id = cliente_actual
                print(
                    "DIAGNOSTICO RESUMENES - preservando_cliente_desde_instancia_previa "
                    f"cliente_id={cliente_id} origen={origen_creacion}"
                )

        self.limpiar_panel()
        try:
            resumenes = ResumenesFrame(
                self.panel,
                cliente_id=cliente_id,
                on_cambio=on_cambio,
                contexto_facturacion=contexto_facturacion,
                origen_creacion=origen_creacion,
            )
            resumenes.grid(row=0, column=0, sticky="nsew")
        except Exception as error:
            messagebox.showerror("Error", f"No se pudo cargar Resúmenes.\n{error}", parent=self)
            error_label = ctk.CTkLabel(
                self.panel,
                text="Error al cargar Resúmenes.",
                text_color="#C00000",
                font=("Arial", 14, "bold"),
            )
            error_label.grid(row=0, column=0, sticky="nsew", padx=20, pady=20)

    def mostrar_cobros(self, cliente_id=None):
        self.limpiar_panel()
        try:
            cobros = CobrosFrame(self.panel, cliente_id=cliente_id)
            cobros.grid(row=0, column=0, sticky="nsew")
        except Exception as error:
            messagebox.showerror("Error", f"No se pudo cargar Cobros.\n{error}", parent=self)
            error_label = ctk.CTkLabel(
                self.panel,
                text="Error al cargar Cobros.",
                text_color="#C00000",
                font=("Arial", 14, "bold"),
            )
            error_label.grid(row=0, column=0, sticky="nsew", padx=20, pady=20)

    def mostrar_configuracion(self):
        self.limpiar_panel()
        try:
            configuracion = ConfiguracionFrame(self.panel)
            configuracion.grid(row=0, column=0, sticky="nsew")
        except Exception as error:
            messagebox.showerror("Error", f"No se pudo cargar Configuración.\n{error}", parent=self)
            error_label = ctk.CTkLabel(
                self.panel,
                text="Error al cargar Configuración.",
                text_color="#C00000",
                font=("Arial", 14, "bold"),
            )
            error_label.grid(row=0, column=0, sticky="nsew", padx=20, pady=20)

    def mostrar_usuarios(self):
        self.limpiar_panel()
        try:
            usuarios = UsuariosFrame(self.panel)
            usuarios.grid(row=0, column=0, sticky="nsew")
        except Exception as error:
            messagebox.showerror("Error", f"No se pudo cargar Usuarios.\n{error}", parent=self)
            error_label = ctk.CTkLabel(
                self.panel,
                text="Error al cargar Usuarios.",
                text_color="#C00000",
                font=("Arial", 14, "bold"),
            )
            error_label.grid(row=0, column=0, sticky="nsew", padx=20, pady=20)

    def mostrar_renovaciones(self):
        self.limpiar_panel()
        try:
            renovaciones = RenovacionesFrame(self.panel)
            renovaciones.grid(row=0, column=0, sticky="nsew")
        except Exception as error:
            messagebox.showerror("Error", f"No se pudo cargar Renovaciones.\n{error}", parent=self)
            error_label = ctk.CTkLabel(
                self.panel,
                text="Error al cargar Renovaciones.",
                text_color="#C00000",
                font=("Arial", 14, "bold"),
            )
            error_label.grid(row=0, column=0, sticky="nsew", padx=20, pady=20)

    def mostrar_agenda(self, cliente_id=None, nueva_tarea=False):
        self.limpiar_panel()
        try:
            agenda = AgendaFrame(
                self.panel,
                cliente_id=cliente_id,
                abrir_nueva=nueva_tarea,
            )
            agenda.grid(row=0, column=0, sticky="nsew")
        except Exception as error:
            messagebox.showerror("Error", f"No se pudo cargar Agenda.\n{error}", parent=self)
            error_label = ctk.CTkLabel(
                self.panel,
                text="Error al cargar Agenda.",
                text_color="#C00000",
                font=("Arial", 14, "bold"),
            )
            error_label.grid(row=0, column=0, sticky="nsew", padx=20, pady=20)

    def mostrar_informes(self):
        self.limpiar_panel()
        try:
            informes = InformesFrame(self.panel)
            informes.grid(row=0, column=0, sticky="nsew")
        except Exception as error:
            messagebox.showerror("Error", f"No se pudo cargar Informes.\n{error}", parent=self)
            error_label = ctk.CTkLabel(
                self.panel,
                text="Error al cargar Informes.",
                text_color="#C00000",
                font=("Arial", 14, "bold"),
            )
            error_label.grid(row=0, column=0, sticky="nsew", padx=20, pady=20)

    def mostrar_oportunidades(self):
        self.limpiar_panel()
        try:
            oportunidades = OportunidadesFrame(self.panel)
            oportunidades.grid(row=0, column=0, sticky="nsew")
        except Exception as error:
            messagebox.showerror("Error", f"No se pudo cargar Oportunidades.\n{error}", parent=self)
            error_label = ctk.CTkLabel(
                self.panel,
                text="Error al cargar Oportunidades.",
                text_color="#C00000",
                font=("Arial", 14, "bold"),
            )
            error_label.grid(row=0, column=0, sticky="nsew", padx=20, pady=20)

    def mostrar_estadisticas(self):
        self.limpiar_panel()
        try:
            estadisticas = EstadisticasFrame(self.panel)
            estadisticas.grid(row=0, column=0, sticky="nsew")
        except Exception as error:
            messagebox.showerror("Error", f"No se pudo cargar Estadísticas.\n{error}", parent=self)
            error_label = ctk.CTkLabel(
                self.panel,
                text="Error al cargar Estadísticas.",
                text_color="#C00000",
                font=("Arial", 14, "bold"),
            )
            error_label.grid(row=0, column=0, sticky="nsew", padx=20, pady=20)

    def mostrar_notificaciones(self):
        self.limpiar_panel()
        try:
            notificaciones = NotificacionesFrame(self.panel)
            notificaciones.grid(row=0, column=0, sticky="nsew")
        except Exception as error:
            messagebox.showerror("Error", f"No se pudo cargar Notificaciones.\n{error}", parent=self)
            error_label = ctk.CTkLabel(
                self.panel,
                text="Error al cargar Notificaciones.",
                text_color="#C00000",
                font=("Arial", 14, "bold"),
            )
            error_label.grid(row=0, column=0, sticky="nsew", padx=20, pady=20)

    def mostrar_ayuda(self):
        self.limpiar_panel()
        try:
            ayuda = AyudaFrame(self.panel)
            ayuda.grid(row=0, column=0, sticky="nsew")
        except Exception as error:
            messagebox.showerror("Error", f"No se pudo cargar Ayuda.\n{error}", parent=self)
            error_label = ctk.CTkLabel(
                self.panel,
                text="Error al cargar Ayuda.",
                text_color="#C00000",
                font=("Arial", 14, "bold"),
            )
            error_label.grid(row=0, column=0, sticky="nsew", padx=20, pady=20)

    def mostrar_facturacion_arca(self):
        self.limpiar_panel()
        try:
            facturacion = FacturacionArcaFrame(self.panel)
            facturacion.grid(row=0, column=0, sticky="nsew")
        except Exception as error:
            messagebox.showerror("Error", f"No se pudo cargar Facturación ARCA.\n{error}", parent=self)
            error_label = ctk.CTkLabel(
                self.panel,
                text="Error al cargar Facturación ARCA.",
                text_color="#C00000",
                font=("Arial", 14, "bold"),
            )
            error_label.grid(row=0, column=0, sticky="nsew", padx=20, pady=20)

    def mostrar_facturas_electronicas(self):
        self.limpiar_panel()
        try:
            facturas = FacturasElectronicasFrame(self.panel)
            facturas.grid(row=0, column=0, sticky="nsew")
        except Exception as error:
            messagebox.showerror("Error", f"No se pudo cargar Facturas Electrónicas.\n{error}", parent=self)
            error_label = ctk.CTkLabel(
                self.panel,
                text="Error al cargar Facturas Electrónicas.",
                text_color="#C00000",
                font=("Arial", 14, "bold"),
            )
            error_label.grid(row=0, column=0, sticky="nsew", padx=20, pady=20)

    def mostrar_cierre_mensual(self):
        self.limpiar_panel()
        try:
            cierre = CierreMensualFrame(self.panel)
            cierre.grid(row=0, column=0, sticky="nsew")
        except Exception as error:
            messagebox.showerror("Error", f"No se pudo cargar Cierre del Mes.\n{error}", parent=self)
            error_label = ctk.CTkLabel(
                self.panel,
                text="Error al cargar Cierre del Mes.",
                text_color="#C00000",
                font=("Arial", 14, "bold"),
            )
            error_label.grid(row=0, column=0, sticky="nsew", padx=20, pady=20)


def iniciar_sesion(app):
    app.current_user = {"usuario": "admin", "rol": "Administrador"}
    app.aplicar_permisos()
    app.deiconify()
    app.state("zoomed")
    app.lift()
    app.focus_force()
    app.update_idletasks()
    return True


def programar_aviso_pendientes_inicio(app, intentos_service=None, messagebox_module=messagebox):
    if getattr(app, "_aviso_pendientes_arca_programado", False):
        return False

    app._aviso_pendientes_arca_programado = True
    servicio = intentos_service or IntentoEmisionArcaService()

    def mostrar_aviso():
        try:
            conteos = servicio.contar_pendientes_reconciliacion()
            total = int(conteos.get("total") or 0)
            if total <= 0:
                return

            plural = "emisión" if total == 1 else "emisiones"
            mensaje = (
                f"Hay {total} {plural} pendiente(s) de verificar con ARCA.\n\n"
                "Ingrese a Facturas Electrónicas y utilice\n"
                "'Reconciliar pendientes' antes de intentar volver a emitir esos resúmenes."
            )
            if int(conteos.get("CONFLICTO_MANUAL") or 0) > 0:
                mensaje += "\n\nHay casos con conflicto que requieren revisión manual."
            messagebox_module.showwarning(
                "Emisiones ARCA pendientes",
                mensaje,
                parent=app,
            )
        except Exception as error:
            print(f"AVISO ARCA - No se pudieron leer emisiones pendientes: {error}")

    app.after(600, mostrar_aviso)
    return True


def iniciar_servicios_post_login(app):
    backup_automatico = None
    error_backup = None
    try:
        backup_automatico = BackupService.crear_backup_automatico()
    except Exception as error:
        error_backup = str(error)

    error_notificaciones = None
    try:
        NotificacionService.generar_automaticas()
    except Exception as error:
        error_notificaciones = str(error)

    if backup_automatico:
        app.after(
            250,
            lambda ruta=backup_automatico: messagebox.showinfo(
                "Backup automatico",
                f"La copia de seguridad diaria se creo correctamente.\n{ruta}",
                parent=app,
            ),
        )
    elif error_backup:
        app.after(
            250,
            lambda detalle=error_backup: messagebox.showwarning(
                "Backup automatico",
                f"No se pudo crear la copia de seguridad diaria.\n{detalle}",
                parent=app,
            ),
        )
    if error_notificaciones:
        app.after(
            350,
            lambda detalle=error_notificaciones: messagebox.showwarning(
                "Notificaciones",
                f"No se pudieron generar las notificaciones automáticas.\n{detalle}",
                parent=app,
            ),
        )

    programar_aviso_pendientes_inicio(app)


def mostrar_error_arranque(titulo, mensaje):
    """Muestra el error sin construir la aplicacion; si Tk falla, usa stderr."""
    try:
        raiz = tk.Tk()
        raiz.withdraw()
        try:
            messagebox.showerror(titulo, mensaje, parent=raiz)
        finally:
            raiz.destroy()
    except Exception:
        if sys.stderr is not None:
            print(f"{titulo}\n{mensaje}", file=sys.stderr)


def _mensaje_base_ausente(estado_base):
    mensaje = (
        "No se encontró la base de datos de FM Master Gestión:\n"
        f"{estado_base.ruta_base}\n\n"
    )
    if estado_base.estado == ESTADO_BASE_AUSENTE_CON_RASTROS:
        rastros = "\n".join(f"- {ruta}" for ruta in estado_base.rastros[:5])
        mensaje += (
            "Se detectaron rastros de una instalación anterior:\n"
            f"{rastros}\n\n"
            "Es posible que la base se haya movido, renombrado o eliminado.\n"
            "Restaure la base o un backup antes de volver a iniciar el programa."
        )
    else:
        mensaje += (
            "No hay rastros suficientes de una instalación anterior.\n"
            "La creación de una instalación nueva requiere una confirmación\n"
            "explícita que todavía no está disponible."
        )
    return mensaje + "\n\nEl programa se cerrará sin crear ni modificar ninguna base."


def verificar_base_antes_de_arrancar(
    *,
    inspeccionar=inspeccionar_archivo_base,
    preparar=preparar_directorios,
    notificar=mostrar_error_arranque,
):
    """Barrera previa a crear_base(): sin base existente, el arranque se detiene."""
    try:
        estado_base = inspeccionar()
    except OSError as error:
        notificar(
            "No se pudo iniciar FM Master Gestión",
            f"No se pudo inspeccionar la ubicación de la base de datos.\n{error}",
        )
        return False

    if estado_base.estado != ESTADO_BASE_EXISTENTE:
        notificar("Base de datos no encontrada", _mensaje_base_ausente(estado_base))
        return False

    try:
        preparar()
    except OSError as error:
        notificar(
            "No se pudo iniciar FM Master Gestión",
            f"No se pudieron preparar las carpetas de trabajo.\n{error}",
        )
        return False
    return True


def _registrar_error_inicializacion(error):
    # No registrar mensajes, notas ni variables: pueden contener datos fiscales o credenciales.
    ubicaciones = [
        f"{frame.f_globals.get('__name__', '<modulo>')}.{frame.f_code.co_name}:{linea}"
        for frame, linea in traceback.walk_tb(error.__traceback__)
    ]
    logging.getLogger(__name__).error(
        "Fallo de inicializacion de la base. Tipo: %s. Ubicaciones: %s",
        type(error).__name__,
        " -> ".join(ubicaciones),
    )


def inicializar_base_antes_de_arrancar(
    *,
    inicializar=crear_base,
    inspeccionar=inspeccionar_archivo_base,
    notificar=mostrar_error_arranque,
):
    """Bloquea el arranque ante errores ordinarios, sin reintentar ni reparar la base."""
    try:
        inicializar()
    except Exception as error:
        _registrar_error_inicializacion(error)
        titulo = "No se pudo iniciar FM Master Gestión"
        mensaje = (
            "No se pudo completar la inicialización de la base de datos.\n"
            "El programa se cerrará sin abrir la interfaz ni iniciar los servicios.\n\n"
            "No debe continuar utilizando el programa hasta resolver el problema.\n"
            "Contacte al soporte técnico para revisar el diagnóstico."
        )
        if isinstance(error, sqlite3.OperationalError):
            try:
                estado_base = inspeccionar()
            except Exception as error_inspeccion:
                _registrar_error_inicializacion(error_inspeccion)
            else:
                if estado_base.estado != ESTADO_BASE_EXISTENTE:
                    titulo = "Base de datos no encontrada"
                    mensaje = _mensaje_base_ausente(estado_base) + "\n\n" + mensaje
        notificar(titulo, mensaje)
        return False
    return True


if __name__ == "__main__":
    if not verificar_base_antes_de_arrancar():
        sys.exit(1)
    if not inicializar_base_antes_de_arrancar(
        inicializar=crear_base,
        inspeccionar=inspeccionar_archivo_base,
        notificar=mostrar_error_arranque,
    ):
        sys.exit(1)
    UsuarioService.init_admin_if_missing()

    app = FMMasterApp()
    app.current_user = {"usuario": "admin", "rol": "Administrador"}
    app.aplicar_permisos()
    iniciar_servicios_post_login(app)
    app.deiconify()
    app.state("zoomed")
    app.lift()
    app.focus_force()
    app.update_idletasks()
    app.mainloop()