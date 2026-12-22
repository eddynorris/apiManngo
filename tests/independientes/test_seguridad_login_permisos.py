"""Pruebas independientes del contrato «Seguridad: login y permisos de reportes» (S1-S5)."""

import copy
import time

import pytest
from flask import Flask, request
from flask_limiter.util import get_remote_address
from werkzeug.security import generate_password_hash

import app as app_module
import extensions
from app import app as manngo_app
from app import crear_limiter
from extensions import db
from models import Cliente, Users

LOGIN_PATH = "/auth"
MENSAJE_CREDENCIALES = "Credenciales inválidas"
MENSAJE_BLOQUEO = "Demasiados intentos fallidos. Intenta nuevamente en 15 minutos."
MENSAJE_PROXY_HOPS_INVALIDO = "TRUSTED_PROXY_HOPS debe ser un entero entre 0 y 3"

ENDPOINTS_S4 = (
    "/reportes/ventas-presentacion",
    "/reportes/resumen-financiero",
    "/reportes/unificado",
    "/reportes/depositos-historial",
    "/clientes/exportar",
    "/clientes/proyecciones/exportar",
)

ENDPOINTS_NO_RESTRINGIDOS_S4 = (
    "/clientes/proyecciones",
    "/dashboard",
    "/reportes/produccion-general",
    "/reportes/produccion-briquetas",
    "/reportes/produccion-entradas",
)

RUTAS_SWAGGER = (
    "/apidocs",
    "/apidocs/",
    "/apispec_1.json",
    "/flasgger_static/swagger-ui.css",
)


def _auth_headers(client, username, password):
    response = client.post(LOGIN_PATH, json={"username": username, "password": password})
    assert response.status_code == 200, response.get_data(as_text=True)
    return {"Authorization": f"Bearer {response.get_json()['access_token']}"}


def _app_con_limiter_en_memoria():
    prueba = Flask(__name__)
    prueba.config.update(
        RATELIMIT_ENABLED=True,
        RATELIMIT_STORAGE_URI="memory://",
        RATELIMIT_STRATEGY="fixed-window",
        RATELIMIT_SWALLOW_ERRORS=False,
        RATELIMIT_IN_MEMORY_FALLBACK_ENABLED=False,
        RATELIMIT_IN_MEMORY_FALLBACK=None,
    )
    return prueba


@pytest.fixture(scope="module")
def gerente_user(test_client):
    """Crea un usuario con rol gerente para las pruebas de S4 y lo borra al terminar."""
    username = "gerente_seg_s4"
    password = "gerentepass1"
    usuario = Users(
        username=username,
        password=generate_password_hash(password),
        rol="gerente",
    )
    db.session.add(usuario)
    db.session.commit()
    usuario_id = usuario.id
    try:
        yield username, password
    finally:
        db.session.rollback()
        creado = db.session.get(Users, usuario_id)
        if creado is not None:
            db.session.delete(creado)
            db.session.commit()


@pytest.fixture(scope="module")
def cliente_con_proyeccion(test_client):
    """Cliente temporal con frecuencia de compra para que /clientes/proyecciones/exportar responda 200."""
    cliente = Cliente(
        nombre="Cliente Proyección Seg S4",
        frecuencia_compra_dias=15,
    )
    db.session.add(cliente)
    db.session.commit()
    cliente_id = cliente.id
    try:
        yield cliente_id
    finally:
        db.session.rollback()
        creado = db.session.get(Cliente, cliente_id)
        if creado is not None:
            db.session.delete(creado)
            db.session.commit()


@pytest.fixture
def bloqueo_login_activo(monkeypatch):
    """Activa el bloqueo de S3 y limpia contadores antes y después del test."""
    import services.login_lockout

    monkeypatch.setitem(manngo_app.config, "BLOQUEO_LOGIN_ACTIVO", True)
    services.login_lockout.reiniciar()
    try:
        yield
    finally:
        services.login_lockout.reiniciar()


# ---------------------------------------------------------------------------
# S1: IP real del cliente
# ---------------------------------------------------------------------------


