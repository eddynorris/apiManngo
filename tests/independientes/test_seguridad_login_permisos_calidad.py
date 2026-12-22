"""Revisión de calidad independiente para «Seguridad: login y permisos de reportes» (S1-S5)."""

import pytest
from flask import Flask, request
from flask_jwt_extended import JWTManager, create_access_token
from flask_limiter.util import get_remote_address
from flask_restful import Api
from limits.storage import RedisStorage
from werkzeug.security import generate_password_hash

import app as app_module
from app import app as manngo_app
from app import crear_limiter
from common import AUTH_VERSION_CLAIM
from extensions import db
from models import Users
from resources import init_resources
from services import login_lockout

LOGIN_PATH = "/auth"
MENSAJE_CREDENCIALES = "Credenciales inválidas"
MENSAJE_BLOQUEO = "Demasiados intentos fallidos. Intenta nuevamente en 15 minutos."

ENDPOINTS_S4 = (
    "/reportes/ventas-presentacion",
    "/reportes/resumen-financiero",
    "/reportes/unificado",
    "/reportes/depositos-historial",
    "/clientes/exportar",
    "/clientes/proyecciones/exportar",
)


def _auth_headers(client, username, password):
    response = client.post(LOGIN_PATH, json={"username": username, "password": password})
    assert response.status_code == 200, response.get_data(as_text=True)
    return {"Authorization": f"Bearer {response.get_json()['access_token']}"}


def _app_auth_real_con_ip_real_y_limiter(monkeypatch):
    """Arma una app Flask con el mismo cableado de app.py: aplicar_ip_real + Limiter + init_resources."""
    monkeypatch.setenv("DEFAULT_RATE_LIMIT", "200 per day;50 per hour")
    prueba = Flask(__name__)
    prueba.config.update(
        TESTING=True,
        JWT_SECRET_KEY="clave-secreta-pruebas-calidad-seg-32-chars",
        RATELIMIT_ENABLED=True,
        RATELIMIT_STORAGE_URI="memory://",
        RATELIMIT_STRATEGY="fixed-window",
        RATELIMIT_SWALLOW_ERRORS=False,
        RATELIMIT_IN_MEMORY_FALLBACK_ENABLED=False,
        RATELIMIT_IN_MEMORY_FALLBACK=None,
        BLOQUEO_LOGIN_ACTIVO=False,
    )
    app_module.aplicar_ip_real(prueba, is_production=True)
    JWTManager(prueba)
    limiter = crear_limiter(prueba)
    api = Api(prueba)
    with prueba.app_context():
        init_resources(api, limiter=limiter)
    return prueba


@pytest.fixture
def bloqueo_login_activo(monkeypatch):
    """Activa el bloqueo de S3 y limpia los contadores en memoria antes y después."""
    monkeypatch.setitem(manngo_app.config, "BLOQUEO_LOGIN_ACTIVO", True)
    login_lockout.reiniciar()
    try:
        yield
    finally:
        login_lockout.reiniciar()


# ---------------------------------------------------------------------------
# Defectos reales detectados (xfail strict=True)
# ---------------------------------------------------------------------------


def test_bug_s1_auth_real_no_aplica_limite_10_por_minuto_por_ip(monkeypatch):
    """S1: el /auth real cableado con init_resources debe limitar a 10/minute por IP real (X-Real-IP)."""
    prueba = _app_auth_real_con_ip_real_y_limiter(monkeypatch)
    client = prueba.test_client()
    proxy = {"REMOTE_ADDR": "10.0.0.1"}

    for _ in range(10):
        resp = client.post(
            LOGIN_PATH,
            json={"username": "", "password": "x"},
            headers={"X-Real-IP": "198.51.100.10"},
            environ_base=proxy,
        )
        assert resp.status_code != 429

    resp_11 = client.post(
        LOGIN_PATH,
        json={"username": "", "password": "x"},
        headers={"X-Real-IP": "198.51.100.10"},
        environ_base=proxy,
    )
    assert resp_11.status_code == 429

    # Cambiar X-Forwarded-For no evade el límite de 10/minute en /auth.
    resp_con_xff = client.post(
        LOGIN_PATH,
        json={"username": "", "password": "x"},
        headers={"X-Real-IP": "198.51.100.10", "X-Forwarded-For": "203.0.113.99"},
        environ_base=proxy,
    )
    assert resp_con_xff.status_code == 429

    resp_otra_ip = client.post(
        LOGIN_PATH,
        json={"username": "", "password": "x"},
        headers={"X-Real-IP": "203.0.113.20"},
        environ_base=proxy,
    )
    assert resp_otra_ip.status_code != 429


