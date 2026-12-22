# services/login_lockout.py
"""Bloqueo de /auth por cuenta tras intentos fallidos.

Tras 5 respuestas 401 para un mismo nombre de usuario en 15 minutos, los siguientes
intentos para ese nombre se rechazan con 429 hasta que pase la ventana, aunque la
contraseña sea correcta. El contador vive en el mismo almacenamiento que el limiter
(``RATELIMIT_STORAGE_URI``: Redis en producción, memoria en tests) y no toca la BD.

Lo activa ``app.config['BLOQUEO_LOGIN_ACTIVO']`` (apagado con ``FLASK_ENV=testing``).
Si el almacenamiento falla, la excepción sube y ``/auth`` responde 500: no hay
fallback silencioso que deje el login sin protección.
"""
import hashlib
import threading

from flask import current_app
from limits import parse
from limits.storage import MemoryStorage, storage_from_string
from limits.strategies import FixedWindowRateLimiter

LIMITE_FALLOS = parse("5 per 15 minutes")
MENSAJE_BLOQUEO = "Demasiados intentos fallidos. Intenta nuevamente en 15 minutos."
_AMBITO = "bloqueo-login"

_candado = threading.Lock()
_estado = {"uri": None, "storage": None, "limitador": None}


def _limitador():
    uri = str(current_app.config.get('RATELIMIT_STORAGE_URI') or 'memory://').strip()
    with _candado:
        if _estado["limitador"] is None or _estado["uri"] != uri:
            storage = storage_from_string(uri)
            _estado.update(uri=uri, storage=storage, limitador=FixedWindowRateLimiter(storage))
        return _estado["limitador"]


def _activo():
    return bool(current_app.config.get('BLOQUEO_LOGIN_ACTIVO'))


def _clave(username):
    """Nombre normalizado (sin espacios alrededor, minúsculas) y con hash: clave corta y sin caracteres raros."""
    normalizado = str(username).strip().lower()
    return hashlib.sha256(normalizado.encode('utf-8')).hexdigest()


def esta_bloqueado(username):
    """True si ese nombre de usuario ya agotó sus intentos fallidos en la ventana vigente."""
    if not _activo():
        return False
    return not _limitador().test(LIMITE_FALLOS, _AMBITO, _clave(username))


def registrar_fallo(username):
    """Cuenta un intento fallido (respuesta 401) para ese nombre de usuario."""
    if not _activo():
        return
    _limitador().hit(LIMITE_FALLOS, _AMBITO, _clave(username))


def reiniciar():
    """Borra los contadores. Solo actúa sobre almacenamiento en memoria (tests)."""
    with _candado:
        storage = _estado["storage"]
        if isinstance(storage, MemoryStorage):
            storage.reset()
