from datetime import datetime
from tkinter import TclError, messagebox, ttk

import customtkinter as ctk

from pdf.resumen_pdf import ResumenPDF
from services.resumen_service import (
    ErrorTransaccionalResumen,
    ResumenConcurrenteError,
    ResumenConfirmadoNoEntregadoError,
    ResumenConfirmadoRecursosError,
    ResumenInciertoError,
    ResumenesBloqueadosError,
    ResumenService,
)
from services.servicio_service import (
    ErrorTransaccionalRenovacion,
    EstadoConfirmacion,
    EstadoRecursos,
    RenovacionConcurrenteError,
    RenovacionConfirmadaNoEntregadaError,
    RenovacionConfirmadaRecursosError,
    RenovacionInciertaError,
    RenovacionesBloqueadasError,
    ServicioService,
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
    "La generación de resúmenes está inhabilitada hasta que se verifique la "
    "operación anterior. La nueva solicitud no se ejecutó."
)
_MSG_RES_CONCURRENTE = (
    "Existe otra operación de resúmenes en curso. La nueva solicitud no se ejecutó."
)
_MSG_RES_VERIFICACION = (
    "La operación de resúmenes requiere una verificación. No repita la operación."
)
_MSG_RES_YA_RESUELTOS = (
    "Los resúmenes de las renovaciones de esta sesión ya se generaron o están "
    "pendientes de verificación. El resultado se conserva y no se ejecutó una "
    "nueva generación."
)
_MSG_RES_COMPENSACION_RECHAZADA = (
    "La compensación no se ejecutó por una operación de resúmenes en curso. El "
    "resumen sigue confirmado y no se procesaron más compensaciones."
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


def _avisar_resumenes(frame, mensaje):
    try:
        messagebox.showwarning("Resúmenes", mensaje, parent=frame)
    except Exception:
        pass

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
_MSG_RESUMENES_BLOQUEADOS = (
    "La generación de resúmenes está inhabilitada hasta que se verifique la "
    "renovación pendiente. Las renovaciones confirmadas se conservan."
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


def _limpiar_seleccion_local(frame):
    """Descarta la selección sin consultar la base de datos."""
    frame.seleccionados.clear()
    deseleccionar = getattr(frame, "deseleccionar_todos", None)
    if callable(deseleccionar):
        try:
            deseleccionar()
        except Exception:
            pass


def _mensaje_recursos_no_verificados(error):
    confirmacion = _ESTADOS_CONFIRMACION.get(
        getattr(error, "estado_confirmacion", None),
        "No se pudo establecer el estado de la renovación.",
    )
    return (
        f"{confirmacion}\nNo se pudo verificar la liberación de los recursos. "
        "Se requiere una verificación."
    )


def _resumen_confirmado(resultado):
    return (
        f"Renovados: {len(resultado.get('renovados', []))}\n"
        f"Omitidos: {resultado.get('omitidos', 0)}\n"
        f"Errores: {len(resultado.get('errores', []))}"
    )


def _recargar_servicios(frame):
    try:
        frame.cargar_servicios()
    except Exception:
        _limpiar_seleccion_local(frame)
        return False
    return True


def _tratar_error_renovacion(frame, error):
    """Informa una renovación fallida sin reintentar ni desbloquear."""
    if isinstance(error, RenovacionConcurrenteError):
        messagebox.showwarning("Renovaciones", _MSG_CONCURRENTE, parent=frame)
        return
    if not isinstance(error, ErrorTransaccionalRenovacion):
        messagebox.showerror("Renovaciones", _MSG_ORDINARIA, parent=frame)
        return

    frame._renovacion_bloqueada = True
    _limpiar_seleccion_local(frame)
    if isinstance(error, RenovacionesBloqueadasError):
        messagebox.showwarning("Renovaciones", _MSG_BLOQUEADA, parent=frame)
        return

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
        resultado = error.resultado_legado or {}
        frame.renovaciones_ids.update(
            renovacion["renovacion_id"]
            for renovacion in resultado.get("renovados", [])
            if renovacion.get("renovacion_id") is not None
        )
        mensaje += "\n" + _resumen_confirmado(resultado)
        if (
            error.estado_recursos is EstadoRecursos.LIBERADOS
            and not _recargar_servicios(frame)
        ):
            mensaje += "\n" + _MSG_LISTA_NO_ACTUALIZADA
    messagebox.showwarning("Renovaciones", mensaje, parent=frame)


class RenovacionesFrame(ctk.CTkFrame):

    def __init__(self, master):
        super().__init__(master, fg_color="white", corner_radius=0)
        self.seleccionados = set()
        self.renovaciones_ids = set()
        self.crear_interfaz()
        self.cargar_servicios()

    def crear_interfaz(self):
        self.grid_rowconfigure(3, weight=1)
        self.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            self,
            text="SERVICIOS",
            font=("Arial", 26, "bold"),
            text_color="#C00000",
        ).grid(row=0, column=0, sticky="w", padx=20, pady=(20, 8))

        self.resumen_label = ctk.CTkLabel(
            self,
            text="",
            font=("Arial", 13, "bold"),
            text_color="#333333",
        )
        self.resumen_label.grid(row=1, column=0, sticky="w", padx=20, pady=(0, 8))

        acciones = ctk.CTkFrame(self, fg_color="white", corner_radius=0)
        acciones.grid(row=2, column=0, sticky="ew", padx=20, pady=(0, 10))
        acciones.grid_columnconfigure(5, weight=1)

        ctk.CTkButton(
            acciones,
            text="Seleccionar todos",
            width=135,
            height=38,
            fg_color="#444444",
            hover_color="#222222",
            command=self.seleccionar_todos,
        ).grid(row=0, column=0, padx=(0, 8))
        ctk.CTkButton(
            acciones,
            text="Deseleccionar todos",
            width=145,
            height=38,
            fg_color="#666666",
            hover_color="#444444",
            command=self.deseleccionar_todos,
        ).grid(row=0, column=1, padx=8)
        self.boton_renovar = ctk.CTkButton(
            acciones,
            text="Renovar seleccionados",
            width=165,
            height=38,
            fg_color="#C00000",
            hover_color="#990000",
            command=self.renovar_seleccionados,
        )
        self.boton_renovar.grid(row=0, column=2, padx=8)
        self.boton_generar = ctk.CTkButton(
            acciones,
            text="Generar resúmenes de los renovados",
            width=245,
            height=38,
            fg_color="#333333",
            hover_color="#111111",
            command=self.generar_resumenes_renovados,
        )
        self.boton_generar.grid(row=0, column=3, padx=8)

        tabla_frame = ctk.CTkFrame(self, fg_color="white", corner_radius=0)
        tabla_frame.grid(row=3, column=0, sticky="nsew", padx=20, pady=(0, 20))
        tabla_frame.grid_rowconfigure(0, weight=1)
        tabla_frame.grid_columnconfigure(0, weight=1)
        columnas = (
            "seleccion", "cliente", "concepto", "inicio", "fin",
            "importe", "estado",
        )
        self.tabla = ttk.Treeview(
            tabla_frame,
            columns=columnas,
            show="headings",
            selectmode="none",
            height=18,
        )
        encabezados = {
            "seleccion": ("Sel.", 55),
            "cliente": ("Cliente", 230),
            "concepto": ("Concepto", 220),
            "inicio": ("Fecha inicio", 105),
            "fin": ("Fecha fin", 105),
            "importe": ("Importe", 115),
            "estado": ("Estado", 100),
        }
        for columna, (texto, ancho) in encabezados.items():
            self.tabla.heading(columna, text=texto)
            self.tabla.column(
                columna,
                width=ancho,
                anchor="center" if columna != "cliente" and columna != "concepto" else "w",
                stretch=columna in ("cliente", "concepto"),
            )
        self.tabla.tag_configure("vencido", foreground="#C00000")
        self.tabla.tag_configure("proximo", foreground="#9A6A00")
        self.tabla.tag_configure("renovado", foreground="#138A43")
        self.tabla.bind("<ButtonRelease-1>", self.alternar_seleccion_fila)
        scroll = ttk.Scrollbar(tabla_frame, orient="vertical", command=self.tabla.yview)
        self.tabla.configure(yscrollcommand=scroll.set)
        self.tabla.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")

    def cargar_servicios(self):
        self.seleccionados.clear()
        for item in self.tabla.get_children():
            self.tabla.delete(item)

        servicios = ServicioService.listar_para_renovacion()
        for servicio in servicios:
            estado = servicio["estado"]
            if estado == "Vencido":
                tag = "vencido"
            elif estado == "Renovado":
                tag = "renovado"
            else:
                tag = "proximo"
            self.tabla.insert(
                "",
                "end",
                iid=str(servicio["id"]),
                values=(
                    "☐", servicio["cliente"], servicio["concepto"],
                    self.formatear_fecha(servicio["fecha_inicio"]),
                    self.formatear_fecha(servicio["fecha_fin"]),
                    self.formatear_moneda(servicio["importe"]), estado,
                ),
                tags=(tag,),
            )
        self.actualizar_resumen()

    def alternar_seleccion_fila(self, evento):
        item = self.tabla.identify_row(evento.y)
        if not item:
            return
        servicio_id = int(item)
        if servicio_id in self.seleccionados:
            self.seleccionados.remove(servicio_id)
        else:
            self.seleccionados.add(servicio_id)
        self.actualizar_marca(item)
        self.actualizar_resumen()

    def seleccionar_todos(self):
        self.seleccionados = {int(item) for item in self.tabla.get_children()}
        for item in self.tabla.get_children():
            self.actualizar_marca(item)
        self.actualizar_resumen()

    def deseleccionar_todos(self):
        self.seleccionados.clear()
        for item in self.tabla.get_children():
            self.actualizar_marca(item)
        self.actualizar_resumen()

    def actualizar_marca(self, item):
        valores = list(self.tabla.item(item, "values"))
        valores[0] = "☑" if int(item) in self.seleccionados else "☐"
        self.tabla.item(item, values=valores)

    def actualizar_resumen(self):
        total = len(self.tabla.get_children())
        self.resumen_label.configure(
            text=f"Servicios disponibles: {total}  |  Seleccionados: {len(self.seleccionados)}"
        )

    def renovar_seleccionados(self):
        if getattr(self, "_renovacion_en_curso", False):
            return
        if getattr(self, "_renovacion_bloqueada", False):
            messagebox.showwarning(
                "Renovaciones", _MSG_ACCION_BLOQUEADA, parent=self
            )
            return
        if not self.seleccionados:
            messagebox.showwarning("Renovaciones", "Seleccione al menos un servicio.")
            return

        self._renovacion_en_curso = True
        botones = [getattr(self, "boton_renovar", None), getattr(self, "boton_generar", None)]
        for boton in botones:
            _configurar_boton(boton, "disabled")
        try:
            try:
                resultado = ServicioService.renovar_periodos(sorted(self.seleccionados))
            except Exception as error:
                _tratar_error_renovacion(self, error)
                return
            except BaseException:
                self._renovacion_bloqueada = True
                _limpiar_seleccion_local(self)
                raise

            self.renovaciones_ids.update(
                renovacion["renovacion_id"] for renovacion in resultado["renovados"]
            )
            # La selección se descarta antes de recargar o mostrar mensajes.
            self.seleccionados.clear()
            mensaje = (
                f"Renovados: {len(resultado['renovados'])}\n"
                f"Omitidos: {resultado['omitidos']}\n"
                f"Errores: {len(resultado['errores'])}"
            )
            if not _recargar_servicios(self):
                mensaje += "\n" + _MSG_LISTA_NO_ACTUALIZADA
            try:
                messagebox.showinfo("Renovaciones", mensaje, parent=self)
            except Exception:
                pass
        finally:
            self._renovacion_en_curso = False
            estado = "disabled" if getattr(self, "_renovacion_bloqueada", False) else "normal"
            for boton in botones:
                _configurar_boton(boton, estado)

    def generar_resumenes_renovados(self):
        if getattr(self, "_renovacion_en_curso", False):
            return
        if getattr(self, "_resumenes_en_curso", False):
            return
        if getattr(self, "_resumenes_bloqueados", False):
            _avisar_resumenes(self, _MSG_RES_BLOQUEADA)
            return
        if getattr(self, "_renovacion_bloqueada", False):
            messagebox.showwarning(
                "Resúmenes", _MSG_RESUMENES_BLOQUEADOS, parent=self
            )
            return
        if not self.renovaciones_ids:
            messagebox.showwarning(
                "Resúmenes",
                "No hay renovaciones pendientes de generar en esta sesión.",
                parent=self,
            )
            return

        resumidas = self.__dict__.setdefault("_renovaciones_resumidas", set())
        pendientes_ids = set(self.renovaciones_ids) - resumidas
        if not pendientes_ids:
            _avisar_resumenes(self, _MSG_RES_YA_RESUELTOS)
            return

        enviados = frozenset(pendientes_ids)
        self._resumenes_en_curso = True
        try:
            try:
                resultado = ResumenService.generar_desde_renovaciones(sorted(enviados))
            except ResumenConcurrenteError:
                _avisar_resumenes(self, _MSG_RES_CONCURRENTE)
                return
            except ErrorTransaccionalResumen as error:
                self._resumenes_bloqueados = True
                if getattr(error, "resumen_ids_confirmados", ()):
                    resumidas.update(enviados)
                    self._resumenes_resultado = {
                        "confirmados": list(error.resumen_ids_confirmados),
                        "compensados": [], "inciertos": [], "pendientes": [],
                    }
                _avisar_resumenes(self, _mensaje_error_resumenes(error))
                return
            except BaseException as interrupcion:
                self._resumenes_bloqueados = True
                if getattr(interrupcion, "resumen_ids_confirmados", ()):
                    resumidas.update(enviados)
                raise

            # El resultado confirmado se conserva antes de cualquier PDF o presentación.
            resumidas.update(enviados)
            estado = {
                "confirmados": [resumen.id for resumen in resultado["generados"]],
                "compensados": [], "inciertos": [],
                "pendientes": [resumen.id for resumen in resultado["generados"]],
            }
            self._resumenes_resultado = estado

            generados = 0
            errores = list(resultado["errores"])
            for resumen in resultado["generados"]:
                try:
                    ResumenPDF.generar(resumen.id)
                    generados += 1
                    estado["pendientes"].remove(resumen.id)
                except Exception as error:
                    errores.append(str(error))
                    try:
                        ResumenService.eliminar_generacion(resumen.id)
                        estado["pendientes"].remove(resumen.id)
                        estado["confirmados"].remove(resumen.id)
                        estado["compensados"].append(resumen.id)
                    except ResumenConcurrenteError:
                        # Rechazo sin ejecutar: el resumen sigue confirmado y no se compensa.
                        errores.append(_MSG_RES_COMPENSACION_RECHAZADA)
                        break
                    except ErrorTransaccionalResumen as fallo:
                        self._resumenes_bloqueados = True
                        estado["inciertos"].append(resumen.id)
                        estado["pendientes"].remove(resumen.id)
                        errores.append(_mensaje_error_resumenes(fallo))
                        break
                    except Exception as fallo:
                        errores.append(str(fallo))
                    except BaseException:
                        self._resumenes_bloqueados = True
                        raise
                except BaseException:
                    self._resumenes_bloqueados = True
                    raise

            if (
                estado["compensados"]
                and not estado["pendientes"]
                and not estado["inciertos"]
            ):
                # Política histórica: tras compensar, las renovaciones vuelven a ser elegibles.
                resumidas.difference_update(enviados)

            try:
                messagebox.showinfo(
                    "Resultado de resúmenes",
                    f"Generados: {generados}\n"
                    f"Omitidos: {resultado['omitidos']}\n"
                    f"Errores: {len(errores)}",
                    parent=self,
                )
            except Exception:
                pass
        finally:
            self._resumenes_en_curso = False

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
