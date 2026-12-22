import logging
from decimal import Decimal

from extensions import db
from models import Almacen, Cliente, Inventario
from services.telegram_service import telegram_service
from services.venta_service import VentaService
from telegram.resolvers import almacenes_permitidos, buscar_cliente_db, zona_cliente
from telegram.state_machine import StateMachine

logger = logging.getLogger(__name__)


def nuevo_cliente_en_almacen(almacen_id, **campos):
    """Crea (flush, sin commit) un cliente asociado a la zona del almacén indicado."""
    almacen = db.session.get(Almacen, almacen_id) if almacen_id else None
    cliente = Cliente(
        almacen_preferido_id=almacen.id if almacen else None,
        ciudad=(almacen.ciudad if almacen and almacen.ciudad else None),
        **campos,
    )
    db.session.add(cliente)
    db.session.flush()
    return cliente


def stock_y_lote(presentacion_id, almacen_id):
    """Stock total de una presentación en un almacén y el lote FIFO con saldo."""
    from models import Lote as LoteModel
    primero = (
        Inventario.query
        .join(LoteModel, Inventario.lote_id == LoteModel.id, isouter=True)
        .filter(
            Inventario.presentacion_id == presentacion_id,
            Inventario.almacen_id == almacen_id,
            Inventario.cantidad > 0,
        )
        .order_by(LoteModel.fecha_ingreso.asc(), Inventario.id.asc())
        .first()
    )
    invs = Inventario.query.filter_by(almacen_id=almacen_id, presentacion_id=presentacion_id).all()
    stock = sum(float(i.cantidad) for i in invs) if invs else 0.0
    return stock, (primero.lote_id if primero else None)


def recalcular_items(contexto):
    """Actualiza stock_actual y lote_id de cada ítem según el almacén del borrador."""
    for item in contexto.get("items", []):
        stock, lote_id = stock_y_lote(item["presentacion_id"], contexto["almacen_id"])
        item["stock_actual"] = stock
        item["lote_id"] = lote_id


def _alertas_stock(contexto):
    alertas = []
    almacen_id = contexto.get("almacen_id")
    for item in contexto.get("items", []):
        stock, _ = stock_y_lote(item["presentacion_id"], almacen_id)
        cantidad = float(item.get("cantidad", 0))
        if stock >= cantidad:
            continue
        texto = (
            f"⚠️ Stock insuficiente en {contexto.get('almacen_nombre')} para "
            f"'{item.get('producto_nombre')}'. Solicitado: {item.get('cantidad')}, "
            f"Disponible: {stock}."
        )
        otros = {}
        for inv in Inventario.query.filter(
            Inventario.presentacion_id == item["presentacion_id"],
            Inventario.almacen_id != almacen_id,
            Inventario.cantidad > 0,
        ).all():
            otros[inv.almacen.nombre] = otros.get(inv.almacen.nombre, 0) + float(inv.cantidad)
        hay = [f"{nombre} ({s})" for nombre, s in otros.items() if s >= cantidad]
        if hay:
            texto += f" 💡 Hay stock en: {', '.join(hay)}. Usa «Cambiar Almacén»."
        alertas.append(texto)
    return alertas


def _alerta_zona(contexto, usuario):
    """(texto, botón|None) si el cliente pertenece a otro almacén que el de la venta."""
    cliente = db.session.get(Cliente, contexto.get("cliente_id")) if contexto.get("cliente_id") else None
    zona = zona_cliente(cliente)
    if zona is None or zona.id == contexto.get("almacen_id"):
        return None, None
    almacen = db.session.get(Almacen, contexto.get("almacen_id"))
    nombre = contexto.get("cliente_nombre")
    if almacen is not None and almacen.es_planta:
        return (f"ℹ️ {nombre} es cliente de {zona.nombre}; la venta sale de la planta "
                f"({almacen.nombre})."), None
    texto = (f"⚠️ {nombre} es cliente de {zona.nombre} y la venta sale de "
             f"{contexto.get('almacen_nombre')}.")
    permitido = any(a.id == zona.id for a in almacenes_permitidos(usuario))
    boton = {"text": f"🏪 Vender desde {zona.nombre}", "callback_data": f"almacen:{zona.id}"}
    return texto, (boton if permitido else None)