def test_s1_leer_trusted_proxy_hops_defecto_y_validacion():
    """S1: valor por defecto según entorno y rechazo de valores fuera de 0..3."""
    assert app_module.leer_trusted_proxy_hops({}, is_production=True) == 1
    assert app_module.leer_trusted_proxy_hops({}, is_production=False) == 0

    for esperado in (0, 1, 2, 3):
        assert (
            app_module.leer_trusted_proxy_hops(
                {"TRUSTED_PROXY_HOPS": str(esperado)}, is_production=False
            )
            == esperado
        )
        assert (
            app_module.leer_trusted_proxy_hops(
                {"TRUSTED_PROXY_HOPS": str(esperado)}, is_production=True
            )
            == esperado
        )

    for invalido in ("abc", "-1", "4"):
        for is_prod in (False, True):
            with pytest.raises(RuntimeError) as exc_info:
                app_module.leer_trusted_proxy_hops(
                    {"TRUSTED_PROXY_HOPS": invalido}, is_production=is_prod
                )
            assert str(exc_info.value) == MENSAJE_PROXY_HOPS_INVALIDO


def test_s1_aplicar_proxy_fix_resuelve_ip_real_e_ignora_con_cero():
    """S1: hops=1 toma la última IP de X-Forwarded-For; hops=0 la ignora."""
    app_uno = Flask(__name__)
    app_module.aplicar_proxy_fix(app_uno, 1)

    @app_uno.route("/ip")
    def ip_uno():
        return {"remote_addr": request.remote_addr, "limiter_ip": get_remote_address()}

    resp_uno = app_uno.test_client().get(
        "/ip",
        headers={"X-Forwarded-For": "1.2.3.4, 5.6.7.8"},
        environ_base={"REMOTE_ADDR": "10.0.0.1"},
    )
    assert resp_uno.status_code == 200
    assert resp_uno.get_json() == {"remote_addr": "5.6.7.8", "limiter_ip": "5.6.7.8"}

    app_cero = Flask(__name__)
    wsgi_original = app_cero.wsgi_app
    app_module.aplicar_proxy_fix(app_cero, 0)
    assert app_cero.wsgi_app == wsgi_original

    @app_cero.route("/ip")
    def ip_cero():
        return {"remote_addr": request.remote_addr, "limiter_ip": get_remote_address()}

    resp_cero = app_cero.test_client().get(
        "/ip",
        headers={"X-Forwarded-For": "1.2.3.4, 5.6.7.8"},
        environ_base={"REMOTE_ADDR": "10.0.0.1"},
    )
    assert resp_cero.status_code == 200
    assert resp_cero.get_json() == {"remote_addr": "10.0.0.1", "limiter_ip": "10.0.0.1"}


def test_s1_limiter_separa_contadores_por_ip_real_detras_del_proxy(monkeypatch):
    """S1: el límite de /auth (10/minute) y el límite por defecto sin token usan la IP real."""
    monkeypatch.setenv("DEFAULT_RATE_LIMIT", "2 per minute")
    prueba = _app_con_limiter_en_memoria()
    app_module.aplicar_proxy_fix(prueba, 1)
    limiter = crear_limiter(prueba)

    @prueba.route("/publico")
    def publico():
        return {"ok": True}, 200

    @prueba.route("/auth-simulado", methods=["POST"])
    @limiter.limit("10/minute")
    def auth_simulado():
        return {"ok": True}, 200

    client = prueba.test_client()
    proxy = {"REMOTE_ADDR": "10.0.0.1"}

    # Límite por defecto sin token: dos clientes distintos detrás del mismo proxy no comparten contador.
    for _ in range(2):
        resp = client.get(
            "/publico", headers={"X-Forwarded-For": "198.51.100.10"}, environ_base=proxy
        )
        assert resp.status_code == 200
    assert (
        client.get(
            "/publico", headers={"X-Forwarded-For": "198.51.100.10"}, environ_base=proxy
        ).status_code
        == 429
    )
    # Falsificar una IP delante no evade el contador de 198.51.100.10.
    assert (
        client.get(
            "/publico",
            headers={"X-Forwarded-For": "203.0.113.99, 198.51.100.10"},
            environ_base=proxy,
        ).status_code
        == 429
    )
    assert (
        client.get(
            "/publico", headers={"X-Forwarded-For": "203.0.113.20"}, environ_base=proxy
        ).status_code
        == 200
    )

    # Límite de 10/minute (como /auth): dos IP distintas detrás del mismo proxy no comparten contador.
    for _ in range(10):
        resp = client.post(
            "/auth-simulado", headers={"X-Forwarded-For": "198.51.100.30"}, environ_base=proxy
        )
        assert resp.status_code == 200
    assert (
        client.post(
            "/auth-simulado", headers={"X-Forwarded-For": "198.51.100.30"}, environ_base=proxy
        ).status_code
        == 429
    )
    assert (
        client.post(
            "/auth-simulado", headers={"X-Forwarded-For": "203.0.113.40"}, environ_base=proxy
        ).status_code
        == 200
    )