def test_bug_s1_auth_con_jwt_valido_sigue_contando_por_ip_real(monkeypatch):
    """S1: el límite de /auth debe contarse por IP real (X-Real-IP) incluso con un JWT válido."""
    prueba = _app_auth_real_con_ip_real_y_limiter(monkeypatch)
    with prueba.app_context():
        token = create_access_token(identity="99")

    client = prueba.test_client()
    proxy = {"REMOTE_ADDR": "10.0.0.1"}

    for _ in range(10):
        resp = client.post(
            LOGIN_PATH,
            json={"username": "", "password": "x"},
            headers={"X-Real-IP": "198.51.100.50"},
            environ_base=proxy,
        )
        assert resp.status_code != 429

    # Misma IP con Bearer válido no debe evadir el límite de 10/minute de /auth.
    resp_misma_ip_con_jwt = client.post(
        LOGIN_PATH,
        json={"username": "", "password": "x"},
        headers={
            "X-Real-IP": "198.51.100.50",
            "Authorization": f"Bearer {token}",
        },
        environ_base=proxy,
    )
    assert resp_misma_ip_con_jwt.status_code == 429

    # Otra IP detrás del mismo proxy con el mismo token no debe compartir contador.
    resp_otra_ip_con_jwt = client.post(
        LOGIN_PATH,
        json={"username": "", "password": "x"},
        headers={
            "X-Real-IP": "203.0.113.60",
            "Authorization": f"Bearer {token}",
        },
        environ_base=proxy,
    )
    assert resp_otra_ip_con_jwt.status_code != 429


def test_bug_s3_password_null_revela_existencia_de_usuario_y_evita_bloqueo(
    test_client, bloqueo_login_activo
):
    """S3: password null (o [null]) no debe devolver 500 ni distinguir usuarios existentes de inexistentes."""
    for valor_password in (None, [None]):
        login_lockout.reiniciar()
        resp_existente = test_client.post(
            LOGIN_PATH, json={"username": "admin", "password": valor_password}
        )
        resp_inexistente = test_client.post(
            LOGIN_PATH, json={"username": "fantasma_s3_null", "password": valor_password}
        )

        assert resp_existente.status_code != 500
        assert resp_inexistente.status_code != 500
        assert resp_existente.status_code == resp_inexistente.status_code
        assert resp_existente.get_json() == resp_inexistente.get_json()

        if resp_existente.status_code == 401:
            for _ in range(4):
                assert (
                    test_client.post(
                        LOGIN_PATH, json={"username": "admin", "password": valor_password}
                    ).status_code
                    == 401
                )
                assert (
                    test_client.post(
                        LOGIN_PATH,
                        json={"username": "fantasma_s3_null", "password": valor_password},
                    ).status_code
                    == 401
                )
            assert (
                test_client.post(
                    LOGIN_PATH, json={"username": "admin", "password": "adminpass"}
                ).status_code
                == 429
            )
            assert (
                test_client.post(
                    LOGIN_PATH, json={"username": "fantasma_s3_null", "password": "x"}
                ).status_code
                == 429
            )


def test_bug_s2_s3_username_null_o_json_escalar_devuelve_500_en_vez_de_400(test_client):
    """S2/S3: username null, [null] o JSON escalar deben rechazarse con 400, nunca con 500."""
    resp_null = test_client.post(LOGIN_PATH, json={"username": None, "password": "x"})
    assert resp_null.status_code == 400

    resp_lista_null = test_client.post(LOGIN_PATH, json={"username": [None], "password": "x"})
    assert resp_lista_null.status_code == 400

    resp_escalar = test_client.post(
        LOGIN_PATH, data='"admin"', content_type="application/json"
    )
    assert resp_escalar.status_code == 400


# ---------------------------------------------------------------------------
# Invariantes de alto riesgo no cubiertas por los tests existentes
# ---------------------------------------------------------------------------


