import sqlite3
from datetime import date, datetime
from tkinter import TclError, messagebox, ttk

import customtkinter as ctk

from models.servicio import Servicio
from database import conectar
from services.servicio_service import (
    ErrorTransaccionalRenovacion,
    ErrorTransaccionalServicio,
    EstadoConfirmacion,
    EstadoRecursos,
    RenovacionConcurrenteError,
    RenovacionConfirmadaNoEntregadaError,
    RenovacionConfirmadaRecursosError,
    RenovacionInciertaError,
    RenovacionesBloqueadasError,
    ServicioConfirmacionIncierta,
    ServicioConfirmadoNoEntregadoError,
    ServicioConfirmadoRecursosError,
    ServicioEscrituraConcurrenteError,
    ServicioEscriturasBloqueadasError,
    ServicioService,
)

_MSG_ESCRITURA_INCIERTA = (
    "No se pudo determinar si la operación sobre el servicio quedó confirmada. "
    "No la repita ni dé por hecho su resultado. Se requiere una verificación "
    "antes de continuar."
)
_MSG_ESCRITURA_CONFIRMADA_RECURSOS = (
    "La operación sobre el servicio quedó confirmada, pero no se pudo verificar "
    "la liberación de los recursos. No la repita. Se requiere una verificación."
)
_MSG_ESCRITURA_CONFIRMADA_NO_ENTREGADA = (
    "La operación sobre el servicio quedó confirmada, aunque no pudo completarse "
    "la entrega de su resultado. No la repita."
)
_MSG_ESCRITURA_RECURSOS = (
    "La operación sobre el servicio no pudo completarse y no se pudo verificar "
    "la liberación de los recursos. Se requiere una verificación antes de continuar."
)
_MSG_ESCRITURA_BLOQUEADA = (
    "Las operaciones de servicios están inhabilitadas hasta que se verifique la "
    "operación anterior. La nueva solicitud no se ejecutó."
)
_MSG_ESCRITURA_CONCURRENTE = (
    "Existe otra operación sobre servicios en curso. La nueva solicitud no se ejecutó."
)
_MSG_ESCRITURA_ORDINARIA = {
    "guardar": "No se pudo crear el servicio.",
    "actualizar": "No se pudo modificar el servicio.",
    "eliminar": "No se pudo eliminar el servicio.",
}
_MSG_ESCRITURA_CONFIRMADA = {
    "guardar": "El servicio quedó creado.",
    "actualizar": "El servicio quedó modificado.",
    "eliminar": "El servicio quedó eliminado.",
}

_MSG_INCIERTA = (
    "No se pudo determinar si la renovación quedó confirmada. No repita la "
    "operación. Se requiere una verificación antes de continuar."
)
_MSG_CONFIRMADA_RECURSOS = (
    "La renovación quedó confirmada, pero no se pudo verificar la liberación de "
    "los recursos. No vuelva a realizarla. Se requiere una verificación."
)
_MSG_CONFIRMADA_NO_ENTREGADA = (
    "La renovación quedó confirmada, aunque no pudo completarse la entrega de su "
    "resultado. No repita la operación."
)
_MSG_BLOQUEADA = (
    "Existe una operación anterior pendiente de verificación. La nueva solicitud "
    "no se ejecutó."
)
_MSG_CONCURRENTE = (
    "Existe otra renovación en curso. La nueva solicitud no se ejecutó."
)
_MSG_ORDINARIA = "La renovación no pudo completarse."
_MSG_ACCION_BLOQUEADA = (
    "La renovación está inhabilitada hasta que se verifique la operación "
    "anterior. La nueva solicitud no se ejecutó."
)
_MSG_LISTA_NO_ACTUALIZADA = "No se pudo actualizar la lista de servicios."
_ESTADOS_CONFIRMACION = {
    EstadoConfirmacion.NO_INICIADA: "La renovación no se inició.",
    EstadoConfirmacion.REVERTIDA: "La renovación fue revertida.",
    EstadoConfirmacion.CONFIRMADA: "La renovación quedó confirmada.",
    EstadoConfirmacion.INCIERTA: (
        "No se pudo determinar si la renovación quedó confirmada. No repita la operación."
    ),
}


def _configurar_boton(boton, estado):
    if boton is None:
        return
    try:
        boton.configure(state=estado)
    except TclError:
        pass


def _leer_estado_boton(boton):
    try:
        return boton.cget("state")
    except (AttributeError, TclError):
        return "normal"


def _mensaje_recursos_no_verificados(error):
    confirmacion = _ESTADOS_CONFIRMACION.get(
        getattr(error, "estado_confirmacion", None),
        "No se pudo establecer el estado de la renovación.",
    )
    return (
        f"{confirmacion}\nNo se pudo verificar la liberación de los recursos. "
        "Se requiere una verificación."
    )


