#!/usr/bin/env python3
"""Cliente: habla con un agente o con el orquestador.

Sirve tanto para probar el sistema a mano como para que un agente llame a otro
por su cuenta. Todas las órdenes aceptan `--header` completo o los tres campos
por separado; la cabecera se valida antes de enviar nada.

Ejemplos:

    # ver mi identificador
    python3 agent_client.py id --ip 100.64.0.11

    # pedir al orquestador que reparta una tarea
    python3 agent_client.py dispatch --orchestrator http://100.64.0.10:9000 \\
        --from-ip 100.64.0.11 --issue 42 --phase Implementation \\
        --prompt "implementa el parser de la cabecera" --token-file token.txt

    # hablar directamente con otro agente, sin orquestador
    python3 agent_client.py send --url http://100.64.0.12:8000 \\
        --from-ip 100.64.0.11 --issue 42 --phase Testing \\
        --prompt "revisa los casos límite" --token-file token.txt
"""

from __future__ import annotations

import argparse
import sys
import urllib.parse

import protocol as P


# --------------------------------------------------------------------------- #
# Argumentos comunes
# --------------------------------------------------------------------------- #
def add_header_args(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group("cabecera del mensaje")
    group.add_argument(
        "--header",
        default=None,
        help=f"cabecera completa: '{P.HEADER_HELP}'",
    )
    group.add_argument("--from-ip", default=None, help="IP propia; de ella se deriva el agent-id")
    group.add_argument("--from-id", default=None, help="agent-id propio (alternativa a --from-ip)")
    group.add_argument("--issue", type=int, default=None, help="número de issue, sin almohadilla")
    group.add_argument("--phase", default=None, help="fase: " + ", ".join(P.Phase.all()))


def build_header(args: argparse.Namespace) -> P.Header:
    if args.header:
        return P.Header.parse(args.header)
    if args.issue is None or not args.phase:
        raise P.ProtocolError("indica --header o (--issue y --phase)")
    agent_id = args.from_id
    if not agent_id:
        if not args.from_ip:
            raise P.ProtocolError("indica --from-ip (o --from-id) para firmar el mensaje")
        agent_id = P.agent_id_for_ip(args.from_ip)
    return P.Header(agent_id=agent_id, issue=args.issue, phase=P.Phase.parse(args.phase))


def read_prompt(args: argparse.Namespace) -> str:
    if args.prompt_file:
        try:
            with open(args.prompt_file, "r", encoding="utf-8") as handle:
                text = handle.read()
        except OSError as exc:
            raise P.ProtocolError(f"no se pudo leer --prompt-file: {exc}")
    else:
        text = args.prompt or ""
    if not text.strip():
        raise P.ProtocolError("falta el texto de la tarea (--prompt o --prompt-file)")
    return text


def base_url(value: str) -> str:
    url = (value or "").strip().rstrip("/")
    if not url:
        raise P.ProtocolError("falta la URL del servidor")
    if not urllib.parse.urlsplit(url).scheme:
        url = "http://" + url
    return url


# --------------------------------------------------------------------------- #
# Órdenes
# --------------------------------------------------------------------------- #
def cmd_id(args: argparse.Namespace) -> dict:
    if not args.ip:
        raise P.ProtocolError("indica --ip")
    normalized = P.normalize_host(args.ip)
    return {"ip": normalized, "agent_id": P.agent_id_for_ip(normalized)}


def cmd_card(args: argparse.Namespace) -> dict:
    token = P.resolve_token(args.token, args.token_file)
    return P.get_json(base_url(args.url) + "/v1/card", token=token, timeout=args.timeout)


def cmd_send(args: argparse.Namespace) -> dict:
    token = P.resolve_token(args.token, args.token_file)
    header = build_header(args)
    prompt = read_prompt(args)
    payload = {
        **header.to_dict(),
        "prompt": prompt,
        "context": args.context,
        "task_id": args.task_id,
    }
    return P.post_json(
        base_url(args.url) + "/v1/message",
        payload,
        token=token,
        timeout=args.timeout,
    )


def cmd_dispatch(args: argparse.Namespace) -> dict:
    token = P.resolve_token(args.token, args.token_file)
    header = build_header(args)
    payload = {
        **header.to_dict(),
        "prompt": read_prompt(args),
        "context": args.context,
        "task_id": args.task_id,
    }
    if args.target:
        payload["target"] = args.target
    return P.post_json(
        base_url(args.orchestrator) + "/v1/dispatch",
        payload,
        token=token,
        timeout=args.timeout,
    )


def cmd_claim(args: argparse.Namespace) -> dict:
    token = P.resolve_token(args.token, args.token_file)
    header = build_header(args)
    return P.post_json(
        base_url(args.orchestrator) + "/v1/claims",
        header.to_dict(),
        token=token,
        timeout=args.timeout,
    )


def cmd_release(args: argparse.Namespace) -> dict:
    token = P.resolve_token(args.token, args.token_file)
    header = build_header(args)
    payload = {"header": header.format(), "force": bool(args.force)}
    return P.post_json(
        base_url(args.orchestrator) + "/v1/claims/release",
        payload,
        token=token,
        timeout=args.timeout,
    )


def cmd_board(args: argparse.Namespace) -> dict:
    token = P.resolve_token(args.token, args.token_file)
    return P.get_json(
        base_url(args.orchestrator) + "/v1/board",
        token=token,
        timeout=args.timeout,
    )


def cmd_agents(args: argparse.Namespace) -> dict:
    token = P.resolve_token(args.token, args.token_file)
    return P.get_json(
        base_url(args.orchestrator) + "/v1/agents",
        token=token,
        timeout=args.timeout,
    )


def cmd_journal(args: argparse.Namespace) -> dict:
    token = P.resolve_token(args.token, args.token_file)
    url = base_url(args.orchestrator) + f"/v1/journal?limit={int(args.limit)}"
    return P.get_json(url, token=token, timeout=args.timeout)


def cmd_register(args: argparse.Namespace) -> dict:
    token = P.resolve_token(args.token, args.token_file)
    payload = {
        "agent_id": args.agent_id,
        "name": args.name or args.agent_id,
        "url": base_url(args.url),
        "phases": P.phases_from_csv(args.phases),
    }
    return P.post_json(
        base_url(args.orchestrator) + "/v1/agents/register",
        payload,
        token=token,
        timeout=args.timeout,
    )


def cmd_refresh(args: argparse.Namespace) -> dict:
    token = P.resolve_token(args.token, args.token_file)
    return P.post_json(
        base_url(args.orchestrator) + "/v1/agents/refresh",
        {},
        token=token,
        timeout=args.timeout,
    )


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Cliente del protocolo de agentes.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    def add(name: str, func, help_text: str):
        sub = subparsers.add_parser(name, help=help_text)
        sub.set_defaults(func=func)
        P.add_token_args(sub)
        sub.add_argument("--timeout", type=float, default=120.0, help="segundos de espera máxima")
        return sub

    # id
    sub = add("id", cmd_id, "muestra el agent-id derivado de una IP")
    sub.add_argument("--ip", required=True)

    # card
    sub = add("card", cmd_card, "lee el Agent Card de un agente")
    sub.add_argument("--url", required=True, help="URL del agente, p. ej. http://100.64.0.12:8000")

    # send
    sub = add("send", cmd_send, "envía un mensaje directamente a un agente")
    sub.add_argument("--url", required=True)
    add_header_args(sub)
    sub.add_argument("--prompt", default=None, help="texto de la tarea")
    sub.add_argument("--prompt-file", default=None, help="fichero con el texto de la tarea")
    sub.add_argument("--context", default=None, type=_json_object, help="contexto JSON opcional")
    sub.add_argument("--task-id", default=None)

    # dispatch
    sub = add("dispatch", cmd_dispatch, "pide al orquestador que reparta una tarea")
    sub.add_argument("--orchestrator", required=True)
    add_header_args(sub)
    sub.add_argument("--prompt", default=None)
    sub.add_argument("--prompt-file", default=None)
    sub.add_argument("--context", default=None, type=_json_object)
    sub.add_argument("--task-id", default=None)
    sub.add_argument("--target", default=None, help="agent-id concreto, en vez de dejar elegir")

    # claim / release
    for name, func, text in (
        ("claim", cmd_claim, "bloquea una issue antes de trabajar en ella"),
        ("release", cmd_release, "libera una issue que tenías bloqueada"),
    ):
        sub = add(name, func, text)
        sub.add_argument("--orchestrator", required=True)
        add_header_args(sub)
        if name == "release":
            sub.add_argument("--force", action="store_true", help="liberar aunque sea de otro agente")

    # board / agents / journal / refresh
    for name, func, text in (
        ("board", cmd_board, "estado de las issues en curso"),
        ("agents", cmd_agents, "agentes registrados"),
        ("journal", cmd_journal, "historial de eventos del orquestador"),
        ("refresh", cmd_refresh, "vuelve a leer los Agent Cards"),
    ):
        sub = add(name, func, text)
        sub.add_argument("--orchestrator", required=True)
        if name == "journal":
            sub.add_argument("--limit", type=int, default=50)

    # register
    sub = add("register", cmd_register, "registra un agente a mano en el orquestador")
    sub.add_argument("--orchestrator", required=True)
    sub.add_argument("--agent-id", required=True)
    sub.add_argument("--url", required=True)
    sub.add_argument("--name", default=None)
    sub.add_argument("--phases", default=None)

    return parser


def _json_object(value: str) -> dict:
    import json

    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(f"JSON no válido: {exc}")
    if not isinstance(parsed, dict):
        raise argparse.ArgumentTypeError("--context debe ser un objeto JSON")
    return parsed


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command in {"send", "dispatch"} and args.prompt and args.prompt_file:
        print("error: usa --prompt o --prompt-file, no los dos", file=sys.stderr)
        return 2
    try:
        result = args.func(args)
    except P.ProtocolError as exc:
        print(f"error: {exc.message}", file=sys.stderr)
        if exc.extra.get("conflict"):
            P.print_json(exc.extra["conflict"])
        return 1
    P.print_json(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
