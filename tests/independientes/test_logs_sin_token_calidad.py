"""Pruebas de revisión de calidad (T3) del contrato «Logs sin el token del bot de Telegram»."""

from __future__ import annotations

import io
import logging
import sys
from contextlib import contextmanager
from types import SimpleNamespace

import requests
from gunicorn.config import Config

import utils.log_redaccion as log_redaccion
from services.telegram_service import telegram_service
from utils.gunicorn_logging import LoggerSinSecretos
from utils.logger_config import setup_logging

TOKEN_FALSO = "123456:TOKEN-FALSO-DE-PRUEBA-abcDEF"
TOKEN_CODIFICADO = "123456%3ATOKEN-FALSO-DE-PRUEBA-abcDEF"
SECRETO_WEBHOOK = "secreto-webhook-falso-123"
SECRETO_CABECERA = "cabecera-falsa-456789"
API_URL_FALSA = f"https://api.telegram.org/bot{TOKEN_FALSO}"

VARS_SECRETOS = (
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_WEBHOOK_SECRET",
    "TELEGRAM_BOT_SECRET_TOKEN",
)


@contextmanager
def _capturar_logs(
    logger_objetivo,
    *,
    formato="%(levelname)s|%(name)s|%(message)s",
    nivel=logging.DEBUG,
    propagar=None,
):
    log = (
        logging.getLogger(logger_objetivo)
        if isinstance(logger_objetivo, str)
        else logger_objetivo
    )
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


# ---------------------------------------------------------------------------
# Defectos encontrados (xfail strict=True hasta corregir el código)
# ---------------------------------------------------------------------------


def test_bug_s2_formato_invalido_con_argumento_no_texto_filtra_token_en_stderr(monkeypatch):
    _fijar_secretos(monkeypatch)
    log_redaccion.instalar()
    stderr_buf = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stderr_buf)

    exc = requests.HTTPError(
        f"400 Client Error: Bad Request for url: {API_URL_FALSA}/sendMessage"
    )
    with _capturar_logs("tests.calidad.s2.arg_no_str", propagar=False) as buf:
        # Error habitual: pasar la excepción sin «%s» en la plantilla de formato.
        logging.getLogger("tests.calidad.s2.arg_no_str").error("Error llamando a Telegram", exc)

    salida_total = buf.getvalue() + stderr_buf.getvalue()
    assert TOKEN_FALSO not in salida_total


def test_bug_s2_formato_invalido_con_argumento_dict_filtra_token_en_stderr(monkeypatch):
    _fijar_secretos(monkeypatch)
    log_redaccion.instalar()
    stderr_buf = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stderr_buf)

    with _capturar_logs("tests.calidad.s2.arg_dict", propagar=False) as buf:
        logging.getLogger("tests.calidad.s2.arg_dict").error(
            "Fallo en %(clave_inexistente)s",
            {
                "url": f"{API_URL_FALSA}/sendMessage",
                "ruta": f"/telegram/webhook/{SECRETO_WEBHOOK}",
            },
        )

    salida_total = buf.getvalue() + stderr_buf.getvalue()
    assert TOKEN_FALSO not in salida_total
    assert SECRETO_WEBHOOK not in salida_total


def test_bug_s2_formato_invalido_con_msg_no_texto_filtra_token_en_stderr(monkeypatch):
    _fijar_secretos(monkeypatch)
    log_redaccion.instalar()
    stderr_buf = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stderr_buf)

    exc = requests.HTTPError(
        f"400 Client Error: Bad Request for url: {API_URL_FALSA}/sendMessage"
    )
    with _capturar_logs("tests.calidad.s2.msg_no_str", propagar=False) as buf:
        logging.getLogger("tests.calidad.s2.msg_no_str").error(exc, "dato_extra")

    salida_total = buf.getvalue() + stderr_buf.getvalue()
    assert TOKEN_FALSO not in salida_total