def test_s1_dos_cabeceras_x_real_ip_caen_a_remote_addr():
    """S1: dos cabeceras X-Real-IP en la misma petición no son una única IP válida y caen a REMOTE_ADDR."""
    prueba = Flask(__name__)
    app_module.aplicar_ip_real(prueba, is_production=True)

    @prueba.route("/ip")
    def ip():
        return {"remote_addr": request.remote_addr, "limiter_ip": get_remote_address()}

    client = prueba.test_client()
    proxy = {"REMOTE_ADDR": "10.0.0.1"}

    casos_duplicados = (
        [("X-Real-IP", "5.6.7.8"), ("X-Real-IP", "9.9.9.9")],
        [("X-Real-IP", "5.6.7.8"), ("X-Real-IP", "5.6.7.8")],
        [("X-Real-IP", "5.6.7.8"), ("x-real-ip", "9.9.9.9")],
        [("X-Real-IP", "2001:db8::1"), ("X-Real-IP", "2001:db8::2")],
    )
    for headers in casos_duplicados:
        resp = client.get("/ip", headers=headers, environ_base=proxy)
        assert resp.status_code == 200
        assert resp.get_json() == {"remote_addr": "10.0.0.1", "limiter_ip": "10.0.0.1"}


def test_s1_ipv6_variantes_validas_invalidas_y_limite_por_ip(monkeypatch):
    """S1: IPv6 canónicas válidas, formatos IPv6/puerto/CIDR inválidos, fallback IPv6 y limiter."""
    monkeypatch.setenv("DEFAULT_RATE_LIMIT", "2 per minute")
    prueba = Flask(__name__)
    prueba.config.update(
        RATELIMIT_ENABLED=True,
        RATELIMIT_STORAGE_URI="memory://",
        RATELIMIT_STRATEGY="fixed-window",
        RATELIMIT_SWALLOW_ERRORS=False,
        RATELIMIT_IN_MEMORY_FALLBACK_ENABLED=False,
        RATELIMIT_IN_MEMORY_FALLBACK=None,
    )
    app_module.aplicar_ip_real(prueba, is_production=True)
    limiter = crear_limiter(prueba)

    @prueba.route("/ip")
    @limiter.exempt
    def ip():
        return {"remote_addr": request.remote_addr, "limiter_ip": get_remote_address()}

    @prueba.route("/publico")
    def publico():
        return {"ok": True}, 200

    client = prueba.test_client()
    proxy = {"REMOTE_ADDR": "10.0.0.1"}

    for ipv6_valida in ("::1", "2001:db8:85a3::8a2e:370:7334", "fe80::1"):
        resp = client.get("/ip", headers={"X-Real-IP": ipv6_valida}, environ_base=proxy)
        assert resp.status_code == 200
        assert resp.get_json() == {"remote_addr": ipv6_valida, "limiter_ip": ipv6_valida}

    for invalida in (
        "[2001:db8::1]",
        "[2001:db8::1]:443",
        "2001:db8::1/64",
        "2001:db8:::1",
        "5.6.7.8:8080",
        "5.6.7.8/24",
    ):
        resp = client.get("/ip", headers={"X-Real-IP": invalida}, environ_base=proxy)
        assert resp.status_code == 200
        assert resp.get_json() == {"remote_addr": "10.0.0.1", "limiter_ip": "10.0.0.1"}

    # Fallback a REMOTE_ADDR IPv6 cuando X-Real-IP es inválida.
    resp_fallback_v6 = client.get(
        "/ip", headers={"X-Real-IP": "abc"}, environ_base={"REMOTE_ADDR": "::1"}
    )
    assert resp_fallback_v6.status_code == 200
    assert resp_fallback_v6.get_json() == {"remote_addr": "::1", "limiter_ip": "::1"}

    # Dos clientes IPv6 distintos detrás del mismo proxy tienen contadores separados.
    for _ in range(2):
        assert (
            client.get(
                "/publico", headers={"X-Real-IP": "2001:db8::1"}, environ_base=proxy
            ).status_code
            == 200
        )
    assert (
        client.get(
            "/publico", headers={"X-Real-IP": "2001:db8::1"}, environ_base=proxy
        ).status_code
        == 429
    )
    assert (
        client.get(
            "/publico",
            headers={"X-Real-IP": "2001:db8::1", "X-Forwarded-For": "2001:db8::99"},
            environ_base=proxy,
        ).status_code
        == 429
    )
    assert (
        client.get(
            "/publico", headers={"X-Real-IP": "2001:db8::2"}, environ_base=proxy
        ).status_code
        == 200
    )


