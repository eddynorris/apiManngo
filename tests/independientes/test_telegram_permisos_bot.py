"""Tests independientes del contrato de permisos del bot de Telegram (S1–S7)."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import count
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from werkzeug.exceptions import Forbidden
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
from services.pago_service import PagoValidationError
from services.telegram_service import telegram_service
from telegram.handlers.pago import PagoHandler
from telegram.handlers.produccion import ProduccionHandler
from telegram.handlers.venta import VentaHandler
from telegram.resolvers import buscar_presentacion, resolver_almacen
from telegram.router import TelegramRouter, format_user_friendly_error
from telegram.state_machine import StateMachine

MSG_SIN_PERMISO = "⛔ <b>Sin permiso:</b> no puedes operar en ese almacén."
MSG_DEUDA_CAMBIO = "❌ <b>Atención:</b> La deuda del cliente cambió. Vuelve a dictar el pago."
MSG_EFECTIVO_CAMBIO = (
    "❌ <b>Atención:</b> El efectivo pendiente cambió. Vuelve a dictar el depósito."
)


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
            "id": f"cb-perm-{action}",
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
    sufijo = f"x{uuid4().hex[:8]}"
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
        telegram_chat_id=720002,
    )
    user_sur = Users(
        username=f"usr_sur_{sufijo}",
        password=pwd,
        rol="usuario",
        almacen_id=sur.id,
        telegram_chat_id=720003,
    )
    admin.telegram_chat_id = 720001
    admin.telegram_context = None
    admin.almacen_id = None
    db.session.add_all([user_norte, user_sur])
    db.session.flush()

    producto = Producto(nombre=f"Carbón Perm {sufijo}", precio_compra=Decimal("5.00"))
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

    def crear_cliente(nombre, almacen_preferido=None):
        cli = Cliente(
            nombre=f"{nombre} {sufijo}",
            almacen_preferido_id=almacen_preferido.id if almacen_preferido else None,
        )
        db.session.add(cli)
        db.session.commit()
        clientes_creados.append(cli.id)
        return cli

    def crear_usuario_extra(prefijo, *, rol, almacen=None, chat_id=720099):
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

    def crear_venta(
        cliente,
        almacen,
        total,
        *,
        vendedor=None,
        fecha=None,
        estado_pago="pendiente",
        tipo_pago="credito",
    ):
        v = Venta(
            cliente_id=cliente.id,
            almacen_id=almacen.id,
            vendedor_id=(vendedor or admin).id,
            total=Decimal(str(total)),
            tipo_pago=tipo_pago,
            estado_pago=estado_pago,
            estado="completado",
            fecha=fecha or ahora,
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
        depositado=False,
        monto_depositado=None,
        fecha_deposito=None,
    ):
        p = Pago(
            venta_id=venta.id,
            usuario_id=usuario.id,
            monto=Decimal(str(monto)),
            metodo_pago=metodo_pago,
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

    def agregar_stock_final(almacen, cantidad, lote=None):
        inv = Inventario(
            presentacion_id=pres_final.id,
            almacen_id=almacen.id,
            lote_id=(lote or lote_a).id,
            cantidad=Decimal(str(cantidad)),
        )
        db.session.add(inv)
        db.session.commit()
        return inv

    ids_msg = count(901)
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
    pres_ids = [pres_mp.id, pres_insumo.id, pres_final.id]
    lote_ids = [lote_b.id, lote_a.id]
    receta_id = receta.id
    producto_id = producto.id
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
            crear_venta=crear_venta,
            crear_pago=crear_pago,
            agregar_stock_final=agregar_stock_final,
        )
    finally:
        db.session.rollback()
        all_user_ids = user_ids_base + usuarios_extra
        adm = db.session.get(Users, admin_id)
        adm.telegram_chat_id, adm.telegram_context, adm.almacen_id = admin_orig

        venta_filter = Venta.almacen_id.in_(almacen_ids) | Venta.vendedor_id.in_(all_user_ids)
        if clientes_creados:
            venta_filter = venta_filter | Venta.cliente_id.in_(clientes_creados)
        venta_ids = [v.id for v in Venta.query.filter(venta_filter).all()]

        mov_filter = (
            Movimiento.presentacion_id.in_(pres_ids)
            | Movimiento.lote_id.in_(lote_ids)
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
            Inventario.almacen_id.in_(almacen_ids) | Inventario.presentacion_id.in_(pres_ids)
        ).delete(synchronize_session=False)
        ComponenteReceta.query.filter_by(receta_id=receta_id).delete(synchronize_session=False)
        Receta.query.filter_by(id=receta_id).delete(synchronize_session=False)
        Lote.query.filter(Lote.id.in_(lote_ids)).delete(synchronize_session=False)
        PresentacionProducto.query.filter(PresentacionProducto.id.in_(pres_ids)).delete(
            synchronize_session=False
        )
        Producto.query.filter_by(id=producto_id).delete(synchronize_session=False)
        if clientes_creados:
            Cliente.query.filter(Cliente.id.in_(clientes_creados)).delete(
                synchronize_session=False
            )
        Users.query.filter(Users.id.in_(all_user_ids)).delete(synchronize_session=False)
        Almacen.query.filter(Almacen.id.in_(almacen_ids)).delete(synchronize_session=False)
        db.session.commit()


# ---------------------------------------------------------------------------
# S1: Quién confirma, responde
# ---------------------------------------------------------------------------


def test_s1_format_user_friendly_error_forbidden_y_pago_validation():
    """S1: Forbidden devuelve el mensaje literal de S1 y PagoValidationError devuelve Atención."""
    assert (
        format_user_friendly_error(Forbidden("No tiene permiso para operar en este almacén"))
        == MSG_SIN_PERMISO
    )
    assert (
        format_user_friendly_error(PagoValidationError("La deuda del cliente cambió."))
        == "❌ <b>Atención:</b> La deuda del cliente cambió."
    )


@pytest.mark.parametrize(
    "operacion",
    ["venta", "ventas_lote", "produccion", "compra_insumos", "pago", "deposito"],
)
def test_s1_confirmar_sin_permiso_no_guarda_nada(escenario, operacion):
    """S1: confirmar cada operación sin permiso en el almacén no persiste nada."""
    e = escenario
    cli = e.crear_cliente("Cliente S1")
    e.agregar_stock_final(e.norte, 20)
    e.agregar_stock_final(e.sur, 20)
    venta_sur = e.crear_venta(cli, e.sur, 200, vendedor=e.user_sur, fecha=e.ahora - timedelta(days=2))
    pago_sur = e.crear_pago(venta_sur, 80, e.user_sur, metodo_pago="efectivo", fecha=e.ahora - timedelta(days=1))

    if operacion == "venta":
        actor = e.user_sur
        actor.telegram_context = {
            "action": "venta",
            "cliente_id": cli.id,
            "cliente_nombre": cli.nombre,
            "almacen_id": e.norte.id,
            "almacen_nombre": e.norte.nombre,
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
    elif operacion == "ventas_lote":
        actor = e.user_sur
        actor.telegram_context = {
            "action": "ventas_lote",
            "fecha": None,
            "ventas": [
                {
                    "cliente_id": cli.id,
                    "cliente_nombre": cli.nombre,
                    "cliente_nombre_original": cli.nombre,
                    "almacen_id": e.norte.id,
                    "almacen_nombre": e.norte.nombre,
                    "items": [
                        {
                            "presentacion_id": e.pres_final.id,
                            "presentacion_nombre": e.pres_final.nombre,
                            "cantidad": 2.0,
                            "precio_unitario": 40.0,
                        }
                    ],
                    "total": 80.0,
                }
            ],
        }
    elif operacion == "produccion":
        ProduccionHandler.prepare_produccion(
            e.admin.telegram_chat_id,
            e.admin,
            {"producciones": [{"producto_nombre": e.pres_final.nombre, "cantidad_a_producir": 2}]},
            "hice 2 sacos",
            resolver_almacen,
            buscar_presentacion,
        )
        actor = e.user_sur
        actor.telegram_context = deepcopy(e.admin.telegram_context)
    elif operacion == "compra_insumos":
        PagoHandler.prepare_compra_insumos(
            e.admin.telegram_chat_id,
            e.admin,
            {"items": [{"producto_nombre": e.pres_insumo.nombre, "cantidad": 10, "monto_compra": 50}]},
            "compré 10 sacos vacíos",
            resolver_almacen,
            buscar_presentacion,
        )
        actor = e.user_sur
        actor.telegram_context = deepcopy(e.admin.telegram_context)
    elif operacion == "pago":
        actor = e.user_norte
        actor.telegram_context = {
            "action": "pago",
            "cliente_id": cli.id,
            "cliente_nombre": cli.nombre,
            "monto": 50.0,
            "metodo_pago": "efectivo",
            "referencia": None,
            "saldo_pendiente": 120.0,
            "fecha": None,
        }
    else:
        actor = e.user_norte
        actor.telegram_context = {
            "action": "deposito",
            "monto_depositado": 50.0,
            "referencia": "OP-S1",
        }

    db.session.commit()
    ventas_antes = Venta.query.count()
    pagos_antes = Pago.query.count()
    gastos_antes = Gasto.query.count()
    movs_antes = Movimiento.query.count()
    e.edit.reset_mock()

    _callback_confirm(actor, operacion, message_id=41)
    db.session.expire_all()

    ultimo_msg = _textos_edit(e.edit)[-1]
    if operacion in ("venta", "ventas_lote", "produccion", "compra_insumos"):
        assert ultimo_msg == MSG_SIN_PERMISO
    elif operacion == "pago":
        assert ultimo_msg in (MSG_SIN_PERMISO, MSG_DEUDA_CAMBIO)
    else:
        assert ultimo_msg in (MSG_SIN_PERMISO, MSG_EFECTIVO_CAMBIO)

    assert Venta.query.count() == ventas_antes
    assert Pago.query.count() == pagos_antes
    assert Gasto.query.count() == gastos_antes
    assert Movimiento.query.count() == movs_antes
    assert db.session.get(Lote, e.lote_a.id).cantidad_disponible_kg == Decimal("60.00")
    assert db.session.get(Lote, e.lote_b.id).cantidad_disponible_kg == Decimal("70.00")
    assert db.session.get(Inventario, e.inv_insumo_planta.id).cantidad == Decimal("50")
    p_sur_actual = db.session.get(Pago, pago_sur.id)
    assert p_sur_actual.depositado is False
    assert p_sur_actual.monto_depositado is None


def test_s1_autoriza_con_usuario_vigente_en_bd_al_confirmar(escenario):
    """S1: si el rol del usuario cambió en BD entre tarjeta y confirmación, se rechaza."""
    e = escenario
    cli = e.crear_cliente("Cliente Revocado")
    e.agregar_stock_final(e.norte, 15)
    actor = e.crear_usuario_extra("revocado", rol="admin", almacen=None, chat_id=720004)

    VentaHandler.prepare_venta(
        actor.telegram_chat_id,
        actor,
        {
            "cliente_nombre": cli.nombre,
            "items": [{"producto_nombre": e.pres_final.nombre, "cantidad": 2}],
            "condicion_pago": "credito",
        },
        f"venta en {e.norte.nombre}",
        resolver_almacen,
        buscar_presentacion,
    )
    msg_id = StateMachine.get_context(actor).message_id

    actor.rol = "usuario"
    actor.almacen_id = e.sur.id
    db.session.commit()

    ventas_antes = Venta.query.count()
    e.edit.reset_mock()
    _callback_confirm(actor, "venta", message_id=msg_id)
    db.session.expire_all()

    assert _textos_edit(e.edit)[-1] == MSG_SIN_PERMISO
    assert Venta.query.count() == ventas_antes
    inv_norte = Inventario.query.filter_by(
        almacen_id=e.norte.id, presentacion_id=e.pres_final.id
    ).one()
    assert inv_norte.cantidad == Decimal("15")


# ---------------------------------------------------------------------------
# S2: Pago de cliente
# ---------------------------------------------------------------------------


def test_s2a_pago_usuario_solo_ve_y_cobra_su_almacen_fifo(escenario):
    """S2a: usuario de Norte ve solo deuda de Norte y reparte FIFO solo sobre ventas de Norte."""
    e = escenario
    cli = e.crear_cliente("Cliente Mixto")
    v_sur = e.crear_venta(cli, e.sur, 200, vendedor=e.user_sur, fecha=e.ahora - timedelta(days=5))
    v_norte_1 = e.crear_venta(
        cli, e.norte, 120, vendedor=e.user_norte, fecha=e.ahora - timedelta(days=3)
    )
    v_norte_2 = e.crear_venta(
        cli, e.norte, 180, vendedor=e.user_norte, fecha=e.ahora - timedelta(days=1)
    )

    PagoHandler.prepare_pago(
        e.user_norte.telegram_chat_id,
        e.user_norte,
        {"cliente_nombre": cli.nombre, "monto": 150, "metodo_pago": "yape_plin"},
        resolver_almacen,
    )

    enviados = _mensajes_send(e.send)
    assert len(enviados) == 1
    tarjeta_txt, markup = enviados[0]
    assert markup is not None
    assert "300.00" in tarjeta_txt
    assert "500.00" not in tarjeta_txt
    assert e.user_norte.telegram_context["action"] == "pago"

    PagoHandler.execute_pago(
        e.user_norte.telegram_chat_id, e.user_norte, e.user_norte.telegram_context, 41
    )
    db.session.expire_all()

    assert Pago.query.filter_by(venta_id=v_sur.id).count() == 0
    assert db.session.get(Venta, v_sur.id).saldo_pendiente == Decimal("200.00")

    pagos_n1 = Pago.query.filter_by(venta_id=v_norte_1.id).all()
    pagos_n2 = Pago.query.filter_by(venta_id=v_norte_2.id).all()
    assert [p.monto for p in pagos_n1] == [Decimal("120.00")]
    assert [p.monto for p in pagos_n2] == [Decimal("30.00")]
    assert db.session.get(Venta, v_norte_1.id).estado_pago == "pagado"
    assert db.session.get(Venta, v_norte_2.id).estado_pago == "parcial"
    assert db.session.get(Venta, v_norte_2.id).saldo_pendiente == Decimal("150.00")


def test_s2a_pago_admin_ve_y_cobra_todos_los_almacenes_fifo(escenario):
    """S2a: admin ve la deuda combinada y reparte de la venta más antigua a la más nueva."""
    e = escenario
    cli = e.crear_cliente("Cliente Admin Mixto")
    v_sur = e.crear_venta(cli, e.sur, 200, vendedor=e.user_sur, fecha=e.ahora - timedelta(days=4))
    v_norte = e.crear_venta(
        cli, e.norte, 300, vendedor=e.user_norte, fecha=e.ahora - timedelta(days=1)
    )

    PagoHandler.prepare_pago(
        e.admin.telegram_chat_id,
        e.admin,
        {"cliente_nombre": cli.nombre, "monto": 350, "metodo_pago": "efectivo"},
        resolver_almacen,
    )
    tarjeta_txt, markup = _mensajes_send(e.send)[0]
    assert markup is not None
    assert "500.00" in tarjeta_txt

    PagoHandler.execute_pago(e.admin.telegram_chat_id, e.admin, e.admin.telegram_context, 42)
    db.session.expire_all()

    assert [p.monto for p in Pago.query.filter_by(venta_id=v_sur.id).all()] == [Decimal("200.00")]
    assert [p.monto for p in Pago.query.filter_by(venta_id=v_norte.id).all()] == [Decimal("150.00")]
    assert db.session.get(Venta, v_sur.id).estado_pago == "pagado"
    assert db.session.get(Venta, v_norte.id).estado_pago == "parcial"


@pytest.mark.parametrize("actor_key", ["user_norte", "admin"])
def test_s2b_sin_deuda_cobrable_rechaza_sin_tarjeta(escenario, actor_key):
    """S2b: sin ventas cobrables por el usuario, responde mensaje exacto y no guarda tarjeta."""
    e = escenario
    cli = e.crear_cliente("Cliente Solo Sur")
    if actor_key == "user_norte":
        e.crear_venta(cli, e.sur, 200, vendedor=e.user_sur, fecha=e.ahora - timedelta(days=1))
        actor = e.user_norte
    else:
        e.crear_venta(
            cli, e.norte, 100, vendedor=e.admin, estado_pago="pagado", tipo_pago="contado"
        )
        actor = e.admin

    actor.telegram_context = None
    db.session.commit()

    PagoHandler.prepare_pago(
        actor.telegram_chat_id,
        actor,
        {"cliente_nombre": cli.nombre, "monto": 100, "metodo_pago": "efectivo"},
        resolver_almacen,
    )

    enviados = _mensajes_send(e.send)
    assert len(enviados) == 1
    texto, markup = enviados[0]
    assert texto == f"❌ {cli.nombre} no tiene deudas pendientes que puedas cobrar."
    assert markup is None
    assert (actor.telegram_context or {}).get("action") != "pago"


@pytest.mark.parametrize("actor_key", ["user_norte", "admin"])
def test_s2c_monto_supera_deuda_cobrable_rechaza_sin_tarjeta(escenario, actor_key):
    """S2c: ejemplo literal 300/500 rechaza con mensaje exacto y sin tarjeta."""
    e = escenario
    cli = e.crear_cliente("Cliente 300")
    e.crear_venta(cli, e.norte, 300, vendedor=e.user_norte, fecha=e.ahora - timedelta(days=2))
    if actor_key == "user_norte":
        # Deuda adicional en Sur que el usuario de Norte no puede cobrar
        e.crear_venta(cli, e.sur, 400, vendedor=e.user_sur, fecha=e.ahora - timedelta(days=3))
        actor = e.user_norte
    else:
        actor = e.admin

    actor.telegram_context = None
    db.session.commit()

    PagoHandler.prepare_pago(
        actor.telegram_chat_id,
        actor,
        {"cliente_nombre": cli.nombre, "monto": 500, "metodo_pago": "efectivo"},
        resolver_almacen,
    )

    enviados = _mensajes_send(e.send)
    assert len(enviados) == 1
    texto, markup = enviados[0]
    assert texto == f"❌ El pago de S/ 500.00 supera la deuda de {cli.nombre}: S/ 300.00."
    assert markup is None
    assert (actor.telegram_context or {}).get("action") != "pago"


def test_s2d_deuda_baja_antes_de_confirmar_no_guarda_nada(escenario):
    """S2d: si la deuda baja tras preparar la tarjeta y el monto ya no cabe, no guarda nada."""
    e = escenario
    cli = e.crear_cliente("Cliente Cambio Deuda")
    v1 = e.crear_venta(cli, e.norte, 150, vendedor=e.user_norte, fecha=e.ahora - timedelta(days=3))
    v2 = e.crear_venta(cli, e.norte, 150, vendedor=e.user_norte, fecha=e.ahora - timedelta(days=1))

    PagoHandler.prepare_pago(
        e.user_norte.telegram_chat_id,
        e.user_norte,
        {"cliente_nombre": cli.nombre, "monto": 250, "metodo_pago": "efectivo"},
        resolver_almacen,
    )
    ctx = deepcopy(e.user_norte.telegram_context)

    # Otro pago reduce la deuda total de 300 a 200 antes de confirmar
    e.crear_pago(v1, 100, e.user_norte, metodo_pago="yape_plin", fecha=e.ahora)
    pagos_antes = Pago.query.filter(Pago.venta_id.in_([v1.id, v2.id])).count()

    _, mensaje = _ejecutar_y_obtener_mensaje(
        PagoHandler.execute_pago, e.edit, e.user_norte.telegram_chat_id, e.user_norte, ctx, 41
    )
    db.session.expire_all()

    assert mensaje == MSG_DEUDA_CAMBIO
    assert "¡Pago registrado con éxito!" not in mensaje
    assert Pago.query.filter(Pago.venta_id.in_([v1.id, v2.id])).count() == pagos_antes
    assert db.session.get(Venta, v1.id).saldo_pendiente == Decimal("50.00")
    assert db.session.get(Venta, v2.id).saldo_pendiente == Decimal("150.00")


def test_s2e_pago_feliz_suma_monto_exacto_y_muestra_exito(escenario):
    """S2e: en el caso feliz los pagos guardados suman el monto dictado y sale el mensaje de éxito."""
    e = escenario
    cli = e.crear_cliente("Cliente Feliz")
    v1 = e.crear_venta(cli, e.norte, 100, vendedor=e.user_norte, fecha=e.ahora - timedelta(days=2))
    v2 = e.crear_venta(cli, e.norte, 200, vendedor=e.user_norte, fecha=e.ahora - timedelta(days=1))

    PagoHandler.prepare_pago(
        e.user_norte.telegram_chat_id,
        e.user_norte,
        {"cliente_nombre": cli.nombre, "monto": 250, "metodo_pago": "yape_plin"},
        resolver_almacen,
    )
    PagoHandler.execute_pago(
        e.user_norte.telegram_chat_id, e.user_norte, e.user_norte.telegram_context, 41
    )
    db.session.expire_all()

    pagos = Pago.query.filter(Pago.venta_id.in_([v1.id, v2.id])).all()
    assert sum(p.monto for p in pagos) == Decimal("250.00")
    assert "¡Pago registrado con éxito!" in _textos_edit(e.edit)[-1]


# ---------------------------------------------------------------------------
# S3: Depósito en banco
# ---------------------------------------------------------------------------


def test_s3a_s3b_deposito_usuario_filtra_propios_en_su_almacen_fifo_y_muestra_pendiente(escenario):
    """S3a y S3b: usuario de Norte solo liquida sus pagos en efectivo de Norte (FIFO) y ve el total."""
    e = escenario
    cli = e.crear_cliente("Cliente Dep Norte")
    v_norte = e.crear_venta(cli, e.norte, 1000, vendedor=e.user_norte, fecha=e.ahora - timedelta(days=6))
    v_sur = e.crear_venta(cli, e.sur, 1000, vendedor=e.user_sur, fecha=e.ahora - timedelta(days=6))

    # Pagos NO operables por user_norte (más antiguos para detectar fuga de filtro)
    p_norte_otro = e.crear_pago(
        v_norte, 200, e.admin, metodo_pago="efectivo", fecha=e.ahora - timedelta(days=5)
    )
    p_sur_propio = e.crear_pago(
        v_sur, 300, e.user_norte, metodo_pago="efectivo", fecha=e.ahora - timedelta(days=5)
    )
    p_sur_otro = e.crear_pago(
        v_sur, 400, e.user_sur, metodo_pago="efectivo", fecha=e.ahora - timedelta(days=5)
    )
    p_yape = e.crear_pago(
        v_norte, 500, e.user_norte, metodo_pago="yape_plin", fecha=e.ahora - timedelta(days=5)
    )

    # Pagos SÍ operables por user_norte: 100 + 150 = 250
    p_ok_1 = e.crear_pago(
        v_norte, 100, e.user_norte, metodo_pago="efectivo", fecha=e.ahora - timedelta(days=3)
    )
    p_ok_2 = e.crear_pago(
        v_norte, 150, e.user_norte, metodo_pago="efectivo", fecha=e.ahora - timedelta(days=1)
    )

    PagoHandler.prepare_deposito(
        e.user_norte.telegram_chat_id,
        e.user_norte,
        {"monto_depositado": 180, "referencia": "OP-180"},
    )
    tarjeta_txt, markup = _mensajes_send(e.send)[0]
    assert markup is not None
    assert any(
        linea.strip() == "💵 Efectivo pendiente: S/ 250.00"
        for linea in tarjeta_txt.splitlines()
    )

    PagoHandler.execute_deposito(
        e.user_norte.telegram_chat_id, e.user_norte, e.user_norte.telegram_context, 41
    )
    db.session.expire_all()

    assert db.session.get(Pago, p_ok_1.id).monto_depositado == Decimal("100.00")
    assert db.session.get(Pago, p_ok_1.id).depositado is True
    assert db.session.get(Pago, p_ok_2.id).monto_depositado == Decimal("80.00")
    assert db.session.get(Pago, p_ok_2.id).depositado is True

    for pago_ajeno in (p_norte_otro, p_sur_propio, p_sur_otro, p_yape):
        actual = db.session.get(Pago, pago_ajeno.id)
        assert actual.depositado is False
        assert actual.monto_depositado is None


def test_s3a_s3b_deposito_admin_liquida_todos_fifo_y_muestra_pendiente(escenario):
    """S3a y S3b: admin ve y liquida todos los pagos en efectivo del más antiguo al más nuevo."""
    e = escenario
    cli = e.crear_cliente("Cliente Dep Admin")
    v_sur = e.crear_venta(cli, e.sur, 500, vendedor=e.user_sur, fecha=e.ahora - timedelta(days=4))
    v_norte = e.crear_venta(
        cli, e.norte, 500, vendedor=e.user_norte, fecha=e.ahora - timedelta(days=4)
    )

    p_sur = e.crear_pago(
        v_sur, 100, e.user_sur, metodo_pago="efectivo", fecha=e.ahora - timedelta(days=3)
    )
    p_norte = e.crear_pago(
        v_norte, 200, e.user_norte, metodo_pago="efectivo", fecha=e.ahora - timedelta(days=1)
    )

    PagoHandler.prepare_deposito(
        e.admin.telegram_chat_id, e.admin, {"monto_depositado": 250, "referencia": "OP-ADM"}
    )
    tarjeta_txt, markup = _mensajes_send(e.send)[0]
    assert markup is not None
    assert any(
        linea.strip() == "💵 Efectivo pendiente: S/ 300.00"
        for linea in tarjeta_txt.splitlines()
    )

    PagoHandler.execute_deposito(e.admin.telegram_chat_id, e.admin, e.admin.telegram_context, 42)
    db.session.expire_all()

    assert db.session.get(Pago, p_sur.id).monto_depositado == Decimal("100.00")
    assert db.session.get(Pago, p_sur.id).depositado is True
    assert db.session.get(Pago, p_norte.id).monto_depositado == Decimal("150.00")
    assert db.session.get(Pago, p_norte.id).depositado is True


@pytest.mark.parametrize("actor_key", ["user_norte", "admin"])
def test_s3c_sin_efectivo_pendiente_rechaza_sin_tarjeta(escenario, actor_key):
    """S3c: sin efectivo pendiente operable, responde mensaje exacto y no guarda tarjeta."""
    e = escenario
    cli = e.crear_cliente("Cliente Sin Efectivo")
    if actor_key == "user_norte":
        v_sur = e.crear_venta(cli, e.sur, 200, vendedor=e.user_sur)
        e.crear_pago(v_sur, 100, e.user_sur, metodo_pago="efectivo")
        actor = e.user_norte
    else:
        v_norte = e.crear_venta(cli, e.norte, 200, vendedor=e.admin)
        e.crear_pago(
            v_norte,
            100,
            e.admin,
            metodo_pago="efectivo",
            depositado=True,
            monto_depositado=100,
            fecha_deposito=e.ahora,
        )
        actor = e.admin

    actor.telegram_context = None
    db.session.commit()

    PagoHandler.prepare_deposito(
        actor.telegram_chat_id, actor, {"monto_depositado": 50, "referencia": "OP-0"}
    )

    enviados = _mensajes_send(e.send)
    assert len(enviados) == 1
    texto, markup = enviados[0]
    assert texto == "❌ No hay efectivo pendiente de depósito."
    assert markup is None
    assert (actor.telegram_context or {}).get("action") != "deposito"


@pytest.mark.parametrize("actor_key", ["user_norte", "admin"])
def test_s3c_deposito_supera_pendiente_rechaza_sin_tarjeta(escenario, actor_key):
    """S3c: ejemplo literal 800/1000 rechaza con mensaje exacto y sin tarjeta."""
    e = escenario
    cli = e.crear_cliente("Cliente Dep 800")
    v_norte = e.crear_venta(cli, e.norte, 1000, vendedor=e.user_norte)
    e.crear_pago(v_norte, 800, e.user_norte, metodo_pago="efectivo")

    if actor_key == "user_norte":
        v_sur = e.crear_venta(cli, e.sur, 600, vendedor=e.user_sur)
        e.crear_pago(v_sur, 500, e.user_sur, metodo_pago="efectivo")
        actor = e.user_norte
    else:
        actor = e.admin

    actor.telegram_context = None
    db.session.commit()

    PagoHandler.prepare_deposito(
        actor.telegram_chat_id, actor, {"monto_depositado": 1000, "referencia": "OP-1000"}
    )

    enviados = _mensajes_send(e.send)
    assert len(enviados) == 1
    texto, markup = enviados[0]
    assert texto == "❌ El depósito de S/ 1000.00 supera el efectivo pendiente: S/ 800.00."
    assert markup is None
    assert (actor.telegram_context or {}).get("action") != "deposito"


def test_s3d_deposito_parcial_y_segundo_deposito_completa(escenario):
    """S3d: ejemplo literal 80 -> depósito 50 (quedan 30) -> segundo depósito 30 (total 80)."""
    e = escenario
    cli = e.crear_cliente("Cliente Parcial 80")
    v = e.crear_venta(cli, e.norte, 100, vendedor=e.user_norte)
    pago = e.crear_pago(v, 80, e.user_norte, metodo_pago="efectivo")

    # Primer depósito de 50
    PagoHandler.prepare_deposito(
        e.user_norte.telegram_chat_id,
        e.user_norte,
        {"monto_depositado": 50, "referencia": "OP-1"},
    )
    assert "💵 Efectivo pendiente: S/ 80.00" in _mensajes_send(e.send)[-1][0]
    PagoHandler.execute_deposito(
        e.user_norte.telegram_chat_id, e.user_norte, e.user_norte.telegram_context, 41
    )
    db.session.expire_all()

    pago_tras_1 = db.session.get(Pago, pago.id)
    assert pago_tras_1.monto_depositado == Decimal("50.00")
    assert pago_tras_1.depositado is True

    # Segundo depósito de 30
    e.send.reset_mock()
    PagoHandler.prepare_deposito(
        e.user_norte.telegram_chat_id,
        e.user_norte,
        {"monto_depositado": 30, "referencia": "OP-2"},
    )
    tarjeta_2, markup_2 = _mensajes_send(e.send)[0]
    assert markup_2 is not None
    assert "💵 Efectivo pendiente: S/ 30.00" in tarjeta_2

    PagoHandler.execute_deposito(
        e.user_norte.telegram_chat_id, e.user_norte, e.user_norte.telegram_context, 42
    )
    db.session.expire_all()

    pago_tras_2 = db.session.get(Pago, pago.id)
    assert pago_tras_2.monto_depositado == Decimal("80.00")
    assert pago_tras_2.depositado is True

    # Ya no queda efectivo pendiente
    e.send.reset_mock()
    PagoHandler.prepare_deposito(
        e.user_norte.telegram_chat_id,
        e.user_norte,
        {"monto_depositado": 10, "referencia": "OP-3"},
    )
    assert _mensajes_send(e.send)[0] == ("❌ No hay efectivo pendiente de depósito.", None)


def test_s3e_efectivo_pendiente_cambia_antes_de_confirmar_no_guarda_nada(escenario):
    """S3e: si el pendiente baja tras preparar la tarjeta y no cubre el depósito, no cambia nada."""
    e = escenario
    cli = e.crear_cliente("Cliente Cambio Dep")
    v = e.crear_venta(cli, e.norte, 500, vendedor=e.user_norte)
    p1 = e.crear_pago(
        v, 100, e.user_norte, metodo_pago="efectivo", fecha=e.ahora - timedelta(days=2)
    )
    p2 = e.crear_pago(
        v, 200, e.user_norte, metodo_pago="efectivo", fecha=e.ahora - timedelta(days=1)
    )

    PagoHandler.prepare_deposito(
        e.user_norte.telegram_chat_id,
        e.user_norte,
        {"monto_depositado": 250, "referencia": "OP-250"},
    )
    ctx = deepcopy(e.user_norte.telegram_context)

    # p1 se deposita antes de confirmar -> quedan solo 200 (< 250)
    p1.depositado = True
    p1.monto_depositado = Decimal("100.00")
    p1.fecha_deposito = e.ahora
    db.session.commit()

    _, mensaje = _ejecutar_y_obtener_mensaje(
        PagoHandler.execute_deposito, e.edit, e.user_norte.telegram_chat_id, e.user_norte, ctx, 41
    )
    db.session.expire_all()

    assert mensaje == MSG_EFECTIVO_CAMBIO
    assert "¡Depósito registrado con éxito!" not in mensaje
    p2_actual = db.session.get(Pago, p2.id)
    assert p2_actual.depositado is False
    assert p2_actual.monto_depositado is None
    assert p2_actual.fecha_deposito is None


# ---------------------------------------------------------------------------
# S4: Ventas
# ---------------------------------------------------------------------------


def test_s4a_execute_venta_sin_permiso_rechaza_y_admin_crea(escenario):
    """S4a: execute_venta en otro almacén falla con Forbidden/S1 sin guardar; admin sí la crea."""
    e = escenario
    cli = e.crear_cliente("Cliente Venta S4")
    inv_norte = e.agregar_stock_final(e.norte, 20)

    ctx = {
        "action": "venta",
        "cliente_id": cli.id,
        "cliente_nombre": cli.nombre,
        "almacen_id": e.norte.id,
        "almacen_nombre": e.norte.nombre,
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

    ventas_antes = Venta.query.count()
    movs_antes = Movimiento.query.count()
    exc, mensaje = _ejecutar_y_obtener_mensaje(
        VentaHandler.execute_venta, e.edit, e.user_sur.telegram_chat_id, e.user_sur, ctx, 41
    )
    db.session.expire_all()

    assert isinstance(exc, Forbidden)
    assert mensaje == MSG_SIN_PERMISO
    assert Venta.query.count() == ventas_antes
    assert Movimiento.query.count() == movs_antes
    assert db.session.get(Inventario, inv_norte.id).cantidad == Decimal("20")

    # Con admin sí se crea
    VentaHandler.execute_venta(e.admin.telegram_chat_id, e.admin, ctx, 42)
    db.session.expire_all()

    assert Venta.query.count() == ventas_antes + 1
    assert db.session.get(Inventario, inv_norte.id).cantidad == Decimal("18")


def test_s4a_execute_ventas_lote_todo_o_nada_y_admin_crea(escenario):
    """S4a: lote con una venta permitida y otra prohibida no guarda ninguna; admin crea ambas."""
    e = escenario
    cli1 = e.crear_cliente("Cliente Lote 1")
    cli2 = e.crear_cliente("Cliente Lote 2")
    inv_sur = e.agregar_stock_final(e.sur, 20)
    inv_norte = e.agregar_stock_final(e.norte, 20)

    ctx = {
        "action": "ventas_lote",
        "fecha": None,
        "ventas": [
            {
                "cliente_id": cli1.id,
                "cliente_nombre": cli1.nombre,
                "cliente_nombre_original": cli1.nombre,
                "almacen_id": e.sur.id,
                "almacen_nombre": e.sur.nombre,
                "items": [
                    {
                        "presentacion_id": e.pres_final.id,
                        "presentacion_nombre": e.pres_final.nombre,
                        "cantidad": 3.0,
                        "precio_unitario": 40.0,
                    }
                ],
                "total": 120.0,
            },
            {
                "cliente_id": cli2.id,
                "cliente_nombre": cli2.nombre,
                "cliente_nombre_original": cli2.nombre,
                "almacen_id": e.norte.id,
                "almacen_nombre": e.norte.nombre,
                "items": [
                    {
                        "presentacion_id": e.pres_final.id,
                        "presentacion_nombre": e.pres_final.nombre,
                        "cantidad": 2.0,
                        "precio_unitario": 40.0,
                    }
                ],
                "total": 80.0,
            },
        ],
    }

    ventas_antes = Venta.query.count()
    movs_antes = Movimiento.query.count()
    exc, mensaje = _ejecutar_y_obtener_mensaje(
        VentaHandler.execute_ventas_lote, e.edit, e.user_sur.telegram_chat_id, e.user_sur, ctx, 41
    )
    db.session.expire_all()

    assert isinstance(exc, Forbidden)
    assert mensaje == MSG_SIN_PERMISO
    assert Venta.query.count() == ventas_antes
    assert Movimiento.query.count() == movs_antes
    assert db.session.get(Inventario, inv_sur.id).cantidad == Decimal("20")
    assert db.session.get(Inventario, inv_norte.id).cantidad == Decimal("20")

    # Con admin ambas se crean
    VentaHandler.execute_ventas_lote(e.admin.telegram_chat_id, e.admin, ctx, 42)
    db.session.expire_all()

    assert Venta.query.count() == ventas_antes + 2
    assert db.session.get(Inventario, inv_sur.id).cantidad == Decimal("17")
    assert db.session.get(Inventario, inv_norte.id).cantidad == Decimal("18")


def test_s4b_prepare_ventas_lote_almacen_preferido_solo_si_permitido(escenario):
    """S4b: ejemplo Sur/Norte usa almacén del usuario si no puede en el preferido; admin sí lo usa."""
    e = escenario
    cli_norte = e.crear_cliente("Cliente Pref Norte", almacen_preferido=e.norte)
    e.agregar_stock_final(e.norte, 20)
    e.agregar_stock_final(e.sur, 20)

    args = {
        "ventas": [
            {
                "cliente_nombre": cli_norte.nombre,
                "items": [{"producto_nombre": e.pres_final.nombre, "cantidad": 2}],
            }
        ]
    }

    VentaHandler.prepare_ventas_lote(
        e.user_sur.telegram_chat_id,
        e.user_sur,
        args,
        "lote de ventas",
        resolver_almacen,
        buscar_presentacion,
    )
    assert e.user_sur.telegram_context["action"] == "ventas_lote"
    venta_usr = e.user_sur.telegram_context["ventas"][0]
    assert venta_usr["almacen_id"] == e.sur.id
    assert venta_usr["almacen_nombre"] == e.sur.nombre

    # Admin conserva el almacén preferido del cliente incluso si tiene otro almacén por defecto
    e.admin.almacen_id = e.sur.id
    db.session.commit()
    VentaHandler.prepare_ventas_lote(
        e.admin.telegram_chat_id,
        e.admin,
        args,
        "lote de ventas",
        resolver_almacen,
        buscar_presentacion,
    )
    assert e.admin.telegram_context["action"] == "ventas_lote"
    venta_adm = e.admin.telegram_context["ventas"][0]
    assert venta_adm["almacen_id"] == e.norte.id
    assert venta_adm["almacen_nombre"] == e.norte.nombre


# ---------------------------------------------------------------------------
# S5: Producción
# ---------------------------------------------------------------------------


def test_s5a_produccion_usuario_fuera_de_planta_recibe_s1_y_stock_intacto(escenario):
    """S5a: usuario que no pertenece a la planta recibe Forbidden -> S1 al confirmar y nada cambia."""
    e = escenario
    ProduccionHandler.prepare_produccion(
        e.admin.telegram_chat_id,
        e.admin,
        {"producciones": [{"producto_nombre": e.pres_final.nombre, "cantidad_a_producir": 2}]},
        "hice 2 sacos",
        resolver_almacen,
        buscar_presentacion,
    )
    ctx = deepcopy(e.admin.telegram_context)
    movs_antes = Movimiento.query.count()

    exc, mensaje = _ejecutar_y_obtener_mensaje(
        ProduccionHandler.execute_produccion,
        e.edit,
        e.user_sur.telegram_chat_id,
        e.user_sur,
        ctx,
        41,
    )
    db.session.expire_all()

    assert isinstance(exc, Forbidden)
    assert mensaje == MSG_SIN_PERMISO
    assert db.session.get(Lote, e.lote_a.id).cantidad_disponible_kg == Decimal("60.00")
    assert db.session.get(Lote, e.lote_b.id).cantidad_disponible_kg == Decimal("70.00")
    assert db.session.get(Inventario, e.inv_insumo_planta.id).cantidad == Decimal("50")
    assert (
        Inventario.query.filter_by(
            almacen_id=e.norte.id, presentacion_id=e.pres_final.id
        ).count()
        == 0
    )
    assert Movimiento.query.count() == movs_antes


def test_s5b_produccion_reparte_materia_prima_entre_lotes_mas_reciente_primero(escenario):
    """S5b: 100 kg con lote A (reciente, 60 kg) y lote B (70 kg) -> A en 0, B en 30, producto entra."""
    e = escenario
    # 5 unidades x 20 kg = 100 kg materia prima y 5 sacos vacíos de insumo
    ProduccionHandler.prepare_produccion(
        e.admin.telegram_chat_id,
        e.admin,
        {"producciones": [{"producto_nombre": e.pres_final.nombre, "cantidad_a_producir": 5}]},
        "hice 5 sacos",
        resolver_almacen,
        buscar_presentacion,
    )
    ctx = deepcopy(e.admin.telegram_context)

    ProduccionHandler.execute_produccion(e.admin.telegram_chat_id, e.admin, ctx, 41)
    db.session.expire_all()

    assert db.session.get(Lote, e.lote_a.id).cantidad_disponible_kg == Decimal("0.00")
    assert db.session.get(Lote, e.lote_b.id).cantidad_disponible_kg == Decimal("30.00")
    assert db.session.get(Inventario, e.inv_insumo_planta.id).cantidad == Decimal("45")

    invs_final = Inventario.query.filter_by(
        almacen_id=e.norte.id, presentacion_id=e.pres_final.id
    ).all()
    assert sum(inv.cantidad for inv in invs_final) == Decimal("5")

    movs_ensamblaje = Movimiento.query.filter_by(tipo_operacion="ensamblaje").all()
    assert any(
        m.tipo == "salida" and m.lote_id == e.lote_a.id and m.cantidad == Decimal("60.00")
        for m in movs_ensamblaje
    )
    assert any(
        m.tipo == "salida" and m.lote_id == e.lote_b.id and m.cantidad == Decimal("40.00")
        for m in movs_ensamblaje
    )
    assert all(
        (m.motivo or "").startswith("Ensamblaje ")
        and "Telegram: Fabricación de" in (m.motivo or "")
        for m in movs_ensamblaje
    )
    assert "¡Producción registrada y stock actualizado con éxito!" in _textos_edit(e.edit)[-1]


def test_s5c_produccion_lotes_insuficientes_lanza_error_y_no_guarda_nada(escenario):
    """S5c: si entre todos los lotes no alcanza (140 kg > 130 kg), falla al confirmar y nada cambia."""
    e = escenario
    # 7 unidades x 20 kg = 140 kg (lotes suman 60 + 70 = 130 kg)
    ProduccionHandler.prepare_produccion(
        e.admin.telegram_chat_id,
        e.admin,
        {"producciones": [{"producto_nombre": e.pres_final.nombre, "cantidad_a_producir": 7}]},
        "hice 7 sacos",
        resolver_almacen,
        buscar_presentacion,
    )
    ctx = deepcopy(e.admin.telegram_context)
    movs_antes = Movimiento.query.count()

    exc, mensaje = _ejecutar_y_obtener_mensaje(
        ProduccionHandler.execute_produccion, e.edit, e.admin.telegram_chat_id, e.admin, ctx, 41
    )
    db.session.expire_all()

    assert exc is not None
    assert mensaje.startswith("❌ <b>Atención:</b> ")
    assert db.session.get(Lote, e.lote_a.id).cantidad_disponible_kg == Decimal("60.00")
    assert db.session.get(Lote, e.lote_b.id).cantidad_disponible_kg == Decimal("70.00")
    assert db.session.get(Inventario, e.inv_insumo_planta.id).cantidad == Decimal("50")
    assert (
        Inventario.query.filter_by(
            almacen_id=e.norte.id, presentacion_id=e.pres_final.id
        ).count()
        == 0
    )
    assert Movimiento.query.count() == movs_antes


# ---------------------------------------------------------------------------
# S6: Compra de insumos
# ---------------------------------------------------------------------------


def test_s6_compra_insumos_sin_permiso_forbidden_y_admin_registra(escenario):
    """S6: usuario fuera del almacén destino recibe Forbidden sin cambios; admin suma stock y crea gasto."""
    e = escenario
    PagoHandler.prepare_compra_insumos(
        e.admin.telegram_chat_id,
        e.admin,
        {
            "items": [
                {
                    "producto_nombre": e.pres_insumo.nombre,
                    "cantidad": 100,
                    "monto_compra": 250,
                }
            ]
        },
        "compré 100 sacos vacíos",
        resolver_almacen,
        buscar_presentacion,
    )
    ctx = deepcopy(e.admin.telegram_context)

    gastos_antes = Gasto.query.count()
    movs_antes = Movimiento.query.count()

    exc, mensaje = _ejecutar_y_obtener_mensaje(
        PagoHandler.execute_compra_insumos,
        e.edit,
        e.user_sur.telegram_chat_id,
        e.user_sur,
        ctx,
        41,
    )
    db.session.expire_all()

    assert isinstance(exc, Forbidden)
    assert mensaje == MSG_SIN_PERMISO
    assert Gasto.query.count() == gastos_antes
    assert Movimiento.query.count() == movs_antes
    assert db.session.get(Inventario, e.inv_insumo_planta.id).cantidad == Decimal("50")

    # Con admin funciona igual que hoy
    PagoHandler.execute_compra_insumos(e.admin.telegram_chat_id, e.admin, ctx, 42)
    db.session.expire_all()

    assert db.session.get(Inventario, e.inv_insumo_planta.id).cantidad == Decimal("150")
    assert Gasto.query.count() == gastos_antes + 1
    gasto = Gasto.query.filter_by(almacen_id=e.norte.id, categoria="insumos").one()
    assert gasto.monto == Decimal("250.00")
    assert Movimiento.query.count() == movs_antes + 1
    assert "¡Compra de insumos registrada con éxito!" in _textos_edit(e.edit)[-1]


# ---------------------------------------------------------------------------
# S7: Lo demás queda igual para admin
# ---------------------------------------------------------------------------


def test_s7_admin_pago_normal(escenario):
    """S7: pago normal para admin mantiene su registro y texto de éxito."""
    e = escenario
    cli = e.crear_cliente("Cliente S7 Pago")
    venta = e.crear_venta(cli, e.norte, 200, vendedor=e.admin, fecha=e.ahora - timedelta(days=1))

    PagoHandler.prepare_pago(
        e.admin.telegram_chat_id,
        e.admin,
        {
            "cliente_nombre": cli.nombre,
            "monto": 100,
            "metodo_pago": "yape_plin",
            "referencia": "YP-S7",
        },
        resolver_almacen,
    )
    PagoHandler.execute_pago(e.admin.telegram_chat_id, e.admin, e.admin.telegram_context, 41)
    db.session.expire_all()

    pagos = Pago.query.filter_by(venta_id=venta.id).all()
    assert len(pagos) == 1
    assert pagos[0].monto == Decimal("100.00")
    assert db.session.get(Venta, venta.id).estado_pago == "parcial"
    assert "✅ <b>¡Pago registrado con éxito!</b>" in _textos_edit(e.edit)[-1]


def test_s7_admin_deposito_total(escenario):
    """S7: depósito total para admin liquida el efectivo y mantiene el texto de éxito."""
    e = escenario
    cli = e.crear_cliente("Cliente S7 Dep")
    venta = e.crear_venta(cli, e.sur, 150, vendedor=e.admin)
    pago = e.crear_pago(venta, 150, e.admin, metodo_pago="efectivo")

    PagoHandler.prepare_deposito(
        e.admin.telegram_chat_id,
        e.admin,
        {"monto_depositado": 150, "referencia": "DEP-S7"},
    )
    PagoHandler.execute_deposito(e.admin.telegram_chat_id, e.admin, e.admin.telegram_context, 42)
    db.session.expire_all()

    pago_actual = db.session.get(Pago, pago.id)
    assert pago_actual.depositado is True
    assert pago_actual.monto_depositado == Decimal("150.00")
    assert "✅ <b>¡Depósito registrado con éxito!</b>" in _textos_edit(e.edit)[-1]


def test_s7_admin_venta_individual(escenario):
    """S7: venta individual para admin descuenta stock y mantiene el texto de éxito."""
    e = escenario
    cli = e.crear_cliente("Cliente S7 Venta")
    inv_sur = e.agregar_stock_final(e.sur, 20)
    ventas_antes = Venta.query.count()

    VentaHandler.prepare_venta(
        e.admin.telegram_chat_id,
        e.admin,
        {
            "cliente_nombre": cli.nombre,
            "items": [{"producto_nombre": e.pres_final.nombre, "cantidad": 3}],
            "condicion_pago": "credito",
        },
        f"venta en {e.sur.nombre}",
        resolver_almacen,
        buscar_presentacion,
    )
    ctx = StateMachine.get_context(e.admin).data
    VentaHandler.execute_venta(e.admin.telegram_chat_id, e.admin, ctx, 43)
    db.session.expire_all()

    assert Venta.query.count() == ventas_antes + 1
    assert db.session.get(Inventario, inv_sur.id).cantidad == Decimal("17")
    assert "✅ <b>¡Venta registrada con éxito!</b>" in _textos_edit(e.edit)[-1]


def test_s7_admin_gasto(escenario):
    """S7: prepare_gasto y execute_gasto para admin registran el gasto y mantienen el texto de éxito."""
    e = escenario
    gastos_antes = Gasto.query.count()

    PagoHandler.prepare_gasto(
        e.admin.telegram_chat_id,
        e.admin,
        {"gastos": [{"descripcion": "Flete S7", "monto": 45, "categoria": "logistica"}]},
        f"gasto en {e.norte.nombre}",
        resolver_almacen,
    )
    tarjeta_txt, markup = _mensajes_send(e.send)[0]
    assert markup is not None
    assert "Flete S7" in tarjeta_txt

    PagoHandler.execute_gasto(e.admin.telegram_chat_id, e.admin, e.admin.telegram_context, 44)
    db.session.expire_all()

    assert Gasto.query.count() == gastos_antes + 1
    gasto = Gasto.query.filter_by(descripcion="Flete S7").one()
    assert gasto.monto == Decimal("45.00")
    assert gasto.almacen_id == e.norte.id
    assert "✅ <b>¡Gastos registrados con éxito!</b>" in _textos_edit(e.edit)[-1]
