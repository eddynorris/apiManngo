"""Pruebas independientes del contrato «Logs sin el token del bot de Telegram» (S1-S5)."""

from __future__ import annotations

import io
import logging
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest
import requests
from gunicorn.config import Config

from services.telegram_service import telegram_service
from utils.gunicorn_logging import LoggerSinSecretos, redactar_ruta
from utils.logger_config import setup_logging

RAIZ_REPO = Path(__file__).resolve().parents[2]

TOKEN_FALSO = "123456:TOKEN-FALSO-DE-PRUEBA-abcDEF"
SECRETO_WEBHOOK = "secreto-webhook-falso-123"
SECRETO_CABECERA = "cabecera-falsa-456789"
API_URL_FALSA = f"https://api.telegram.org/bot{TOKEN_FALSO}"

VARS_SECRETOS = (
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_WEBHOOK_SECRET",
    "TELEGRAM_BOT_SECRET_TOKEN",
)

METODOS_TELEGRAM = [
    pytest.param(
        lambda svc: svc.send_message(12345, "hola"),
        "sendMessage",
        "Error al enviar mensaje a Telegram",
        id="send_message",
    ),
    pytest.param(
        lambda svc: svc.send_document(12345, "guia.pdf", b"%PDF-1.4", caption="Guía"),
        "sendDocument",
        "Error al enviar documento a Telegram",
        id="send_document",
    ),
    pytest.param(
        lambda svc: svc.edit_message(12345, 99, "editado"),
        "editMessageText",
        "Error al editar mensaje en Telegram",
        id="edit_message",
    ),
    pytest.param(
        lambda svc: svc.answer_callback_query("cbq-1", text="Listo"),
        "answerCallbackQuery",
        "Error al responder callback query",
        id="answer_callback_query",
    ),
]


class _RespuestaFalsa:
    def __init__(self, *, status_code=200, payload=None, json_error=None, url=""):
        self.status_code = status_code
        self._payload = payload
        self._json_error = json_error
        self._url = url

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(
                f"{self.status_code} Client Error: Bad Request for url: {self._url}",
                response=self,
            )

    def json(self):
        if self._json_error is not None:
            raise self._json_error
        return self._payload


class _RecolectorRegistros(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.registros: list[logging.LogRecord] = []

    def emit(self, record):
        self.registros.append(record)


@contextmanager
def _capturar_logs(
    logger_objetivo,
    *,
    formato="%(levelname)s|%(name)s|%(message)s",
    nivel=logging.DEBUG,
    propagar=None,
):
    log = logging.getLogger(logger_objetivo) if isinstance(logger_objetivo, str) else logger_objetivo
    nivel_previo = log.level
    propagar_previo = log.propagate
    buffer = io.StringIO()
    handler = logging.StreamHandler(buffer)
    handler.setLevel(logging.DEBUG)
    handler.setFormatter(logging.Formatter(formato))
    log.setLevel(nivel)
    if propagar is not None:
        log.propagate = propagar
    log.addHandler(handler)
    try:
        yield buffer
    finally:
        log.removeHandler(handler)
        handler.close()
        log.setLevel(nivel_previo)
        log.propagate = propagar_previo


def _fijar_secretos(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN_FALSO)
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", SECRETO_WEBHOOK)
    monkeypatch.setenv("TELEGRAM_BOT_SECRET_TOKEN", SECRETO_CABECERA)


def _limpiar_secretos(monkeypatch):
    for nombre in VARS_SECRETOS:
        monkeypatch.delenv(nombre, raising=False)


def _entorno_subproceso_aislado():
    env = os.environ.copy()
    pythonpath_actual = env.get("PYTHONPATH", "")
    raiz = str(RAIZ_REPO)
    env["PYTHONPATH"] = f"{raiz}{os.pathsep}{pythonpath_actual}" if pythonpath_actual else raiz
    env["FLASK_ENV"] = "testing"
    env["MANNGO_OFFLINE_TESTS"] = "1"
    env["TELEGRAM_BOT_TOKEN"] = TOKEN_FALSO
    env["TELEGRAM_WEBHOOK_SECRET"] = SECRETO_WEBHOOK
    env["TELEGRAM_BOT_SECRET_TOKEN"] = SECRETO_CABECERA
    env.pop("LOG_LEVEL", None)
    return env


@pytest.fixture
def servicio_telegram_falso(monkeypatch):
    monkeypatch.setattr(telegram_service, "token", TOKEN_FALSO)
    monkeypatch.setattr(telegram_service, "api_url", API_URL_FALSA)
    return telegram_service


# ---------------------------------------------------------------------------
# S1: Fallos de Telegram registrados sin URL ni token
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("invocar", "endpoint", "prefijo"), METODOS_TELEGRAM)
def test_s1_rechazo_400_con_description(servicio_telegram_falso, monkeypatch, invocar, endpoint, prefijo):
    respuesta = _RespuestaFalsa(
        status_code=400,
        payload={
            "ok": False,
            "error_code": 400,
            "description": "Bad Request: can't parse entities",
        },
        url=f"{API_URL_FALSA}/{endpoint}",
    )
    monkeypatch.setattr("services.telegram_service.requests.post", lambda *a, **kw: respuesta)

    with _capturar_logs("services.telegram_service", propagar=False) as buf:
        resultado = invocar(servicio_telegram_falso)

    salida = buf.getvalue()
    lineas = salida.strip().splitlines()
    assert resultado is None
    assert lineas == [
        f"ERROR|services.telegram_service|{prefijo}: HTTPError 400: Bad Request: can't parse entities"
    ]
    assert TOKEN_FALSO not in salida
    assert "api.telegram.org" not in salida