def test_s1_valores_muy_largos_y_caracteres_raros_caen_a_remote_addr():
    """S1: valores muy largos, caracteres de control, Unicode o inyecciones caen a REMOTE_ADDR sin fallar."""
    prueba = Flask(__name__)
    app_module.aplicar_ip_real(prueba, is_production=True)

    @prueba.route("/ip")
    def ip():
        return {"remote_addr": request.remote_addr, "limiter_ip": get_remote_address()}

    client = prueba.test_client()
    proxy = {"REMOTE_ADDR": "10.0.0.1"}

    valores_header = (
        "1" * 10_000,
        "5.6.7.8," * 1000 + "5.6.7.8",
        " " * 10_000,
        "5.6.7.8; DROP TABLE users;--",
        "<script>5.6.7.8</script>",
        "5.6.7.8 9.9.9.9",
        "5.6.7.8\t9.9.9.9",
        "5.6.7",
        "01.02.03.04",
    )
    for valor in valores_header:
        resp = client.get("/ip", headers={"X-Real-IP": valor}, environ_base=proxy)
        assert resp.status_code == 200
        assert resp.get_json() == {"remote_addr": "10.0.0.1", "limiter_ip": "10.0.0.1"}

    valores_environ = (
        "5.6.7.8\x00",
        "5.6.7.8\r\nX-Injected: 1",
        "5.6.7.8\u00e9",
        "5.6.7.8🔥",
        "５.６.７.８",
    )
    for valor in valores_environ:
        resp = client.get(
            "/ip",
            environ_base={"REMOTE_ADDR": "10.0.0.1", "HTTP_X_REAL_IP": valor},
        )
        assert resp.status_code == 200
        assert resp.get_json() == {"remote_addr": "10.0.0.1", "limiter_ip": "10.0.0.1"}


def test_s2_usuarios_con_comodines_literales_y_mayusculas_en_bd(test_client):
    """S2: % y _ en nombres reales de BD se comparan literal; espacios internos y comodines no coinciden."""
    creados = [
        Users(username="user_lit_1", password=generate_password_hash("pass_lit1"), rol="usuario"),
        Users(username="50%off_s2", password=generate_password_hash("pass_lit2"), rol="usuario"),
        Users(username="MixCaseS2", password=generate_password_hash("pass_lit3"), rol="usuario"),
    ]
    db.session.add_all(creados)
    db.session.commit()
    ids = [u.id for u in creados]
    try:
        assert (
            test_client.post(
                LOGIN_PATH, json={"username": "USER_LIT_1", "password": "pass_lit1"}
            ).status_code
            == 200
        )
        assert (
            test_client.post(
                LOGIN_PATH, json={"username": "userXlitX1", "password": "pass_lit1"}
            ).status_code
            == 401
        )
        assert (
            test_client.post(
                LOGIN_PATH, json={"username": "50%OFF_S2", "password": "pass_lit2"}
            ).status_code
            == 200
        )
        assert (
            test_client.post(
                LOGIN_PATH, json={"username": "5000off_s2", "password": "pass_lit2"}
            ).status_code
            == 401
        )
        assert (
            test_client.post(
                LOGIN_PATH, json={"username": "mixcases2", "password": "pass_lit3"}
            ).status_code
            == 200
        )

        for invalido in ("_____", "admin%", r"\admin", "ad min"):
            resp = test_client.post(
                LOGIN_PATH, json={"username": invalido, "password": "adminpass"}
            )
            assert resp.status_code == 401
            assert resp.get_json() == {"message": MENSAJE_CREDENCIALES}

        resp_espacios = test_client.post(
            LOGIN_PATH, json={"username": "   ", "password": "adminpass"}
        )
        assert resp_espacios.status_code == 400
    finally:
        db.session.rollback()
        for uid in ids:
            obj = db.session.get(Users, uid)
            if obj is not None:
                db.session.delete(obj)
        db.session.commit()


