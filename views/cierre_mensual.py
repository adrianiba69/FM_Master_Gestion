from datetime import datetime
from tkinter import TclError, messagebox, ttk

import customtkinter as ctk

from services.cierre_mensual_service import (
    CierreMensualService,
    RenovacionCierreBloqueadaError,
)
from services.resumen_service import (
    ResumenConcurrenteError,
    ResumenConfirmadoNoEntregadoError,
    ResumenConfirmadoRecursosError,
    ResumenInciertoError,
    ResumenesBloqueadosError,
)
from services.servicio_service import (
    ErrorTransaccionalRenovacion,
    EstadoConfirmacion,
    RenovacionConcurrenteError,
    RenovacionConfirmadaNoEntregadaError,
    RenovacionConfirmadaRecursosError,
    RenovacionInciertaError,
    RenovacionesBloqueadasError,
)

_MSG_RES_INCIERTA = (
    "No se pudo determinar si los resúmenes quedaron confirmados. No repita la "
    "operación. Se requiere una verificación antes de continuar."
)
_MSG_RES_CONFIRMADA_RECURSOS = (
    "El resumen quedó confirmado, pero no se pudo verificar la liberación de los "
    "recursos. No lo genere nuevamente. Se requiere una verificación."
)
_MSG_RES_NO_ENTREGADA = (
    "El resumen quedó confirmado, aunque no pudo entregarse completamente. No lo "
    "genere nuevamente."
)
_MSG_RES_BLOQUEADA = (
    "Existe una operación de resúmenes pendiente de verificación. La nueva "
    "solicitud no se ejecutó."
)
_MSG_RES_CONCURRENTE = (
    "Existe otra operación de resúmenes en curso. La nueva solicitud no se ejecutó."
)
_MSG_RES_VERIFICACION = (
    "La operación de resúmenes requiere una verificación. No se continuó con más "
    "clientes."
)
_MSG_RES_YA_RESUELTA = (
    "La generación de resúmenes de este cierre ya fue resuelta. El resultado se "
    "conserva y la nueva solicitud no se ejecutó."
)
_MSG_RES_PRESENTACION = (
    "La generación de resúmenes quedó confirmada, pero no pudo mostrarse el "
    "resultado. No la repita; el resultado se conserva."
)
_MSG_RES_COMPENSACION_RECHAZADA = (
    "La compensación de un resumen no se ejecutó por una operación en curso. El "
    "resumen sigue confirmado y se detuvo el procesamiento."
)
_MSG_RES_CIERRE_INCOMPLETO = (
    "El cierre quedó incompleto: no se ejecutaron la renovación, el backup ni los "
    "informes. Los resúmenes confirmados se conservan. No repita la generación "
    "desde este cierre."
)


def _mensaje_error_resumenes(error):
    if isinstance(error, ResumenConcurrenteError):
        return _MSG_RES_CONCURRENTE
    if isinstance(error, ResumenesBloqueadosError):
        return _MSG_RES_BLOQUEADA
    if isinstance(error, ResumenConfirmadoRecursosError):
        return _MSG_RES_CONFIRMADA_RECURSOS
    if isinstance(error, ResumenConfirmadoNoEntregadoError):
        return _MSG_RES_NO_ENTREGADA
    if isinstance(error, ResumenInciertoError):
        return _MSG_RES_INCIERTA
    return _MSG_RES_VERIFICACION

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
_MSG_CIERRE_INCOMPLETO = (
    "El cierre quedó incompleto: no se ejecutaron el backup ni los informes. Los "
    "resúmenes generados y las renovaciones confirmadas se conservan. No repita "
    "la renovación desde este cierre."
)
_ESTADOS_CONFIRMACION = {
    EstadoConfirmacion.NO_INICIADA: "La renovación no se inició.",
    EstadoConfirmacion.REVERTIDA: "La renovación fue revertida.",
    EstadoConfirmacion.CONFIRMADA: "La renovación quedó confirmada.",
    EstadoConfirmacion.INCIERTA: (
        "No se pudo determinar si la renovación quedó confirmada. No repita la operación."
    ),
}