def _periodo_confirmado(ventana, error, id_servicio):
    legado = getattr(error, "resultado_legado", None) or {}
    formatear = getattr(ventana, "formatear_fecha", lambda valor: valor)
    for renovacion in legado.get("renovados", []):
        if renovacion.get("servicio_id") == id_servicio:
            return (
                f"\nNuevo periodo: {formatear(renovacion['fecha_inicio_nueva'])} "
                f"al {formatear(renovacion['fecha_fin_nueva'])}."
            )
    return ""


def _tratar_error_renovacion(ventana, error, id_servicio):
    """Muestra el resultado de una renovación fallida sin reintentar ni desbloquear."""
    if isinstance(error, RenovacionConcurrenteError):
        messagebox.showwarning("Renovacion", _MSG_CONCURRENTE, parent=ventana)
        return
    if isinstance(error, RenovacionesBloqueadasError):
        ventana._renovacion_bloqueada = True
        messagebox.showwarning("Renovacion", _MSG_BLOQUEADA, parent=ventana)
        return
    if not isinstance(error, ErrorTransaccionalRenovacion):
        if isinstance(error, ValueError):
            messagebox.showerror("Renovacion", str(error), parent=ventana)
        else:
            messagebox.showerror("Renovacion", _MSG_ORDINARIA, parent=ventana)
        return

    ventana._renovacion_bloqueada = True
    confirmada = isinstance(error, (
        RenovacionConfirmadaRecursosError, RenovacionConfirmadaNoEntregadaError,
    ))
    if isinstance(error, RenovacionConfirmadaRecursosError):
        mensaje = _MSG_CONFIRMADA_RECURSOS
    elif isinstance(error, RenovacionConfirmadaNoEntregadaError):
        mensaje = _MSG_CONFIRMADA_NO_ENTREGADA
    elif isinstance(error, RenovacionInciertaError):
        mensaje = _MSG_INCIERTA
    else:
        mensaje = _mensaje_recursos_no_verificados(error)
    if confirmada:
        mensaje += _periodo_confirmado(ventana, error, id_servicio)
        if error.estado_recursos is EstadoRecursos.LIBERADOS:
            try:
                ventana.cargar_servicios(seleccionar_id=id_servicio)
            except Exception:
                mensaje += "\n" + _MSG_LISTA_NO_ACTUALIZADA
    messagebox.showwarning("Renovacion", mensaje, parent=ventana)


def _mostrar_mensaje_escritura(funcion, ventana, mensaje):
    try:
        funcion("Servicios", mensaje, parent=ventana)
    except Exception:
        pass


def _tratar_error_escritura(ventana, error, operacion, id_servicio=None):
    """Informa el resultado de una escritura fallida sin reintentar ni desbloquear."""
    if isinstance(error, ServicioEscrituraConcurrenteError):
        _mostrar_mensaje_escritura(messagebox.showwarning, ventana, _MSG_ESCRITURA_CONCURRENTE)
        return
    if isinstance(error, ServicioEscriturasBloqueadasError):
        ventana._escritura_bloqueada = True
        _mostrar_mensaje_escritura(messagebox.showwarning, ventana, _MSG_ESCRITURA_BLOQUEADA)
        return
    if not isinstance(error, ErrorTransaccionalServicio):
        mensaje = (
            str(error) if isinstance(error, ValueError)
            else _MSG_ESCRITURA_ORDINARIA[operacion]
        )
        _mostrar_mensaje_escritura(messagebox.showerror, ventana, mensaje)
        return

    # Protección previa a cualquier recarga o mensaje susceptible de fallar.
    ventana._escritura_bloqueada = True
    confirmada = isinstance(error, (
        ServicioConfirmadoRecursosError, ServicioConfirmadoNoEntregadoError,
    ))
    if isinstance(error, ServicioConfirmadoRecursosError):
        mensaje = _MSG_ESCRITURA_CONFIRMADA_RECURSOS
    elif isinstance(error, ServicioConfirmadoNoEntregadoError):
        mensaje = _MSG_ESCRITURA_CONFIRMADA_NO_ENTREGADA
    elif isinstance(error, ServicioConfirmacionIncierta):
        mensaje = _MSG_ESCRITURA_INCIERTA
    else:
        mensaje = _MSG_ESCRITURA_RECURSOS
    if confirmada:
        identificador = id_servicio
        if operacion == "guardar":
            identificador = (
                error.resultado_legado if error.resultado_disponible else None
            )
            if identificador is not None:
                mensaje += f"\nIdentificador del servicio: {identificador}."
        mensaje = f"{_MSG_ESCRITURA_CONFIRMADA[operacion]}\n{mensaje}"
        if error.estado_recursos is EstadoRecursos.LIBERADOS:
            try:
                ventana.cargar_servicios(
                    seleccionar_id=None if operacion == "eliminar" else identificador
                )
            except Exception:
                mensaje += "\n" + _MSG_LISTA_NO_ACTUALIZADA
    _mostrar_mensaje_escritura(messagebox.showwarning, ventana, mensaje)