# ---------------------------------------------------------------------------
# S2: Login sin comodines
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("username", ["Admin", " admin "])
def test_s2_login_insensible_a_mayusculas_y_espacios(test_client, username):
    """S2: /auth acepta el usuario completo sin distinguir mayúsculas ni espacios extremos."""
    response = test_client.post(LOGIN_PATH, json={"username": username, "password": "adminpass"})
    assert response.status_code == 200
    assert "access_token" in response.get_json()


@pytest.mark.parametrize("username", ["%", "adm%", "adm_n", "%admin%"])
def test_s2_login_rechaza_comodines_como_texto_literal(test_client, username):
    """S2: % y _ en /auth son texto literal y devuelven 401 con el mensaje estándar."""
    response = test_client.post(LOGIN_PATH, json={"username": username, "password": "adminpass"})
    assert response.status_code == 401
    assert response.get_json() == {"message": MENSAJE_CREDENCIALES}


# ---------------------------------------------------------------------------
# S3: Bloqueo por cuenta
# ---------------------------------------------------------------------------


def test_s3_bloqueo_tras_5_fallos_y_liberacion_tras_15_minutos(test_client, monkeypatch):
    """S3: 5 fallos bloquean la cuenta (incluso con clave correcta) durante 15 minutos."""
    assert manngo_app.config["BLOQUEO_LOGIN_ACTIVO"] is False

    import services.login_lockout

    monkeypatch.setitem(manngo_app.config, "BLOQUEO_LOGIN_ACTIVO", True)
    services.login_lockout.reiniciar()
    ahora = [time.time()]
    monkeypatch.setattr(time, "time", lambda: ahora[0])

    try:
        for _ in range(5):
            resp = test_client.post(
                LOGIN_PATH, json={"username": "admin", "password": "incorrecta"}
            )
            assert resp.status_code == 401
            assert resp.get_json() == {"message": MENSAJE_CREDENCIALES}

        # El 6.º intento falla con 429 tanto con contraseña incorrecta como correcta.
        resp_bloqueado_mal = test_client.post(
            LOGIN_PATH, json={"username": "admin", "password": "incorrecta"}
        )
        assert resp_bloqueado_mal.status_code == 429
        assert resp_bloqueado_mal.get_json() == {"message": MENSAJE_BLOQUEO}

        resp_bloqueado_bien = test_client.post(
            LOGIN_PATH, json={"username": "admin", "password": "adminpass"}
        )
        assert resp_bloqueado_bien.status_code == 429
        assert resp_bloqueado_bien.get_json() == {"message": MENSAJE_BLOQUEO}

        # A los 14 minutos sigue bloqueado.
        ahora[0] += 14 * 60
        resp_aun_bloqueado = test_client.post(
            LOGIN_PATH, json={"username": "admin", "password": "adminpass"}
        )
        assert resp_aun_bloqueado.status_code == 429
        assert resp_aun_bloqueado.get_json() == {"message": MENSAJE_BLOQUEO}

        # Pasados los 15 minutos se permite iniciar sesión de nuevo.
        ahora[0] += 61
        resp_liberado = test_client.post(
            LOGIN_PATH, json={"username": "admin", "password": "adminpass"}
        )
        assert resp_liberado.status_code == 200
        assert "access_token" in resp_liberado.get_json()
    finally:
        services.login_lockout.reiniciar()


def test_s3_normalizacion_comparte_contador(test_client, bloqueo_login_activo):
    """S3: variantes con mayúsculas o espacios extremos comparten el mismo contador."""
    variantes = ("Admin", " admin ", "ADMIN", "Admin ", " admin")
    for variante in variantes:
        resp = test_client.post(LOGIN_PATH, json={"username": variante, "password": "incorrecta"})
        assert resp.status_code == 401

    resp_bloqueado = test_client.post(
        LOGIN_PATH, json={"username": "admin", "password": "adminpass"}
    )
    assert resp_bloqueado.status_code == 429
    assert resp_bloqueado.get_json() == {"message": MENSAJE_BLOQUEO}