def _mensaje_error_transaccional(error):
    if isinstance(error, RenovacionConcurrenteError):
        return _MSG_CONCURRENTE
    if isinstance(error, (RenovacionesBloqueadasError, RenovacionCierreBloqueadaError)):
        return _MSG_BLOQUEADA
    if isinstance(error, RenovacionConfirmadaRecursosError):
        return _MSG_CONFIRMADA_RECURSOS
    if isinstance(error, RenovacionConfirmadaNoEntregadaError):
        return _MSG_CONFIRMADA_NO_ENTREGADA
    if isinstance(error, RenovacionInciertaError):
        return _MSG_INCIERTA
    confirmacion = _ESTADOS_CONFIRMACION.get(
        getattr(error, "estado_confirmacion", None),
        "No se pudo establecer el estado de la renovación.",
    )
    return (
        f"{confirmacion}\nNo se pudo verificar la liberación de los recursos. "
        "Se requiere una verificación."
    )


def _configurar_boton(boton, estado):
    if boton is None:
        return
    try:
        boton.configure(state=estado)
    except TclError:
        pass


def _configurar_boton_texto(boton, estado, texto):
    if boton is None:
        return
    try:
        boton.configure(state=estado, text=texto)
    except TclError:
        pass


def _contar(valor):
    try:
        return len(valor)
    except TypeError:
        return 0