def test_bug_s2_ruta_bot_con_dos_puntos_codificados_porcentaje_filtra_token(monkeypatch):
    _fijar_secretos(monkeypatch)

    casos = [
        f"/bot{TOKEN_CODIFICADO}/sendMessage",
        f"/bot{TOKEN_CODIFICADO.lower()}/sendMessage",
        f"/file/bot{TOKEN_CODIFICADO}/documents/file_0.pdf",
        f"https://api.telegram.org:443/bot{TOKEN_CODIFICADO}/sendMessage",
    ]
    for texto in casos:
        resultado = log_redaccion.redactar(texto)
        assert TOKEN_CODIFICADO not in resultado
        assert TOKEN_CODIFICADO.lower() not in resultado
        assert "/bot[oculto]/" in resultado


def test_bug_s2_ruta_bot_mayusculas_y_puerto_443_sin_entorno_filtran_token(monkeypatch):
    _limpiar_secretos(monkeypatch)

    ruta_mayus = log_redaccion.redactar(f"/BOT{TOKEN_FALSO}/sendMessage")
    assert TOKEN_FALSO not in ruta_mayus
    assert ruta_mayus == "/BOT[oculto]/sendMessage"

    url_puerto = log_redaccion.redactar("https://api.telegram.org:443/botMI_TOKEN_SIN_PUNTOS/getMe")
    assert "MI_TOKEN_SIN_PUNTOS" not in url_puerto
    assert url_puerto == "https://api.telegram.org:443/bot[oculto]/getMe"


def test_bug_s2_make_log_record_omite_redaccion_del_mensaje(monkeypatch):
    _fijar_secretos(monkeypatch)
    log_redaccion.instalar()

    registro = logging.makeLogRecord(
        {
            "name": "tests.calidad.s2.make_record",
            "levelno": logging.ERROR,
            "levelname": "ERROR",
            "msg": f"Fallo recibido por socket: {API_URL_FALSA}/sendMessage",
            "args": (),
        }
    )
    with _capturar_logs("tests.calidad.s2.make_record", propagar=False) as buf:
        logging.getLogger("tests.calidad.s2.make_record").handle(registro)

    salida = buf.getvalue()
    assert TOKEN_FALSO not in salida
    assert "https://api.telegram.org/bot[oculto]/sendMessage" in salida


# ---------------------------------------------------------------------------
# Invariantes de alto riesgo no cubiertas en la suite base
# ---------------------------------------------------------------------------


def test_s1_respuesta_requests_real_falsa_4xx_y_payloads_raros(monkeypatch):
    _limpiar_secretos(monkeypatch)
    monkeypatch.setattr(telegram_service, "token", TOKEN_FALSO)
    monkeypatch.setattr(telegram_service, "api_url", API_URL_FALSA)

    # 1) Response real de requests: bool(resp) es False para 4xx/5xx.
    resp_real = requests.Response()
    resp_real.status_code = 400
    resp_real.reason = "Bad Request"
    resp_real.url = f"{API_URL_FALSA}/sendMessage"
    resp_real._content = (
        b'{"ok": false, "error_code": 400, "description": "Bad Request: chat not found"}'
    )
    assert bool(resp_real) is False

    monkeypatch.setattr("services.telegram_service.requests.post", lambda *a, **kw: resp_real)
    with _capturar_logs("services.telegram_service", propagar=False) as buf:
        assert telegram_service.send_message(1, "hola") is None
    assert buf.getvalue().strip() == (
        "ERROR|services.telegram_service|"
        "Error al enviar mensaje a Telegram: HTTPError 400: Bad Request: chat not found"
    )

    # 2) Payloads malformados y description con URL de Telegram.
    def _respuesta(status_code, payload=None, json_exc=None):
        def _json():
            if json_exc is not None:
                raise json_exc
            return payload

        def _raise():
            if status_code >= 400:
                raise requests.HTTPError(
                    f"{status_code} Error for url: {API_URL_FALSA}/sendMessage",
                    response=obj,
                )

        obj = SimpleNamespace(status_code=status_code, json=_json, raise_for_status=_raise)
        return obj

    escenarios = [
        (_respuesta(400, payload=[1, 2, 3]), "HTTPError 400"),
        (_respuesta(400, payload={"error_code": "400", "description": "Bad"}), "HTTPError 400: Bad"),
        (_respuesta(400, payload={"error_code": True, "description": 123}), "HTTPError 400"),
        (
            _respuesta(
                400,
                payload={
                    "error_code": 400,
                    "description": f"Bad url {API_URL_FALSA}/sendMessage",
                },
            ),
            "HTTPError 400: Bad url https://api.telegram.org/bot[oculto]/sendMessage",
        ),
        (
            _respuesta(200, json_exc=requests.exceptions.JSONDecodeError("err", "<html>", 0)),
            "JSONDecodeError",
        ),
    ]
    for resp_falsa, esperado in escenarios:
        monkeypatch.setattr("services.telegram_service.requests.post", lambda *a, r=resp_falsa, **kw: r)
        with _capturar_logs("services.telegram_service", propagar=False) as buf:
            assert telegram_service.send_message(1, "hola") is None
        salida = buf.getvalue().strip()
        assert salida == f"ERROR|services.telegram_service|Error al enviar mensaje a Telegram: {esperado}"
        assert TOKEN_FALSO not in salida