def _escritura_permitida(ventana):
    if getattr(ventana, "_escritura_en_curso", False):
        return False
    if getattr(ventana, "_renovacion_en_curso", False):
        return False
    if getattr(ventana, "_renovacion_bloqueada", False):
        _mostrar_mensaje_escritura(
            messagebox.showwarning, ventana, _MSG_ESCRITURA_BLOQUEADA
        )
        return False
    if getattr(ventana, "_escritura_bloqueada", False):
        _mostrar_mensaje_escritura(
            messagebox.showwarning, ventana, _MSG_ESCRITURA_BLOQUEADA
        )
        return False
    return True


def _botones_escritura(ventana):
    return {
        nombre: getattr(ventana, nombre, None)
        for nombre in (
            "boton_guardar", "boton_modificar", "boton_eliminar", "boton_renovar",
        )
    }


def _deshabilitar_escrituras(ventana):
    for nombre, boton in _botones_escritura(ventana).items():
        if nombre != "boton_renovar":
            _configurar_boton(boton, "disabled")


def _comenzar_escritura(ventana):
    ventana._escritura_en_curso = True
    ventana._estado_renovar_diferido = None
    botones = _botones_escritura(ventana)
    previos = {nombre: _leer_estado_boton(boton) for nombre, boton in botones.items()}
    for boton in botones.values():
        _configurar_boton(boton, "disabled")
    return previos


def _finalizar_escritura(ventana, previos):
    ventana._escritura_en_curso = False
    diferido = getattr(ventana, "_estado_renovar_diferido", None)
    ventana._estado_renovar_diferido = None
    renovacion_bloqueada = getattr(ventana, "_renovacion_bloqueada", False)
    escritura_bloqueada = getattr(ventana, "_escritura_bloqueada", False)
    for nombre, boton in _botones_escritura(ventana).items():
        bloqueado = (
            renovacion_bloqueada or escritura_bloqueada
        )
        previo = previos.get(nombre, "normal")
        if nombre == "boton_renovar" and diferido is not None:
            previo = diferido
        _configurar_boton(boton, "disabled" if bloqueado else previo)


def _ejecutar_escritura(ventana, operacion, ejecutar, id_servicio=None):
    """Ejecuta ejecutar() y devuelve (confirmada, resultado) sin ocultar BaseException."""
    try:
        return True, ejecutar()
    except Exception as error:
        _tratar_error_escritura(ventana, error, operacion, id_servicio)
        return False, None
    except BaseException:
        ventana._escritura_bloqueada = True
        raise


try:
    from services.catalogo_service import CatalogoService
except Exception:
    CatalogoService = None