@pytest.mark.parametrize(("invocar", "endpoint", "prefijo"), METODOS_TELEGRAM)
def test_s1_corte_de_red_solo_registra_tipo(servicio_telegram_falso, monkeypatch, invocar, endpoint, prefijo):
    def fallar_red(*args, **kwargs):
        raise requests.ConnectionError(
            "HTTPSConnectionPool(host='api.telegram.org', port=443): "
            f"Max retries exceeded with url: /bot{TOKEN_FALSO}/{endpoint}"
        )

    monkeypatch.setattr("services.telegram_service.requests.post", fallar_red)

    with _capturar_logs("services.telegram_service", propagar=False) as buf:
        resultado = invocar(servicio_telegram_falso)

    salida = buf.getvalue()
    lineas = salida.strip().splitlines()
    assert resultado is None
    assert lineas == [f"ERROR|services.telegram_service|{prefijo}: ConnectionError"]
    assert TOKEN_FALSO not in salida
    assert "api.telegram.org" not in salida


@pytest.mark.parametrize(("invocar", "endpoint", "prefijo"), METODOS_TELEGRAM)
@pytest.mark.parametrize(
    ("status_code", "payload", "json_error"),
    [
        pytest.param(
            502,
            None,
            requests.exceptions.JSONDecodeError("Expecting value", "<html>Bad Gateway</html>", 0),
            id="sin_json",
        ),
        pytest.param(
            400,
            {"ok": False, "error_code": 400},
            None,
            id="sin_description",
        ),
    ],
)
def test_s1_error_sin_json_o_sin_description_termina_en_codigo(
    servicio_telegram_falso,
    monkeypatch,
    invocar,
    endpoint,
    prefijo,
    status_code,
    payload,
    json_error,
):
    respuesta = _RespuestaFalsa(
        status_code=status_code,
        payload=payload,
        json_error=json_error,
        url=f"{API_URL_FALSA}/{endpoint}",
    )
    monkeypatch.setattr("services.telegram_service.requests.post", lambda *a, **kw: respuesta)

    with _capturar_logs("services.telegram_service", propagar=False) as buf:
        resultado = invocar(servicio_telegram_falso)

    salida = buf.getvalue()
    lineas = salida.strip().splitlines()
    assert resultado is None
    assert lineas == [f"ERROR|services.telegram_service|{prefijo}: HTTPError {status_code}"]
    assert TOKEN_FALSO not in salida
    assert "api.telegram.org" not in salida


