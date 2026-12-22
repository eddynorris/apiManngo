"""Oculta los secretos de Telegram en todo lo que la aplicación escribe en sus logs.

El token del bot viaja en la URL de la API (``https://api.telegram.org/bot<token>/...``) y el
secreto del webhook en la ruta (``/telegram/webhook/<secreto>``): cualquier excepción de red o
línea de acceso que los cite los dejaría escritos. ``instalar()`` pone una fábrica de registros
de ``logging`` que los sustituye por ``[oculto]`` en el mensaje y en la traza, para cualquier
logger y cualquier manejador. Sin dependencias de Flask ni de gunicorn.
"""
import logging
import os
import re
from urllib.parse import quote

OCULTO = "[oculto]"

_VARIABLES = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_WEBHOOK_SECRET", "TELEGRAM_BOT_SECRET_TOKEN")
# Por debajo de este largo un valor no se busca: taparía texto corriente del log.
_LARGO_MINIMO = 8
_MARCA = "_manngo_redaccion"

# https://api.telegram.org[:443]/bot<lo que sea>/metodo (también /file/bot<token>/ruta)
_URL_TELEGRAM = re.compile(
    r"(api\.telegram\.org(?::\d+)?/(?:file/)?bot)[^/\s\"'<>]+", re.IGNORECASE
)
# /bot123456:ABC.../metodo, como lo cita urllib3 sin el host; los dos puntos pueden venir como %3A
_RUTA_BOT = re.compile(r"(/bot)\d+(?::|%3A)[A-Za-z0-9_-]+", re.IGNORECASE)
_RUTA_WEBHOOK = re.compile(r"(/telegram/webhook/)[^/?\s\"']+")


def _valores_secretos():
    valores = set()
    for nombre in _VARIABLES:
        valor = os.environ.get(nombre) or ""
        if len(valor) >= _LARGO_MINIMO:
            # También como va dentro de una URL (":" → "%3A"), en mayúsculas y en minúsculas.
            codificado = quote(valor, safe="")
            valores.update({valor, codificado, codificado.lower()})
    return sorted(valores, key=len, reverse=True)


def redactar(texto):
    """Devuelve ``texto`` con los secretos de Telegram sustituidos por ``[oculto]``."""
    if not texto or not isinstance(texto, str):
        return texto
    for valor in _valores_secretos():
        if valor in texto:
            texto = texto.replace(valor, OCULTO)
    texto = _URL_TELEGRAM.sub(rf"\1{OCULTO}", texto)
    texto = _RUTA_BOT.sub(rf"\1{OCULTO}", texto)
    return _RUTA_WEBHOOK.sub(rf"\1{OCULTO}", texto)


def _redactar_registro(registro):
    try:
        mensaje = registro.getMessage()
    except Exception:
        # Formato y argumentos no encajan. logging avisaría por stderr citando el mensaje y los
        # argumentos tal cual: si llevan un secreto, se deja una sola línea ya redactada.
        crudo = f"{registro.msg} {registro.args!r}"
        limpio = redactar(crudo)
        if limpio != crudo:
            registro.msg = limpio
            registro.args = ()
        mensaje = None

    if isinstance(mensaje, str):
        limpio = redactar(mensaje)
        if limpio != mensaje:
            registro.msg = limpio
            registro.args = ()

    if registro.exc_info and not registro.exc_text and registro.exc_info[0] is not None:
        traza = logging.Formatter().formatException(registro.exc_info)
        limpia = redactar(traza)
        if limpia != traza:
            # El formateador usa exc_text si ya viene puesto, en vez de volver a formatear.
            registro.exc_text = limpia

    if isinstance(registro.stack_info, str):
        registro.stack_info = redactar(registro.stack_info)


class RegistroRedactado(logging.LogRecord):
    """Registro que también redacta al formatear: cubre los que se rellenan después de crearse
    (``logging.makeLogRecord``) o cuyo mensaje cambia tras pasar por la fábrica."""

    def getMessage(self):
        mensaje = super().getMessage()
        try:
            return redactar(mensaje)
        except Exception:
            return mensaje


def instalar():
    """Instala el filtro en ``logging``. Llamarla varias veces equivale a llamarla una."""
    anterior = logging.getLogRecordFactory()
    if getattr(anterior, _MARCA, False):
        return

    def crear_registro(*args, **kwargs):
        registro = anterior(*args, **kwargs)
        try:
            _redactar_registro(registro)
            if type(registro) is logging.LogRecord:
                registro.__class__ = RegistroRedactado
        except Exception:  # noqa: BLE001 - el filtro nunca debe impedir que se escriba el log
            pass
        return registro

    setattr(crear_registro, _MARCA, True)
    logging.setLogRecordFactory(crear_registro)