def test_s2_excepciones_encadenadas_instancia_tupla_y_stack_info(monkeypatch):
    _fijar_secretos(monkeypatch)
    log_redaccion.instalar()
    log = logging.getLogger("tests.calidad.s2.trazas")

    with _capturar_logs(log, propagar=False) as buf:
        try:
            try:
                raise ValueError(f"causa {API_URL_FALSA}/sendMessage")
            except ValueError as err:
                raise RuntimeError("externa") from err
        except RuntimeError:
            log.exception("encadenada cause")

        try:
            try:
                raise ValueError(f"contexto /telegram/webhook/{SECRETO_WEBHOOK}")
            except ValueError:
                raise RuntimeError("externa ctx")  # noqa: B904
        except RuntimeError:
            log.exception("encadenada context")

        exc_con_nota = ValueError("base")
        exc_con_nota.add_note(f"nota {SECRETO_CABECERA}")
        log.error("con instancia", exc_info=exc_con_nota)
        log.error("con tupla", exc_info=(ValueError, ValueError(f"tupla {TOKEN_FALSO}"), None))
        # La línea siguiente incluye un patrón de webhook literal para probar stack_info=True.
        log.error("con stack", stack_info=True); _ = "/telegram/webhook/secreto-en-stack-999"  # noqa: E702

    salida = buf.getvalue()
    assert TOKEN_FALSO not in salida
    assert SECRETO_WEBHOOK not in salida
    assert SECRETO_CABECERA not in salida
    assert "secreto-en-stack-999" not in salida
    assert "Stack (most recent call last):" in salida
    assert "[oculto]" in salida


def test_s2_secreto_partido_argumentos_no_texto_raiz_e_hijos(monkeypatch):
    _fijar_secretos(monkeypatch)
    log_redaccion.instalar()

    exc = requests.HTTPError(f"400 for url: {API_URL_FALSA}/sendMessage")
    carga_bytes = f"ruta /telegram/webhook/{SECRETO_WEBHOOK}".encode()

    with _capturar_logs("tests.calidad.s2.padre", propagar=False) as buf_hijo:
        hijo = logging.getLogger("tests.calidad.s2.padre.hijo")
        hijo.error("Partido: %s%s", TOKEN_FALSO[:10], TOKEN_FALSO[10:])
        hijo.error("Exc: %s | Dict: %s | Bytes: %s", exc, {"hdr": SECRETO_CABECERA}, carga_bytes)

    salida_hijo = buf_hijo.getvalue()
    assert TOKEN_FALSO not in salida_hijo
    assert SECRETO_WEBHOOK not in salida_hijo
    assert SECRETO_CABECERA not in salida_hijo
    assert "https://api.telegram.org/bot[oculto]/sendMessage" in salida_hijo

    # Sin variables de entorno, el patrón partido entre plantilla y argumento también se redacta.
    _limpiar_secretos(monkeypatch)
    with _capturar_logs(logging.getLogger(), propagar=None) as buf_raiz:
        logging.warning("https://api.telegram.org/bot%s/sendMessage", TOKEN_FALSO)

    salida_raiz = buf_raiz.getvalue()
    assert TOKEN_FALSO not in salida_raiz
    assert "https://api.telegram.org/bot[oculto]/sendMessage" in salida_raiz