def test_s3_solo_cuentan_401_exito_no_suma_ni_reinicia(test_client, bloqueo_login_activo):
    """S3: solo cuentan las respuestas 401; los 400 y los 200 no suman ni reinician."""
    # Peticiones 400 (sin contraseña) no suman al contador.
    for _ in range(5):
        resp_400 = test_client.post(LOGIN_PATH, json={"username": "admin"})
        assert resp_400.status_code == 400

    # Logins exitosos (200) no suman al contador.
    for _ in range(5):
        resp_ok = test_client.post(
            LOGIN_PATH, json={"username": "admin", "password": "adminpass"}
        )
        assert resp_ok.status_code == 200

    # 3 fallos + 1 éxito + 2 fallos = 5 fallos (el éxito no reinició ni sumó).
    for _ in range(3):
        resp = test_client.post(LOGIN_PATH, json={"username": "admin", "password": "incorrecta"})
        assert resp.status_code == 401

    resp_medio = test_client.post(LOGIN_PATH, json={"username": "admin", "password": "adminpass"})
    assert resp_medio.status_code == 200

    for _ in range(2):
        resp = test_client.post(LOGIN_PATH, json={"username": "admin", "password": "incorrecta"})
        assert resp.status_code == 401

    resp_bloqueado = test_client.post(
        LOGIN_PATH, json={"username": "admin", "password": "adminpass"}
    )
    assert resp_bloqueado.status_code == 429
    assert resp_bloqueado.get_json() == {"message": MENSAJE_BLOQUEO}


def test_s3_usuario_inexistente_y_aislamiento_entre_cuentas(test_client, bloqueo_login_activo):
    """S3: usuarios inexistentes bloquean igual y un usuario bloqueado no afecta a otro."""
    for _ in range(5):
        resp = test_client.post(
            LOGIN_PATH, json={"username": "inexistente_s3", "password": "incorrecta"}
        )
        assert resp.status_code == 401
        assert resp.get_json() == {"message": MENSAJE_CREDENCIALES}

    resp_inexistente_429 = test_client.post(
        LOGIN_PATH, json={"username": "inexistente_s3", "password": "incorrecta"}
    )
    assert resp_inexistente_429.status_code == 429
    assert resp_inexistente_429.get_json() == {"message": MENSAJE_BLOQUEO}

    # Bloquear admin no impide autenticar a vendedor.
    for _ in range(5):
        resp = test_client.post(LOGIN_PATH, json={"username": "admin", "password": "incorrecta"})
        assert resp.status_code == 401
    assert (
        test_client.post(
            LOGIN_PATH, json={"username": "admin", "password": "adminpass"}
        ).status_code
        == 429
    )

    resp_vendedor = test_client.post(
        LOGIN_PATH, json={"username": "vendedor", "password": "ventapass"}
    )
    assert resp_vendedor.status_code == 200
    assert "access_token" in resp_vendedor.get_json()


# ---------------------------------------------------------------------------
# S4: Reportes financieros y exportación de clientes solo para admin y gerente
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("endpoint", ENDPOINTS_S4)
def test_s4_rol_usuario_recibe_403_estandar(test_client, cliente_con_proyeccion, endpoint):
    """S4: rol usuario recibe 403 con el cuerpo estándar de rol_requerido en los 6 endpoints."""
    headers = _auth_headers(test_client, "vendedor", "ventapass")
    response = test_client.get(endpoint, headers=headers)

    assert response.status_code == 403
    body = response.get_json()
    assert set(body.keys()) == {"error", "mensaje", "required_roles", "current_role"}
    assert body["error"] == "Acceso denegado"
    assert body["mensaje"] == "No tiene permisos suficientes para esta acción"
    assert body["current_role"] == "usuario"
    assert isinstance(body["required_roles"], list)
    assert len(body["required_roles"]) == 2
    assert set(body["required_roles"]) == {"admin", "gerente"}


@pytest.mark.parametrize("endpoint", ENDPOINTS_S4)
def test_s4_rol_gerente_conserva_acceso(
    test_client, gerente_user, cliente_con_proyeccion, endpoint
):
    """S4: rol gerente sigue accediendo a los 6 endpoints financieros y de exportación."""
    username, password = gerente_user
    headers = _auth_headers(test_client, username, password)
    response = test_client.get(endpoint, headers=headers)

    assert response.status_code != 403
    assert response.status_code == 200


@pytest.mark.parametrize("endpoint", ENDPOINTS_NO_RESTRINGIDOS_S4)
def test_s4_rol_usuario_conserva_acceso_en_endpoints_no_restringidos(test_client, endpoint):
    """S4: /clientes/proyecciones, /dashboard y reportes de producción no cambian para usuario."""
    headers = _auth_headers(test_client, "vendedor", "ventapass")
    response = test_client.get(endpoint, headers=headers)

    assert response.status_code != 403
    assert response.status_code == 200


