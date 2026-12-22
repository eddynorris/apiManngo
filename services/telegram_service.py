import logging
import os

import requests

from utils.log_redaccion import redactar

logger = logging.getLogger(__name__)

_MAX_DESCRIPCION = 200


def _detalle_error(exc):
    """Tipo de error, código HTTP y motivo que da Telegram. Nunca la URL: lleva el token del bot."""
    detalle = type(exc).__name__
    respuesta = getattr(exc, "response", None)
    if respuesta is None:  # ojo: una Response 4xx es «falsa», por eso no vale `if not respuesta`
        return detalle

    codigo = None
    descripcion = None
    try:
        cuerpo = respuesta.json()
    except Exception:
        cuerpo = None
    if isinstance(cuerpo, dict):
        codigo = cuerpo.get("error_code")
        descripcion = cuerpo.get("description")
    if not isinstance(codigo, int) or isinstance(codigo, bool):
        codigo = getattr(respuesta, "status_code", None)

    if isinstance(codigo, int) and not isinstance(codigo, bool):
        detalle += f" {codigo}"
    if isinstance(descripcion, str) and descripcion:
        detalle += f": {redactar(descripcion)[:_MAX_DESCRIPCION]}"
    return detalle

class TelegramService:
    def __init__(self):
        self.token = os.environ.get("TELEGRAM_BOT_TOKEN")
        if not self.token:
            logger.warning("TELEGRAM_BOT_TOKEN no configurada en las variables de entorno.")
        self.api_url = f"https://api.telegram.org/bot{self.token}"

    def send_message(self, chat_id, text, reply_markup=None):
        """
        Envía un mensaje de texto a un chat de Telegram.
        """
        if not self.token:
            logger.error("No se puede enviar mensaje: TELEGRAM_BOT_TOKEN no configurada.")
            return None

        url = f"{self.api_url}/sendMessage"
        payload = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML"
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup

        try:
            response = requests.post(url, json=payload, timeout=10)
            response.raise_for_status()
            return response.json()
        except Exception as e:
            logger.error("Error al enviar mensaje a Telegram: %s", _detalle_error(e))
            return None

    def send_document(self, chat_id, filename, content: bytes, caption=None):
        """Envía un archivo (p. ej. el PDF de una guía) como documento de Telegram."""
        if not self.token:
            logger.error("No se puede enviar documento: TELEGRAM_BOT_TOKEN no configurada.")
            return None

        url = f"{self.api_url}/sendDocument"
        data = {"chat_id": chat_id}
        if caption:
            data["caption"] = caption
        try:
            response = requests.post(
                url,
                data=data,
                files={"document": (filename, content, "application/pdf")},
                timeout=30,
            )
            response.raise_for_status()
            return response.json()
        except Exception as e:
            logger.error("Error al enviar documento a Telegram: %s", _detalle_error(e))
            return None

    def edit_message(self, chat_id, message_id, text, reply_markup=None):
        """
        Edita el texto de un mensaje existente.
        """
        if not self.token:
            logger.error("No se puede editar mensaje: TELEGRAM_BOT_TOKEN no configurada.")
            return None

        url = f"{self.api_url}/editMessageText"
        payload = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": "HTML"
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup

        try:
            response = requests.post(url, json=payload, timeout=10)
            response.raise_for_status()
            return response.json()
        except Exception as e:
            logger.error("Error al editar mensaje en Telegram: %s", _detalle_error(e))
            return None

    def answer_callback_query(self, callback_query_id, text=None):
        """
        Responde a una consulta de devolución de llamada (callback_query) de un botón.
        """
        if not self.token:
            return None

        url = f"{self.api_url}/answerCallbackQuery"
        payload = {
            "callback_query_id": callback_query_id
        }
        if text:
            payload["text"] = text

        try:
            response = requests.post(url, json=payload, timeout=10)
            response.raise_for_status()
            return response.json()
        except Exception as e:
            logger.error("Error al responder callback query: %s", _detalle_error(e))
            return None

telegram_service = TelegramService()