def test_s2_variantes_url_file_bot_mayusculas_y_ruta_sin_host(monkeypatch):
    _limpiar_secretos(monkeypatch)

    assert (
        log_redaccion.redactar(
            f"Max retries exceeded with url: /bot{TOKEN_FALSO}/sendMessage"
        )
        == "Max retries exceeded with url: /bot[oculto]/sendMessage"
    )
    assert (
        log_redaccion.redactar(f"https://api.telegram.org/file/bot{TOKEN_FALSO}/docs/f.pdf")
        == "https://api.telegram.org/file/bot[oculto]/docs/f.pdf"
    )
    assert (
        log_redaccion.redactar(f"/file/bot{TOKEN_FALSO}/docs/f.pdf")
        == "/file/bot[oculto]/docs/f.pdf"
    )
    assert (
        log_redaccion.redactar(f"HTTPS://API.TELEGRAM.ORG/BOT{TOKEN_FALSO}/sendMessage")
        == "HTTPS://API.TELEGRAM.ORG/BOT[oculto]/sendMessage"
    )
    assert (
        log_redaccion.redactar(f"https://api.telegram.org/bot{TOKEN_CODIFICADO}/sendMessage")
        == "https://api.telegram.org/bot[oculto]/sendMessage"
    )


def test_s2_secretos_prefijo_metacaracteres_regex_unicode_y_texto_grande(monkeypatch):
    _limpiar_secretos(monkeypatch)
    # Un secreto es prefijo del otro: debe ocultarse el largo completo sin filtrar el sufijo.
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "secreto123")
    monkeypatch.setenv("TELEGRAM_BOT_SECRET_TOKEN", "secreto123_sufijo_largo")
    assert log_redaccion.redactar("a=secreto123_sufijo_largo b=secreto123") == "a=[oculto] b=[oculto]"

    # Metacaracteres de regex no deben romper ni expandir la búsqueda.
    secreto_regex = r"sec.*+?()[]^$\|123"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", secreto_regex)
    assert log_redaccion.redactar(f"valor={secreto_regex} fin") == "valor=[oculto] fin"

    # Texto grande con acentos, emojis y '%'.
    bloque = "Carbón 100% áéíóúñ 🚀 " * 20_000
    texto_grande = f"{bloque}https://api.telegram.org/bot{TOKEN_FALSO}/sendMessage"
    limpio = log_redaccion.redactar(texto_grande)
    assert TOKEN_FALSO not in limpio
    assert limpio.endswith("https://api.telegram.org/bot[oculto]/sendMessage")
    assert "Carbón 100% áéíóúñ 🚀" in limpio


def test_s3_gunicorn_error_log_traza_y_access_log_referer(monkeypatch):
    _fijar_secretos(monkeypatch)
    error_logger = logging.getLogger("gunicorn.error")
    access_logger = logging.getLogger("gunicorn.access")
    estado_previo = [
        (log, log.handlers[:], log.level, log.propagate) for log in (error_logger, access_logger)
    ]

    try:
        cfg = Config()
        cfg.set("accesslog", "-")
        glogger = LoggerSinSecretos(cfg)

        with _capturar_logs(glogger.error_log) as buf_err:
            try:
                raise RuntimeError(f"boom {API_URL_FALSA}/sendMessage")
            except RuntimeError:
                glogger.exception("Error interno en worker")

        with _capturar_logs(glogger.access_log) as buf_acc:
            req = SimpleNamespace(
                method="POST",
                path=f"/telegram/webhook/{SECRETO_WEBHOOK}",
                query="",
                uri=f"/telegram/webhook/{SECRETO_WEBHOOK}",
                version=(1, 1),
                headers=[],
            )
            resp = SimpleNamespace(status="200 OK", response_length=2, sent=2, headers=[])
            environ = {
                "REQUEST_METHOD": "POST",
                "RAW_URI": f"/telegram/webhook/{SECRETO_WEBHOOK}",
                "PATH_INFO": f"/telegram/webhook/{SECRETO_WEBHOOK}",
                "QUERY_STRING": "",
                "SERVER_PROTOCOL": "HTTP/1.1",
                "REMOTE_ADDR": "127.0.0.1",
                "HTTP_REFERER": f"{API_URL_FALSA}/setWebhook",
            }
            delta = SimpleNamespace(seconds=0, microseconds=500)
            glogger.access(resp, req, environ, delta)
    finally:
        for log, handlers, level, propagate in estado_previo:
            for h in log.handlers:
                if h not in handlers:
                    h.close()
            log.handlers[:] = handlers
            log.setLevel(level)
            log.propagate = propagate

    salida_err = buf_err.getvalue()
    assert TOKEN_FALSO not in salida_err
    assert "https://api.telegram.org/bot[oculto]/sendMessage" in salida_err
    assert "Traceback" in salida_err

    salida_acc = buf_acc.getvalue()
    assert SECRETO_WEBHOOK not in salida_acc
    assert TOKEN_FALSO not in salida_acc
    assert "/telegram/webhook/[oculto]" in salida_acc
    assert "https://api.telegram.org/bot[oculto]/setWebhook" in salida_acc


