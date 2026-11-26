#!/usr/bin/env python3
"""Servidor de agente: expone el agente de este ordenador al resto de la red.

Cada persona ejecuta este script en su equipo. Escucha en la IP de la LAN o de
Tailscale (por eso `--host 0.0.0.0`) y responde a los mensajes que le envíen el
orquestador o cualquier otro agente.

Ejemplo:

    python3 agent_server.py --ip 100.64.0.11 --name ana --token-file token.txt \\
        --handler examples.handler_ejemplo:handle

El identificador del agente se deriva de `--ip` (MD5), de modo que no hace falta
inventarlo ni mantenerlo a mano; `--agent-id` existe solo para pruebas.
"""

from __future__ import annotations

import argparse
import importlib
import sys
import time
import traceback

import protocol as P


def echo_handler(request: dict) -> dict:
    """Handler por defecto: no piensa, solo confirma que el mensaje llegó."""
    return {
        "status": "completed",
        "output": (
            f"eco de {request['agent_id']} en fase {request['phase']} "
            f"para la issue #{request['issue']}: {request['prompt']}"
        ),
    }


def load_handler(spec: str | None):
    """Carga `modulo:funcion`; sin argumento, usa el eco."""
    if not spec:
        return echo_handler, "echo"
    module_name, _, func_name = spec.partition(":")
    if not module_name or not func_name:
        raise SystemExit("--handler debe tener la forma 'modulo:funcion'")
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:
        raise SystemExit(f"no se pudo importar {module_name!r}: {exc}")
    handler = getattr(module, func_name, None)
    if not callable(handler):
        raise SystemExit(f"{module_name!r} no tiene una función {func_name!r}")
    return handler, spec


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Servidor de un agente: uno por ordenador.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--ip", default=None, help="IP del equipo en la LAN/VPN; de ella sale el agent-id")
    parser.add_argument("--agent-id", default=None, help="identificador explícito (por defecto, MD5 de --ip)")
    parser.add_argument("--name", default=None, help="nombre legible del agente (por defecto, el agent-id)")
    parser.add_argument("--port", type=int, default=P.DEFAULT_PORT_AGENT)
    parser.add_argument(
        "--host",
        default="0.0.0.0",
        help="interfaz de escucha (0.0.0.0 = todas las interfaces, incluida la VPN)",
    )
    parser.add_argument("--public-url", default=None, help="URL con la que otros equipos te alcanzan")
    parser.add_argument(
        "--phases",
        default=None,
        help="fases que atiende, separadas por comas (por defecto, todas)",
    )
    parser.add_argument("--handler", default=None, help="'modulo:funcion' que procesa cada mensaje")
    P.add_token_args(parser)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        token = P.resolve_token(args.token, args.token_file)
        if not args.ip and not args.agent_id:
            raise P.ProtocolError("indica --ip (o --agent-id, solo para pruebas)")
        agent_id = args.agent_id or P.agent_id_for_ip(args.ip)
        phases = P.phases_from_csv(args.phases)
    except P.ProtocolError as exc:
        print(f"error: {exc.message}", file=sys.stderr)
        return 2

    if args.ip and args.agent_id and P.agent_id_for_ip(args.ip) != args.agent_id:
        print(
            f"aviso: --agent-id ({args.agent_id}) no coincide con el MD5 de {args.ip}; "
            "el resto del equipo debe usar ese identificador tal cual",
            file=sys.stderr,
        )

    name = args.name or agent_id
    public_url = args.public_url or f"http://{args.ip or args.host}:{args.port}"
    handler, handler_spec = load_handler(args.handler)
    started_at = P.now_iso()

    card = {
        "protocol": P.PROTOCOL_NAME,
        "version": P.PROTOCOL_VERSION,
        "role": "agent",
        "agent_id": agent_id,
        "name": name,
        "url": public_url,
        "phases": phases,
        "handler": handler_spec,
        "auth": "bearer" if token else "none",
        "started_at": started_at,
    }

    def log(message: str) -> None:
        print(f"[agente {name}] {message}", flush=True)

    def health(request: P.Request) -> tuple[int, dict]:
        return 200, {"status": "ok", "role": "agent", "agent_id": agent_id}

    def get_card(request: P.Request) -> tuple[int, dict]:
        return 200, card

    def message(request: P.Request) -> tuple[int, dict]:
        payload = request.payload
        header = P.Header.from_payload(payload)

        target = payload.get("to")
        if target and target != agent_id:
            raise P.ProtocolError(
                f"este agente es {agent_id}, no {target}",
                status=409,
            )

        prompt = payload.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise P.ProtocolError("falta 'prompt' (texto de la tarea)")

        context = payload.get("context") or {}
        if not isinstance(context, dict):
            raise P.ProtocolError("'context' debe ser un objeto JSON")

        task_id = payload.get("task_id")
        task = {
            "header": header.format(),
            "agent_id": header.agent_id,
            "issue": header.issue,
            "phase": header.phase.value,
            "prompt": prompt,
            "context": context,
            "task_id": task_id,
        }

        log(f"recibido {header.format()} de {request.peer}")
        started = time.monotonic()
        try:
            result = handler(task)
        except Exception as exc:  # noqa: BLE001 - se informa al orquestador
            log(f"el handler falló: {exc}")
            traceback.print_exc()
            raise P.ProtocolError(f"el handler falló: {exc}", status=500) from None

        if not isinstance(result, dict):
            raise P.ProtocolError("el handler debe devolver un dict", status=500)

        elapsed_ms = int((time.monotonic() - started) * 1000)
        log(f"terminado en {elapsed_ms} ms")

        return 200, {
            **header.to_dict(),
            "agent_id": agent_id,
            "name": name,
            "to": header.agent_id,
            "task": {
                "id": task_id,
                "status": result.get("status", "completed"),
                "output": result.get("output", ""),
                "data": result.get("data"),
            },
            "timing": {"elapsed_ms": elapsed_ms},
            "reported_at": P.now_iso(),
        }

    routes = {
        ("GET", "/health"): health,
        ("GET", "/v1/card"): get_card,
        ("POST", "/v1/message"): message,
    }

    log(f"agent-id {agent_id}")
    log(f"url pública {public_url}")
    log(f"fases {', '.join(phases)}")
    log(f"autenticación {'Bearer' if token else 'ninguna (no recomendado)'}")
    P.serve(
        routes,
        args.host,
        args.port,
        token=token,
        logger=log,
        server_name="agente",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
