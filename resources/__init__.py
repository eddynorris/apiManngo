from flask_limiter.util import get_remote_address

from .almacen_resource import AlmacenResource
from .auth_resource import AuthResource
from .chat_resource import ChatResource
from .cliente_resource import (
    ClienteExportResource,
    ClienteProyeccionExportResource,
    ClienteProyeccionResource,
    ClienteResource,
)
from .compra_insumo_resource import CompraInsumoResource, InsumoAlertaResource
from .dashboard_resource import DashboardResource
from .gasto_resource import GastoExportResource, GastoResource
from .guia_resource import ConductorResource, GuiaRemisionResource, VehiculoResource
from .inventario_resource import InventarioGlobalResource, InventarioResource
from .lote_resource import LoteResource
from .merma_resource import MermaResource
from .movimiento_resource import MovimientoResource
from .pago_resource import (
    CierreCajaResource,
    PagoBatchResource,
    PagoExportResource,
    PagoResource,
    PagosPorVentaResource,
)
from .pago_resource import DepositoBancarioResource as PagoDepositoBancarioResource
from .pedido_resource import PedidoConversionResource, PedidoFormDataResource, PedidoResource
from .presentacion_resource import PresentacionResource
from .produccion_resource import ProduccionEnsamblajeResource, ProduccionResource
from .producto_resource import ProductoResource
from .proveedor_resource import ProveedorResource
from .receta_resource import RecetaResource
from .reporte_financiero_resource import (
    DepositosHistorialResource,
    ReporteUnificadoResource,
    ReporteVentasPresentacionResource,
    ResumenFinancieroResource,
)
from .reporte_produccion_resource import (
    ReporteProduccionBriquetasResource,
    ReporteProduccionEntradasResource,
    ReporteProduccionGeneralResource,
)
from .telegram_webhook_resource import TelegramLinkResource, TelegramWebhookResource
from .transferencia_resource import (
    TransferenciaInventarioResource,  # <-- Importado desde el nuevo archivo
)
from .user_resource import UserResource
from .venta_resource import (
    VentaExportResource,
    VentaFilterDataResource,
    VentaFormDataResource,
    VentaResource,
)
from .ventadetalle_resource import VentaDetalleResource
from .voice_resource import VoiceCommandResource

__all__ = [
    'AlmacenResource',
    'ConductorResource',
    'GuiaRemisionResource',
    'VehiculoResource',
    'AuthResource',
    'ChatResource',
    'ClienteExportResource',
    'ClienteProyeccionResource',
    'ClienteProyeccionExportResource',
    'ClienteResource',
    'DashboardResource',
    'GastoResource',
    'GastoExportResource',
    'InventarioResource',
    'InventarioGlobalResource',
    'TransferenciaInventarioResource',
    'LoteResource',
    'MermaResource',
    'MovimientoResource',
    'PagoResource',
    'PagosPorVentaResource',
    'PagoBatchResource',
    'PagoDepositoBancarioResource',
    'PagoExportResource',
    'CierreCajaResource',
    'PedidoResource',
    'PedidoConversionResource',
    'PedidoFormDataResource',
    'PresentacionResource',
    'ProduccionEnsamblajeResource',
    'InsumoAlertaResource',
    'CompraInsumoResource',
    'ProduccionResource',
    'ProductoResource',
    'ProveedorResource',
    'RecetaResource',
    'ReporteVentasPresentacionResource',
    'ResumenFinancieroResource',
    'ReporteProduccionBriquetasResource',
    'ReporteProduccionGeneralResource',
    'UserResource',
    'VentaResource',
    'VentaFormDataResource',
    'VentaExportResource',
    'VentaFilterDataResource',
    'VentaDetalleResource',
    'VoiceCommandResource',
    'TelegramWebhookResource',
    'TelegramLinkResource',
]

from resources.transaccion_resource import TransaccionCompletaResource


def _aplicar_limites(api, limiter):
    """Aplica los límites propios de /auth, /voice/command y el webhook de Telegram.

    Se aplican a la función de vista ya registrada: Flask-Limiter identifica cada ruta por su
    función de vista, así que decorar la clase del recurso no tenía ningún efecto.
    """
    app = api.app
    if limiter is None or app is None:
        return

    def vista(recurso):
        endpoint = recurso.__name__.lower()
        return endpoint, app.view_functions[endpoint]

    # Login: siempre por IP real, aunque la petición traiga un token válido
    endpoint, funcion = vista(AuthResource)
    app.view_functions[endpoint] = limiter.limit(
        "10/minute",
        key_func=get_remote_address,
        error_message="Demasiados intentos de autenticación. Intenta nuevamente en un minuto.",
    )(funcion)

    # Comandos de voz (Gemini): por usuario
    endpoint, funcion = vista(VoiceCommandResource)
    app.view_functions[endpoint] = limiter.limit(
        "20/minute", error_message="Demasiados comandos de voz. Espera un momento."
    )(funcion)

    # El webhook de Telegram no cuenta para los límites por defecto
    endpoint, funcion = vista(TelegramWebhookResource)
    app.view_functions[endpoint] = limiter.exempt(funcion)


