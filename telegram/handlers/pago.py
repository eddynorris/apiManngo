import logging
from datetime import datetime
from decimal import Decimal

from sqlalchemy import func

from extensions import db
from models import Almacen, Cliente, Gasto, Inventario, Movimiento, Pago, Venta
from services.authorization import (
    autorizar_almacen,
    autorizar_pago,
    autorizar_venta_para_pago,
    es_admin,
)
from services.money import monto_decimal_positivo
from services.pago_service import PagoService
from services.telegram_service import telegram_service
from telegram.ui import escape_html

logger = logging.getLogger(__name__)


_CENTIMO = Decimal("0.01")


def _monto_valido(valor):
    """Monto en soles, positivo y con dos decimales como máximo; ``None`` si no vale.

    Tolera el ruido de los ``float`` (el contexto de Telegram guarda los montos así),
    pero no redondea un monto dictado con más de dos decimales.
    """
    try:
        monto = monto_decimal_positivo(valor)
    except ValueError:
        return None
    redondeado = monto.quantize(_CENTIMO)
    if abs(monto - redondeado) > Decimal("0.000001"):
        return None
    return redondeado


def _pendiente_deposito(pago):
    """Monto de un pago en efectivo que aún no se depositó."""
    return Decimal(str(pago.monto)) - Decimal(str(pago.monto_depositado or 0))


def _query_pagos_efectivo_pendientes(user):
    """Pagos en efectivo con algo sin depositar que el usuario puede operar.

    ``admin`` ve todos; los demás, solo los que registraron ellos mismos sobre
    ventas de su almacén (la misma regla de ``autorizar_pago``).
    """
    pendiente = Pago.monto - func.coalesce(Pago.monto_depositado, 0)
    query = Pago.query.filter(Pago.metodo_pago == 'efectivo', pendiente > 0)
    if not es_admin(user):
        query = query.join(Venta).filter(
            Pago.usuario_id == user.id,
            Venta.almacen_id == user.almacen_id,
        )
    return query