@pytest.mark.parametrize(("invocar", "endpoint", "prefijo"), METODOS_TELEGRAM)
def test_s1_description_mayor_a_200_se_corta_a_200(
    servicio_telegram_falso, monkeypatch, invocar, endpoint, prefijo
):
    descripcion_larga = "Bad Request: " + ("x" * 187) + "MARCADOR_EXCEDENTE_NO_DEBE_SALIR"
    respuesta = _RespuestaFalsa(
        status_code=400,
        payload={
            "ok": False,
            "error_code": 400,
            "description": descripcion_larga,
        },
        url=f"{API_URL_FALSA}/{endpoint}",
    )
    monkeypatch.setattr("services.telegram_service.requests.post", lambda *a, **kw: respuesta)

    with _capturar_logs("services.telegram_service", propagar=False) as buf:
        resultado = invocar(servicio_telegram_falso)

    salida = buf.getvalue()
    lineas = salida.strip().splitlines()
    prefijo_esperado = f"ERROR|services.telegram_service|{prefijo}: HTTPError 400: "
    assert resultado is None
    assert len(lineas) == 1
    assert lineas[0].startswith(prefijo_esperado)
    descripcion_registrada = lineas[0][len(prefijo_esperado) :]
    assert len(descripcion_registrada) == 200
    assert descripcion_registrada.startswith("Bad Request: " + ("x" * 180))
    assert "MARCADOR_EXCEDENTE_NO_DEBE_SALIR" not in salida
    assert TOKEN_FALSO not in salida
    assert "api.telegram.org" not in salida


@pytest.mark.parametrize(("invocar", "endpoint", "prefijo"), METODOS_TELEGRAM)
def test_s1_llamada_correcta_devuelve_json_sin_registrar_error(
    servicio_telegram_falso, monkeypatch, invocar, endpoint, prefijo
):
    payload_ok = {"ok": True, "result": {"message_id": 777}}
    respuesta = _RespuestaFalsa(status_code=200, payload=payload_ok, url=f"{API_URL_FALSA}/{endpoint}")
    monkeypatch.setattr("services.telegram_service.requests.post", lambda *a, **kw: respuesta)

    with _capturar_logs("services.telegram_service", propagar=False) as buf:
        resultado = invocar(servicio_telegram_falso)

    errores = [
        linea for linea in buf.getvalue().splitlines() if linea.startswith(("ERROR|", "CRITICAL|"))
    ]
    assert resultado == payload_ok
    assert errores == []


# ---------------------------------------------------------------------------
# S2: Red de seguridad en todos los logs de la aplicación
# ---------------------------------------------------------------------------


def test_s2_app_instala_redaccion_al_arrancar(monkeypatch):
    _fijar_secretos(monkeypatch)
    with _capturar_logs("tests.s2.arranque", propagar=False) as buf:
        logging.getLogger("tests.s2.arranque").error(
            "Arranque con %s %s %s", TOKEN_FALSO, SECRETO_WEBHOOK, SECRETO_CABECERA
        )

    salida = buf.getvalue()
    assert TOKEN_FALSO not in salida
    assert SECRETO_WEBHOOK not in salida
    assert SECRETO_CABECERA not in salida
    assert "[oculto]" in salida


def test_s2_redactar_oculta_secretos_del_entorno_dinamicamente(monkeypatch):
    from utils.log_redaccion import redactar

    _fijar_secretos(monkeypatch)
    assert redactar(f"bot={TOKEN_FALSO}") == "bot=[oculto]"
    assert redactar(f"hook={SECRETO_WEBHOOK}") == "hook=[oculto]"
    assert redactar(f"hdr={SECRETO_CABECERA}") == "hdr=[oculto]"

    nuevo_token = "999888:OTRO-TOKEN-FALSO-XYZ"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", nuevo_token)
    assert redactar(f"nuevo={nuevo_token}") == "nuevo=[oculto]"
    assert redactar(f"viejo={TOKEN_FALSO}") == f"viejo={TOKEN_FALSO}"