def test_s4_request_formatter_oculta_ruta_webhook_en_campo_url_dev_y_prod(
    test_client, monkeypatch, tmp_path
):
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

    # Incluso sin TELEGRAM_WEBHOOK_SECRET en entorno, RequestFormatter debe ocultar la ruta.
    _limpiar_secretos(monkeypatch)
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    monkeypatch.setenv("LOG_DIR", str(tmp_path))

    salidas = {}
    try:
        for modo in ("development", "production"):
            app.config["FLASK_ENV"] = modo
            buf = io.StringIO()
            monkeypatch.setattr(sys, "stdout", buf)
            setup_logging(app)
            with app.test_request_context(f"/telegram/webhook/{SECRETO_WEBHOOK}?origen=tg"):
                logging.getLogger("tests.calidad.s4.req").info("Webhook entrante")
            for h in root.handlers[:]:
                if h not in original_handlers:
                    h.close()
            salidas[modo] = buf.getvalue()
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

    for modo in ("development", "production"):
        assert SECRETO_WEBHOOK not in salidas[modo]
        assert "/telegram/webhook/[oculto]?origen=tg" in salidas[modo]

    archivo_prod = (tmp_path / "app.log").read_text(encoding="utf-8")
    assert SECRETO_WEBHOOK not in archivo_prod
    assert "/telegram/webhook/[oculto]?origen=tg" in archivo_prod


def test_s5_porcentajes_literales_tras_redaccion_y_fabrica_previa_preservada(monkeypatch):
    _fijar_secretos(monkeypatch)
    fabrica_original = logging.getLogRecordFactory()
    base = logging.LogRecord

    def fabrica_previa(*args, **kwargs):
        rec = base(*args, **kwargs)
        rec.etiqueta_previa = "conservada"
        return rec

    try:
        logging.setLogRecordFactory(fabrica_previa)
        log_redaccion.instalar()

        with _capturar_logs(
            "tests.calidad.s5.fabrica",
            formato="%(etiqueta_previa)s|%(message)s",
            propagar=False,
        ) as buf:
            log = logging.getLogger("tests.calidad.s5.fabrica")
            log.error("Avance 100%% en %s", f"{API_URL_FALSA}/sendMessage")
            log.error("Literal %%s con %s", SECRETO_CABECERA)
    finally:
        logging.setLogRecordFactory(fabrica_original)

    lineas = buf.getvalue().strip().splitlines()
    assert lineas == [
        "conservada|Avance 100% en https://api.telegram.org/bot[oculto]/sendMessage",
        "conservada|Literal %s con [oculto]",
    ]


def test_s5_filtro_nunca_lanza_si_redactar_falla_y_escribe_linea(monkeypatch):
    log_redaccion.instalar()

    def explotar(_texto):
        raise RuntimeError("fallo simulado en redactar")

    monkeypatch.setattr(log_redaccion, "redactar", explotar)

    with _capturar_logs("tests.calidad.s5.fallo_filtro", propagar=False) as buf:
        logging.getLogger("tests.calidad.s5.fallo_filtro").error("Mensaje operativo %d", 42)

    assert buf.getvalue().strip() == (
        "ERROR|tests.calidad.s5.fallo_filtro|Mensaje operativo 42"
    )