class ServiciosWindow(ctk.CTkToplevel):

    def __init__(self, master, cliente_id, cliente_nombre):
        super().__init__(master)

        self.cliente_id = cliente_id
        self.cliente_nombre = cliente_nombre
        self.campos_formulario = {}
        self.activo_var = ctk.IntVar(value=1)
        self.renovable_var = ctk.IntVar(value=1)
        self._catalogo_map = {}
        self.catalogo_values = []
        self._fecha_fin_editada_manual = False

        self.title(f"Servicios - {cliente_nombre}")
        self.geometry("1180x700")
        self.minsize(1000, 650)
        self.configure(fg_color="white")
        self.transient(master.winfo_toplevel())
        self.grab_set()

        self.crear_interfaz()
        try:
            self.cargar_catalogo_values()
        except sqlite3.Error as error:
            self.aviso_label.configure(
                text=f"No se pudo cargar el catalogo de servicios: {error}",
                text_color="#C00000",
            )
            self.catalogo_cb.configure(state="disabled")
            self.boton_usar_catalogo.configure(state="disabled")
            self.boton_admin_catalogo.configure(state="disabled")
            return
        self.cargar_servicios()
        self.limpiar_formulario()

    def crear_interfaz(self):
        self.grid_rowconfigure(2, weight=1)
        self.grid_columnconfigure(0, weight=1)

        encabezado = ctk.CTkFrame(self, fg_color="white", corner_radius=0)
        encabezado.grid(row=0, column=0, sticky="ew", padx=20, pady=(18, 8))
        encabezado.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            encabezado,
            text=f"SERVICIOS DE {self.cliente_nombre.upper()}",
            font=("Arial", 22, "bold"),
            text_color="#C00000",
        ).grid(row=0, column=0, sticky="w")

        self.total_label = ctk.CTkLabel(
            encabezado,
            text="Total activo: $ 0,00",
            font=("Arial", 16, "bold"),
            text_color="#111111",
        )
        self.total_label.grid(row=0, column=1, sticky="e")

        self.aviso_label = ctk.CTkLabel(
            self,
            text="Seleccione una fila para editarla o complete los datos para crear un servicio.",
            font=("Arial", 12),
            text_color="#555555",
            wraplength=1000,
        )
        self.aviso_label.grid(row=1, column=0, sticky="w", padx=20, pady=(0, 8))

        contenido = ctk.CTkFrame(self, fg_color="white", corner_radius=0)
        contenido.grid(row=2, column=0, sticky="nsew", padx=20)
        contenido.grid_rowconfigure(0, weight=1)
        contenido.grid_columnconfigure(0, weight=0, minsize=300)
        contenido.grid_columnconfigure(1, weight=1)

        formulario = ctk.CTkScrollableFrame(contenido, fg_color="#F3F3F3", corner_radius=4)
        formulario.grid(row=0, column=0, sticky="nsew", padx=(0, 14))
        formulario.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            formulario,
            text="Datos del servicio",
            font=("Arial", 16, "bold"),
            text_color="#222222",
        ).grid(row=0, column=0, sticky="w", padx=16, pady=(14, 8))

        catalogo_frame = ctk.CTkFrame(formulario, fg_color="#FFFFFF", corner_radius=6)
        catalogo_frame.grid(row=1, column=0, sticky="ew", padx=16, pady=(8, 10))
        catalogo_frame.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            catalogo_frame,
            text="Seleccionar servicio del catálogo",
            font=("Arial", 14, "bold"),
            text_color="#222222",
        ).grid(row=0, column=0, sticky="w", padx=12, pady=(10, 4))

        self.catalogo_cb = ctk.CTkComboBox(
            catalogo_frame,
            values=self.catalogo_values,
            width=260,
            command=self.aplicar_catalogo,
        )
        self.catalogo_cb.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 8))
        self.catalogo_cb.set("")

        botones_catalogo = ctk.CTkFrame(catalogo_frame, fg_color="transparent")
        botones_catalogo.grid(row=2, column=0, sticky="w", padx=12, pady=(0, 10))

        self.boton_usar_catalogo = ctk.CTkButton(
            botones_catalogo,
            text="Usar servicio seleccionado",
            width=220,
            height=34,
            fg_color="#C00000",
            hover_color="#990000",
            command=self.usar_servicio_catalogo,
        )
        self.boton_usar_catalogo.grid(row=0, column=0, padx=(0, 8))

        self.boton_admin_catalogo = ctk.CTkButton(
            botones_catalogo,
            text="Administrar catálogo",
            width=170,
            height=34,
            fg_color="#444444",
            hover_color="#222222",
            command=self.abrir_catalogo_informacion,
        )
        self.boton_admin_catalogo.grid(row=0, column=1)

        campos = (
            ("concepto", "Concepto *"),
            ("descripcion", "Descripcion"),
            ("cantidad", "Cantidad"),
            ("importe", "Importe"),
            ("descuento", "Descuento"),
            ("fecha_inicio", "Fecha de inicio * (DD/MM/AAAA)"),
            ("fecha_fin", "Fecha de fin"),
        )
        for fila, (clave, etiqueta) in enumerate(campos, start=1):
            etiqueta_row = fila * 2 + 3
            entrada_row = etiqueta_row + 1
            ctk.CTkLabel(formulario, text=etiqueta, anchor="w").grid(
                row=etiqueta_row,
                column=0,
                sticky="ew",
                padx=16,
                pady=(8, 0),
            )
            entrada = ctk.CTkEntry(formulario)
            entrada.grid(row=entrada_row, column=0, sticky="ew", padx=16)
            self.campos_formulario[clave] = entrada

        self.campos_formulario["fecha_inicio"].bind(
            "<KeyRelease>", lambda _evento: self.actualizar_fecha_fin_formulario()
        )
        self.campos_formulario["fecha_inicio"].bind(
            "<FocusOut>", lambda _evento: self.actualizar_fecha_fin_formulario()
        )
        self.campos_formulario["fecha_fin"].bind(
            "<KeyRelease>", lambda _evento: self._marcar_fecha_fin_manual()
        )

        self.check_activo = ctk.CTkCheckBox(
            formulario,
            text="Servicio activo",
            variable=self.activo_var,
            onvalue=1,
            offvalue=0,
            fg_color="#C00000",
            hover_color="#990000",
        )
        self.check_activo.grid(row=25, column=0, sticky="w", padx=16, pady=(18, 6))

        self.check_renovable = ctk.CTkCheckBox(
            formulario,
            text="Renovable",
            variable=self.renovable_var,
            onvalue=1,
            offvalue=0,
            fg_color="#C00000",
            hover_color="#990000",
        )
        self.check_renovable.grid(row=26, column=0, sticky="w", padx=16, pady=(4, 14))

        tabla_frame = ctk.CTkFrame(contenido, fg_color="white", corner_radius=0)
        tabla_frame.grid(row=0, column=1, sticky="nsew")
        tabla_frame.grid_rowconfigure(0, weight=1)
        tabla_frame.grid_columnconfigure(0, weight=1)

        columnas = (
            "id", "concepto", "cantidad", "total", "inicio", "fin",
            "renovable", "estado_periodo", "activo",
        )
        self.tabla = ttk.Treeview(tabla_frame, columns=columnas, show="headings", height=15)
        encabezados = {
            "id": ("ID", 48),
            "concepto": ("Concepto", 210),
            "cantidad": ("Cantidad", 75),
            "total": ("Total", 105),
            "inicio": ("Inicio", 95),
            "fin": ("Fin", 95),
            "renovable": ("Renovable", 80),
            "estado_periodo": ("Periodo", 90),
            "activo": ("Activo", 60),
        }
        for columna, (texto, ancho) in encabezados.items():
            self.tabla.heading(columna, text=texto)
            self.tabla.column(
                columna,
                width=ancho,
                anchor="w" if columna == "concepto" else "center",
                stretch=columna == "concepto",
            )

        self.tabla.bind("<<TreeviewSelect>>", self.cargar_seleccion_en_formulario)
        self.tabla.bind("<Double-1>", self.cargar_seleccion_en_formulario)
        self.tabla.tag_configure("vencido", foreground="#C00000")

        scroll_y = ttk.Scrollbar(tabla_frame, orient="vertical", command=self.tabla.yview)
        scroll_x = ttk.Scrollbar(tabla_frame, orient="horizontal", command=self.tabla.xview)
        self.tabla.configure(yscrollcommand=scroll_y.set, xscrollcommand=scroll_x.set)
        self.tabla.grid(row=0, column=0, sticky="nsew")
        scroll_y.grid(row=0, column=1, sticky="ns")
        scroll_x.grid(row=1, column=0, sticky="ew")

        acciones = ctk.CTkFrame(self, fg_color="white", corner_radius=0)
        acciones.grid(row=3, column=0, sticky="ew", padx=20, pady=18)
        acciones.grid_columnconfigure(5, weight=1)

        self.boton_guardar = ctk.CTkButton(
            acciones,
            text="Guardar",
            width=125,
            height=38,
            fg_color="#C00000",
            hover_color="#990000",
            command=self.guardar_servicio,
        )
        self.boton_guardar.grid(row=0, column=0, padx=(0, 8))

        self.boton_modificar = ctk.CTkButton(
            acciones,
            text="Modificar",
            width=125,
            height=38,
            fg_color="#444444",
            hover_color="#222222",
            command=self.modificar_servicio,
        )
        self.boton_modificar.grid(row=0, column=1, padx=8)

        self.boton_eliminar = ctk.CTkButton(
            acciones,
            text="Eliminar",
            width=125,
            height=38,
            fg_color="#7A0000",
            hover_color="#550000",
            command=self.eliminar_servicio_seleccionado,
        )
        self.boton_eliminar.grid(row=0, column=2, padx=8)

        self.boton_renovar = ctk.CTkButton(
            acciones,
            text="Renovar periodo",
            width=140,
            height=38,
            fg_color="#333333",
            hover_color="#111111",
            command=self.renovar_periodo,
        )
        self.boton_renovar.grid(row=0, column=3, padx=8)

        self.boton_limpiar = ctk.CTkButton(
            acciones,
            text="Limpiar",
            width=145,
            height=38,
            fg_color="#555555",
            hover_color="#333333",
            command=self.limpiar_formulario,
        )
        self.boton_limpiar.grid(row=0, column=4, padx=8)

        self.boton_cerrar = ctk.CTkButton(
            acciones,
            text="Cerrar",
            width=110,
            height=38,
            fg_color="#666666",
            hover_color="#444444",
            command=self.destroy,
        )
        self.boton_cerrar.grid(row=0, column=6, sticky="e")

    def cargar_servicios(self, seleccionar_id=None):
        ahora = datetime.now()
        for item in self.tabla.get_children():
            self.tabla.delete(item)

        item_seleccionado = None
        for servicio in ServicioService.listar_solo_lectura(self.cliente_id, ahora):
            estado_periodo = servicio[12] or "Activo"
            item = self.tabla.insert(
                "",
                "end",
                values=(
                    servicio[0],
                    servicio[2],
                    self.formatear_numero(servicio[4]),
                    self.formatear_moneda(servicio[8]),
                    self.formatear_fecha(servicio[9]),
                    self.formatear_fecha(servicio[10]),
                    "Si" if servicio[11] else "No",
                    estado_periodo,
                    "Si" if servicio[7] else "No",
                ),
                tags=("vencido",)
                if estado_periodo in ("Vencido", "Finalizado")
                else (),
            )
            if servicio[0] == seleccionar_id:
                item_seleccionado = item

        if item_seleccionado:
            self.tabla.selection_set(item_seleccionado)
            self.tabla.focus(item_seleccionado)
            self.tabla.see(item_seleccionado)

        total_cliente = ServicioService.total_cliente(self.cliente_id, ahora)
        self.total_label.configure(
            text=f"Total activo: {self.formatear_moneda(total_cliente)}"
        )

    def guardar_servicio(self):
        if not _escritura_permitida(self):
            return
        previos = _comenzar_escritura(self)
        try:
            servicio = self.obtener_servicio_formulario()
            if servicio is None:
                return

            confirmada, nuevo_id = _ejecutar_escritura(
                self,
                "guardar", lambda: ServicioService.guardar(servicio)
            )
            if not confirmada:
                return

            # Protección previa a cualquier recarga o mensaje susceptible de fallar.
            self._escritura_bloqueada = True
            try:
                self.cargar_servicios(seleccionar_id=nuevo_id)
                self.limpiar_formulario(limpiar_seleccion=False)
            except Exception:
                _mostrar_mensaje_escritura(
                    messagebox.showwarning,
                    self,
                    f"El servicio quedó creado (identificador {nuevo_id}). "
                    f"{_MSG_LISTA_NO_ACTUALIZADA} No repita la operación.",
                )
                return
            try:
                messagebox.showinfo(
                    "Servicios",
                    "Servicio creado correctamente.",
                    parent=self,
                )
            except Exception:
                return
            self._escritura_bloqueada = False
        finally:
            _finalizar_escritura(self, previos)

    def modificar_servicio(self):
        if not _escritura_permitida(self):
            return
        previos = _comenzar_escritura(self)
        try:
            id_servicio = self.obtener_id_seleccionado()
            if id_servicio is None:
                messagebox.showwarning("Atencion", "Seleccione un servicio para modificar.")
                return

            servicio = self.obtener_servicio_formulario(id_servicio=id_servicio)
            if servicio is None:
                return

            confirmada, _ = _ejecutar_escritura(
                self,
                "actualizar", lambda: ServicioService.actualizar(servicio), id_servicio
            )
            if not confirmada:
                return

            self._escritura_bloqueada = True
            try:
                self.cargar_servicios(seleccionar_id=id_servicio)
            except Exception:
                _mostrar_mensaje_escritura(
                    messagebox.showwarning,
                    self,
                    f"El servicio quedó modificado. {_MSG_LISTA_NO_ACTUALIZADA} "
                    "No repita la operación.",
                )
                return
            try:
                messagebox.showinfo(
                    "Servicios",
                    "Servicio modificado correctamente.",
                    parent=self,
                )
            except Exception:
                return
            self._escritura_bloqueada = False
        finally:
            _finalizar_escritura(self, previos)

    def renovar_periodo(self):
        if getattr(self, "_escritura_en_curso", False):
            return
        if getattr(self, "_renovacion_en_curso", False):
            return
        if getattr(self, "_renovacion_bloqueada", False):
            messagebox.showwarning("Renovacion", _MSG_ACCION_BLOQUEADA, parent=self)
            return
        if getattr(self, "_escritura_bloqueada", False):
            messagebox.showwarning("Renovacion", _MSG_ACCION_BLOQUEADA, parent=self)
            return
        id_servicio = self.obtener_id_seleccionado()
        if id_servicio is None:
            messagebox.showwarning("Atencion", "Seleccione un servicio para renovar.")
            return

        self._renovacion_en_curso = True
        boton = getattr(self, "boton_renovar", None)
        estado_previo = _leer_estado_boton(boton)
        _configurar_boton(boton, "disabled")
        try:
            try:
                inicio, fin = ServicioService.renovar_periodo(id_servicio)
            except Exception as error:
                _tratar_error_renovacion(self, error, id_servicio)
                return
            except BaseException:
                self._renovacion_bloqueada = True
                raise

            periodo = (
                f"Nuevo periodo: {self.formatear_fecha(inicio)} "
                f"al {self.formatear_fecha(fin)}."
            )
            # Protección previa a cualquier recarga o mensaje susceptible de fallar.
            self._renovacion_bloqueada = True
            try:
                self.cargar_servicios(seleccionar_id=id_servicio)
            except Exception:
                try:
                    messagebox.showwarning(
                        "Renovacion",
                        f"La renovación quedó confirmada. {periodo}\n"
                        f"{_MSG_LISTA_NO_ACTUALIZADA} No repita la operación.",
                        parent=self,
                    )
                except Exception:
                    pass
                return
            try:
                messagebox.showinfo("Periodo renovado", periodo, parent=self)
            except Exception:
                return
            self._renovacion_bloqueada = False
        finally:
            self._renovacion_en_curso = False
            _configurar_boton(
                boton,
                "disabled"
                if getattr(self, "_renovacion_bloqueada", False)
                or getattr(self, "_escritura_bloqueada", False)
                else estado_previo,
            )
            if getattr(self, "_renovacion_bloqueada", False):
                _deshabilitar_escrituras(self)

    def eliminar_servicio_seleccionado(self):
        if not _escritura_permitida(self):
            return
        previos = _comenzar_escritura(self)
        try:
            id_servicio = self.obtener_id_seleccionado()
            if id_servicio is None:
                messagebox.showwarning("Atencion", "Seleccione un servicio para eliminar.")
                return

            valores = self.tabla.item(self.tabla.selection()[0], "values")
            if not messagebox.askyesno(
                "Confirmar eliminacion",
                f"Desea eliminar el servicio '{valores[1]}'?",
                parent=self,
            ):
                return

            confirmada, _ = _ejecutar_escritura(
                self,
                "eliminar", lambda: ServicioService.eliminar(id_servicio), id_servicio
            )
            if not confirmada:
                return

            self._escritura_bloqueada = True
            try:
                self.cargar_servicios()
                self.limpiar_formulario()
            except Exception:
                _mostrar_mensaje_escritura(
                    messagebox.showwarning,
                    self,
                    f"El servicio quedó eliminado. {_MSG_LISTA_NO_ACTUALIZADA} "
                    "No repita la operación.",
                )
                return
            self._escritura_bloqueada = False
        finally:
            _finalizar_escritura(self, previos)

    def cargar_seleccion_en_formulario(self, _evento=None):
        id_servicio = self.obtener_id_seleccionado()
        if id_servicio is None:
            return
        ahora = datetime.now()
        fila = ServicioService.obtener_solo_lectura(id_servicio, ahora)
        if fila is None:
            self.cargar_servicios()
            return

        valores = {
            "concepto": fila[2] or "",
            "descripcion": fila[3] or "",
            "cantidad": self.formatear_numero(fila[4]),
            "importe": self.formatear_numero(fila[5]),
            "descuento": self.formatear_numero(fila[6]),
            "fecha_inicio": self.formatear_fecha(fila[8]),
            "fecha_fin": self.formatear_fecha(fila[9]),
        }
        for clave, valor in valores.items():
            self.establecer_campo(clave, valor)
        self._fecha_fin_editada_manual = False
        self.activo_var.set(1 if fila[7] else 0)
        self.renovable_var.set(1 if fila[10] else 0)
        self.boton_renovar.configure(
            state="normal"
            if fila[10]
            and not getattr(self, "_renovacion_bloqueada", False)
            and not getattr(self, "_escritura_bloqueada", False)
            and not getattr(self, "_escritura_en_curso", False)
            else "disabled"
        )
        if getattr(self, "_escritura_en_curso", False):
            self._estado_renovar_diferido = "normal" if fila[10] else "disabled"

    def limpiar_formulario(self, limpiar_seleccion=True):
        for clave in self.campos_formulario:
            self.establecer_campo(clave, "")
        self._fecha_fin_editada_manual = False
        self.establecer_campo("cantidad", "1")
        self.establecer_campo("importe", "0")
        self.establecer_campo("descuento", "0")
        self.establecer_campo("fecha_inicio", date.today().strftime("%d/%m/%Y"))
        self.actualizar_fecha_fin_formulario(forzar=True)
        self.activo_var.set(1)
        self.renovable_var.set(1)
        self.boton_renovar.configure(state="disabled")
        if getattr(self, "_escritura_en_curso", False):
            self._estado_renovar_diferido = "disabled"
        if limpiar_seleccion:
            self.tabla.selection_remove(self.tabla.selection())
        self.campos_formulario["concepto"].focus_set()

    def _crear_tabla_catalogo_si_falta(self):
        conn = conectar()
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS catalogo_servicios(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                nombre TEXT NOT NULL,
                descripcion TEXT,
                precio REAL NOT NULL DEFAULT 0,
                activo INTEGER DEFAULT 1
            )
        """)
        conn.commit()
        conn.close()

    def _seed_catalogo_inicial(self):
        conn = conectar()
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM catalogo_servicios")
        if cur.fetchone()[0] > 0:
            conn.close()
            return
        servicios = [
            ("Publicidad rotativa", "Servicio de publicidad rotativa", 1500.0, 1),
            ("Auspicio", "Auspicio de eventos o programas", 2500.0, 1),
            ("Programa radial", "Publicidad en programa radial", 1800.0, 1),
            ("Streaming", "Publicidad o contenido en streaming", 2200.0, 1),
            ("Facebook", "Campaña publicitaria en Facebook", 1600.0, 1),
            ("Instagram", "Campaña publicitaria en Instagram", 1700.0, 1),
            ("Cobertura de eventos", "Cobertura y producción de eventos", 3000.0, 1),
            ("Producción comercial", "Producción comercial y edición", 3500.0, 1),
            ("Publicidad política", "Campaña política y difusión", 4000.0, 1),
            ("Banner web", "Diseño y publicación de banner web", 1200.0, 1),
            ("Publicidad especial", "Campaña publicitaria especial", 2800.0, 1),
            ("Otro", "Otro tipo de servicio", 1000.0, 1),
        ]
        cur.executemany(
            "INSERT INTO catalogo_servicios(nombre, descripcion, precio, activo) VALUES(?,?,?,?)",
            servicios,
        )
        conn.commit()
        conn.close()

    def cargar_catalogo_values(self):
        self._crear_tabla_catalogo_si_falta()
        self._seed_catalogo_inicial()

        conn = conectar()
        cur = conn.cursor()
        cur.execute(
            "SELECT id, nombre, descripcion, precio, activo FROM catalogo_servicios WHERE activo=1 ORDER BY nombre"
        )
        filas = cur.fetchall()
        conn.close()

        self._catalogo_map = {}
        valores = []
        for fila in filas:
            display = f"{fila[1]} - {self.formatear_moneda(fila[3])}"
            valores.append(display)
            self._catalogo_map[display] = fila

        try:
            self.catalogo_cb.configure(values=valores)
            self.catalogo_cb.set("")
        except Exception:
            pass

    def aplicar_catalogo(self, _valor=None):
        seleccionado = self.catalogo_cb.get()
        if not seleccionado:
            return
        info = getattr(self, '_catalogo_map', {}).get(seleccionado)
        if not info:
            return
        self.establecer_campo('concepto', info[1] or '')
        self.establecer_campo('descripcion', info[2] or '')
        self.establecer_campo('importe', f"{float(info[3] or 0):.2f}")

    def usar_servicio_catalogo(self):
        self.aplicar_catalogo()
        if self.campos_formulario['concepto'].get().strip():
            self.campos_formulario['importe'].focus_set()

    def abrir_catalogo_informacion(self):
        messagebox.showinfo(
            'Catálogo',
            'Puede administrar los precios base desde Configuración > Catálogo de Servicios.',
            parent=self,
        )

    def obtener_servicio_formulario(self, id_servicio=None):
        concepto = self.campos_formulario["concepto"].get().strip()
        if not concepto:
            messagebox.showerror("Error", "El concepto es obligatorio.", parent=self)
            return None

        try:
            cantidad = self.convertir_decimal(self.campos_formulario["cantidad"].get() or "1")
            importe = self.convertir_decimal(self.campos_formulario["importe"].get() or "0")
            descuento = self.convertir_decimal(self.campos_formulario["descuento"].get() or "0")
            fecha_inicio = datetime.strptime(
                self.campos_formulario["fecha_inicio"].get().strip(),
                "%d/%m/%Y",
            ).date()
            fecha_fin = datetime.strptime(
                self.campos_formulario["fecha_fin"].get().strip(),
                "%d/%m/%Y",
            ).date()
        except ValueError:
            messagebox.showerror(
                "Error",
                "Ingrese valores numericos validos y una fecha DD/MM/AAAA.",
                parent=self,
            )
            return None

        if cantidad <= 0 or importe < 0 or descuento < 0:
            messagebox.showerror(
                "Error",
                "Cantidad debe ser mayor que cero; importe y descuento no pueden ser negativos.",
                parent=self,
            )
            return None

        if fecha_fin < fecha_inicio:
            messagebox.showerror(
                "Error",
                "La fecha de fin no puede ser anterior a la fecha de inicio.",
                parent=self,
            )
            return None

        return Servicio(
            id=id_servicio,
            cliente_id=self.cliente_id,
            concepto=concepto,
            descripcion=self.campos_formulario["descripcion"].get().strip(),
            cantidad=cantidad,
            importe=importe,
            descuento=descuento,
            activo=self.activo_var.get(),
            fecha_inicio=fecha_inicio.isoformat(),
            fecha_fin=fecha_fin.isoformat(),
            renovable=self.renovable_var.get(),
            estado_periodo="Activo",
        )

    def actualizar_fecha_fin_formulario(self, forzar=False):
        if self._fecha_fin_editada_manual and not forzar:
            return
        try:
            inicio = datetime.strptime(
                self.campos_formulario["fecha_inicio"].get().strip(),
                "%d/%m/%Y",
            ).date()
        except ValueError:
            self.establecer_campo("fecha_fin", "")
            return
        fin = ServicioService.sumar_un_mes(inicio)
        self.establecer_campo("fecha_fin", fin.strftime("%d/%m/%Y"))

    def _marcar_fecha_fin_manual(self):
        self._fecha_fin_editada_manual = True

    def establecer_campo(self, clave, valor):
        entrada = self.campos_formulario[clave]
        estado_anterior = entrada.cget("state")
        if estado_anterior == "disabled":
            entrada.configure(state="normal")
        entrada.delete(0, "end")
        entrada.insert(0, valor)
        if estado_anterior == "disabled":
            entrada.configure(state="disabled")

    def obtener_id_seleccionado(self):
        seleccion = self.tabla.selection()
        if not seleccion:
            return None
        valores = self.tabla.item(seleccion[0], "values")
        return int(valores[0]) if valores else None

    @staticmethod
    def convertir_decimal(valor):
        normalizado = valor.strip().replace("$", "").replace(" ", "")
        if "," in normalizado and "." in normalizado:
            normalizado = normalizado.replace(".", "").replace(",", ".")
        else:
            normalizado = normalizado.replace(",", ".")
        return float(normalizado)

    @staticmethod
    def formatear_numero(valor):
        return f"{float(valor or 0):.2f}"

    @staticmethod
    def formatear_fecha(valor):
        try:
            return datetime.strptime(valor, "%Y-%m-%d").strftime("%d/%m/%Y")
        except (TypeError, ValueError):
            return valor or ""

    @staticmethod
    def formatear_moneda(valor):
        numero = f"{float(valor or 0):,.2f}"
        return "$ " + numero.replace(",", "X").replace(".", ",").replace("X", ".")
