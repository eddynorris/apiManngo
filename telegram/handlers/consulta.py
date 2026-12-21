import logging
from decimal import Decimal

from sqlalchemy import case, func

from extensions import db
from models import Almacen, Cliente, Inventario, Pago, PresentacionProducto, Venta
from services.telegram_service import telegram_service
from telegram.ui import escape_html

logger = logging.getLogger(__name__)

class ConsultaHandler:
    @staticmethod
    def consultar_stock(chat_id, user, args, buscar_presentacion_fn):
        producto_nombre = args.get("producto_nombre")
        if not producto_nombre:
            # Consultar todo el inventario del almacén del usuario
            almacen_id = user.almacen_id
            if not almacen_id:
                telegram_service.send_message(chat_id, "❌ No tienes un almacén asignado para consultar stock.")
                return

            inventarios = db.session.query(
                Inventario.presentacion_id,
                func.sum(Inventario.cantidad).label("stock_total")
            ).filter(
                Inventario.almacen_id == almacen_id,
                Inventario.cantidad > 0
            ).group_by(Inventario.presentacion_id).all()

            if not inventarios:
                telegram_service.send_message(chat_id, "📦 Tu almacén actualmente no tiene stock registrado.")
                return

            # Precargar todas las presentaciones en una sola query (evita N+1)
            pres_ids = [inv.presentacion_id for inv in inventarios]
            presentaciones = {p.id: p for p in PresentacionProducto.query.filter(PresentacionProducto.id.in_(pres_ids)).all()}

            detalles = []
            for inv in inventarios:
                pres = presentaciones.get(inv.presentacion_id)
                nombre_pres = pres.nombre if pres else f"Presentación #{inv.presentacion_id}"
                detalles.append(f"• <b>{nombre_pres}:</b> {inv.stock_total} unidades")

            detalles_txt = "\n".join(detalles)
            almacen = db.session.get(Almacen, almacen_id)
            nombre_almacen = almacen.nombre if almacen else "Desconocido"

            telegram_service.send_message(
                chat_id,
                f"📊 <b>Stock Actual - {nombre_almacen}</b>\n\n{detalles_txt}"
            )
            return

        presentacion = buscar_presentacion_fn(producto_nombre)
        if not presentacion:
            telegram_service.send_message(chat_id, f"❌ No se encontró la presentación '{producto_nombre}' en el catálogo.")
            return

        almacen_id = user.almacen_id
        if not almacen_id:
            telegram_service.send_message(chat_id, "❌ No tienes un almacén asignado para consultar stock.")
            return

        stock_total = db.session.query(
            func.sum(Inventario.cantidad)
        ).filter(
            Inventario.almacen_id == almacen_id,
            Inventario.presentacion_id == presentacion.id
        ).scalar() or Decimal("0")

        almacen = db.session.get(Almacen, almacen_id)
        nombre_almacen = almacen.nombre if almacen else "Desconocido"

        telegram_service.send_message(
            chat_id,
            f"📦 <b>Consulta de Stock</b>\n\n"
            f"• <b>Producto:</b> {presentacion.nombre}\n"
            f"• <b>Almacén:</b> {nombre_almacen}\n"
            f"• <b>Stock Disponible:</b> {stock_total} unidades"
        )

    @staticmethod
    def consultar_deudas(chat_id, user, args):
        # El saldo de cada venta (total menos sus pagos) se calcula en SQL: la
        # propiedad Venta.saldo_pendiente no es una columna y no se puede filtrar.
        pagos_por_venta = (
            db.session.query(
                Pago.venta_id.label("venta_id"),
                func.sum(Pago.monto).label("total_pagado"),
            )
            .group_by(Pago.venta_id)
            .subquery()
        )
        saldo_venta = Venta.total - func.coalesce(pagos_por_venta.c.total_pagado, 0)

        cliente_nombre = args.get("cliente_nombre")
        if cliente_nombre:
            cliente = Cliente.query.filter(Cliente.nombre.ilike(f"%{cliente_nombre}%")).first()
            if not cliente:
                telegram_service.send_message(
                    chat_id, f"❌ No se encontró el cliente '{escape_html(cliente_nombre)}'."
                )
                return

            ventas_pendientes = (
                db.session.query(Venta, saldo_venta.label("saldo"))
                .outerjoin(pagos_por_venta, pagos_por_venta.c.venta_id == Venta.id)
                .filter(Venta.cliente_id == cliente.id, saldo_venta > 0)
                .order_by(Venta.id.asc())
                .all()
            )

            if not ventas_pendientes:
                telegram_service.send_message(
                    chat_id,
                    f"✅ El cliente <b>{escape_html(cliente.nombre)}</b> no tiene deudas pendientes."
                )
                return

            saldo_total = sum((saldo for _, saldo in ventas_pendientes), 0)
            detalles = [
                f"• Venta #{venta.id} (Fecha: {venta.created_at.strftime('%Y-%m-%d')}): "
                f"Deuda S/ {saldo:.2f}"
                for venta, saldo in ventas_pendientes
            ]
            detalles_txt = "\n".join(detalles)

            telegram_service.send_message(
                chat_id,
                f"💳 <b>Estado de Cuenta - {escape_html(cliente.nombre)}</b>\n\n"
                f"<b>Total Deuda:</b> S/ {saldo_total:.2f}\n\n"
                f"<b>Ventas pendientes:</b>\n{detalles_txt}"
            )
        else:
            # Consultar top clientes con deudas
            # Solo suman las ventas con saldo mayor que cero (S14)
            deuda_total = func.sum(case((saldo_venta > 0, saldo_venta), else_=0))
            clientes_con_deuda = (
                db.session.query(Venta.cliente_id, deuda_total.label("deuda_total"))
                .outerjoin(pagos_por_venta, pagos_por_venta.c.venta_id == Venta.id)
                .group_by(Venta.cliente_id)
                .having(deuda_total > 0)
                .order_by(deuda_total.desc())
                .limit(10)
                .all()
            )

            if not clientes_con_deuda:
                telegram_service.send_message(chat_id, "✅ No hay clientes con deudas pendientes registradas.")
                return

            # Precargar todos los clientes en una sola query (evita N+1)
            cliente_ids = [item.cliente_id for item in clientes_con_deuda]
            clientes_map = {c.id: c for c in Cliente.query.filter(Cliente.id.in_(cliente_ids)).all()}

            detalles = []
            for item in clientes_con_deuda:
                cl = clientes_map.get(item.cliente_id)
                nombre_cl = escape_html(cl.nombre if cl else f"Cliente #{item.cliente_id}")
                detalles.append(f"• <b>{nombre_cl}:</b> S/ {item.deuda_total:.2f}")

            detalles_txt = "\n".join(detalles)
            telegram_service.send_message(
                chat_id,
                f"💳 <b>Top Clientes con Saldo Pendiente</b>\n\n{detalles_txt}"
            )