def test_s3_no_se_evade_bloqueo_por_query_string_lista_o_whitespace_unicode(
    test_client, bloqueo_login_activo
):
    """S3: una cuenta bloqueada no puede evadir el 429 vía query string, form, lista JSON o espacios Unicode."""
    for _ in range(5):
        resp = test_client.post(LOGIN_PATH, json={"username": "admin", "password": "incorrecta"})
        assert resp.status_code == 401

    # Query string con cuerpo JSON vacío (fallback values de reqparse) sigue bloqueado.
    resp_qs_json = test_client.post(f"{LOGIN_PATH}?username=admin&password=adminpass", json={})
    assert resp_qs_json.status_code == 429
    assert resp_qs_json.get_json() == {"message": MENSAJE_BLOQUEO}

    # Lista JSON con el nombre de usuario bloqueado tampoco evade el bloqueo.
    resp_lista = test_client.post(
        LOGIN_PATH, json={"username": ["admin", "otro"], "password": "adminpass"}
    )
    assert resp_lista.status_code == 429
    assert resp_lista.get_json() == {"message": MENSAJE_BLOQUEO}

    # Variantes con tabs, saltos de línea o espacio duro (NBSP) comparten el bloqueo.
    for variante in ("\tADMIN\n", "\u00a0Admin\u00a0"):
        resp_var = test_client.post(
            LOGIN_PATH, json={"username": variante, "password": "adminpass"}
        )
        assert resp_var.status_code == 429
        assert resp_var.get_json() == {"message": MENSAJE_BLOQUEO}

    # Form data o query string sin JSON nunca autentican (415).
    resp_form = test_client.post(
        LOGIN_PATH, data={"username": "admin", "password": "adminpass"}
    )
    assert resp_form.status_code != 200
    resp_qs = test_client.post(f"{LOGIN_PATH}?username=admin&password=adminpass")
    assert resp_qs.status_code != 200


def test_s3_fallo_en_almacenamiento_de_bloqueo_cierra_login_fail_closed(
    test_client, bloqueo_login_activo, monkeypatch
):
    """S3: si el almacenamiento del bloqueo falla, /auth no deja pasar el login ni devuelve 200."""
    # Inicializar el almacenamiento en memoria para inyectar fallos controlados.
    assert (
        test_client.post(LOGIN_PATH, json={"username": "probe_s3", "password": "x"}).status_code
        == 401
    )
    storage = login_lockout._limitador().storage

    def _almacenamiento_caido(*args, **kwargs):
        raise RuntimeError("Redis no disponible")

    monkeypatch.setattr(storage, "get", _almacenamiento_caido)
    resp_con_clave_correcta = test_client.post(
        LOGIN_PATH, json={"username": "admin", "password": "adminpass"}
    )
    assert resp_con_clave_correcta.status_code == 500
    assert "access_token" not in (resp_con_clave_correcta.get_json() or {})

    monkeypatch.undo()
    monkeypatch.setitem(manngo_app.config, "BLOQUEO_LOGIN_ACTIVO", True)
    monkeypatch.setattr(storage, "incr", _almacenamiento_caido)
    resp_al_registrar_fallo = test_client.post(
        LOGIN_PATH, json={"username": "admin", "password": "incorrecta"}
    )
    assert resp_al_registrar_fallo.status_code == 500


def test_s3_frontera_4_fallos_permite_login_y_nombres_largos_o_especiales_bloquean(
    test_client, bloqueo_login_activo
):
    """S3: 4 fallos aún permiten login correcto; nombres muy largos, emoji/HTML y no-texto bloquean al 6.º."""
    for _ in range(4):
        assert (
            test_client.post(
                LOGIN_PATH, json={"username": "admin", "password": "incorrecta"}
            ).status_code
            == 401
        )
    resp_quinto_ok = test_client.post(
        LOGIN_PATH, json={"username": "admin", "password": "adminpass"}
    )
    assert resp_quinto_ok.status_code == 200
    assert "access_token" in resp_quinto_ok.get_json()

    for raro in ("u" * 5000, "<script>🔥</script>", 123456, {"k": "v"}):
        for _ in range(5):
            r_fallo = test_client.post(LOGIN_PATH, json={"username": raro, "password": "x"})
            assert r_fallo.status_code == 401
            assert r_fallo.get_json() == {"message": MENSAJE_CREDENCIALES}
        r_bloq = test_client.post(LOGIN_PATH, json={"username": raro, "password": "x"})
        assert r_bloq.status_code == 429
        assert r_bloq.get_json() == {"message": MENSAJE_BLOQUEO}


def test_s3_lockout_usa_backend_redis_configurado_y_reiniciar_es_seguro(monkeypatch):
    """S3: login_lockout toma el backend Redis de RATELIMIT_STORAGE_URI y reiniciar() no intenta borrar Redis."""
    estado_previo = dict(login_lockout._estado)
    try:
        for uri in ("redis://127.0.0.1:6379/0", "rediss://redis.example:6379/0"):
            monkeypatch.setitem(manngo_app.config, "RATELIMIT_STORAGE_URI", uri)
            with manngo_app.app_context():
                lim = login_lockout._limitador()
                assert isinstance(lim.storage, RedisStorage)
                login_lockout.reiniciar()
    finally:
        with login_lockout._candado:
            login_lockout._estado.update(estado_previo)