def test_s2_redactar_oculta_url_telegram_y_ruta_webhook_sin_entorno(monkeypatch):
    from utils.log_redaccion import redactar

    _limpiar_secretos(monkeypatch)
    assert (
        redactar("https://api.telegram.org/bot123456:ABCdef_789-xyz/sendMessage")
        == "https://api.telegram.org/bot[oculto]/sendMessage"
    )
    assert redactar("/telegram/webhook/abc123") == "/telegram/webhook/[oculto]"
    assert (
        redactar("POST /telegram/webhook/abc123?x=1 HTTP/1.1")
        == "POST /telegram/webhook/[oculto]?x=1 HTTP/1.1"
    )


def test_s2_redactar_texto_sin_secretos_none_y_vacio(monkeypatch):
    from utils.log_redaccion import redactar

    _fijar_secretos(monkeypatch)
    assert redactar("Venta 42 registrada sin secretos") == "Venta 42 registrada sin secretos"
    assert redactar(None) is None
    assert redactar("") == ""


def test_s2_redactar_ignora_secretos_sin_definir_vacios_o_menores_de_8(monkeypatch):
    from utils.log_redaccion import redactar

    url_tg = "https://api.telegram.org/bot123456:ABCdef_789/sendMessage"
    ruta_hook = "/telegram/webhook/abc123"

    # Sin definir
    _limpiar_secretos(monkeypatch)
    assert redactar("mensaje normal") == "mensaje normal"
    assert redactar(url_tg) == "https://api.telegram.org/bot[oculto]/sendMessage"
    assert redactar(ruta_hook) == "/telegram/webhook/[oculto]"

    # Vacíos
    for nombre in VARS_SECRETOS:
        monkeypatch.setenv(nombre, "")
    assert redactar("mensaje normal") == "mensaje normal"
    assert redactar(url_tg) == "https://api.telegram.org/bot[oculto]/sendMessage"
    assert redactar(ruta_hook) == "/telegram/webhook/[oculto]"

    # Menos de 8 caracteres (7, 7 y 5)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "1234567")
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "abc1234")
    monkeypatch.setenv("TELEGRAM_BOT_SECRET_TOKEN", "corto")
    assert redactar("valores 1234567 abc1234 corto") == "valores 1234567 abc1234 corto"
    assert redactar(url_tg) == "https://api.telegram.org/bot[oculto]/sendMessage"
    assert redactar(ruta_hook) == "/telegram/webhook/[oculto]"

    # Límite exacto de 8 caracteres: sí se oculta por valor
    monkeypatch.setenv("TELEGRAM_BOT_SECRET_TOKEN", "12345678")
    assert redactar("valor 12345678 exacto") == "valor [oculto] exacto"


def test_s2_instalar_redacta_mensaje_argumentos_y_trazas(monkeypatch):
    from utils.log_redaccion import instalar

    _fijar_secretos(monkeypatch)
    instalar()

    url_con_token = f"https://api.telegram.org/bot{TOKEN_FALSO}/sendMessage"
    ruta_con_secreto = f"/telegram/webhook/{SECRETO_WEBHOOK}"

    with _capturar_logs("tests.s2.integracion", propagar=False) as buf:
        log = logging.getLogger("tests.s2.integracion")
        log.error(f"En mensaje: {TOKEN_FALSO} {SECRETO_WEBHOOK} {SECRETO_CABECERA}")
        log.error("x %s %s %s", url_con_token, ruta_con_secreto, SECRETO_CABECERA)
        try:
            raise RuntimeError(f"boom {TOKEN_FALSO} {SECRETO_WEBHOOK} {SECRETO_CABECERA}")
        except RuntimeError:
            log.exception("Excepción al llamar %s", url_con_token)
        try:
            raise ValueError(f"fallo exc_info {TOKEN_FALSO}")
        except ValueError:
            log.error("Error con exc_info", exc_info=True)

    salida = buf.getvalue()
    assert TOKEN_FALSO not in salida
    assert SECRETO_WEBHOOK not in salida
    assert SECRETO_CABECERA not in salida
    assert "RuntimeError" in salida
    assert "ValueError" in salida
    assert "Traceback" in salida
    assert "[oculto]" in salida


