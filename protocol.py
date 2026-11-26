#!/usr/bin/env python3
"""Elementos compartidos por el servidor de agente, el cliente y el orquestador.

La cabecera es una sola línea con tres campos separados por «|»:

    <agent-id> | #<issue> | <fase>

Ejemplo:

    4f2b8c0e1d9a7b3c5e6f708192a3b4c5 | #42 | Implementation

Es el único campo obligatorio de todos los mensajes. Tanto el servidor de cada
agente como el orquestador la vuelven a analizar con `Header.parse`, así que no
puede haber dos interpretaciones distintas del mismo mensaje.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Iterable

PROTOCOL_NAME = "agentes-lan"
PROTOCOL_VERSION = "0.1"

HEADER_HELP = "<agent-id> | #<issue> | <fase>"

DEFAULT_PORT_AGENT = 8000
DEFAULT_PORT_ORCHESTRATOR = 9000

AGENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,63}$")
HOST_PATTERN = re.compile(r"^[a-z0-9][a-z0-9.\-]{1,252}$")


# --------------------------------------------------------------------------- #
# Errores
# --------------------------------------------------------------------------- #
class ProtocolError(Exception):
    """Error que se devuelve al cliente como JSON y con su código HTTP."""

    def __init__(self, message: str, status: int = 400, **extra: Any) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.extra = extra

    def to_dict(self) -> dict:
        payload: dict[str, Any] = {"error": self.message, "status": self.status}
        payload.update(self.extra)
        return payload


# --------------------------------------------------------------------------- #
# Fases de trabajo
# --------------------------------------------------------------------------- #
class Phase(str, Enum):
    REQUIREMENTS = "Requirements"
    ANALYSIS = "Analysis"
    DESIGN = "Design"
    IMPLEMENTATION = "Implementation"
    TESTING = "Testing"
    DOCS = "Docs"

    def __str__(self) -> str:  # para que f"..." muestre el valor y no "Phase.X"
        return self.value

    @classmethod
    def parse(cls, value: Any) -> "Phase":
        if isinstance(value, Phase):
            return value
        raw = str(value or "").strip()
        for phase in cls:
            if phase.value.casefold() == raw.casefold():
                return phase
        valid = ", ".join(p.value for p in cls)
        raise ProtocolError(f"fase desconocida: {value!r}; válidas: {valid}")

    @classmethod
    def all(cls) -> list[str]:
        return [p.value for p in cls]


# --------------------------------------------------------------------------- #
# Identificadores de agente
# --------------------------------------------------------------------------- #
def normalize_host(value: str) -> str:
    """Devuelve la IP normalizada o, si no lo es, el nombre de host en minúsculas."""
    raw = str(value or "").strip().strip("[]")
    if not raw:
        raise ProtocolError("falta la IP (o el host) del agente")
    try:
        return ipaddress.ip_address(raw).compressed
    except ValueError:
        host = raw.rstrip(".").lower()
        if not HOST_PATTERN.match(host):
            raise ProtocolError(f"IP o host no válido: {value!r}") from None
        return host


def agent_id_for_ip(value: str) -> str:
    """Identificador estable derivado de la IP del equipo (MD5 en hexadecimal).

    MD5 se usa aquí solo como función de resumen para acortar la IP: no aporta
    ninguna seguridad y no sirve para autenticar a nadie. La autenticación es el
    token Bearer.
    """
    return hashlib.md5(normalize_host(value).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# Cabecera
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Header:
    agent_id: str
    issue: int
    phase: Phase

    def format(self) -> str:
        return f"{self.agent_id} | #{self.issue} | {self.phase.value}"

    def to_dict(self) -> dict:
        return {
            "header": self.format(),
            "agent_id": self.agent_id,
            "issue": self.issue,
            "phase": self.phase.value,
        }

    @classmethod
    def parse(cls, text: Any) -> "Header":
        if not isinstance(text, str) or not text.strip():
            raise ProtocolError(f"falta la cabecera (formato: {HEADER_HELP})")
        parts = [part.strip() for part in text.strip().split("|")]
        if len(parts) != 3:
            raise ProtocolError(
                f"cabecera mal formada: {text!r}; se esperaban 3 campos "
                f"(formato: {HEADER_HELP})"
            )
        agent_id, issue_raw, phase_raw = parts
        if not AGENT_ID_PATTERN.match(agent_id):
            raise ProtocolError(
                f"agent-id no válido: {agent_id!r} "
                "(3-64 caracteres: letras, números, '.', '_' o '-')"
            )
        if not issue_raw.startswith("#"):
            raise ProtocolError(
                f"la issue debe escribirse como #<número>: {issue_raw!r}"
            )
        number = issue_raw[1:].strip()
        if not number.isdigit() or int(number) < 1:
            raise ProtocolError(f"número de issue no válido: {issue_raw!r}")
        return cls(
            agent_id=agent_id,
            issue=int(number),
            phase=Phase.parse(phase_raw),
        )

    @classmethod
    def from_payload(cls, payload: Any, key: str = "header") -> "Header":
        """Acepta un cuerpo JSON con la cabecera, o con los tres campos por separado."""
        if not isinstance(payload, dict):
            raise ProtocolError("el cuerpo del mensaje debe ser un objeto JSON")
        raw = payload.get(key)
        if raw is not None:
            return cls.parse(raw)
        agent_id = payload.get("agent_id")
        issue = payload.get("issue")
        phase = payload.get("phase")
        if agent_id is None or issue is None or phase is None:
            raise ProtocolError(f"falta 'header' (formato: {HEADER_HELP})")
        return cls.parse(f"{agent_id} | #{issue} | {phase}")


# --------------------------------------------------------------------------- #
# Utilidades
# --------------------------------------------------------------------------- #
def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_token_file(path: str) -> str:
    try:
        with open(os.path.expanduser(path), "r", encoding="utf-8") as handle:
            value = handle.read().strip()
    except OSError as exc:
        raise ProtocolError(f"no se pudo leer el fichero de token {path!r}: {exc}")
    if not value:
        raise ProtocolError(f"el fichero de token {path!r} está vacío")
    return value


def resolve_token(token: str | None, token_file: str | None) -> str | None:
    if token and token_file:
        raise ProtocolError("usa --token o --token-file, no los dos")
    if token_file:
        return read_token_file(token_file)
    return token or None


def add_token_args(parser: Any) -> None:
    parser.add_argument("--token", default=None, help="token Bearer para autenticar peticiones")
    parser.add_argument(
        "--token-file",
        default=None,
        help="fichero con el token (mejor que --token en unidades systemd y en el historial)",
    )


# --------------------------------------------------------------------------- #
# Cliente HTTP
# --------------------------------------------------------------------------- #
def _request(
    method: str,
    url: str,
    payload: dict | None = None,
    token: str | None = None,
    timeout: float = 30.0,
) -> dict:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", "replace")
            if not body.strip():
                return {}
            parsed = json.loads(body)
            return parsed if isinstance(parsed, dict) else {"result": parsed}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            parsed = {"error": body.strip()[:500] or f"HTTP {exc.code}"}
        message = parsed.get("error") or f"HTTP {exc.code}"
        raise ProtocolError(message, status=exc.code, remote=parsed) from None
    except (TimeoutError, socket.timeout):
        raise ProtocolError(f"tiempo de espera agotado contra {url}", status=504) from None
    except urllib.error.URLError as exc:
        raise ProtocolError(f"no se pudo conectar con {url}: {exc.reason}", status=502) from None
    except json.JSONDecodeError:
        raise ProtocolError(f"respuesta no JSON de {url}", status=502) from None


def get_json(url: str, token: str | None = None, timeout: float = 30.0) -> dict:
    return _request("GET", url, None, token, timeout)


def post_json(
    url: str,
    payload: dict,
    token: str | None = None,
    timeout: float = 30.0,
) -> dict:
    return _request("POST", url, payload, token, timeout)


# --------------------------------------------------------------------------- #
# Servidor HTTP mínimo
# --------------------------------------------------------------------------- #
class Request:
    """Petición ya deserializada que reciben las rutas."""

    __slots__ = ("method", "path", "query", "payload", "headers", "peer", "raw_body")

    def __init__(
        self,
        method: str,
        path: str,
        query: dict,
        payload: dict,
        headers: Any,
        peer: str,
        raw_body: bytes = b"",
    ) -> None:
        self.method = method
        self.path = path
        self.query = query
        self.payload = payload
        self.headers = headers
        self.peer = peer
        self.raw_body = raw_body

    def header_from_payload(self) -> Header:
        return Header.from_payload(self.payload)


Route = Callable[[Request], "tuple[int, dict]"]


def serve(
    routes: dict[tuple[str, str], Route],
    host: str,
    port: int,
    token: str | None = None,
    logger: Callable[[str], None] = print,
    server_name: str = "servidor",
    log_requests: bool = False,
) -> None:
    """Sirve las rutas indicadas hasta que se interrumpe con Ctrl+C.

    `routes` se indexa por (método, ruta) y cada ruta devuelve (status, cuerpo).
    Si se pasa `token`, toda petición salvo /health exige `Authorization: Bearer`.
    """

    class Handler(BaseHTTPRequestHandler):
        server_version = f"{PROTOCOL_NAME}/{PROTOCOL_VERSION}"
        protocol_version = "HTTP/1.1"
        timeout = 120

        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            if log_requests:
                logger(f"{self.address_string()} {fmt % args}")

        def do_GET(self) -> None:  # noqa: N802
            self._handle("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._handle("POST")

        def _handle(self, method: str) -> None:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            raw = self.rfile.read(length) if length > 0 else b""

            parts = urllib.parse.urlsplit(self.path)
            path = parts.path.rstrip("/") or "/"
            status, body = 500, {"error": "error interno"}

            try:
                payload: dict = {}
                if raw:
                    try:
                        decoded = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        raise ProtocolError("el cuerpo no es JSON válido") from None
                    if not isinstance(decoded, dict):
                        raise ProtocolError("el cuerpo debe ser un objeto JSON")
                    payload = decoded

                if token and path != "/health":
                    if self.headers.get("Authorization", "") != f"Bearer {token}":
                        raise ProtocolError("token inválido o ausente", status=401)

                route = routes.get((method, path))
                if route is None:
                    raise ProtocolError(f"ruta desconocida: {method} {path}", status=404)

                request = Request(
                    method=method,
                    path=path,
                    query=dict(urllib.parse.parse_qsl(parts.query)),
                    payload=payload,
                    headers=self.headers,
                    peer=self.client_address[0],
                    raw_body=raw,
                )
                status, body = route(request)
            except ProtocolError as exc:
                status, body = exc.status, exc.to_dict()
            except Exception as exc:  # noqa: BLE001 - una ruta no debe tumbar el servidor
                import traceback

                traceback.print_exc()
                status, body = 500, {"error": f"error interno: {exc}"}

            self._respond(status, body)

        def _respond(self, status: int, body: dict) -> None:
            data = json.dumps(body, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    httpd = ThreadingHTTPServer((host, port), Handler)
    logger(f"[{server_name}] escuchando en http://{host}:{port}")
    logger(f"[{server_name}] rutas: " + ", ".join(f"{m} {p}" for (m, p) in routes))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        logger(f"[{server_name}] cerrando")
    finally:
        httpd.server_close()


# --------------------------------------------------------------------------- #
# Utilidades de CLI
# --------------------------------------------------------------------------- #
def print_json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def split_csv(value: str | None) -> list[str]:
    if not value:
        return []
    return [part.strip() for part in value.split(",") if part.strip()]


def phases_from_csv(value: str | None) -> list[str]:
    raw = split_csv(value)
    if not raw:
        return Phase.all()
    return [Phase.parse(part).value for part in raw]


def unique(items: Iterable[str]) -> list[str]:
    seen: list[str] = []
    for item in items:
        if item not in seen:
            seen.append(item)
    return seen