def test_s4_metodos_alternativos_barra_final_y_sin_token_no_evaden_permisos(test_client):
    """S4: HEAD, barra final, POST, sin token o filtros vacíos no evaden el 403 de los 6 endpoints."""
    headers_usuario = _auth_headers(test_client, "vendedor", "ventapass")

    for endpoint in ENDPOINTS_S4:
        assert test_client.get(endpoint).status_code == 401
        assert test_client.head(endpoint, headers=headers_usuario).status_code == 403
        assert test_client.get(f"{endpoint}/", headers=headers_usuario).status_code == 404
        assert test_client.post(endpoint, headers=headers_usuario).status_code == 405

    for export_ep in ("/clientes/exportar", "/clientes/proyecciones/exportar"):
        resp = test_client.get(f"{export_ep}?ciudad=CiudadInexistenteXYZ", headers=headers_usuario)
        assert resp.status_code == 403
        assert resp.get_json()["current_role"] == "usuario"


def test_s4_roles_inesperados_sin_almacen_y_claim_forjado_rechazados(test_client):
    """S4: roles no autorizados (operador, ADMIN), usuario sin almacén y JWT con rol forjado son rechazados."""
    creados = [
        Users(username="operador_s4", password=generate_password_hash("op_pass1"), rol="operador"),
        Users(username="admin_mayus_s4", password=generate_password_hash("am_pass1"), rol="ADMIN"),
        Users(
            username="usuario_sin_alm_s4",
            password=generate_password_hash("ua_pass1"),
            rol="usuario",
            almacen_id=None,
        ),
    ]
    db.session.add_all(creados)
    db.session.commit()
    ids = [u.id for u in creados]
    usuario_sin_alm = creados[2]
    try:
        headers_por_rol = [
            ("operador", _auth_headers(test_client, "operador_s4", "op_pass1")),
            ("ADMIN", _auth_headers(test_client, "admin_mayus_s4", "am_pass1")),
            ("usuario", _auth_headers(test_client, "usuario_sin_alm_s4", "ua_pass1")),
        ]
        token_forjado = create_access_token(
            identity=str(usuario_sin_alm.id),
            additional_claims={
                "username": usuario_sin_alm.username,
                "rol": "admin",
                "almacen_id": None,
                AUTH_VERSION_CLAIM: 0,
            },
        )
        headers_forjado = {"Authorization": f"Bearer {token_forjado}"}

        for endpoint in ENDPOINTS_S4:
            for rol_esperado, headers in headers_por_rol:
                resp = test_client.get(endpoint, headers=headers)
                assert resp.status_code == 403
                body = resp.get_json()
                assert body["error"] == "Acceso denegado"
                assert body["current_role"] == rol_esperado
                assert set(body["required_roles"]) == {"admin", "gerente"}

            resp_forjado = test_client.get(endpoint, headers=headers_forjado)
            assert resp_forjado.status_code == 401
    finally:
        db.session.rollback()
        for uid in ids:
            obj = db.session.get(Users, uid)
            if obj is not None:
                db.session.delete(obj)
        db.session.commit()


def test_s5_swagger_en_produccion_cerrado_con_api_restful_y_rutas_extra():
    """S5: en producción con Api(app) y PROPAGATE_EXCEPTIONS, todas las rutas Flasgger dan 404 JSON."""
    target_app = Flask(__name__)
    target_app.config["PROPAGATE_EXCEPTIONS"] = True
    Api(target_app)
    target_app.register_error_handler(404, app_module.handle_not_found_error)
    app_module.registrar_swagger(target_app, is_production=True)

    rutas = (
        "/apidocs",
        "/apidocs/",
        "/apidocs/index.html",
        "/apispec_1.json",
        "/flasgger_static/swagger-ui.css",
        "/oauth2-redirect.html",
    )
    client = target_app.test_client()
    for ruta in rutas:
        resp_get = client.get(ruta)
        assert resp_get.status_code == 404, f"GET {ruta} devolvió {resp_get.status_code}"
        assert resp_get.get_json() == {"error": "Recurso no encontrado"}
        assert client.head(ruta).status_code == 404
