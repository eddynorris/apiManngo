"""Pruebas de calidad y caza de defectos para permisos del bot de Telegram (T3, S1–S7)."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import count
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy.orm import Query
from werkzeug.security import generate_password_hash

from extensions import db
from models import (
    Almacen,
    Cliente,
    ComponenteReceta,
    Gasto,
    Inventario,
    Lote,
    Movimiento,
    Pago,
    PresentacionProducto,
    Producto,
    Receta,
    Users,
    Venta,
    VentaDetalle,
)
from services.produccion_service import ProduccionValidationError
from services.telegram_service import telegram_service
from telegram.handlers.pago import PagoHandler
from telegram.handlers.produccion import ProduccionHandler
from telegram.handlers.venta import VentaHandler
from telegram.resolvers import buscar_presentacion, resolver_almacen
from telegram.router import TelegramRouter, format_user_friendly_error

MSG_SIN_PERMISO = "⛔ <b>Sin permiso:</b> no puedes operar en ese almacén."


def _mensajes_send(mock):
    return [
        (
            c.args[1] if len(c.args) > 1 else c.kwargs["text"],
            c.args[2] if len(c.args) > 2 else c.kwargs.get("reply_markup"),
        )
        for c in mock.call_args_list
    ]


def _textos_edit(mock):
    return [
        c.args[2] if len(c.args) > 2 else c.kwargs["text"]
        for c in mock.call_args_list
    ]


def _callback_confirm(user, action, message_id=41):
    TelegramRouter.handle_callback_query(
        {
            "id": f"cb-calidad-{action}-{message_id}",
            "from": {"id": user.telegram_chat_id},
            "data": f"confirm:{action}",
            "message": {
                "message_id": message_id,
                "chat": {"id": user.telegram_chat_id, "type": "private"},
            },
        }
    )


def _ejecutar_y_obtener_mensaje(fn, edit_mock, chat_id, user, context, message_id=41):
    """Ejecuta un execute_* igual que router.py (rollback + format_user_friendly_error)."""
    edit_mock.reset_mock()
    try:
        fn(chat_id, user, context, message_id)
    except Exception as exc:
        db.session.rollback()
        return exc, format_user_friendly_error(exc)
    textos = _textos_edit(edit_mock)
    assert textos, "El handler no editó la tarjeta ni lanzó excepción"
    return None, textos[-1]


@pytest.fixture
def escenario(test_client, monkeypatch):
    """Datos aislados por test; compatible con SQLite y PostgreSQL."""
    sufijo = f"q{uuid4().hex[:8]}"
    admin = Users.query.filter_by(username="admin").one()
    admin_id = admin.id
    admin_orig = (
        admin.telegram_chat_id,
        deepcopy(admin.telegram_context),
        admin.almacen_id,
    )

    norte = Almacen(nombre=f"Planta Norte {sufijo}", ciudad="Abancay", es_planta=True)
    sur = Almacen(nombre=f"Almacén Sur {sufijo}", ciudad="Andahuaylas", es_planta=False)
    db.session.add_all([norte, sur])
    db.session.flush()

    pwd = generate_password_hash("clave-test")
    user_norte = Users(
        username=f"usr_norte_{sufijo}",
        password=pwd,
        rol="usuario",
        almacen_id=norte.id,
        telegram_chat_id=730002,
    )
    user_sur = Users(
        username=f"usr_sur_{sufijo}",
        password=pwd,
        rol="usuario",
        almacen_id=sur.id,
        telegram_chat_id=730003,
    )
    admin.telegram_chat_id = 730001
    admin.telegram_context = None
    admin.almacen_id = None
    db.session.add_all([user_norte, user_sur])
    db.session.flush()

    producto = Producto(nombre=f"Carbón Calidad {sufijo}", precio_compra=Decimal("5.00"))
    db.session.add(producto)
    db.session.flush()

    pres_mp = PresentacionProducto(
        nombre=f"Carbón Bruto {sufijo}",
        producto_id=producto.id,
        capacidad_kg=Decimal("1.00"),
        tipo="bruto",
        precio_venta=Decimal("5.00"),
    )
    pres_insumo = PresentacionProducto(
        nombre=f"Saco Vacío Insumo {sufijo}",
        producto_id=producto.id,
        capacidad_kg=Decimal("0.10"),
        tipo="insumo",
        precio_venta=Decimal("1.00"),
    )
    pres_final = PresentacionProducto(
        nombre=f"Saco Carbón 20kg {sufijo}",
        producto_id=producto.id,
        capacidad_kg=Decimal("20.00"),
        tipo="procesado",
        precio_venta=Decimal("40.00"),
    )
    db.session.add_all([pres_mp, pres_insumo, pres_final])
    db.session.flush()

    ahora = datetime.now(UTC)
    lote_b = Lote(
        producto_id=producto.id,
        descripcion=f"Lote B Antiguo {sufijo}",
        peso_humedo_kg=Decimal("70.00"),
        peso_seco_kg=Decimal("70.00"),
        cantidad_disponible_kg=Decimal("70.00"),
        fecha_ingreso=ahora - timedelta(days=5),
        created_at=ahora - timedelta(days=5),
        is_active=True,
    )
    lote_a = Lote(
        producto_id=producto.id,
        descripcion=f"Lote A Reciente {sufijo}",
        peso_humedo_kg=Decimal("60.00"),
        peso_seco_kg=Decimal("60.00"),
        cantidad_disponible_kg=Decimal("60.00"),
        fecha_ingreso=ahora - timedelta(days=1),
        created_at=ahora - timedelta(days=1),
        is_active=True,
    )
    db.session.add_all([lote_b, lote_a])
    db.session.flush()

    receta = Receta(presentacion_id=pres_final.id, nombre=f"Receta 20kg {sufijo}")
    db.session.add(receta)
    db.session.flush()
    db.session.add_all(
        [
            ComponenteReceta(
                receta_id=receta.id,
                componente_presentacion_id=pres_mp.id,
                cantidad_necesaria=Decimal("20.00"),
                tipo_consumo="materia_prima",
            ),
            ComponenteReceta(
                receta_id=receta.id,
                componente_presentacion_id=pres_insumo.id,
                cantidad_necesaria=Decimal("1.00"),
                tipo_consumo="insumo",
            ),
        ]
    )

    inv_insumo_planta = Inventario(
        presentacion_id=pres_insumo.id,
        almacen_id=norte.id,
        lote_id=None,
        cantidad=Decimal("50"),
    )
    db.session.add(inv_insumo_planta)
    db.session.commit()

    clientes_creados = []
    usuarios_extra = []
    productos_extra = []
    pres_extra = []
    lotes_extra = []
    recetas_extra = []

    def crear_cliente(nombre, almacen_preferido=None, *, con_sufijo=True):
        nombre_final = f"{nombre} {sufijo}" if con_sufijo else nombre
        cli = Cliente(
            nombre=nombre_final,
            almacen_preferido_id=almacen_preferido.id if almacen_preferido else None,
        )
        db.session.add(cli)
        db.session.commit()
        clientes_creados.append(cli.id)
        return cli

    def crear_usuario_extra(prefijo, *, rol, almacen=None, chat_id=730099):
        u = Users(
            username=f"{prefijo}_{sufijo}",
            password=pwd,
            rol=rol,
            almacen_id=almacen.id if almacen else None,
            telegram_chat_id=chat_id,
        )
        db.session.add(u)
        db.session.commit()
        usuarios_extra.append(u.id)
        return u

    def crear_producto(nombre, precio_compra=Decimal("5.00")):
        prod = Producto(nombre=f"{nombre} {sufijo}", precio_compra=precio_compra)
        db.session.add(prod)
        db.session.commit()
        productos_extra.append(prod.id)
        return prod

    def crear_presentacion(nombre, prod, *, tipo, capacidad_kg, precio_venta=Decimal("10.00")):
        pres = PresentacionProducto(
            nombre=f"{nombre} {sufijo}",
            producto_id=prod.id,
            capacidad_kg=Decimal(str(capacidad_kg)),
            tipo=tipo,
            precio_venta=Decimal(str(precio_venta)),
        )
        db.session.add(pres)
        db.session.commit()
        pres_extra.append(pres.id)
        return pres

    def crear_lote(prod, descripcion, kg, *, dias_atras=1):
        lote = Lote(
            producto_id=prod.id,
            descripcion=f"{descripcion} {sufijo}",
            peso_humedo_kg=Decimal(str(kg)),
            peso_seco_kg=Decimal(str(kg)),
            cantidad_disponible_kg=Decimal(str(kg)),
            fecha_ingreso=ahora - timedelta(days=dias_atras),
            created_at=ahora - timedelta(days=dias_atras),
            is_active=True,
        )
        db.session.add(lote)
        db.session.commit()
        lotes_extra.append(lote.id)
        return lote

    def crear_receta(presentacion, componentes):
        rec = Receta(presentacion_id=presentacion.id, nombre=f"Receta {presentacion.nombre}")
        db.session.add(rec)
        db.session.flush()
        for pres_comp, cantidad_nec, tipo_consumo in componentes:
            db.session.add(
                ComponenteReceta(
                    receta_id=rec.id,
                    componente_presentacion_id=pres_comp.id,
                    cantidad_necesaria=Decimal(str(cantidad_nec)),
                    tipo_consumo=tipo_consumo,
                )
            )
        db.session.commit()
        recetas_extra.append(rec.id)
        return rec

    def crear_venta(
        cliente,
        almacen,
        total,
        *,
        vendedor=None,
        fecha=ahora,
        estado_pago="pendiente",
        tipo_pago="credito",
        estado="completado",
    ):
        v = Venta(
            cliente_id=cliente.id,
            almacen_id=almacen.id,
            vendedor_id=(vendedor or admin).id,
            total=Decimal(str(total)),
            tipo_pago=tipo_pago,
            estado_pago=estado_pago,
            estado=estado,
            fecha=fecha,
        )
        db.session.add(v)
        db.session.commit()
        return v

    def crear_pago(
        venta,
        monto,
        usuario,
        *,
        metodo_pago="efectivo",
        fecha=None,
        referencia=None,
        depositado=False,
        monto_depositado=None,
        fecha_deposito=None,
    ):
        p = Pago(
            venta_id=venta.id,
            usuario_id=usuario.id,
            monto=Decimal(str(monto)),
            metodo_pago=metodo_pago,
            referencia=referencia,
            fecha=fecha or ahora,
            depositado=depositado,
            monto_depositado=(
                Decimal(str(monto_depositado)) if monto_depositado is not None else None
            ),
            fecha_deposito=fecha_deposito,
        )
        db.session.add(p)
        db.session.flush()
        venta.actualizar_estado()
        db.session.commit()
        return p

    def agregar_stock_final(almacen, cantidad, lote=None, presentacion=None):
        inv = Inventario(
            presentacion_id=(presentacion or pres_final).id,
            almacen_id=almacen.id,
            lote_id=(lote or lote_a).id if lote is not False else None,
            cantidad=Decimal(str(cantidad)),
        )
        db.session.add(inv)
        db.session.commit()
        return inv

    ids_msg = count(950)
    send = Mock(
        side_effect=lambda chat_id, text, reply_markup=None: {
            "ok": True,
            "result": {"message_id": next(ids_msg)},
        }
    )
    edit = Mock(return_value={"ok": True})
    monkeypatch.setattr(telegram_service, "send_message", send)
    monkeypatch.setattr(telegram_service, "edit_message", edit)

    almacen_ids = [norte.id, sur.id]
    pres_ids_base = [pres_mp.id, pres_insumo.id, pres_final.id]
    lote_ids_base = [lote_b.id, lote_a.id]
    receta_id_base = receta.id
    producto_id_base = producto.id
    user_ids_base = [user_norte.id, user_sur.id]

    try:
        yield SimpleNamespace(
            sufijo=sufijo,
            ahora=ahora,
            norte=norte,
            sur=sur,
            admin=admin,
            user_norte=user_norte,
            user_sur=user_sur,
            producto=producto,
            pres_mp=pres_mp,
            pres_insumo=pres_insumo,
            pres_final=pres_final,
            lote_a=lote_a,
            lote_b=lote_b,
            inv_insumo_planta=inv_insumo_planta,
            send=send,
            edit=edit,
            crear_cliente=crear_cliente,
            crear_usuario_extra=crear_usuario_extra,
            crear_producto=crear_producto,
            crear_presentacion=crear_presentacion,
            crear_lote=crear_lote,
            crear_receta=crear_receta,
            crear_venta=crear_venta,
            crear_pago=crear_pago,
            agregar_stock_final=agregar_stock_final,
        )
    finally:
        db.session.rollback()
        all_user_ids = user_ids_base + usuarios_extra
        all_pres_ids = pres_ids_base + pres_extra
        all_lote_ids = lote_ids_base + lotes_extra
        all_receta_ids = [receta_id_base] + recetas_extra
        all_producto_ids = [producto_id_base] + productos_extra
        adm = db.session.get(Users, admin_id)
        adm.telegram_chat_id, adm.telegram_context, adm.almacen_id = admin_orig

        # Clientes auto-creados por ventas en lote en estos almacenes
        clientes_auto = [
            c.id
            for c in Cliente.query.filter(Cliente.almacen_preferido_id.in_(almacen_ids)).all()
        ]
        all_cliente_ids = list(set(clientes_creados + clientes_auto))

        venta_filter = Venta.almacen_id.in_(almacen_ids) | Venta.vendedor_id.in_(all_user_ids)
        if all_cliente_ids:
            venta_filter = venta_filter | Venta.cliente_id.in_(all_cliente_ids)
        venta_ids = [v.id for v in Venta.query.filter(venta_filter).all()]

        mov_filter = (
            Movimiento.presentacion_id.in_(all_pres_ids)
            | Movimiento.lote_id.in_(all_lote_ids)
            | Movimiento.usuario_id.in_(all_user_ids)
        )
        if venta_ids:
            mov_filter = mov_filter | Movimiento.venta_id.in_(venta_ids)
        Movimiento.query.filter(mov_filter).delete(synchronize_session=False)

        if venta_ids:
            Pago.query.filter(Pago.venta_id.in_(venta_ids)).delete(synchronize_session=False)
            VentaDetalle.query.filter(VentaDetalle.venta_id.in_(venta_ids)).delete(
                synchronize_session=False
            )
            Venta.query.filter(Venta.id.in_(venta_ids)).delete(synchronize_session=False)

        Gasto.query.filter(
            Gasto.almacen_id.in_(almacen_ids) | Gasto.usuario_id.in_(all_user_ids)
        ).delete(synchronize_session=False)
        Inventario.query.filter(
            Inventario.almacen_id.in_(almacen_ids)
            | Inventario.presentacion_id.in_(all_pres_ids)
        ).delete(synchronize_session=False)
        ComponenteReceta.query.filter(
            ComponenteReceta.receta_id.in_(all_receta_ids)
        ).delete(synchronize_session=False)
        Receta.query.filter(Receta.id.in_(all_receta_ids)).delete(synchronize_session=False)
        Lote.query.filter(Lote.id.in_(all_lote_ids)).delete(synchronize_session=False)
        PresentacionProducto.query.filter(
            PresentacionProducto.id.in_(all_pres_ids)
        ).delete(synchronize_session=False)
        Producto.query.filter(Producto.id.in_(all_producto_ids)).delete(
            synchronize_session=False
        )
        if all_cliente_ids:
            Cliente.query.filter(Cliente.id.in_(all_cliente_ids)).delete(
                synchronize_session=False
            )
        Users.query.filter(Users.id.in_(all_user_ids)).delete(synchronize_session=False)
        Almacen.query.filter(Almacen.id.in_(almacen_ids)).delete(synchronize_session=False)
        db.session.commit()


# ===========================================================================
# Defectos reales detectados (xfail strict=True)
# ===========================================================================


def test_bug_s1_s5a_produccion_sin_permiso_con_stock_insuficiente_no_responde_s1(escenario):
    """S1/S5a: un usuario fuera de Planta debe recibir S1 incluso si el stock no alcanza."""
    e = escenario
    # 7 sacos x 20kg = 140kg > 130kg disponibles en Planta Norte
    ProduccionHandler.prepare_produccion(
        e.admin.telegram_chat_id,
        e.admin,
        {"producciones": [{"producto_nombre": e.pres_final.nombre, "cantidad_a_producir": 7}]},
        "hice 7 sacos",
        resolver_almacen,
        buscar_presentacion,
    )
    e.user_sur.telegram_context = deepcopy(e.admin.telegram_context)
    db.session.commit()
    movs_antes = Movimiento.query.count()
    e.edit.reset_mock()

    _callback_confirm(e.user_sur, "produccion", message_id=41)
    db.session.expire_all()

    ultimo_msg = _textos_edit(e.edit)[-1]
    assert ultimo_msg == MSG_SIN_PERMISO
    assert Movimiento.query.count() == movs_antes


def test_bug_s2e_pago_monto_negativo_o_cero_muestra_exito_sin_guardar_pagos(escenario):
    """S2e: un monto negativo o cero no debe generar tarjeta ni mostrar éxito con 0 pagos."""
    e = escenario
    cli = e.crear_cliente("Cliente Monto Negativo")
    e.crear_venta(cli, e.norte, 300, vendedor=e.user_norte, fecha=e.ahora - timedelta(days=1))

    e.user_norte.telegram_context = None
    db.session.commit()

    PagoHandler.prepare_pago(
        e.user_norte.telegram_chat_id,
        e.user_norte,
        {"cliente_nombre": cli.nombre, "monto": -50, "metodo_pago": "efectivo"},
        resolver_almacen,
    )
    _, markup = _mensajes_send(e.send)[-1]
    assert markup is None
    assert (e.user_norte.telegram_context or {}).get("action") != "pago"

    pagos_antes = Pago.query.count()
    _, msg_exec = _ejecutar_y_obtener_mensaje(
        PagoHandler.execute_pago,
        e.edit,
        e.user_norte.telegram_chat_id,
        e.user_norte,
        {
            "action": "pago",
            "cliente_id": cli.id,
            "cliente_nombre": cli.nombre,
            "monto": -50.0,
            "metodo_pago": "efectivo",
            "referencia": None,
            "fecha": None,
        },
        41,
    )
    assert "¡Pago registrado con éxito!" not in msg_exec
    assert Pago.query.count() == pagos_antes


def test_bug_s2e_pago_con_mas_de_dos_decimales_guarda_suma_distinta_y_pago_cero(escenario):
    """S2e: si aparece '¡Pago registrado con éxito!', lo guardado debe sumar el monto dictado."""
    e = escenario
    cli = e.crear_cliente("Cliente Decimales")
    v1 = e.crear_venta(cli, e.norte, 100, vendedor=e.user_norte, fecha=e.ahora - timedelta(days=2))
    v2 = e.crear_venta(cli, e.norte, 100, vendedor=e.user_norte, fecha=e.ahora - timedelta(days=1))

    PagoHandler.prepare_pago(
        e.user_norte.telegram_chat_id,
        e.user_norte,
        {"cliente_nombre": cli.nombre, "monto": "100.004", "metodo_pago": "yape_plin"},
        resolver_almacen,
    )
    ctx = e.user_norte.telegram_context
    if ctx and ctx.get("action") == "pago":
        _, msg = _ejecutar_y_obtener_mensaje(
            PagoHandler.execute_pago,
            e.edit,
            e.user_norte.telegram_chat_id,
            e.user_norte,
            deepcopy(ctx),
            41,
        )
        db.session.expire_all()
        pagos = Pago.query.filter(Pago.venta_id.in_([v1.id, v2.id])).all()
        if "¡Pago registrado con éxito!" in msg:
            assert all(p.monto > 0 for p in pagos)
            assert sum(p.monto for p in pagos) == Decimal("100.004")


def test_bug_s3_deposito_monto_negativo_o_cero_muestra_exito_sin_liquidar(escenario):
    """S3: un depósito negativo o cero no debe generar tarjeta ni mostrar éxito."""
    e = escenario
    cli = e.crear_cliente("Cliente Dep Negativo")
    v = e.crear_venta(cli, e.norte, 200, vendedor=e.user_norte)
    pago = e.crear_pago(v, 200, e.user_norte, metodo_pago="efectivo")

    e.user_norte.telegram_context = None
    db.session.commit()

    PagoHandler.prepare_deposito(
        e.user_norte.telegram_chat_id,
        e.user_norte,
        {"monto_depositado": -50, "referencia": "OP-NEG"},
    )
    _, markup = _mensajes_send(e.send)[-1]
    assert markup is None
    assert (e.user_norte.telegram_context or {}).get("action") != "deposito"

    _, msg_exec = _ejecutar_y_obtener_mensaje(
        PagoHandler.execute_deposito,
        e.edit,
        e.user_norte.telegram_chat_id,
        e.user_norte,
        {"action": "deposito", "monto_depositado": -50.0, "referencia": "OP-NEG"},
        41,
    )
    db.session.expire_all()
    assert "¡Depósito registrado con éxito!" not in msg_exec
    assert db.session.get(Pago, pago.id).depositado is False


def test_bug_s3d_depositos_parciales_sucesivos_desbordan_referencia_varchar50(escenario):
    """S3d: completar un pago en varios depósitos parciales con referencias no debe superar 50 chars."""
    e = escenario
    cli = e.crear_cliente("Cliente Ref Larga")
    v = e.crear_venta(cli, e.norte, 100, vendedor=e.user_norte)
    pago = e.crear_pago(
        v,
        100,
        e.user_norte,
        metodo_pago="efectivo",
        referencia="RECIBO-CAJA-00123456",
    )

    PagoHandler.prepare_deposito(
        e.user_norte.telegram_chat_id,
        e.user_norte,
        {"monto_depositado": 40, "referencia": "OP-BCP-20261221-0001"},
    )
    PagoHandler.execute_deposito(
        e.user_norte.telegram_chat_id, e.user_norte, e.user_norte.telegram_context, 41
    )

    PagoHandler.prepare_deposito(
        e.user_norte.telegram_chat_id,
        e.user_norte,
        {"monto_depositado": 60, "referencia": "OP-BCP-20261221-0002"},
    )
    PagoHandler.execute_deposito(
        e.user_norte.telegram_chat_id, e.user_norte, e.user_norte.telegram_context, 42
    )
    db.session.expire_all()

    pago_final = db.session.get(Pago, pago.id)
    assert pago_final.monto_depositado == Decimal("100.00")
    assert len(pago_final.referencia or "") <= 50


def test_bug_s2_html_sin_escapar_en_tarjeta_pago_y_errores(escenario):
    """S2/S1: nombres con '<' o '&' deben escaparse en tarjeta, éxito y mensajes de error HTML."""
    e = escenario
    cli = e.crear_cliente('Pollería "A & B" <Sur>')
    e.crear_venta(cli, e.norte, 300, vendedor=e.user_norte)

    PagoHandler.prepare_pago(
        e.user_norte.telegram_chat_id,
        e.user_norte,
        {"cliente_nombre": cli.nombre, "monto": 100, "metodo_pago": "efectivo"},
        resolver_almacen,
    )
    tarjeta_txt, _ = _mensajes_send(e.send)[-1]
    assert "<Sur>" not in tarjeta_txt
    assert "&lt;Sur&gt;" in tarjeta_txt

    PagoHandler.execute_pago(
        e.user_norte.telegram_chat_id, e.user_norte, e.user_norte.telegram_context, 41
    )
    exito_txt = _textos_edit(e.edit)[-1]
    assert "<Sur>" not in exito_txt
    assert "&lt;Sur&gt;" in exito_txt

    err_txt = format_user_friendly_error(
        ProduccionValidationError("Stock insuficiente para 'Carbón <A & B>'")
    )
    assert "<A & B>" not in err_txt
    assert "&lt;A &amp; B&gt;" in err_txt


def test_bug_s1_confirm_boton_de_tarjeta_anterior_ejecuta_otra_operacion(escenario):
    """S1: pulsar confirm:pago en una tarjeta vieja no debe ejecutar un depósito posterior."""
    e = escenario
    cli = e.crear_cliente("Cliente Doble Tarjeta")
    v = e.crear_venta(cli, e.norte, 300, vendedor=e.user_norte)
    pago_efectivo = e.crear_pago(v, 100, e.user_norte, metodo_pago="efectivo")

    # Tarjeta 1: pago (deuda restante 200)
    PagoHandler.prepare_pago(
        e.user_norte.telegram_chat_id,
        e.user_norte,
        {"cliente_nombre": cli.nombre, "monto": 100, "metodo_pago": "yape_plin"},
        resolver_almacen,
    )
    # Tarjeta 2: depósito (sobrescribe telegram_context sin message_id)
    PagoHandler.prepare_deposito(
        e.user_norte.telegram_chat_id,
        e.user_norte,
        {"monto_depositado": 100, "referencia": "OP-MISMATCH"},
    )
    pagos_antes = Pago.query.count()
    e.edit.reset_mock()

    # Usuario pulsa el botón viejo confirm:pago
    _callback_confirm(e.user_norte, "pago", message_id=41)
    db.session.expire_all()

    p_actual = db.session.get(Pago, pago_efectivo.id)
    assert p_actual.depositado is False
    assert p_actual.monto_depositado is None
    assert Pago.query.count() == pagos_antes
    assert "¡Depósito registrado con éxito!" not in _textos_edit(e.edit)[-1]


# ===========================================================================
# Invariantes de alto riesgo y ejemplos literales de S5d y S5e
# ===========================================================================


def test_s5d_briqueta_con_materia_prima_de_otro_producto_entra_sin_lote(escenario):
    """S5d (ejemplo literal 1): briqueta hecha con carbón molido (otro producto) entra sin lote."""
    e = escenario
    prod_molido = e.crear_producto("Carbón vegetal molido")
    pres_molido = e.crear_presentacion(
        "Carbón vegetal molido KG", prod_molido, tipo="bruto", capacidad_kg=1
    )
    lote_molido = e.crear_lote(prod_molido, "Lote Molido", 100, dias_atras=2)

    prod_briqueta = e.crear_producto("Briqueta de carbón")
    pres_briqueta = e.crear_presentacion(
        "Briqueta de carbón por KG", prod_briqueta, tipo="briqueta", capacidad_kg=1
    )
    e.crear_receta(pres_briqueta, [(pres_molido, 1, "materia_prima")])

    ProduccionHandler.prepare_produccion(
        e.admin.telegram_chat_id,
        e.admin,
        {"producciones": [{"producto_nombre": pres_briqueta.nombre, "cantidad_a_producir": 10}]},
        "hice 10 briquetas",
        resolver_almacen,
        buscar_presentacion,
    )
    ctx = deepcopy(e.admin.telegram_context)
    assert ctx["producciones"][0]["lote_destino_id"] is None

    ProduccionHandler.execute_produccion(e.admin.telegram_chat_id, e.admin, ctx, 41)
    db.session.expire_all()

    assert db.session.get(Lote, lote_molido.id).cantidad_disponible_kg == Decimal("90.00")
    inv_briq = Inventario.query.filter_by(
        almacen_id=e.norte.id, presentacion_id=pres_briqueta.id
    ).one()
    assert inv_briq.lote_id is None
    assert inv_briq.cantidad == Decimal("10")


def test_s5d_saco_30kg_hereda_lote_de_mismo_producto_sin_importar_orden(escenario):
    """S5d (ejemplo literal 2): receta con briqueta primero y carbón segundo hereda lote del carbón."""
    e = escenario
    prod_carbon = e.crear_producto("Carbón vegetal 30")
    pres_carbon_mp = e.crear_presentacion(
        "Carbón vegetal bruto 30", prod_carbon, tipo="bruto", capacidad_kg=1
    )
    lote_carbon = e.crear_lote(prod_carbon, "Lote Carbón 30", 100, dias_atras=2)
    pres_saco_30 = e.crear_presentacion(
        "Saco de 30kg", prod_carbon, tipo="procesado", capacidad_kg=30, precio_venta=60
    )

    prod_briq = e.crear_producto("Briqueta mezcla 30")
    pres_briq_mp = e.crear_presentacion(
        "Briqueta mezcla KG", prod_briq, tipo="briqueta", capacidad_kg=1
    )
    lote_briq = e.crear_lote(prod_briq, "Lote Briqueta 30", 50, dias_atras=1)

    # Orden intencional: primero el otro producto (briqueta), segundo el mismo producto (carbón)
    e.crear_receta(
        pres_saco_30,
        [
            (pres_briq_mp, 5, "materia_prima"),
            (pres_carbon_mp, 25, "materia_prima"),
        ],
    )

    ProduccionHandler.prepare_produccion(
        e.admin.telegram_chat_id,
        e.admin,
        {"producciones": [{"producto_nombre": pres_saco_30.nombre, "cantidad_a_producir": 2}]},
        "hice 2 sacos de 30kg",
        resolver_almacen,
        buscar_presentacion,
    )
    ctx = deepcopy(e.admin.telegram_context)
    assert ctx["producciones"][0]["lote_destino_id"] == lote_carbon.id

    ProduccionHandler.execute_produccion(e.admin.telegram_chat_id, e.admin, ctx, 41)
    db.session.expire_all()

    assert db.session.get(Lote, lote_briq.id).cantidad_disponible_kg == Decimal("40.00")
    assert db.session.get(Lote, lote_carbon.id).cantidad_disponible_kg == Decimal("50.00")
    inv_saco = Inventario.query.filter_by(
        almacen_id=e.norte.id, presentacion_id=pres_saco_30.id
    ).one()
    assert inv_saco.lote_id == lote_carbon.id
    assert inv_saco.cantidad == Decimal("2")


def test_s5e_dos_producciones_en_mismo_mensaje_comparten_lotes(escenario):
    """S5e (ejemplo literal): lote A=60kg y B=70kg; dos producciones de 50kg -> 50 A; 10 A + 40 B."""
    e = escenario
    pres_10 = e.crear_presentacion(
        "Bolsa 10kg S5e", e.producto, tipo="procesado", capacidad_kg=10, precio_venta=20
    )
    pres_25 = e.crear_presentacion(
        "Saco 25kg S5e", e.producto, tipo="procesado", capacidad_kg=25, precio_venta=50
    )
    e.crear_receta(pres_10, [(e.pres_mp, 10, "materia_prima")])
    e.crear_receta(pres_25, [(e.pres_mp, 25, "materia_prima")])

    # 5x10kg = 50kg y 2x25kg = 50kg en el mismo mensaje
    ProduccionHandler.prepare_produccion(
        e.admin.telegram_chat_id,
        e.admin,
        {
            "producciones": [
                {"producto_nombre": pres_10.nombre, "cantidad_a_producir": 5},
                {"producto_nombre": pres_25.nombre, "cantidad_a_producir": 2},
            ]
        },
        "hice 5 bolsas de 10kg y 2 sacos de 25kg",
        resolver_almacen,
        buscar_presentacion,
    )
    ctx = deepcopy(e.admin.telegram_context)
    p1_lotes = [(x["lote_id"], x["cantidad_req_kg"]) for x in ctx["producciones"][0]["lotes_seleccionados"]]
    p2_lotes = [(x["lote_id"], x["cantidad_req_kg"]) for x in ctx["producciones"][1]["lotes_seleccionados"]]
    assert p1_lotes == [(e.lote_a.id, 50.0)]
    assert p2_lotes == [(e.lote_a.id, 10.0), (e.lote_b.id, 40.0)]

    ProduccionHandler.execute_produccion(e.admin.telegram_chat_id, e.admin, ctx, 41)
    db.session.expire_all()

    assert db.session.get(Lote, e.lote_a.id).cantidad_disponible_kg == Decimal("0.00")
    assert db.session.get(Lote, e.lote_b.id).cantidad_disponible_kg == Decimal("30.00")

    inv_10 = Inventario.query.filter_by(almacen_id=e.norte.id, presentacion_id=pres_10.id).one()
    inv_25 = Inventario.query.filter_by(almacen_id=e.norte.id, presentacion_id=pres_25.id).one()
    assert inv_10.cantidad == Decimal("5")
    assert inv_10.lote_id == e.lote_a.id
    assert inv_25.cantidad == Decimal("2")
    assert inv_25.lote_id == e.lote_a.id

    salidas = [
        (m.lote_id, m.cantidad)
        for m in Movimiento.query.filter_by(tipo_operacion="ensamblaje", tipo="salida").all()
        if m.lote_id in (e.lote_a.id, e.lote_b.id)
    ]
    assert sorted(salidas) == sorted(
        [
            (e.lote_a.id, Decimal("50.00")),
            (e.lote_a.id, Decimal("10.00")),
            (e.lote_b.id, Decimal("40.00")),
        ]
    )


def test_s1_s4_s5_s6_rol_gerente_y_usuario_sin_almacen_bloqueados(escenario):
    """S1/S2/S3/S4/S5/S6: 'gerente' no es 'admin' y un usuario sin almacén no opera en ninguno."""
    e = escenario
    gerente_sur = e.crear_usuario_extra("ger_sur", rol="gerente", almacen=e.sur, chat_id=730010)
    sin_almacen = e.crear_usuario_extra("sin_alm", rol="usuario", almacen=None, chat_id=730011)
    cli_norte = e.crear_cliente("Cliente Gerente", almacen_preferido=e.norte)
    e.agregar_stock_final(e.norte, 20)
    e.agregar_stock_final(e.sur, 20)
    v_norte = e.crear_venta(cli_norte, e.norte, 200, vendedor=e.user_norte)
    e.crear_pago(v_norte, 50, e.user_norte, metodo_pago="efectivo")

    # S4b: gerente en Sur con cliente preferido Norte -> la venta sale de Sur (no Norte)
    VentaHandler.prepare_ventas_lote(
        gerente_sur.telegram_chat_id,
        gerente_sur,
        {
            "ventas": [
                {
                    "cliente_nombre": cli_norte.nombre,
                    "items": [{"producto_nombre": e.pres_final.nombre, "cantidad": 1}],
                }
            ]
        },
        f"lote en {e.norte.nombre}",
        resolver_almacen,
        buscar_presentacion,
    )
    assert gerente_sur.telegram_context["ventas"][0]["almacen_id"] == e.sur.id

    # S4b: usuario sin almacén no puede heredar almacen_preferido del cliente
    e.send.reset_mock()
    sin_almacen.telegram_context = None
    db.session.commit()
    VentaHandler.prepare_ventas_lote(
        sin_almacen.telegram_chat_id,
        sin_almacen,
        {
            "ventas": [
                {
                    "cliente_nombre": cli_norte.nombre,
                    "items": [{"producto_nombre": e.pres_final.nombre, "cantidad": 1}],
                }
            ]
        },
        "lote",
        resolver_almacen,
        buscar_presentacion,
    )
    assert (sin_almacen.telegram_context or {}).get("action") != "ventas_lote"

    # S2b y S3c: usuario sin almacén no puede cobrar ni depositar
    e.send.reset_mock()
    PagoHandler.prepare_pago(
        sin_almacen.telegram_chat_id,
        sin_almacen,
        {"cliente_nombre": cli_norte.nombre, "monto": 50},
        resolver_almacen,
    )
    assert _mensajes_send(e.send)[-1] == (
        f"❌ {cli_norte.nombre} no tiene deudas pendientes que puedas cobrar.",
        None,
    )
    e.send.reset_mock()
    PagoHandler.prepare_deposito(
        sin_almacen.telegram_chat_id, sin_almacen, {"monto_depositado": 50}
    )
    assert _mensajes_send(e.send)[-1] == ("❌ No hay efectivo pendiente de depósito.", None)

    # S1/S5a/S6: ni gerente_sur ni sin_almacen pueden producir ni comprar insumos en Planta Norte
    ProduccionHandler.prepare_produccion(
        e.admin.telegram_chat_id,
        e.admin,
        {"producciones": [{"producto_nombre": e.pres_final.nombre, "cantidad_a_producir": 1}]},
        "hice 1 saco",
        resolver_almacen,
        buscar_presentacion,
    )
    ctx_prod = deepcopy(e.admin.telegram_context)

    PagoHandler.prepare_compra_insumos(
        e.admin.telegram_chat_id,
        e.admin,
        {"items": [{"producto_nombre": e.pres_insumo.nombre, "cantidad": 5, "monto_compra": 10}]},
        "compré 5 sacos",
        resolver_almacen,
        buscar_presentacion,
    )
    ctx_insumo = deepcopy(e.admin.telegram_context)

    for actor in (gerente_sur, sin_almacen):
        _, msg_p = _ejecutar_y_obtener_mensaje(
            ProduccionHandler.execute_produccion,
            e.edit,
            actor.telegram_chat_id,
            actor,
            deepcopy(ctx_prod),
            41,
        )
        assert msg_p == MSG_SIN_PERMISO
        _, msg_i = _ejecutar_y_obtener_mensaje(
            PagoHandler.execute_compra_insumos,
            e.edit,
            actor.telegram_chat_id,
            actor,
            deepcopy(ctx_insumo),
            42,
        )
        assert msg_i == MSG_SIN_PERMISO


def test_s2b_s2c_mensajes_literales_con_caracteres_html_y_comillas(escenario):
    """S2b/S2c: mensajes literales exactos y escapados con '<', '&' y comillas en el nombre."""
    e = escenario
    cli = e.crear_cliente('Pollería "A & B" <Sur>')
    nombre_esc = f'Pollería &quot;A &amp; B&quot; &lt;Sur&gt; {e.sufijo}'

    # S2b: sin deuda cobrable
    PagoHandler.prepare_pago(
        e.user_norte.telegram_chat_id,
        e.user_norte,
        {"cliente_nombre": cli.nombre, "monto": 100},
        resolver_almacen,
    )
    assert _mensajes_send(e.send)[-1] == (
        f"❌ {nombre_esc} no tiene deudas pendientes que puedas cobrar.",
        None,
    )

    # S2c: monto 500 supera deuda 300
    e.crear_venta(cli, e.norte, 300, vendedor=e.user_norte)
    e.send.reset_mock()
    PagoHandler.prepare_pago(
        e.user_norte.telegram_chat_id,
        e.user_norte,
        {"cliente_nombre": cli.nombre, "monto": 500},
        resolver_almacen,
    )
    assert _mensajes_send(e.send)[-1] == (
        f"❌ El pago de S/ 500.00 supera la deuda de {nombre_esc}: S/ 300.00.",
        None,
    )


def test_s2_s3_reparto_con_centimos_entre_varias_ventas_y_pagos_exacto(escenario):
    """S2a/S2e/S3a/S3d: céntimos exactos entre 4 ventas (una sin fecha) y 2 depósitos parciales."""
    e = escenario
    cli = e.crear_cliente("Cliente Centimos")
    v1 = e.crear_venta(cli, e.norte, Decimal("33.33"), vendedor=e.user_norte, fecha=e.ahora - timedelta(days=3))
    v2 = e.crear_venta(cli, e.norte, Decimal("33.33"), vendedor=e.user_norte, fecha=e.ahora - timedelta(days=2))
    v3 = e.crear_venta(cli, e.norte, Decimal("33.34"), vendedor=e.user_norte, fecha=e.ahora - timedelta(days=1))
    v_sin_fecha = e.crear_venta(
        cli, e.norte, Decimal("50.05"), vendedor=e.user_norte, fecha=None, estado="pedido"
    )

    PagoHandler.prepare_pago(
        e.user_norte.telegram_chat_id,
        e.user_norte,
        {"cliente_nombre": cli.nombre, "monto": "120.05", "metodo_pago": "efectivo"},
        resolver_almacen,
    )
    PagoHandler.execute_pago(
        e.user_norte.telegram_chat_id, e.user_norte, e.user_norte.telegram_context, 41
    )
    db.session.expire_all()

    pagos = Pago.query.filter(
        Pago.venta_id.in_([v1.id, v2.id, v3.id, v_sin_fecha.id])
    ).order_by(Pago.id.asc()).all()
    assert [(p.venta_id, p.monto) for p in pagos] == [
        (v1.id, Decimal("33.33")),
        (v2.id, Decimal("33.33")),
        (v3.id, Decimal("33.34")),
        (v_sin_fecha.id, Decimal("20.05")),
    ]
    assert sum(p.monto for p in pagos) == Decimal("120.05")
    assert db.session.get(Venta, v_sin_fecha.id).saldo_pendiente == Decimal("30.00")

    # Depósito parcial 1 (75.50) y depósito 2 (44.55) sobre los 4 pagos en efectivo
    PagoHandler.prepare_deposito(
        e.user_norte.telegram_chat_id,
        e.user_norte,
        {"monto_depositado": "75.50", "referencia": "OP-1"},
    )
    assert "💵 Efectivo pendiente: S/ 120.05" in _mensajes_send(e.send)[-1][0]
    PagoHandler.execute_deposito(
        e.user_norte.telegram_chat_id, e.user_norte, e.user_norte.telegram_context, 42
    )

    PagoHandler.prepare_deposito(
        e.user_norte.telegram_chat_id,
        e.user_norte,
        {"monto_depositado": "44.55", "referencia": "OP-2"},
    )
    assert "💵 Efectivo pendiente: S/ 44.55" in _mensajes_send(e.send)[-1][0]
    PagoHandler.execute_deposito(
        e.user_norte.telegram_chat_id, e.user_norte, e.user_norte.telegram_context, 43
    )
    db.session.expire_all()

    pagos_final = Pago.query.filter(
        Pago.venta_id.in_([v1.id, v2.id, v3.id, v_sin_fecha.id])
    ).all()
    assert sum(p.monto_depositado for p in pagos_final) == Decimal("120.05")
    assert all(p.monto_depositado == p.monto and p.depositado is True for p in pagos_final)


def test_s4a_lote_fallo_parcial_revierte_cliente_nuevo_y_deja_sesion_sana(escenario):
    """S4a: fallo de stock en la 2ª venta revierte la 1ª venta y su cliente auto-creado."""
    e = escenario
    cli_existente = e.crear_cliente("Cliente Lote Stock")
    inv_sur = e.agregar_stock_final(e.sur, 10)
    nombre_nuevo = f"Cliente Efimero {e.sufijo}"

    e.user_sur.telegram_context = {
        "action": "ventas_lote",
        "fecha": None,
        "ventas": [
            {
                "cliente_id": None,
                "cliente_nombre": nombre_nuevo,
                "cliente_nombre_original": nombre_nuevo,
                "almacen_id": e.sur.id,
                "almacen_nombre": e.sur.nombre,
                "items": [
                    {
                        "presentacion_id": e.pres_final.id,
                        "presentacion_nombre": e.pres_final.nombre,
                        "cantidad": 6.0,
                        "precio_unitario": 40.0,
                    }
                ],
                "total": 240.0,
            },
            {
                "cliente_id": cli_existente.id,
                "cliente_nombre": cli_existente.nombre,
                "cliente_nombre_original": cli_existente.nombre,
                "almacen_id": e.sur.id,
                "almacen_nombre": e.sur.nombre,
                "items": [
                    {
                        "presentacion_id": e.pres_final.id,
                        "presentacion_nombre": e.pres_final.nombre,
                        "cantidad": 6.0,
                        "precio_unitario": 40.0,
                    }
                ],
                "total": 240.0,
            },
        ],
    }
    db.session.commit()

    ventas_antes = Venta.query.count()
    movs_antes = Movimiento.query.count()
    e.edit.reset_mock()

    _callback_confirm(e.user_sur, "ventas_lote", message_id=41)
    db.session.expire_all()

    assert _textos_edit(e.edit)[-1].startswith("❌ <b>Atención:</b> ")
    assert Venta.query.count() == ventas_antes
    assert Movimiento.query.count() == movs_antes
    assert Cliente.query.filter_by(nombre=nombre_nuevo).first() is None
    assert db.session.get(Inventario, inv_sur.id).cantidad == Decimal("10")
    assert db.session.get(Users, e.user_sur.id).telegram_context is None

    # La sesión quedó sana para una venta válida posterior
    e.user_sur.telegram_context = {
        "action": "venta",
        "cliente_id": cli_existente.id,
        "cliente_nombre": cli_existente.nombre,
        "almacen_id": e.sur.id,
        "almacen_nombre": e.sur.nombre,
        "items": [
            {
                "presentacion_id": e.pres_final.id,
                "producto_id": e.pres_final.id,
                "producto_nombre": e.pres_final.nombre,
                "cantidad": 2,
                "precio_unitario": 40.0,
                "subtotal": 80.0,
            }
        ],
        "pagos": [],
        "gasto_asociado": None,
        "total": 80.0,
        "estado": "completado",
        "fecha": None,
    }
    db.session.commit()
    _callback_confirm(e.user_sur, "venta", message_id=42)
    db.session.expire_all()
    assert Venta.query.count() == ventas_antes + 1
    assert db.session.get(Inventario, inv_sur.id).cantidad == Decimal("8")


def test_s6_compra_insumos_planta_bloquea_inventario_y_doble_click_no_duplica(
    escenario, monkeypatch
):
    """S6: usuario de Planta puede comprar insumos, bloquea la fila con FOR UPDATE y el 2º click no duplica."""
    e = escenario
    PagoHandler.prepare_compra_insumos(
        e.user_norte.telegram_chat_id,
        e.user_norte,
        {
            "items": [
                {
                    "producto_nombre": e.pres_insumo.nombre,
                    "cantidad": 30,
                    "monto_compra": 75,
                }
            ]
        },
        "compré 30 sacos vacíos",
        resolver_almacen,
        buscar_presentacion,
    )

    with_for_update_calls = []
    orig_with_for_update = Query.with_for_update

    def spy_with_for_update(self, *args, **kwargs):
        with_for_update_calls.append(self.column_descriptions)
        return orig_with_for_update(self, *args, **kwargs)

    monkeypatch.setattr(Query, "with_for_update", spy_with_for_update)
    e.edit.reset_mock()

    _callback_confirm(e.user_norte, "compra_insumos", message_id=41)
    # Repetir el click tras completar no debe sumar otra vez
    _callback_confirm(e.user_norte, "compra_insumos", message_id=41)
    db.session.expire_all()

    assert any(
        any(desc.get("entity") is Inventario for desc in cols)
        for cols in with_for_update_calls
    )
    assert db.session.get(Inventario, e.inv_insumo_planta.id).cantidad == Decimal("80")
    gastos = Gasto.query.filter_by(almacen_id=e.norte.id, categoria="insumos").all()
    assert len(gastos) == 1
    assert gastos[0].monto == Decimal("75.00")
    assert gastos[0].usuario_id == e.user_norte.id
    assert "expiró o ya fue procesada" in _textos_edit(e.edit)[-1]