def test_s2_mensaje_sin_secretos_conserva_msg_y_args(monkeypatch):
    from utils.log_redaccion import instalar

    _fijar_secretos(monkeypatch)
    instalar()

    log = logging.getLogger("tests.s2.sin_secretos")
    nivel_previo = log.level
    propagar_previo = log.propagate
    recolector = _RecolectorRegistros()
    log.setLevel(logging.DEBUG)
    log.propagate = False
    log.addHandler(recolector)
    try:
        log.info("Pedido %d por %s", 42, "150.00")
    finally:
        log.removeHandler(recolector)
        recolector.close()
        log.setLevel(nivel_previo)
        log.propagate = propagar_previo

    assert len(recolector.registros) == 1
    registro = recolector.registros[0]
    assert registro.msg == "Pedido %d por %s"
    assert registro.args == (42, "150.00")
    assert registro.getMessage() == "Pedido 42 por 150.00"


def test_s2_instalar_dos_veces_equivale_a_una(monkeypatch):
    from utils.log_redaccion import instalar

    _fijar_secretos(monkeypatch)
    instalar()
    with _capturar_logs("tests.s2.idempotente", propagar=False) as buf1:
        log = logging.getLogger("tests.s2.idempotente")
        log.error("Fallo %s", f"https://api.telegram.org/bot{TOKEN_FALSO}/sendMessage")
        log.info("Normal %d", 7)

    instalar()
    with _capturar_logs("tests.s2.idempotente", propagar=False) as buf2:
        log = logging.getLogger("tests.s2.idempotente")
        log.error("Fallo %s", f"https://api.telegram.org/bot{TOKEN_FALSO}/sendMessage")
        log.info("Normal %d", 7)

    assert buf1.getvalue() == buf2.getvalue()
    assert TOKEN_FALSO not in buf2.getvalue()
    assert "https://api.telegram.org/bot[oculto]/sendMessage" in buf2.getvalue()


# ---------------------------------------------------------------------------
# S3: Log de errores de gunicorn + conservación de redactar_ruta
# ---------------------------------------------------------------------------


def test_s3_gunicorn_error_log_redacta_webhook_y_url_telegram(monkeypatch):
    _fijar_secretos(monkeypatch)
    error_logger = logging.getLogger("gunicorn.error")
    access_logger = logging.getLogger("gunicorn.access")
    estado_previo = [
        (log, log.handlers[:], log.level, log.propagate) for log in (error_logger, access_logger)
    ]

    try:
        glogger = LoggerSinSecretos(Config())
        with _capturar_logs(glogger.error_log) as buf:
            glogger.error_log.error("Fallo en POST /telegram/webhook/%s", SECRETO_WEBHOOK)
            glogger.error_log.error(
                "Error llamando a https://api.telegram.org/bot%s/sendMessage", TOKEN_FALSO
            )
    finally:
        for log, handlers, level, propagate in estado_previo:
            log.handlers[:] = handlers
            log.setLevel(level)
            log.propagate = propagate

    salida = buf.getvalue()
    assert SECRETO_WEBHOOK not in salida
    assert TOKEN_FALSO not in salida
    assert "/telegram/webhook/[oculto]" in salida
    assert "https://api.telegram.org/bot[oculto]/sendMessage" in salida


