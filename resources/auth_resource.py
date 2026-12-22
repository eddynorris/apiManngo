import logging
from datetime import timedelta
from typing import Any

from flask import request
from flask_jwt_extended import create_access_token
from flask_restful import Resource, reqparse
from sqlalchemy import func
from werkzeug.exceptions import HTTPException
from werkzeug.security import check_password_hash

import config
from common import AUTH_VERSION_CLAIM
from models import Almacen, Users
from services import login_lockout

# Configurar logging
logger = logging.getLogger(__name__)

CAMPOS_LOGIN = {
    'username': 'El nombre de usuario es requerido',
    'password': 'La contraseña es requerida',
}


class AuthResource(Resource):
    def post(self) -> tuple[dict[str, Any], int]:
        try:
            # Un cuerpo JSON que no sea un objeto, o un campo null, es un 400 igual exista o no el
            # usuario (antes acababa en 500 solo si la cuenta existía, y eso delataba cuentas).
            cuerpo = request.get_json(silent=True)
            if cuerpo is not None and not isinstance(cuerpo, dict):
                return {'message': 'El cuerpo de la petición debe ser un objeto JSON'}, 400

            parser = reqparse.RequestParser()
            for campo, ayuda in CAMPOS_LOGIN.items():
                parser.add_argument(campo, type=str, required=True, nullable=False, help=ayuda)

            data = parser.parse_args()

            # Sanitizar entradas
            username = data['username'].strip()
            password = data['password']

            if not username:
                return {'message': 'El nombre de usuario es requerido'}, 400

            # Cuenta bloqueada por intentos fallidos: se rechaza antes de mirar la contraseña
            if login_lockout.esta_bloqueado(username):
                logger.warning("Login rechazado por bloqueo de cuenta: %r desde %s", username[:64], request.remote_addr)
                return {'message': login_lockout.MENSAJE_BLOQUEO}, 429

            # Nombre completo, sin distinguir mayúsculas; % y _ son texto literal (nada de LIKE)
            usuario = Users.query.filter(func.lower(Users.username) == username.lower()).first()

            # Verificación real de credenciales
            if not usuario or not check_password_hash(usuario.password, password):
                login_lockout.registrar_fallo(username)
                # Log de intento fallido (sin exponer qué campo falló)
                logger.warning("Intento de login fallido para el usuario: %r desde %s", username[:64], request.remote_addr)
                return {'message': 'Credenciales inválidas'}, 401

            # Determinar expiración del token basado en el rol
            if usuario.rol == 'admin':
                expires = timedelta(hours=config.JWT_EXPIRES_HOURS_ADMIN)
            else:
                expires = timedelta(hours=config.JWT_EXPIRES_HOURS_USER)

            # Crear token con datos mínimos necesarios
            access_token = create_access_token(
                identity=str(usuario.id),
                additional_claims={
                    'username': usuario.username,
                    'rol': usuario.rol,
                    'almacen_id': usuario.almacen_id,
                    AUTH_VERSION_CLAIM: int(usuario.auth_version or 0)
                },
                expires_delta=expires
            )

            # Obtener nombre del almacén si existe
            nombre_almacen = None
            if usuario.almacen_id:
                almacen = Almacen.query.get(usuario.almacen_id)
                if almacen:
                    nombre_almacen = almacen.nombre

            # Log de login exitoso
            logger.info(f"Login exitoso para usuario: {username}")

            return {
                'access_token': access_token,
                'token_type': 'Bearer',
                'expires_in': int(expires.total_seconds()),
                'user': {
                    'id': usuario.id,
                    'username': usuario.username,
                    'rol': usuario.rol,
                    'almacen_id': usuario.almacen_id,
                    'almacen_nombre': nombre_almacen
                }
            }, 200

        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"[{self.__class__.__name__}] Error en login: {str(e)}", exc_info=True)
            return {'message': 'Error en el servidor'}, 500