def construir_tarjeta_venta(contexto, usuario):
    """Texto y teclado de la tarjeta de confirmación de una venta o pedido (borrador)."""
    estado = contexto.get("estado", "completado")
    es_pedido = estado == 'pedido'
    card_title = "Pedido (Sin descuento de Stock)" if es_pedido else "Venta"
    confirm_text = "pedido" if es_pedido else "venta"

    items_txt = "\n".join(
        f"• {item['cantidad']}x {item['producto_nombre']} (a S/ {float(item['precio_unitario']):.2f} c/u)"
        f" = S/ {float(item.get('subtotal', item['cantidad'] * item['precio_unitario'])):.2f}"
        for item in contexto.get("items", [])
    )
    pagos = contexto.get("pagos") or []
    pagos_txt = "\n".join(
        f"• S/ {float(p['monto']):.2f} ({p['metodo_pago']})" for p in pagos
    ) if pagos else "• Al crédito"
    gasto = contexto.get("gasto_asociado")
    gasto_txt = (
        f"\n💸 <b>Gasto Asociado:</b> S/ {float(gasto.get('monto', 0)):.2f} ({gasto.get('descripcion')})"
        if gasto else ""
    )
    fecha = contexto.get("fecha")
    fecha_txt = f"\n📅 <b>Fecha:</b> {fecha}" if fecha else ""

    alertas = list(contexto.get("avisos") or [])
    if not es_pedido:
        alertas.extend(_alertas_stock(contexto))
    texto_zona, boton_zona = _alerta_zona(contexto, usuario)
    if texto_zona:
        alertas.append(texto_zona)

    card = (
        f"📋 <b>Confirmar {card_title}</b>\n\n"
        f"👤 <b>Cliente:</b> {contexto.get('cliente_nombre')}\n"
        f"🏪 <b>Almacén:</b> {contexto.get('almacen_nombre')}\n"
        f"📦 <b>Productos:</b>\n{items_txt}\n"
        f"💰 <b>Total:</b> S/ {float(contexto.get('total', 0)):.2f}\n"
        f"💳 <b>Pagos:</b>\n{pagos_txt}"
        f"{gasto_txt}"
        f"{fecha_txt}\n"
    )
    if alertas:
        card += "\n<b>Alertas:</b>\n" + "\n".join(alertas) + "\n"
    card += f"\n¿Confirmas el registro de este {confirm_text}?"

    filas = []
    if boton_zona:
        filas.append([boton_zona])
    filas += [
        [
            {"text": "👤 Cambiar Cliente", "callback_data": "edit:cliente"},
            {"text": "💲 Modificar Precio", "callback_data": "edit:precio"},
        ],
        [
            {"text": "💸 Agregar Gasto", "callback_data": "edit:gasto"},
            {"text": "🏪 Cambiar Almacén", "callback_data": "edit:almacen"},
        ],
        [
            {"text": f"✅ Confirmar {confirm_text.capitalize()}", "callback_data": "confirm:venta"},
            {"text": "❌ Cancelar", "callback_data": "cancel"},
        ],
    ]
    return card, {"inline_keyboard": filas}


def _message_id(respuesta):
    if isinstance(respuesta, dict):
        resultado = respuesta.get("result")
        if isinstance(resultado, dict):
            return resultado.get("message_id")
    return None


def enviar_tarjeta_venta(chat_id, user, contexto, message_id_anterior=None):
    """Envía la tarjeta completa como mensaje nuevo al final del chat.

    La tarjeta anterior (si la hay) se queda sin botones para que no se confirme una
    versión desactualizada, y el borrador queda en espera de confirmación con el
    message_id nuevo.
    """
    texto, teclado = construir_tarjeta_venta(contexto, user)
    nuevo_id = _message_id(telegram_service.send_message(chat_id, texto, teclado))
    if message_id_anterior:
        telegram_service.edit_message(
            chat_id, message_id_anterior, "✏️ <i>Tarjeta actualizada: revisa la de abajo.</i>",
            reply_markup=None,
        )
    StateMachine.set_awaiting_confirmation(
        user, contexto.get("action", "venta"), contexto, nuevo_id or message_id_anterior
    )