def test_s3_gunicorn_instala_redaccion_sin_importar_app():
    codigo = """
import io
import logging
import os
from gunicorn.config import Config
from utils.gunicorn_logging import LoggerSinSecretos

glogger = LoggerSinSecretos(Config())
buf = io.StringIO()
handler = logging.StreamHandler(buf)
glogger.error_log.addHandler(handler)
glogger.error_log.error(
    "Ruta /telegram/webhook/%s URL https://api.telegram.org/bot%s/sendMessage",
    os.environ["TELEGRAM_WEBHOOK_SECRET"],
    os.environ["TELEGRAM_BOT_TOKEN"],
)
print(buf.getvalue(), end="")
"""
    proc = subprocess.run(
        [sys.executable, "-c", codigo],
        cwd=str(RAIZ_REPO),
        env=_entorno_subproceso_aislado(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert SECRETO_WEBHOOK not in proc.stdout
    assert TOKEN_FALSO not in proc.stdout
    assert "/telegram/webhook/[oculto]" in proc.stdout
    assert "https://api.telegram.org/bot[oculto]/sendMessage" in proc.stdout


def test_s3_redactar_ruta_conserva_comportamiento():
    assert (
        redactar_ruta("POST /telegram/webhook/abc123-SECRETO?x=1 HTTP/1.1")
        == "POST /telegram/webhook/[oculto]?x=1 HTTP/1.1"
    )


# ---------------------------------------------------------------------------
# S4: utils/logger_config.setup_logging
# ---------------------------------------------------------------------------


def test_s4_setup_logging_redacta_logs(test_client, monkeypatch):
    app = test_client.application
    root = logging.getLogger()
    werkzeug_logger = logging.getLogger("werkzeug")
    sqlalchemy_logger = logging.getLogger("sqlalchemy.engine")

    original_handlers = root.handlers[:]
    original_level = root.level
    original_werkzeug_level = werkzeug_logger.level
    original_sqlalchemy_level = sqlalchemy_logger.level

    sentinel = object()
    old_env = app.config.pop("ENV", sentinel)
    old_flask_env = app.config.get("FLASK_ENV", sentinel)

    app.config["FLASK_ENV"] = "testing"
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    _fijar_secretos(monkeypatch)
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf)

    try:
        setup_logging(app)
        logging.getLogger("tests.s4.app").error("Fallo con token %s", TOKEN_FALSO)
    finally:
        if old_env is sentinel:
            app.config.pop("ENV", None)
        else:
            app.config["ENV"] = old_env
        if old_flask_env is sentinel:
            app.config.pop("FLASK_ENV", None)
        else:
            app.config["FLASK_ENV"] = old_flask_env

        root.handlers[:] = original_handlers
        root.setLevel(original_level)
        werkzeug_logger.setLevel(original_werkzeug_level)
        sqlalchemy_logger.setLevel(original_sqlalchemy_level)

    salida = buf.getvalue()
    assert TOKEN_FALSO not in salida
    assert "[oculto]" in salida


def test_s4_setup_logging_instala_redaccion_sin_importar_app():
    codigo = """
import logging
import os
from flask import Flask
from utils.logger_config import setup_logging

app_aislada = Flask("s4_aislada")
app_aislada.config["FLASK_ENV"] = "testing"
setup_logging(app_aislada)
logging.getLogger("tests.s4.aislado").error("Token filtrado: %s", os.environ["TELEGRAM_BOT_TOKEN"])
"""
    proc = subprocess.run(
        [sys.executable, "-c", codigo],
        cwd=str(RAIZ_REPO),
        env=_entorno_subproceso_aislado(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert TOKEN_FALSO not in proc.stdout
    assert "[oculto]" in proc.stdout


# ---------------------------------------------------------------------------
# S5: El filtro nunca lanza y la aplicación arranca
# ---------------------------------------------------------------------------


def test_s5_filtro_no_lanza_en_formato_invalido_ni_mensaje_no_texto(monkeypatch):
    from utils.log_redaccion import instalar

    _fijar_secretos(monkeypatch)
    instalar()
    monkeypatch.setattr(sys, "stderr", io.StringIO())

    with _capturar_logs("tests.s5.resiliencia", propagar=False) as buf:
        log = logging.getLogger("tests.s5.resiliencia")
        log.error("%d", "x")
        log.error({"a": 1})

    assert "{'a': 1}" in buf.getvalue()


def test_s5_aplicacion_arranca_y_health_no_devuelve_5xx(test_client):
    respuesta = test_client.get("/health")
    assert respuesta.status_code < 500