class CierreMensualFrame(ctk.CTkFrame):
    ROJO = "#C00000"
    NEGRO = "#1B1B1B"

    _renovacion_en_curso = False
    _renovacion_resuelta = False
    _cierre_incompleto = False
    _backup_iniciado = False
    _informes_en_curso = False
    _informes_exportados = False
    _generacion_en_curso = False
    _generacion_resuelta = False
    _presentacion_pendiente = False
    _resumenes_bloqueados = False
    boton_renovar_si = None
    boton_renovar_no = None

    def __init__(self, master):
        super().__init__(master, fg_color="white", corner_radius=0)
        self.servicio = CierreMensualService()
        self.paso = 1
        self.pendientes = []
        self.seleccionados = set()
        self.resultado_generacion = None
        self._crear_base()
        self.mostrar_paso_1()

    def _crear_base(self):
        self.grid_rowconfigure(1, weight=1)
        self.grid_columnconfigure(1, weight=1)
        cabecera = ctk.CTkFrame(self, fg_color="white", corner_radius=0)
        cabecera.grid(row=0, column=0, columnspan=2, sticky="ew", padx=20, pady=(18, 10))
        cabecera.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            cabecera, text="CIERRE DEL MES", font=("Arial", 26, "bold"),
            text_color=self.ROJO,
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(
            cabecera, text=self.servicio.periodo, font=("Arial", 15, "bold"),
            text_color="#555555",
        ).grid(row=0, column=1, sticky="e")

        self.barra_pasos = ctk.CTkFrame(self, width=190, fg_color=self.NEGRO, corner_radius=0)
        self.barra_pasos.grid(row=1, column=0, sticky="nsw")
        self.barra_pasos.grid_propagate(False)
        self.etiquetas_pasos = []
        nombres = ("Análisis", "Selección", "Resúmenes PDF", "Resultado", "Renovación", "Backup", "Informes")
        for indice, nombre in enumerate(nombres, 1):
            etiqueta = ctk.CTkLabel(
                self.barra_pasos, text=f"PASO {indice}\n{nombre}", anchor="w",
                justify="left", height=54, corner_radius=4, padx=14,
                font=("Arial", 12, "bold"), text_color="#BBBBBB",
            )
            etiqueta.pack(fill="x", padx=10, pady=(10 if indice == 1 else 3, 0))
            self.etiquetas_pasos.append(etiqueta)

        self.contenido = ctk.CTkFrame(self, fg_color="white", corner_radius=0)
        self.contenido.grid(row=1, column=1, sticky="nsew", padx=22, pady=(0, 18))
        self.contenido.grid_rowconfigure(1, weight=1)
        self.contenido.grid_columnconfigure(0, weight=1)

    def _preparar_paso(self, numero, titulo, detalle):
        self.paso = numero
        for widget in self.contenido.winfo_children():
            widget.destroy()
        for indice, etiqueta in enumerate(self.etiquetas_pasos, 1):
            if indice < numero:
                etiqueta.configure(fg_color="#333333", text_color="#FFFFFF")
            elif indice == numero:
                etiqueta.configure(fg_color=self.ROJO, text_color="#FFFFFF")
            else:
                etiqueta.configure(fg_color="transparent", text_color="#BBBBBB")
        encabezado = ctk.CTkFrame(self.contenido, fg_color="white", corner_radius=0)
        encabezado.grid(row=0, column=0, sticky="ew", pady=(4, 12))
        ctk.CTkLabel(
            encabezado, text=f"PASO {numero} · {titulo}", font=("Arial", 20, "bold"),
            text_color="#222222",
        ).pack(anchor="w")
        ctk.CTkLabel(
            encabezado, text=detalle, font=("Arial", 12), text_color="#666666",
        ).pack(anchor="w", pady=(3, 0))

    def _boton_continuar(self, comando, texto="Continuar"):
        boton = ctk.CTkButton(
            self.contenido, text=texto, width=180, height=42,
            fg_color=self.ROJO, hover_color="#990000", command=comando,
        )
        boton.grid(row=2, column=0, sticky="e", pady=(14, 0))
        return boton

    def mostrar_paso_1(self):
        self._preparar_paso(1, "ANÁLISIS DE SERVICIOS", "Estado de todos los servicios al día de hoy y próximos 7 días.")
        analisis = self.servicio.analizar_servicios()
        marco = ctk.CTkFrame(self.contenido, fg_color="#F5F5F5", corner_radius=6)
        marco.grid(row=1, column=0, sticky="nsew")
        marco.grid_rowconfigure(1, weight=1)
        marco.grid_columnconfigure(0, weight=1)
        resumen = (
            f"Vencidos: {len(analisis['vencidos'])}     "
            f"Vencen hoy: {len(analisis['hoy'])}     "
            f"Vencen en 7 días: {len(analisis['proximos'])}"
        )
        ctk.CTkLabel(marco, text=resumen, font=("Arial", 14, "bold"), text_color=self.ROJO).grid(
            row=0, column=0, sticky="w", padx=14, pady=12
        )
        tabla = ttk.Treeview(marco, columns=("estado", "cliente", "concepto", "fin", "renovable"), show="headings")
        for columna, texto, ancho in (
            ("estado", "Estado", 105), ("cliente", "Cliente", 230),
            ("concepto", "Servicio", 250), ("fin", "Vencimiento", 110),
            ("renovable", "Renovable", 90),
        ):
            tabla.heading(columna, text=texto)
            tabla.column(columna, width=ancho, anchor="w", stretch=columna in ("cliente", "concepto"))
        for clave, estado in (("vencidos", "Vencido"), ("hoy", "Vence hoy"), ("proximos", "Próximo")):
            for item in analisis[clave]:
                tabla.insert("", "end", values=(estado, item["cliente"], item["concepto"], self.fecha(item["fecha_fin"]), "Sí" if item["renovable"] else "No"))
        tabla.grid(row=1, column=0, sticky="nsew", padx=(14, 0), pady=(0, 14))
        scroll = ttk.Scrollbar(marco, command=tabla.yview)
        tabla.configure(yscrollcommand=scroll.set)
        scroll.grid(row=1, column=1, sticky="ns", padx=(0, 14), pady=(0, 14))
        self._boton_continuar(self.mostrar_paso_2)

    def mostrar_paso_2(self):
        self._preparar_paso(2, "CLIENTES CON RESUMEN PENDIENTE", "Seleccione todos los clientes o elija cada uno individualmente.")
        self.pendientes = self.servicio.clientes_pendientes()
        self.seleccionados = {item["cliente_id"] for item in self.pendientes}
        marco = ctk.CTkFrame(self.contenido, fg_color="#F5F5F5", corner_radius=6)
        marco.grid(row=1, column=0, sticky="nsew")
        marco.grid_rowconfigure(1, weight=1)
        marco.grid_columnconfigure(0, weight=1)
        barra = ctk.CTkFrame(marco, fg_color="transparent")
        barra.grid(row=0, column=0, columnspan=2, sticky="ew", padx=12, pady=10)
        ctk.CTkButton(barra, text="☑ Todos", width=105, fg_color="#333333", command=self.seleccionar_todos).pack(side="left", padx=(0, 8))
        ctk.CTkButton(barra, text="☐ Ninguno", width=105, fg_color="#666666", command=self.deseleccionar_todos).pack(side="left")
        self.etiqueta_seleccion = ctk.CTkLabel(barra, text="", font=("Arial", 12, "bold"))
        self.etiqueta_seleccion.pack(side="right")
        self.tabla_pendientes = ttk.Treeview(marco, columns=("marca", "cliente", "servicios", "periodo", "total"), show="headings")
        for columna, texto, ancho in (
            ("marca", "", 45), ("cliente", "Cliente", 220), ("servicios", "Servicios", 300),
            ("periodo", "Período", 190), ("total", "Total", 110),
        ):
            self.tabla_pendientes.heading(columna, text=texto)
            self.tabla_pendientes.column(columna, width=ancho, anchor="w", stretch=columna in ("cliente", "servicios"))
        for item in self.pendientes:
            conceptos = ", ".join(servicio["concepto"] for servicio in item["servicios"])
            periodo = f"{self.fecha(item['fecha_inicio'])} — {self.fecha(item['fecha_fin'])}"
            self.tabla_pendientes.insert("", "end", iid=str(item["cliente_id"]), values=("☑", item["cliente"], conceptos, periodo, self.moneda(item["total"])))
        self.tabla_pendientes.bind("<Double-1>", self.alternar_cliente)
        self.tabla_pendientes.bind("<space>", self.alternar_cliente)
        self.tabla_pendientes.grid(row=1, column=0, sticky="nsew", padx=(12, 0), pady=(0, 12))
        scroll = ttk.Scrollbar(marco, command=self.tabla_pendientes.yview)
        self.tabla_pendientes.configure(yscrollcommand=scroll.set)
        scroll.grid(row=1, column=1, sticky="ns", padx=(0, 12), pady=(0, 12))
        self.actualizar_seleccion()
        self._boton_continuar(self.mostrar_paso_3)

    def seleccionar_todos(self):
        self.seleccionados = {item["cliente_id"] for item in self.pendientes}
        self.actualizar_seleccion()

    def deseleccionar_todos(self):
        self.seleccionados.clear()
        self.actualizar_seleccion()

    def alternar_cliente(self, _evento=None):
        seleccion = self.tabla_pendientes.selection()
        if not seleccion:
            return
        cliente_id = int(seleccion[0])
        if cliente_id in self.seleccionados:
            self.seleccionados.remove(cliente_id)
        else:
            self.seleccionados.add(cliente_id)
        self.actualizar_seleccion()

    def actualizar_seleccion(self):
        for item in self.tabla_pendientes.get_children():
            valores = list(self.tabla_pendientes.item(item, "values"))
            valores[0] = "☑" if int(item) in self.seleccionados else "☐"
            self.tabla_pendientes.item(item, values=valores)
        self.etiqueta_seleccion.configure(text=f"{len(self.seleccionados)} de {len(self.pendientes)} seleccionados")

    def mostrar_paso_3(self):
        self._preparar_paso(3, "GENERAR RESÚMENES PDF", "Los períodos ya incluidos en otro resumen se omiten automáticamente.")
        marco = self._panel_centrado(
            "Generación automática",
            f"Se procesarán {len(self.seleccionados)} clientes y sus servicios pendientes.",
        )
        self.boton_generar = ctk.CTkButton(
            marco, text="Generar todos los resúmenes PDF", width=260, height=46,
            fg_color=self.ROJO, hover_color="#990000", command=self.generar_resumenes,
        )
        self.boton_generar.pack(pady=(20, 0))
        if self._generacion_en_curso:
            _configurar_boton_texto(self.boton_generar, "disabled", "Generando...")
        elif self._generacion_resuelta or self._resumenes_bloqueados:
            _configurar_boton_texto(self.boton_generar, "disabled", "Generación resuelta")

    def generar_resumenes(self):
        if self._generacion_en_curso:
            return
        if self._resumenes_bloqueados:
            self._avisar_resumenes(_MSG_RES_BLOQUEADA)
            return
        if self._generacion_resuelta:
            self._avisar_resumenes(_MSG_RES_YA_RESUELTA)
            return
        self._generacion_en_curso = True
        try:
            _configurar_boton_texto(self.boton_generar, "disabled", "Generando...")
            try:
                self.update_idletasks()
            except TclError:
                pass
            try:
                resultado = self.servicio.generar_resumenes(sorted(self.seleccionados))
            except BaseException:
                self._bloquear_resumenes()
                raise
            self.resultado_generacion = resultado
            if resultado.get("rechazada_concurrencia"):
                self._avisar_resumenes(_MSG_RES_CONCURRENTE)
                _configurar_boton_texto(
                    self.boton_generar, "normal", "Generar todos los resúmenes PDF"
                )
                return
            # Resuelta antes de cualquier presentación: no se repite la generación.
            self._generacion_resuelta = True
            if resultado.get("requiere_verificacion"):
                self._bloquear_resumenes()
                self._avisar_resumenes(
                    _mensaje_error_resumenes(resultado.get("error_transaccional"))
                    + "\n\n" + _MSG_RES_CIERRE_INCOMPLETO
                )
                self._presentar_paso_4(self.mostrar_paso_4)
                return
            if resultado.get("compensacion_rechazada"):
                self._avisar_resumenes(_MSG_RES_COMPENSACION_RECHAZADA)
            self._presentar_paso_4(self.mostrar_paso_4)
        finally:
            self._generacion_en_curso = False

    def _presentar_paso_4(self, presentar):
        self._presentacion_pendiente = True
        try:
            presentar()
        except Exception:
            self._avisar_resumenes(_MSG_RES_PRESENTACION)
            return
        self._presentacion_pendiente = False

    def _bloquear_resumenes(self):
        self._resumenes_bloqueados = True
        self._cierre_incompleto = True

    def _avisar_resumenes(self, mensaje):
        try:
            messagebox.showwarning("Cierre mensual", mensaje, parent=self)
        except Exception:
            pass

    def mostrar_paso_4(self):
        self._preparar_paso(4, "RESULTADO DE GENERACIÓN", "Resumen de la emisión realizada durante este cierre.")
        resultado = self.resultado_generacion or {"generados": 0, "omitidos": 0, "importe_total": 0, "errores": []}
        marco = ctk.CTkFrame(self.contenido, fg_color="#F5F5F5", corner_radius=6)
        marco.grid(row=1, column=0, sticky="nsew")
        for indice, (titulo, valor) in enumerate((
            ("Cantidad generada", resultado["generados"]),
            ("Importe total", self.moneda(resultado["importe_total"])),
            ("Omitidos (sin duplicar)", resultado["omitidos"]),
            ("Errores encontrados", len(resultado["errores"])),
        )):
            tarjeta = ctk.CTkFrame(marco, fg_color=self.ROJO if titulo == "Errores encontrados" and valor else self.NEGRO, corner_radius=6)
            tarjeta.grid(row=0, column=indice, sticky="nsew", padx=8, pady=16)
            marco.grid_columnconfigure(indice, weight=1)
            ctk.CTkLabel(tarjeta, text=titulo.upper(), text_color="white", font=("Arial", 10, "bold")).pack(padx=10, pady=(12, 4))
            ctk.CTkLabel(tarjeta, text=str(valor), text_color="white", font=("Arial", 20, "bold")).pack(padx=10, pady=(0, 12))
        if resultado["errores"]:
            texto = "\n".join(f"• {error}" for error in resultado["errores"])
            ctk.CTkTextbox(marco, height=180).grid(row=1, column=0, columnspan=4, sticky="nsew", padx=8, pady=(0, 16))
            caja = marco.grid_slaves(row=1, column=0)[0]
            caja.insert("1.0", texto)
            caja.configure(state="disabled")
        self._boton_continuar(self.mostrar_paso_5)

    def mostrar_paso_5(self):
        if self._cierre_incompleto:
            self.mostrar_cierre_incompleto()
            return
        cerrado = self._renovacion_en_curso or self._renovacion_resuelta
        estado = "disabled" if cerrado else "normal"
        detalle = "Cada renovación actualizará el período y quedará registrada en el historial."
        if self._renovacion_en_curso:
            detalle = "Hay una renovación en curso. Espere a que finalice."
        elif self._renovacion_resuelta:
            detalle = "La renovación de este cierre ya fue resuelta y no puede repetirse."
        self._preparar_paso(5, "RENOVACIÓN AUTOMÁTICA", "Los servicios renovables vencidos o que vencen hoy pueden avanzar al período siguiente.")
        marco = self._panel_centrado("¿Desea renovar automáticamente los servicios renovables?", detalle)
        botones = ctk.CTkFrame(marco, fg_color="transparent")
        botones.pack(pady=(24, 0))
        self.boton_renovar_si = ctk.CTkButton(botones, text="Sí, renovar", width=150, height=42, fg_color=self.ROJO, state=estado, command=lambda: self.procesar_renovacion(True))
        self.boton_renovar_si.pack(side="left", padx=6)
        self.boton_renovar_no = ctk.CTkButton(botones, text="No renovar", width=150, height=42, fg_color="#555555", state=estado, command=lambda: self.procesar_renovacion(False))
        self.boton_renovar_no.pack(side="left", padx=6)

    def procesar_renovacion(self, renovar):
        if self._renovacion_en_curso or self._renovacion_resuelta:
            return
        self._renovacion_en_curso = True
        _configurar_boton(self.boton_renovar_si, "disabled")
        _configurar_boton(self.boton_renovar_no, "disabled")
        try:
            try:
                resultado = self.servicio.renovar_servicios(renovar)
            except Exception as error:
                self._renovacion_resuelta = True
                continuar = self._resolver_error_renovacion(error)
            except BaseException:
                self._renovacion_resuelta = True
                self._cierre_incompleto = True
                raise
            else:
                continuar = True
                self._renovacion_resuelta = True
                if renovar:
                    try:
                        messagebox.showinfo("Renovaciones", f"Renovados: {len(resultado['renovados'])}\nOmitidos: {resultado['omitidos']}\nErrores: {len(resultado['errores'])}", parent=self)
                    except Exception:
                        pass
            if continuar:
                self.mostrar_paso_6()
            else:
                self.mostrar_cierre_incompleto()
        finally:
            self._renovacion_en_curso = False

    def _resolver_error_renovacion(self, error):
        """Devuelve True solo si el cierre puede continuar sin verificación previa."""
        if isinstance(error, (
            RenovacionConcurrenteError,
            RenovacionCierreBloqueadaError,
            ErrorTransaccionalRenovacion,
        )):
            mensaje = _mensaje_error_transaccional(error)
            self._cierre_incompleto = True
            self.servicio.errores.append(f"Renovación: {mensaje}")
            try:
                messagebox.showwarning(
                    "Cierre mensual", f"{mensaje}\n\n{_MSG_CIERRE_INCOMPLETO}", parent=self
                )
            except Exception:
                pass
            return False
        self.servicio.errores.append(f"Renovación: {_MSG_ORDINARIA}")
        try:
            messagebox.showerror(
                "Cierre mensual",
                f"No se pudieron procesar las renovaciones. {_MSG_ORDINARIA}",
                parent=self,
            )
        except Exception:
            pass
        return True

    def mostrar_cierre_incompleto(self):
        if self._resumenes_bloqueados:
            self._preparar_paso(5, "CIERRE INCOMPLETO", "La generación de resúmenes requiere una verificación antes de continuar.")
            marco = self._panel_centrado(
                "EL CIERRE MENSUAL QUEDÓ INCOMPLETO",
                f"Resúmenes generados: {(self.resultado_generacion or {}).get('generados', 0)}\n\n"
                f"{_MSG_RES_CIERRE_INCOMPLETO}",
            )
            ctk.CTkButton(marco, text="Volver al Panel de Control", width=190, height=42, fg_color=self.NEGRO, command=self.volver_inicio).pack(pady=(24, 0))
            return
        self._preparar_paso(5, "CIERRE INCOMPLETO", "La renovación requiere una verificación antes de continuar.")
        marco = self._panel_centrado(
            "EL CIERRE MENSUAL QUEDÓ INCOMPLETO",
            f"Resúmenes generados: {(self.resultado_generacion or {}).get('generados', 0)}\n"
            f"Renovaciones confirmadas: {_contar(getattr(self.servicio, 'renovaciones', ()))}\n\n"
            f"{_MSG_CIERRE_INCOMPLETO}",
        )
        ctk.CTkButton(marco, text="Volver al Panel de Control", width=190, height=42, fg_color=self.NEGRO, command=self.volver_inicio).pack(pady=(24, 0))

    def mostrar_paso_6(self):
        if self._cierre_incompleto or self._backup_iniciado:
            return
        self._backup_iniciado = True
        self._preparar_paso(6, "BACKUP DEL SISTEMA", "El asistente está creando y verificando una copia de la base de datos.")
        marco = self._panel_centrado("Creando backup...", "La copia también se guardará dentro de la carpeta del cierre.")
        self.update_idletasks()
        try:
            ruta = self.servicio.crear_backup()
        except Exception as error:
            self.servicio.errores.append(f"Backup: {error}")
            titulo, detalle = "No se pudo crear el backup", str(error)
        else:
            titulo, detalle = "Backup creado correctamente", ruta
        for widget in marco.winfo_children():
            widget.destroy()
        ctk.CTkLabel(marco, text=titulo, font=("Arial", 20, "bold"), text_color=self.ROJO).pack(pady=(10, 8))
        ctk.CTkLabel(marco, text=detalle, wraplength=650, text_color="#555555").pack()
        self._boton_continuar(self.mostrar_paso_7, "Exportar informes")

    def mostrar_paso_7(self):
        if self._cierre_incompleto or self._informes_en_curso or self._informes_exportados:
            return
        self._informes_en_curso = True
        try:
            self._preparar_paso(7, "INFORMES DEL MES", "Generando el informe mensual en PDF y Excel.")
            marco = self._panel_centrado("Exportando...", f"Destino: cierres/{self.servicio.periodo}/")
            self.update_idletasks()
            try:
                rutas = self.servicio.exportar_informes()
            except Exception as error:
                self.servicio.errores.append(f"Informes: {error}")
                for widget in marco.winfo_children():
                    widget.destroy()
                ctk.CTkLabel(marco, text="No se pudieron exportar los informes", font=("Arial", 20, "bold"), text_color=self.ROJO).pack(pady=(10, 8))
                ctk.CTkLabel(marco, text=str(error), wraplength=650).pack()
                self._boton_continuar(self.mostrar_paso_7, "Reintentar")
                return
            self._informes_exportados = True
            incidencias = bool(self.servicio.errores)
            for widget in marco.winfo_children():
                widget.destroy()
            titulo = (
                "CIERRE MENSUAL FINALIZADO CON INCIDENCIAS" if incidencias
                else "CIERRE MENSUAL FINALIZADO CORRECTAMENTE"
            )
            ctk.CTkLabel(marco, text=titulo, font=("Arial", 20, "bold"), text_color=self.ROJO).pack(pady=(8, 14))
            ctk.CTkLabel(marco, text=f"PDF: {rutas['pdf']}\n\nExcel: {rutas['excel']}", justify="left", wraplength=700, text_color="#444444").pack()
            ctk.CTkButton(marco, text="Volver al Panel de Control", width=190, height=42, fg_color=self.NEGRO, command=self.volver_inicio).pack(pady=(24, 0))
            if incidencias:
                messagebox.showwarning("Cierre del Mes", "El cierre mensual finalizó con incidencias. Revise el detalle de errores en el informe.", parent=self)
            else:
                messagebox.showinfo("Cierre del Mes", "Cierre mensual finalizado correctamente", parent=self)
        finally:
            self._informes_en_curso = False

    def _panel_centrado(self, titulo, detalle):
        marco = ctk.CTkFrame(self.contenido, fg_color="#F5F5F5", corner_radius=6)
        marco.grid(row=1, column=0, sticky="nsew")
        interior = ctk.CTkFrame(marco, fg_color="transparent")
        interior.place(relx=0.5, rely=0.45, anchor="center")
        ctk.CTkLabel(interior, text=titulo, font=("Arial", 20, "bold"), text_color="#222222", wraplength=700).pack()
        ctk.CTkLabel(interior, text=detalle, font=("Arial", 12), text_color="#666666", wraplength=700).pack(pady=(8, 0))
        return interior

    def volver_inicio(self):
        self.winfo_toplevel().mostrar_inicio()

    @staticmethod
    def fecha(valor):
        try:
            return datetime.strptime(str(valor), "%Y-%m-%d").strftime("%d/%m/%Y")
        except (TypeError, ValueError):
            return valor or ""

    @staticmethod
    def moneda(valor):
        return CierreMensualService.moneda(valor)