# ---------------------------------------------------------------------------
# S5: Documentación de la API cerrada en producción
# ---------------------------------------------------------------------------


def test_s5_registrar_swagger_en_produccion_devuelve_404_json():
    """S5: con is_production=True no se registran rutas de documentación y devuelven 404 JSON."""
    target_app = Flask(__name__)
    target_app.register_error_handler(404, app_module.handle_not_found_error)

    app_module.registrar_swagger(target_app, is_production=True)

    reglas = {regla.rule for regla in target_app.url_map.iter_rules()}
    assert "/apidocs/" not in reglas
    assert "/apispec_1.json" not in reglas
    assert not any("flasgger_static" in regla for regla in reglas)

    client = target_app.test_client()
    for ruta in RUTAS_SWAGGER:
        resp = client.get(ruta)
        assert resp.status_code == 404, f"{ruta} respondió {resp.status_code}"
        assert resp.get_json() == {"error": "Recurso no encontrado"}


def test_s5_registrar_swagger_fuera_de_produccion_registra_rutas():
    """S5: con is_production=False se registran las rutas de documentación de Flasgger."""
    target_app = Flask(__name__)
    target_app.config["SWAGGER"] = dict(manngo_app.config["SWAGGER"])

    swagger_app_prev = getattr(extensions.swagger, "app", None)
    swagger_config_prev = copy.deepcopy(getattr(extensions.swagger, "config", None))
    try:
        app_module.registrar_swagger(target_app, is_production=False)
        client = target_app.test_client()
        assert client.get("/apidocs/").status_code == 200
        assert client.get("/apispec_1.json").status_code == 200
        assert client.get("/flasgger_static/swagger-ui.css").status_code == 200
        assert client.get("/apidocs").status_code != 404
    finally:
        if swagger_app_prev is not None:
            extensions.swagger.app = swagger_app_prev
        if swagger_config_prev is not None:
            extensions.swagger.config = swagger_config_prev


# ---------------------------------------------------------------------------
# Comportamientos existentes que deben permanecer iguales
# ---------------------------------------------------------------------------


def test_existente_auth_credenciales_correctas_devuelve_200_con_token(test_client):
    """Regresión: /auth con credenciales correctas devuelve 200 con access_token."""
    response = test_client.post(LOGIN_PATH, json={"username": "admin", "password": "adminpass"})
    assert response.status_code == 200
    data = response.get_json()
    assert isinstance(data.get("access_token"), str)
    assert data["access_token"]


def test_existente_auth_password_incorrecta_devuelve_401(test_client):
    """Regresión: /auth con contraseña incorrecta devuelve 401 con mensaje estándar."""
    response = test_client.post(LOGIN_PATH, json={"username": "admin", "password": "incorrecta"})
    assert response.status_code == 401
    assert response.get_json() == {"message": MENSAJE_CREDENCIALES}


def test_existente_auth_bloqueo_apagado_mas_de_5_fallos_no_da_429(test_client):
    """Regresión: con el bloqueo apagado por defecto en tests, más de 5 fallos no producen 429."""
    for _ in range(6):
        resp = test_client.post(LOGIN_PATH, json={"username": "admin", "password": "incorrecta"})
        assert resp.status_code == 401
        assert resp.get_json() == {"message": MENSAJE_CREDENCIALES}


@pytest.mark.parametrize("endpoint", ENDPOINTS_S4)
def test_existente_admin_accede_a_los_6_endpoints_s4(
    test_client, cliente_con_proyeccion, endpoint
):
    """Regresión: admin no recibe 403 en ninguno de los 6 endpoints restringidos por S4."""
    headers = _auth_headers(test_client, "admin", "adminpass")
    response = test_client.get(endpoint, headers=headers)

    assert response.status_code != 403
    assert response.status_code == 200


def test_existente_rol_usuario_accede_a_clientes(test_client):
    """Regresión: el rol usuario sigue pudiendo consultar GET /clientes."""
    headers = _auth_headers(test_client, "vendedor", "ventapass")
    response = test_client.get("/clientes", headers=headers)

    assert response.status_code == 200
    assert "data" in response.get_json()


def test_existente_swagger_responde_200_fuera_de_produccion(test_client):
    """Regresión: fuera de producción /apidocs/ y /apispec_1.json responden 200."""
    resp_docs = test_client.get("/apidocs/")
    assert resp_docs.status_code == 200

    resp_spec = test_client.get("/apispec_1.json")
    assert resp_spec.status_code == 200
    assert isinstance(resp_spec.get_json(), dict)
