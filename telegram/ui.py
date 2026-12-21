import html

# Opciones del menú de botones, en el orden en que se muestran (dos por fila).
MENU_OPCIONES = [
    {
        "clave": "venta",
        "emoji": "🛒",
        "nombre": "Venta",
        "indicacion": "Escribe la venta: cliente, productos y si pagó.",
        "ejemplo": "20 sacos de 20kg a Pollería X, pagó 500",
    },
    {
        "clave": "pago",
        "emoji": "💵",
        "nombre": "Pago de cliente",
        "indicacion": "Escribe el pago: cliente, monto y medio.",
        "ejemplo": "María abonó 100 soles por yape",
    },
    {
        "clave": "gasto",
        "emoji": "🧾",
        "nombre": "Gasto",
        "indicacion": "Escribe el gasto: concepto y monto.",
        "ejemplo": "combustible 100 soles",
    },
    {
        "clave": "deposito",
        "emoji": "🏦",
        "nombre": "Depósito",
        "indicacion": "Escribe el depósito: monto y referencia.",
        "ejemplo": "depositados 500 soles ref 74829",
    },
    {
        "clave": "produccion",
        "emoji": "🏭",
        "nombre": "Producción",
        "indicacion": "Escribe lo producido.",
        "ejemplo": "hice 60 sacos de 20kg y 100 de 5kg",
    },
    {
        "clave": "compra",
        "emoji": "📦",
        "nombre": "Compra de insumos",
        "indicacion": "Escribe la compra de insumos.",
        "ejemplo": "compré 500 sacos de 20kg y 30 hilos",
    },
    {
        "clave": "traslado",
        "emoji": "🚚",
        "nombre": "Traslado",
        "indicacion": "Escribe el traslado: origen, destino y cantidades.",
        "ejemplo": "de planta a Abancay 100 sacos de 20kg",
    },
    {
        "clave": "guia",
        "emoji": "📄",
        "nombre": "Guía de remisión",
        "indicacion": "Escribe la guía: destino y cantidades.",
        "ejemplo": "guía de 160 sacos de 20 a Andahuaylas",
    },
    {
        "clave": "cliente",
        "emoji": "👤",
        "nombre": "Cliente nuevo",
        "indicacion": "Escribe el nombre y el celular.",
        "ejemplo": "Juan Pérez celular 987654321",
    },
    {
        "clave": "stock",
        "emoji": "📊",
        "nombre": "Stock",
    },
    {
        "clave": "deudas",
        "emoji": "💳",
        "nombre": "Deudas",
    },
]


def escape_html(text):
    """
    Escapes special HTML characters (&, <, >) to prevent HTML injection errors in Telegram formatting (SEG-09).
    """
    if not text:
        return ""
    return html.escape(str(text))

def build_inline_keyboard(buttons_matrix):
    """
    Constructs a dictionary representation of an inline keyboard markup for Telegram API.
    :param buttons_matrix: List of rows, where each row is a list of dicts with 'text' and 'callback_data'.
    """
    return {
        "inline_keyboard": buttons_matrix
    }


def build_menu_keyboard():
    """Teclado en línea del menú de operaciones, con dos botones por fila."""
    filas = []
    fila = []
    for opcion in MENU_OPCIONES:
        fila.append({
            "text": f"{opcion['emoji']} {opcion['nombre']}",
            "callback_data": f"menu:{opcion['clave']}",
        })
        if len(fila) == 2:
            filas.append(fila)
            fila = []
    if fila:
        filas.append(fila)
    return build_inline_keyboard(filas)


def build_force_reply(placeholder):
    """Markup para pedir el texto de una operación con el ejemplo como placeholder."""
    return {
        "force_reply": True,
        "input_field_placeholder": placeholder,
    }