def init_resources(api, limiter=None):
    # ... (existing resources)
    api.add_resource(TransaccionCompletaResource, '/transacciones/venta-completa')

    # Autenticación y Usuarios
    api.add_resource(AuthResource, '/auth')
    api.add_resource(UserResource, '/usuarios', '/usuarios/<int:user_id>')

    # Recursos Principales
    api.add_resource(ProductoResource, '/productos', '/productos/<int:producto_id>')
    api.add_resource(PresentacionResource, '/presentaciones', '/presentaciones/<int:presentacion_id>')
    api.add_resource(AlmacenResource, '/almacenes', '/almacenes/<int:almacen_id>')
    api.add_resource(ClienteResource, '/clientes', '/clientes/<int:cliente_id>')
    api.add_resource(ClienteProyeccionResource, '/clientes/proyecciones', '/clientes/proyecciones/<int:cliente_id>')
    api.add_resource(ClienteExportResource, '/clientes/exportar')
    api.add_resource(ClienteProyeccionExportResource, '/clientes/proyecciones/exportar')
    api.add_resource(ProveedorResource, '/proveedores', '/proveedores/<int:proveedor_id>')
    api.add_resource(LoteResource, '/lotes', '/lotes/<int:lote_id>')

    # Inventario y Movimientos
    api.add_resource(InventarioResource, '/inventarios', '/inventarios/<int:inventario_id>')
    api.add_resource(InventarioGlobalResource, '/inventario/reporte-global')
    api.add_resource(TransferenciaInventarioResource, '/inventario/transferir')
    api.add_resource(InsumoAlertaResource, '/inventario/alertas-insumos')

    api.add_resource(MovimientoResource, '/movimientos', '/movimientos/<int:movimiento_id>')

    # Ventas
    api.add_resource(VentaResource, '/ventas', '/ventas/<int:venta_id>')
    api.add_resource(VentaFormDataResource, '/ventas/form-data')
    api.add_resource(VentaDetalleResource, '/ventas/<int:venta_id>/detalles')
    api.add_resource(VentaExportResource, '/ventas/exportar')
    api.add_resource(VentaFilterDataResource, '/ventas/filtros')

    # Pagos
    api.add_resource(PagoResource, '/pagos', '/pagos/<int:pago_id>')
    api.add_resource(PagosPorVentaResource, '/pagos/venta/<int:venta_id>')
    api.add_resource(PagoBatchResource, '/pagos/batch')
    api.add_resource(PagoDepositoBancarioResource, '/pagos/depositos')
    api.add_resource(PagoExportResource, '/pagos/exportar')
    api.add_resource(CierreCajaResource, '/pagos/cierrecaja')

    # Gastos
    api.add_resource(GastoResource, '/gastos', '/gastos/<int:gasto_id>')
    api.add_resource(CompraInsumoResource, '/compras/insumos')
    api.add_resource(GastoExportResource, '/gastos/exportar')

    # Otros
    api.add_resource(MermaResource, '/mermas', '/mermas/<int:merma_id>')
    api.add_resource(PedidoResource, '/pedidos', '/pedidos/<int:pedido_id>')
    api.add_resource(PedidoConversionResource, '/pedidos/<int:pedido_id>/convertir')
    api.add_resource(PedidoFormDataResource, '/pedidos/form-data')

    # --- Producción y Recetas ---
    # Gestión de Recetas (Admin)
    api.add_resource(RecetaResource, '/recetas', '/recetas/<int:id>')
    # Endpoint principal para registrar producción (para operadores)
    api.add_resource(ProduccionResource, '/produccion')
    # Endpoint de motor interno para ensamblaje (uso interno)
    api.add_resource(ProduccionEnsamblajeResource, '/produccion/ensamblaje')

    # Dashboard y Reportes
    api.add_resource(DashboardResource, '/dashboard')
    api.add_resource(ReporteVentasPresentacionResource, '/reportes/ventas-presentacion')
    api.add_resource(ResumenFinancieroResource, '/reportes/resumen-financiero')
    api.add_resource(ReporteUnificadoResource, '/reportes/unificado')
    api.add_resource(DepositosHistorialResource, '/reportes/depositos-historial')
    api.add_resource(ReporteProduccionBriquetasResource, '/reportes/produccion-briquetas')
    api.add_resource(ReporteProduccionGeneralResource, '/reportes/produccion-general')
    api.add_resource(ReporteProduccionEntradasResource, '/reportes/produccion-entradas', '/reportes/movimientos-entrada')

    # Chat
    api.add_resource(ChatResource, '/chat')

    api.add_resource(VoiceCommandResource, '/voice/command')
    api.add_resource(TelegramWebhookResource, '/telegram/webhook/<string:webhook_token>')
    api.add_resource(TelegramLinkResource, '/telegram/vincular')

    # Guía de remisión electrónica (SUNAT)
    api.add_resource(VehiculoResource, '/vehiculos', '/vehiculos/<int:registro_id>')
    api.add_resource(ConductorResource, '/conductores', '/conductores/<int:registro_id>')
    api.add_resource(GuiaRemisionResource, '/guias', '/guias/<int:guia_id>')

    # Límites de intentos: al final, cuando todas las vistas ya están registradas
    _aplicar_limites(api, limiter)