class VentaHandler:
    @staticmethod
    def prepare_venta(chat_id, user, args, original_text, resolver_almacen_fn, buscar_presentacion_fn, forced_cliente=None):
        almacen_id, almacen_nombre, is_almacen_explicit = resolver_almacen_fn(user, original_text)
        if not almacen_id:
            telegram_service.send_message(chat_id, "❌ Error: Especifica el almacén en tu mensaje o asigna uno por defecto a tu usuario.")
            return

        cliente_nombre = args.get("cliente_nombre")
        phone_match = args.get("cliente_telefono")
        ruc_match = args.get("cliente_ruc")
        items_raw = args.get("items", [])

        import re
        if not phone_match and original_text:
            phone_match = re.search(r'\b(9\d{8})\b', original_text)
        if not ruc_match and original_text:
            ruc_match = re.search(r'\b(\d{11})\b', original_text)

        if not items_raw:
            telegram_service.send_message(chat_id, "❌ Error: No se pudo interpretar la lista de productos de la venta.")
            return

        # Resolver Cliente
        phone = phone_match.group(1) if hasattr(phone_match, 'group') else phone_match
        ruc_val = ruc_match.group(1) if hasattr(ruc_match, 'group') else ruc_match
        cliente = forced_cliente  # Si viene un cliente forzado (de un flujo anterior), usarlo
        warnings = []

        if not cliente and phone:
            cliente = buscar_cliente_db(nombre=None, telefono=phone, ruc=ruc_val)
            if cliente:
                if ruc_val and not cliente.ruc:
                    cliente.ruc = ruc_val
                    db.session.commit()
                    warnings.append(f"Se identificó al cliente {cliente.nombre} y se le asignó RUC {ruc_val}.")
                else:
                    warnings.append(f"Se identificó al cliente {cliente.nombre} por el número de teléfono {phone}.")
            else:
                nombre_nuevo = cliente_nombre if cliente_nombre and cliente_nombre.strip() else f"Cliente {phone}"
                cliente = nuevo_cliente_en_almacen(
                    almacen_id,
                    nombre=nombre_nuevo,
                    telefono=phone,
                    ruc=ruc_val,
                    direccion="Dirección no especificada",
                )
                extra_ruc_txt = f" y RUC {ruc_val}" if ruc_val else ""
                warnings.append(f"👤 <b>Cliente Nuevo Creado</b>: Se registró automáticamente a '{nombre_nuevo}' con teléfono {phone}{extra_ruc_txt}.")

        if not cliente and cliente_nombre:
            cliente = buscar_cliente_db(nombre=cliente_nombre, almacen_id=almacen_id)
            if cliente and cliente.nombre.lower() != cliente_nombre.lower():
                warnings.append(f"No se encontró cliente exacto '{cliente_nombre}', se asumió '{cliente.nombre}'.")

        if not cliente:
            # === MÁQUINA DE ESTADOS: Preguntar si crear cliente nuevo ===
            # Guardar todos los datos de la venta en el contexto para reanudar después
            venta_data = {
                "almacen_id": almacen_id,
                "almacen_nombre": almacen_nombre,
                "items_raw": items_raw,
                "cliente_nombre_original": cliente_nombre,
                "phone": phone,
                "ruc_val": ruc_val,
                "original_text": original_text,
                "args": args
            }

            StateMachine.ask_for_client_creation(user, cliente_nombre, "venta", venta_data)

            msg = (
                f"❓ <b>Cliente no encontrado</b>\n\n"
                f"No encontré un cliente llamado '<b>{cliente_nombre}</b>'.\n\n"
                f"¿Qué deseas hacer?\n\n"
                f"1️⃣ Responde '<b>Sí</b>' para crear un nuevo cliente con ese nombre\n"
                f"2️⃣ Responde con el <b>nombre correcto</b> del cliente\n"
                f"3️⃣ Responde '<b>No</b>' para usar el cliente genérico\n\n"
                f"(También puedes escribir /cancel para cancelar la venta)"
            )
            telegram_service.send_message(chat_id, msg)
            return

        # Resolver Productos y Verificar Stock
        items_enriched = []
        total_estimado = Decimal("0")

        for item in items_raw:
            prod_name = item.get("producto_nombre")
            cantidad = item.get("cantidad", 1)
            precio_explicito = item.get("precio")

            presentacion = buscar_presentacion_fn(prod_name, ['procesado', 'briqueta'])
            if not presentacion:
                telegram_service.send_message(chat_id, f"❌ Error: No se encontró el producto '{prod_name}' en el catálogo.")
                return

            precio_unitario = precio_explicito if precio_explicito else float(presentacion.precio_venta)
            subtotal = cantidad * precio_unitario
            total_estimado += Decimal(str(subtotal))

            # Las alertas de stock las calcula la tarjeta (se recalculan en cada edición).
            stock_actual, lote_id = stock_y_lote(presentacion.id, almacen_id)

            items_enriched.append({
                "producto_id": presentacion.id,
                "producto_nombre": presentacion.nombre,
                "presentacion_id": presentacion.id,
                "cantidad": cantidad,
                "precio_unitario": precio_unitario,
                "subtotal": subtotal,
                "lote_id": lote_id,
                "stock_actual": stock_actual
            })

        # Lógica de Pago
        condicion_pago = args.get("condicion_pago")
        porcentaje_abono = args.get("porcentaje_abono")
        pagos_raw = args.get("pagos", [])

        if not condicion_pago:
            if pagos_raw:
                condicion_pago = "completo"
            elif porcentaje_abono and porcentaje_abono > 0:
                condicion_pago = "parcial"
            else:
                condicion_pago = "credito"

        pagos = []
        if condicion_pago == "completo":
            metodo = pagos_raw[0].get("metodo_pago", "efectivo") if pagos_raw else "efectivo"
            pagos = [{
                "monto": float(total_estimado),
                "metodo_pago": metodo,
                "es_deposito": False
            }]
        elif porcentaje_abono and porcentaje_abono > 0:
            monto_abono = round(float(total_estimado) * porcentaje_abono / 100.0, 2)
            metodo = pagos_raw[0].get("metodo_pago", "efectivo") if pagos_raw else "efectivo"
            pagos = [{
                "monto": monto_abono,
                "metodo_pago": metodo,
                "es_deposito": False
            }]
        elif pagos_raw:
            for p in pagos_raw:
                pagos.append({
                    "monto": p.get("monto"),
                    "metodo_pago": p.get("metodo_pago", "efectivo"),
                    "es_deposito": p.get("es_deposito", False)
                })

        gasto_asociado = args.get("gasto_asociado")
        estado = args.get("estado", "completado").lower()
        fecha = args.get("fecha")

        context_data = {
            "action": "venta",
            "cliente_id": cliente.id,
            "cliente_nombre": cliente.nombre,
            "items": items_enriched,
            "pagos": pagos,
            "gasto_asociado": gasto_asociado,
            "total": float(total_estimado),
            "almacen_id": almacen_id,
            "almacen_nombre": almacen_nombre,
            "estado": estado,
            "fecha": fecha,
            "avisos": warnings,
        }
        enviar_tarjeta_venta(chat_id, user, context_data)
        db.session.commit()

    @staticmethod
    def execute_venta(chat_id, user, context, message_id):
        almacen_id = context["almacen_id"]
        almacen_nombre = context["almacen_nombre"]
        estado = context.get("estado", "completado")

        fecha_str = context.get("fecha")
        from utils.date_parser import parse_telegram_date
        fecha_transaccion = parse_telegram_date(fecha_str)

        detalles_data = [
            {
                "presentacion_id": item["presentacion_id"],
                "cantidad": item["cantidad"],
                "precio_unitario": item["precio_unitario"]
            }
            for item in context["items"]
        ]

        pagos = context.get("pagos", [])
        monto_pago = Decimal(str(sum(p["monto"] for p in pagos))) if pagos else Decimal("0")
        metodo_pago = pagos[0]["metodo_pago"] if pagos else "efectivo"

        gasto_data = context.get("gasto_asociado")
        monto_gasto = Decimal(str(gasto_data.get("monto", 0))) if gasto_data else Decimal("0")

        nueva_venta = VentaService.crear_venta(
            vendedor_id=user.id,
            cliente_id=context["cliente_id"],
            almacen_id=almacen_id,
            detalles_data=detalles_data,
            estado=estado,
            fecha=fecha_transaccion,
            monto_pago=monto_pago,
            metodo_pago=metodo_pago,
            monto_gasto=monto_gasto,
            permitir_stock_negativo=False,  # A24: misma política que la API y las ventas por lote
            actor_id=user.id
        )
        db.session.commit()

        total_venta = Decimal(str(context["total"]))
        items_detail = "\n".join([f"  • {item['cantidad']}x {item['producto_nombre']} (a S/ {item['precio_unitario']:.2f} c/u) = S/ {item['subtotal']:.2f}" for item in context.get("items", [])])

        if estado == 'pedido':
            telegram_service.edit_message(chat_id, message_id, f"✅ <b>¡Pedido registrado con éxito!</b>\n\n<b>Pedido ID:</b> #{nueva_venta.id}\n<b>Cliente:</b> {context['cliente_nombre']}\n<b>Almacén:</b> {almacen_nombre}\n<b>Productos:</b>\n{items_detail}\n\n<b>Total Estimado:</b> S/ {total_venta:.2f}\n<b>Pagado/Abono:</b> S/ {monto_pago:.2f}")
        else:
            telegram_service.edit_message(
                chat_id, message_id,
                f"✅ <b>¡Venta registrada con éxito!</b>\n\n<b>Venta ID:</b> #{nueva_venta.id}\n<b>Cliente:</b> {context['cliente_nombre']}\n<b>Almacén:</b> {almacen_nombre}\n<b>Productos:</b>\n{items_detail}\n\n<b>Total:</b> S/ {total_venta:.2f}\n<b>Pagado:</b> S/ {monto_pago:.2f}",
                reply_markup={"inline_keyboard": [[
                    {"text": "📄 Emitir guía de remisión", "callback_data": f"guia:venta:{nueva_venta.id}"}
                ]]},
            )

    @staticmethod
    def prepare_cliente(chat_id, user, args):
        nombre = args.get("nombre")
        telefono = args.get("telefono")
        documento = args.get("documento")
        direccion = args.get("direccion") or "Dirección no especificada"

        if not nombre or not telefono:
            telegram_service.send_message(chat_id, "❌ Error: Para registrar un cliente debes proporcionar al menos el nombre y el celular de 9 dígitos.")
            return

        existente = Cliente.query.filter_by(telefono=telefono).first()
        if existente:
            telegram_service.send_message(chat_id, f"ℹ️ El cliente <b>{existente.nombre}</b> ya está registrado con el teléfono <code>{telefono}</code>.")
            return

        user.telegram_context = {
            "action": "cliente",
            "nombre": nombre,
            "telefono": telefono,
            "documento": documento,
            "direccion": direccion
        }
        db.session.commit()

        msg = (
            f"👤 <b>Confirmar Registro de Cliente</b>\n\n"
            f"<b>Nombre:</b> {nombre}\n"
            f"<b>Teléfono:</b> {telefono}\n"
            f"<b>Documento:</b> {documento or 'No especificado'}\n"
            f"<b>Dirección:</b> {direccion}\n\n"
            f"¿Confirmas el registro de este cliente?"
        )
        keyboard = {
            "inline_keyboard": [
                [
                    {"text": "✅ Confirmar", "callback_data": "confirm:cliente"},
                    {"text": "❌ Cancelar", "callback_data": "cancel"}
                ]
            ]
        }
        telegram_service.send_message(chat_id, msg, reply_markup=keyboard)

    @staticmethod
    def execute_cliente(chat_id, user, context, message_id):
        nuevo_cliente = nuevo_cliente_en_almacen(
            user.almacen_id,
            nombre=context["nombre"],
            telefono=context["telefono"],
            ruc=context.get("documento"),
            direccion=context.get("direccion"),
        )
        db.session.commit()

        telegram_service.edit_message(
            chat_id,
            message_id,
            f"✅ <b>¡Cliente registrado con éxito!</b>\n\n"
            f"<b>ID:</b> #{nuevo_cliente.id}\n"
            f"<b>Nombre:</b> {context['nombre']}\n"
            f"<b>Teléfono:</b> {context['telefono']}\n"
            f"<b>RUC:</b> {context.get('documento') or 'No especificado'}\n"
            f"<b>Dirección:</b> {context.get('direccion')}"
        )

    @staticmethod
    def prepare_ventas_lote(chat_id, user, args, original_text, resolver_almacen_fn, buscar_presentacion_fn):
        fecha_str = args.get("fecha")
        ventas_raw = args.get("ventas", [])

        if not ventas_raw:
            telegram_service.send_message(chat_id, "❌ Error: No se recibieron ventas en el lote.")
            return

        enriched_ventas = []
        warnings = []
        total_lote = Decimal("0")

        # Almacén por defecto
        user_almacen_id, user_almacen_nombre, is_almacen_explicit = resolver_almacen_fn(user, original_text)
        almacenes_usuario = {a.id for a in almacenes_permitidos(user)}

        for v in ventas_raw:
            cliente_nombre = v.get("cliente_nombre")
            items_raw = v.get("items", [])
            if not cliente_nombre or not items_raw:
                continue

            # Buscar Cliente (priorizando los del almacén del usuario)
            cliente = buscar_cliente_db(nombre=cliente_nombre, almacen_id=user_almacen_id)
            if cliente and cliente.nombre.lower() != cliente_nombre.lower():
                warnings.append(f"No se encontró cliente exacto '{cliente_nombre}', se asumió '{cliente.nombre}' para lote.")

            # Resolver Almacén
            almacen_id = user_almacen_id
            almacen_nombre = user_almacen_nombre
            if (
                not is_almacen_explicit
                and cliente
                and cliente.almacen_preferido_id in almacenes_usuario
            ):
                almacen_preferido = Almacen.query.get(cliente.almacen_preferido_id)
                if almacen_preferido:
                    almacen_id = almacen_preferido.id
                    almacen_nombre = almacen_preferido.nombre

            if not almacen_id:
                telegram_service.send_message(chat_id, "❌ Error: No se pudo determinar el almacén para el lote.")
                return

            enriched_items = []
            total_venta = Decimal("0")
            for item in items_raw:
                prod_name = item.get("producto_nombre")
                cantidad = Decimal(str(item.get("cantidad", 0)))
                if cantidad <= 0 or not prod_name:
                    continue

                presentacion = buscar_presentacion_fn(prod_name, ['procesado', 'briqueta', 'insumo'])
                if not presentacion:
                    telegram_service.send_message(chat_id, f"❌ Error: No se encontró la presentación '{prod_name}' en el catálogo.")
                    return

                # Validar stock disponible
                invs = Inventario.query.filter_by(almacen_id=almacen_id, presentacion_id=presentacion.id).all()
                stock_disp = sum(float(inv.cantidad) for inv in invs)
                if stock_disp < float(cantidad):
                    warning_msg = f"⚠️ Stock bajo en {almacen_nombre} para '{presentacion.nombre}'. Req: {cantidad}, Disp: {stock_disp}."
                    # Buscar alternativas
                    alt_invs = Inventario.query.filter(Inventario.presentacion_id == presentacion.id, Inventario.almacen_id != almacen_id, Inventario.cantidad > 0).all()
                    if alt_invs:
                        alt_stocks = {}
                        for inv in alt_invs:
                            alt_stocks[inv.almacen.nombre] = alt_stocks.get(inv.almacen.nombre, 0) + float(inv.cantidad)
                        alt_hints = []
                        for w_name, w_stock in alt_stocks.items():
                            if w_stock >= float(cantidad):
                                alt_hints.append(f"{w_name} ({w_stock})")
                        if alt_hints:
                            warning_msg += f"\n   💡 Hay stock en: {', '.join(alt_hints)}. Menciona el almacén en tu mensaje para usarlo."
                    warnings.append(warning_msg)

                precio = presentacion.precio_venta or Decimal("0")
                total_venta += cantidad * precio
                enriched_items.append({
                    "presentacion_id": presentacion.id,
                    "presentacion_nombre": presentacion.nombre,
                    "cantidad": float(cantidad),
                    "precio_unitario": float(precio)
                })

            if not enriched_items:
                continue

            total_lote += total_venta
            enriched_ventas.append({
                "cliente_id": cliente.id if cliente else None,
                "cliente_nombre_original": cliente_nombre,
                "cliente_nombre": cliente.nombre if cliente else cliente_nombre,
                "almacen_id": almacen_id,
                "almacen_nombre": almacen_nombre,
                "items": enriched_items,
                "total": float(total_venta)
            })

        if not enriched_ventas:
            telegram_service.send_message(chat_id, "❌ Error: No se interpretaron ventas válidas en el lote.")
            return

        user.telegram_context = {
            "action": "ventas_lote",
            "fecha": fecha_str,
            "ventas": enriched_ventas
        }
        db.session.commit()

        # Construir tarjeta resumen
        resumen_txt = []
        for i, ev in enumerate(enriched_ventas, 1):
            items_desc = ", ".join(f"{it['cantidad']}x {it['presentacion_nombre']} (a S/ {it['precio_unitario']:.2f} c/u)" for it in ev["items"])
            resumen_txt.append(f"{i}. <b>{ev['cliente_nombre']}</b> ({ev['almacen_nombre']}): {items_desc} = S/ {ev['total']:.2f}")

        resumen_str = "\n".join(resumen_txt)
        warnings_txt = "\n".join(warnings) if warnings else ""

        card = (
            f"📋 <b>Confirmar Lote de Ventas</b>\n\n"
            f"📅 <b>Fecha del Lote:</b> {fecha_str or 'Hoy'}\n\n"
            f"📦 <b>Ventas a Registrar:</b>\n{resumen_str}\n\n"
            f"💰 <b>Total Acumulado Lote:</b> S/ {total_lote:.2f}\n\n"
        )
        if warnings_txt:
            card += f"⚠️ <b>Alertas / Advertencias:</b>\n{warnings_txt}\n\n"
        card += "¿Confirmas el registro de este lote de ventas?"

        reply_markup = {
            "inline_keyboard": [
                [
                    {"text": "✅ Confirmar Lote", "callback_data": "confirm:ventas_lote"},
                    {"text": "❌ Cancelar", "callback_data": "cancel"}
                ]
            ]
        }
        telegram_service.send_message(chat_id, card, reply_markup)

    @staticmethod
    def execute_ventas_lote(chat_id, user, context, message_id):
        ventas_list = context.get("ventas", [])
        fecha_str = context.get("fecha")

        # Resolver fecha del lote
        from utils.date_parser import parse_telegram_date
        fecha_transaccion = parse_telegram_date(fecha_str)

        ventas_registradas = []
        for v in ventas_list:
            cliente_id = v.get("cliente_id")
            cliente_nombre_original = v.get("cliente_nombre_original")
            almacen_id = v.get("almacen_id")
            items = v.get("items", [])
            total = Decimal(str(v.get("total", 0)))

            # 1. Auto-registro de cliente si no existe
            if not cliente_id:
                nuevo_cliente = nuevo_cliente_en_almacen(
                    almacen_id,
                    nombre=cliente_nombre_original,
                    telefono="999999999",  # Teléfono genérico
                )
                cliente_id = nuevo_cliente.id
                cliente_nombre = nuevo_cliente.nombre
            else:
                cliente = Cliente.query.get(cliente_id)
                cliente_nombre = cliente.nombre

            # 2. Registrar Venta reutilizando el VentaService
            detalles_data = [
                {
                    "presentacion_id": item["presentacion_id"],
                    "cantidad": Decimal(str(item["cantidad"])),
                    "precio_unitario": Decimal(str(item["precio_unitario"]))
                }
                for item in items
            ]

            nueva_venta = VentaService.crear_venta(
                vendedor_id=user.id,
                cliente_id=cliente_id,
                almacen_id=almacen_id,
                detalles_data=detalles_data,
                estado="completado",
                fecha=fecha_transaccion,
                monto_pago=Decimal("0"),
                metodo_pago="efectivo",
                monto_gasto=Decimal("0"),
                permitir_stock_negativo=False,
                actor_id=user.id
            )

            items_desc = ", ".join(f"{it['cantidad']}x {it.get('presentacion_nombre', 'item')} (a S/ {float(it.get('precio_unitario', 0)):.2f} c/u)" for it in items)
            ventas_registradas.append(f"• Venta #{nueva_venta.id} a <b>{cliente_nombre}</b>:\n  {items_desc} = S/ {total:.2f}")

        db.session.commit()

        detalles_txt = "\n".join(ventas_registradas)
        telegram_service.edit_message(
            chat_id,
            message_id,
            f"✅ <b>¡Lote de {len(ventas_list)} ventas registrado con éxito!</b>\n\n"
            f"📅 Fecha: {fecha_transaccion.strftime('%Y-%m-%d')}\n\n"
            f"<b>Resumen de Ventas creadas:</b>\n{detalles_txt}"
        )