class PagoHandler:
    @staticmethod
    def prepare_pago(chat_id, user, args, resolver_almacen_fn):
        cliente_nombre = args.get("cliente_nombre")
        monto_raw = args.get("monto")
        metodo_pago = args.get("metodo_pago", "efectivo")
        referencia = args.get("referencia")

        monto = _monto_valido(monto_raw)
        if monto is None:
            telegram_service.send_message(chat_id, "❌ Error: No se pudo interpretar el monto del pago.")
            return

        cliente = None
        if cliente_nombre:
            cliente = Cliente.query.filter(Cliente.nombre.ilike(f"%{cliente_nombre}%")).first()
            if not cliente:
                try:
                    cliente = Cliente.query.filter(func.similarity(Cliente.nombre, cliente_nombre) > 0.3).order_by(func.similarity(Cliente.nombre, cliente_nombre).desc()).first()
                except Exception:
                    pass

        if not cliente:
            telegram_service.send_message(chat_id, "❌ Error: Debes especificar un cliente válido con deuda para registrar el pago.")
            return

        # Solo las ventas con saldo que el usuario puede cobrar (S2a).
        ventas_query = Venta.query.filter(
            Venta.cliente_id == cliente.id,
            Venta.estado_pago.in_(['pendiente', 'parcial'])
        )
        if not es_admin(user):
            ventas_query = ventas_query.filter(Venta.almacen_id == user.almacen_id)
        deuda = Decimal("0")
        for venta in ventas_query.all():
            saldo_venta = Decimal(str(venta.saldo_pendiente))
            if saldo_venta > 0:
                deuda += saldo_venta

        cliente_nombre_html = escape_html(cliente.nombre)
        if deuda <= 0:
            telegram_service.send_message(
                chat_id,
                f"❌ {cliente_nombre_html} no tiene deudas pendientes que puedas cobrar."
            )
            return
        if monto > deuda:
            telegram_service.send_message(
                chat_id,
                f"❌ El pago de S/ {monto:.2f} supera la deuda de "
                f"{cliente_nombre_html}: S/ {deuda:.2f}."
            )
            return

        fecha = args.get("fecha")
        context_data = {
            "action": "pago",
            "cliente_id": cliente.id,
            "cliente_nombre": cliente.nombre,
            "monto": float(monto),
            "metodo_pago": metodo_pago,
            "referencia": referencia,
            "saldo_pendiente": float(deuda),
            "fecha": fecha
        }
        user.telegram_context = context_data
        db.session.commit()

        fecha_txt = f"📅 <b>Fecha:</b> {fecha}\n" if fecha else ""
        card = (
            f"📋 <b>Confirmar Pago / Abono de Cliente</b>\n\n"
            f"👤 <b>Cliente:</b> {cliente_nombre_html}\n"
            f"💵 <b>Monto Acreditar:</b> S/ {monto:.2f}\n"
            f"💳 <b>Método:</b> {metodo_pago.upper()}\n"
            f"🔖 <b>Referencia:</b> {referencia or 'Sin referencia'}\n"
            f"📉 <b>Deuda Actual:</b> S/ {deuda:.2f}\n"
            f"{fecha_txt}\n"
        )

        card += "¿Confirmas el ingreso de este pago en la cuenta del cliente?"

        reply_markup = {
            "inline_keyboard": [
                [
                    {"text": "✅ Confirmar Pago", "callback_data": "confirm:pago"},
                    {"text": "❌ Cancelar", "callback_data": "cancel"}
                ]
            ]
        }
        telegram_service.send_message(chat_id, card, reply_markup)

    @staticmethod
    def execute_pago(chat_id, user, context, message_id):
        cliente_id = context["cliente_id"]
        monto = _monto_valido(context.get("monto"))
        if monto is None:
            raise ValueError("El monto del pago no es válido. Vuelve a dictarlo.")
        metodo_pago = context["metodo_pago"]
        referencia = context["referencia"]

        fecha_str = context.get("fecha")
        from utils.date_parser import parse_telegram_date
        fecha_pago = parse_telegram_date(fecha_str)

        ventas_query = Venta.query.filter(
            Venta.cliente_id == cliente_id,
            Venta.estado_pago.in_(['pendiente', 'parcial'])
        )
        if not es_admin(user):
            ventas_query = ventas_query.filter(Venta.almacen_id == user.almacen_id)
        ventas_pendientes = ventas_query.order_by(Venta.fecha.asc(), Venta.id.asc()).all()

        # Bloquear y releer las ventas antes de repartir el pago (S2d).
        ventas_bloqueadas = PagoService._lock_ventas([v.id for v in ventas_pendientes])
        ventas_ordenadas = sorted(
            ventas_bloqueadas.values(),
            key=lambda venta: (venta.fecha is None, venta.fecha or datetime.min, venta.id),
        )

        saldos = {}
        for venta in ventas_ordenadas:
            autorizar_venta_para_pago(user.id, venta)
            saldos[venta.id] = Decimal(str(venta.total)) - PagoService._total_pagado(venta.id)
        deuda_total = sum((saldo for saldo in saldos.values() if saldo > 0), Decimal("0"))

        if monto > deuda_total + Decimal("0.001"):
            raise ValueError("La deuda del cliente cambió. Vuelve a dictar el pago.")

        monto_restante = monto
        pagos_registrados = []

        for venta in ventas_ordenadas:
            if monto_restante <= 0:
                break

            saldo_v = saldos[venta.id]
            if saldo_v <= 0:
                continue

            monto_aplicar = min(monto_restante, saldo_v)
            nuevo_pago = Pago(
                venta_id=venta.id,
                usuario_id=user.id,
                monto=monto_aplicar,
                fecha=fecha_pago,
                metodo_pago=metodo_pago,
                referencia=referencia
            )
            PagoService.create_pago(nuevo_pago, None, user.id, actor_id=user.id)
            monto_restante -= monto_aplicar
            pagos_registrados.append(f"• Venta #{venta.id}: S/ {monto_aplicar:.2f}")

        if monto_restante > 0:
            raise ValueError("La deuda del cliente cambió. Vuelve a dictar el pago.")

        db.session.commit()
        detalles_txt = "\n".join(pagos_registrados) if pagos_registrados else "No se encontraron ventas pendientes. El saldo fue registrado."
        telegram_service.edit_message(chat_id, message_id, f"✅ <b>¡Pago registrado con éxito!</b>\n\n<b>Cliente:</b> {escape_html(context['cliente_nombre'])}\n<b>Monto Total:</b> S/ {monto:.2f}\n<b>Distribución:</b>\n{detalles_txt}")

    @staticmethod
    def prepare_gasto(chat_id, user, args, original_text, resolver_almacen_fn):
        gastos_raw = args.get("gastos")
        if not gastos_raw:
            descripcion = args.get("descripcion")
            monto = args.get("monto")
            categoria = args.get("categoria", "logistica")
            if descripcion and monto:
                gastos_raw = [{"descripcion": descripcion, "monto": monto, "categoria": categoria}]

        if not gastos_raw:
            telegram_service.send_message(chat_id, "❌ Error: No se pudo interpretar la descripción o el monto de los gastos.")
            return

        almacen_id, almacen_nombre, _ = resolver_almacen_fn(user, original_text)
        if not almacen_id:
            telegram_service.send_message(chat_id, "❌ Error: Especifica el almacén en tu mensaje ya que no tienes uno por defecto asignado.")
            return

        gastos_normalized = []
        total_monto = Decimal("0")
        for g in gastos_raw:
            desc = g.get("descripcion")
            monto = Decimal(str(g.get("monto", 0)))
            cat = g.get("categoria", "logistica")
            if desc and monto > 0:
                gastos_normalized.append({
                    "descripcion": desc,
                    "monto": float(monto),
                    "categoria": cat
                })
                total_monto += monto

        if not gastos_normalized:
            telegram_service.send_message(chat_id, "❌ Error: No se encontraron gastos válidos con montos mayores a cero.")
            return

        fecha = args.get("fecha")
        context_data = {
            "action": "gasto",
            "gastos": gastos_normalized,
            "almacen_id": almacen_id,
            "almacen_nombre": almacen_nombre,
            "total_monto": float(total_monto),
            "fecha": fecha
        }
        user.telegram_context = context_data
        db.session.commit()

        gastos_txt = "\n".join([f"• {g['descripcion']}: S/ {g['monto']:.2f} ({g['categoria']})" for g in gastos_normalized])
        fecha_txt = f"📅 <b>Fecha:</b> {fecha}\n" if fecha else ""

        card = (
            f"📋 <b>Confirmar Registro de Gastos</b>\n\n"
            f"🏪 <b>Almacén:</b> {almacen_nombre}\n"
            f"💵 <b>Detalle de Gastos:</b>\n{gastos_txt}\n\n"
            f"{fecha_txt}"
            f"💰 <b>Total Acumulado:</b> S/ {total_monto:.2f}\n\n"
            f"¿Confirmas el registro de estos gastos?"
        )

        reply_markup = {
            "inline_keyboard": [
                [
                    {"text": "✅ Confirmar Gastos", "callback_data": "confirm:gasto"},
                    {"text": "❌ Cancelar", "callback_data": "cancel"}
                ]
            ]
        }
        telegram_service.send_message(chat_id, card, reply_markup)

    @staticmethod
    def execute_gasto(chat_id, user, context, message_id):
        gastos_list = context.get("gastos")
        if not gastos_list:
            gastos_list = [{
                "descripcion": context["descripcion"],
                "monto": context["monto"],
                "categoria": context["categoria"]
            }]

        almacen_id = context.get("almacen_id", user.almacen_id)
        almacen_nombre = context.get("almacen_nombre", "Desconocido")

        fecha_str = context.get("fecha")
        from utils.date_parser import parse_telegram_date_only
        fecha_gasto = parse_telegram_date_only(fecha_str)

        registros_creados = []
        for g in gastos_list:
            nuevo_gasto = Gasto(
                descripcion=g["descripcion"],
                monto=Decimal(str(g["monto"])),
                categoria=g["categoria"],
                fecha=fecha_gasto,
                usuario_id=user.id,
                almacen_id=almacen_id
            )
            db.session.add(nuevo_gasto)
            db.session.flush()
            registros_creados.append(f"• #{nuevo_gasto.id} - {g['descripcion']}: S/ {g['monto']:.2f}")

        db.session.commit()
        detalles = "\n".join(registros_creados)
        telegram_service.edit_message(chat_id, message_id, f"✅ <b>¡Gastos registrados con éxito!</b>\n\n<b>Almacén:</b> {almacen_nombre}\n\n<b>Detalle:</b>\n{detalles}\n\n<b>Total:</b> S/ {context.get('total_monto', 0):.2f}")

    @staticmethod
    def prepare_deposito(chat_id, user, args):
        monto_raw = args.get("monto_depositado")
        referencia = args.get("referencia")

        monto_depositado = _monto_valido(monto_raw)
        if monto_depositado is None:
            telegram_service.send_message(chat_id, "❌ Error: No se pudo interpretar el monto del depósito.")
            return

        pagos_pendientes = _query_pagos_efectivo_pendientes(user).all()
        total_pendiente = sum(
            (_pendiente_deposito(pago) for pago in pagos_pendientes), Decimal("0")
        )

        if total_pendiente <= 0:
            telegram_service.send_message(chat_id, "❌ No hay efectivo pendiente de depósito.")
            return
        if monto_depositado > total_pendiente:
            telegram_service.send_message(
                chat_id,
                f"❌ El depósito de S/ {monto_depositado:.2f} supera el efectivo pendiente: "
                f"S/ {total_pendiente:.2f}."
            )
            return

        context_data = {
            "action": "deposito",
            "monto_depositado": float(monto_depositado),
            "referencia": referencia
        }
        user.telegram_context = context_data
        db.session.commit()

        card = (
            f"📋 <b>Confirmar Depósito en Banco</b>\n\n"
            f"💰 Monto Depósito: S/ {monto_depositado:.2f}\n"
            f"💵 Efectivo pendiente: S/ {total_pendiente:.2f}\n"
            f"🔑 Referencia Bancaria: {referencia if referencia else 'Ninguna'}\n\n"
            f"¿Confirmas que depositaste esta cantidad?"
        )

        reply_markup = {
            "inline_keyboard": [
                [
                    {"text": "✅ Confirmar Depósito", "callback_data": "confirm:deposito"},
                    {"text": "❌ Cancelar", "callback_data": "cancel"}
                ]
            ]
        }
        telegram_service.send_message(chat_id, card, reply_markup)

    @staticmethod
    def execute_deposito(chat_id, user, context, message_id):
        monto_depositado = _monto_valido(context.get("monto_depositado"))
        if monto_depositado is None:
            raise ValueError("El monto del depósito no es válido. Vuelve a dictarlo.")
        referencia = context["referencia"]

        candidatos = _query_pagos_efectivo_pendientes(user).all()
        PagoService._lock_ventas([pago.venta_id for pago in candidatos])
        pagos_bloqueados = PagoService._lock_pagos([pago.id for pago in candidatos])

        pagos_pendientes = []
        for pago in pagos_bloqueados.values():
            autorizar_pago(user.id, pago)
            pendiente = _pendiente_deposito(pago)
            if pago.metodo_pago == 'efectivo' and pendiente > 0:
                pagos_pendientes.append((pendiente, pago))
        pagos_pendientes.sort(
            key=lambda par: (par[1].fecha is None, par[1].fecha or datetime.min, par[1].id)
        )

        total_pendiente = sum((pendiente for pendiente, _ in pagos_pendientes), Decimal("0"))
        if total_pendiente <= 0 or monto_depositado > total_pendiente + Decimal("0.001"):
            raise ValueError("El efectivo pendiente cambió. Vuelve a dictar el depósito.")

        monto_restante = monto_depositado
        fecha_deposito = datetime.now()
        pagos_afectados = []

        for pendiente, pago in pagos_pendientes:
            if monto_restante <= 0:
                break

            abono_deposito = min(monto_restante, pendiente)
            pago.monto_depositado = Decimal(str(pago.monto_depositado or 0)) + abono_deposito
            pago.depositado = True
            pago.fecha_deposito = fecha_deposito
            if referencia:
                # Un pago liquidado en varios depósitos conserva su referencia original y la del
                # último depósito; la columna admite 50 caracteres.
                base = (pago.referencia or "").split(" | Dep: ")[0]
                pago.referencia = f"{base} | Dep: {referencia}".strip(" | ")[:50]  # noqa: B005

            pagos_afectados.append(f"• Depósito de S/ {abono_deposito:.2f} (de Pago #{pago.id})")
            monto_restante -= abono_deposito

        if monto_restante > 0:
            raise ValueError("El efectivo pendiente cambió. Vuelve a dictar el depósito.")

        db.session.commit()

        detalles_dep = "\n".join(pagos_afectados)
        telegram_service.edit_message(chat_id, message_id, f"✅ <b>¡Depósito registrado con éxito!</b>\n\n<b>Monto Depositado:</b> S/ {monto_depositado:.2f}\n<b>Referencia OP:</b> {referencia if referencia else 'Ninguna'}\n\n<b>Pagos liquidados:</b>\n{detalles_dep}")

    @staticmethod
    def prepare_compra_insumos(chat_id, user, args, original_text, resolver_almacen_fn, buscar_presentacion_fn):
        items_raw = args.get("items", [])
        if not items_raw:
            telegram_service.send_message(chat_id, "❌ Error: No se pudo interpretar la lista de insumos comprados.")
            return

        planta = Almacen.query.filter_by(es_planta=True).first()
        if not planta:
            planta = Almacen.query.filter(Almacen.nombre.ilike("%planta%")).first()

        if planta:
            almacen_id = planta.id
            almacen_nombre = planta.nombre
        else:
            almacen_id, almacen_nombre, _ = resolver_almacen_fn(user, original_text)

        if not almacen_id:
            telegram_service.send_message(chat_id, "❌ Error: No se pudo determinar el almacén de producción ('Planta').")
            return

        items_enriched = []
        total_gasto = Decimal("0")

        for item in items_raw:
            prod_name = item.get("producto_nombre")
            cantidad = Decimal(str(item.get("cantidad", 1)))
            monto_compra = item.get("monto_compra")

            if not prod_name or cantidad <= 0:
                continue

            presentacion = buscar_presentacion_fn(prod_name, ['insumo'])
            if not presentacion:
                telegram_service.send_message(chat_id, f"❌ Error: No se encontró el insumo '{prod_name}' en el catálogo.")
                return

            monto_item = Decimal(str(monto_compra)) if monto_compra is not None else Decimal("0")
            total_gasto += monto_item

            items_enriched.append({
                "producto_id": presentacion.id,
                "producto_nombre": presentacion.nombre,
                "cantidad": float(cantidad),
                "monto_compra": float(monto_item)
            })

        if not items_enriched:
            telegram_service.send_message(chat_id, "❌ Error: No se encontraron insumos válidos en el mensaje.")
            return

        context_data = {
            "action": "compra_insumos",
            "items": items_enriched,
            "almacen_id": almacen_id,
            "almacen_nombre": almacen_nombre,
            "total_gasto": float(total_gasto)
        }
        user.telegram_context = context_data
        db.session.commit()

        items_txt = "\n".join([f"• {item['cantidad']}x {item['producto_nombre']}" + (f" (Costo: S/ {item['monto_compra']:.2f})" if item['monto_compra'] > 0 else "") for item in items_enriched])

        card = (
            f"📋 <b>Confirmar Compra de Insumos</b>\n\n"
            f"🏪 <b>Almacén:</b> {almacen_nombre}\n"
            f"📦 <b>Insumos a Ingresar:</b>\n{items_txt}\n\n"
            f"💸 <b>Gasto Total (Insumos):</b> S/ {total_gasto:.2f}\n\n"
            f"¿Confirmas el ingreso al stock y el registro del gasto?"
        )

        reply_markup = {
            "inline_keyboard": [
                [
                    {"text": "✅ Confirmar Compra", "callback_data": "confirm:compra_insumos"},
                    {"text": "❌ Cancelar", "callback_data": "cancel"}
                ]
            ]
        }
        telegram_service.send_message(chat_id, card, reply_markup)

    @staticmethod
    def execute_compra_insumos(chat_id, user, context, message_id):
        items = context["items"]
        almacen_id = context.get("almacen_id", user.almacen_id)
        almacen_nombre = context.get("almacen_nombre", "Desconocido")
        total_gasto = Decimal(str(context.get("total_gasto", 0)))
        fecha_operacion = datetime.now()

        autorizar_almacen(user.id, almacen_id)

        gasto_id = None
        if total_gasto > 0:
            nuevo_gasto = Gasto(
                descripcion="Compra de insumos: " + ", ".join([f"{item['cantidad']} {item['producto_nombre']}" for item in items]),
                monto=total_gasto,
                categoria="insumos",
                fecha=fecha_operacion.date(),
                usuario_id=user.id,
                almacen_id=almacen_id
            )
            db.session.add(nuevo_gasto)
            db.session.flush()
            gasto_id = nuevo_gasto.id

        insumos_ingresados = []
        for item in items:
            prod_id = item["producto_id"]
            cantidad = Decimal(str(item["cantidad"]))

            inv = Inventario.query.filter_by(almacen_id=almacen_id, presentacion_id=prod_id, lote_id=None).with_for_update().first()
            if inv:
                inv.cantidad += cantidad
                inv.ultima_actualizacion = fecha_operacion
            else:
                inv = Inventario(
                    presentacion_id=prod_id,
                    almacen_id=almacen_id,
                    lote_id=None,
                    cantidad=cantidad,
                    ultima_actualizacion=fecha_operacion
                )
                db.session.add(inv)

            db.session.add(Movimiento(
                tipo='entrada',
                presentacion_id=prod_id,
                lote_id=None,
                cantidad=cantidad,
                fecha=fecha_operacion,
                motivo="Compra de insumos (Telegram)" + (f" | Gasto #{gasto_id}" if gasto_id else ""),
                usuario_id=user.id,
                tipo_operacion='compra'
            ))

            insumos_ingresados.append(f"• {cantidad}x {item['producto_nombre']}")

        db.session.commit()

        detalles_txt = "\n".join(insumos_ingresados)
        gasto_info = f"\n💸 <b>Gasto Registrado:</b> S/ {total_gasto:.2f} (Gasto ID: #{gasto_id})" if gasto_id else ""

        telegram_service.edit_message(
            chat_id,
            message_id,
            f"✅ <b>¡Compra de insumos registrada con éxito!</b>\n\n"
            f"🏪 <b>Almacén:</b> {almacen_nombre}\n\n"
            f"📦 <b>Insumos ingresados al stock:</b>\n{detalles_txt}\n"
            f"{gasto_info}"
        )
