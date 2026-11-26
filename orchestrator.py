#!/usr/bin/env python3
"""Orquestador: reparte tareas entre los agentes y bloquea las issues en curso.

Es un proceso pequeño y sin dependencias. Escucha en la IP de Tailscale del
equipo que lo aloja (por defecto, `0.0.0.0:9000`), conoce a los agentes por su
URL y guarda su estado en un JSON para sobrevivir a reinicios.

    python3 orchestrator.py --agents-file agents.json --token-file token.txt \\
        --agent-token-file agent-token.txt --port 9000

Reglas de bloqueo (`--scope`):

    issue  una sola persona trabaja en una issue a la vez (por defecto)
    phase  una sola persona por (issue, fase)

Un bloqueo caduca solo con `--ttl` segundos, para que un agente caído no deje
una issue bloqueada para siempre.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.parse
import uuid
from typing import Any

import protocol as P


# --------------------------------------------------------------------------- #
# Estado: agentes, bloqueos e historial
# --------------------------------------------------------------------------- #
class Board:
    def __init__(
        self,
        *,
        scope: str = "issue",
        ttl: int = 1800,
        state_file: str | None = None,
        journal_file: str | None = None,
        logger=print,
    ) -> None:
        self.scope = scope
        self.ttl = ttl
        self.state_file = state_file
        self.journal_file = journal_file
        self.logger = logger
        self._lock = threading.Lock()
        self.agents: dict[str, dict] = {}
        self.claims: dict[str, dict] = {}
        self.journal: list[dict] = []
        self._load()

    # ------------------------------ persistencia ------------------------------ #
    def _load(self) -> None:
        if not self.state_file or not os.path.exists(self.state_file):
            return
        try:
            with open(self.state_file, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, json.JSONDecodeError) as exc:
            self.logger(f"aviso: no se pudo leer {self.state_file}: {exc}")
            return

        now = time.time()
        for key, claim in (data.get("claims") or {}).items():
            if not claim.get("expires_at") or claim["expires_at"] > now:
                self.claims[key] = claim
        for agent_id, agent in (data.get("agents") or {}).items():
            agent["token"] = None
            self.agents[agent_id] = agent

    def _save_locked(self) -> None:
        if not self.state_file:
            return
        payload = {
            "saved_at": P.now_iso(),
            "scope": self.scope,
            "claims": self.claims,
            "agents": {
                agent_id: {k: v for k, v in agent.items() if k != "token"}
                for agent_id, agent in self.agents.items()
            },
        }
        tmp = f"{self.state_file}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
            os.replace(tmp, self.state_file)
        except OSError as exc:
            self.logger(f"aviso: no se pudo guardar {self.state_file}: {exc}")

    # -------------------------------- historial ------------------------------- #
    def _journal_locked(self, event: str, detail: dict) -> None:
        entry = {
            "at": P.now_iso(),
            "event": event,
            "agent_id": detail.get("agent_id"),
            "issue": detail.get("issue"),
            "phase": detail.get("phase"),
        }
        if detail.get("reason"):
            entry["reason"] = detail["reason"]
        if detail.get("target"):
            entry["target"] = detail["target"]
        self.journal.append(entry)
        del self.journal[:-2000]
        if self.journal_file:
            try:
                with open(self.journal_file, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
            except OSError as exc:
                self.logger(f"aviso: no se pudo escribir {self.journal_file}: {exc}")

    def note(self, event: str, header: P.Header, extra: dict | None = None) -> None:
        with self._lock:
            payload = {"agent_id": header.agent_id, "issue": header.issue, "phase": header.phase.value}
            payload.update(extra or {})
            self._journal_locked(event, payload)

    # --------------------------------- bloqueos -------------------------------- #
    def _key(self, header: P.Header) -> str:
        if self.scope == "phase":
            return f"{header.issue}:{header.phase.value}"
        return str(header.issue)

    def _expire_locked(self) -> None:
        now = time.time()
        for key, claim in list(self.claims.items()):
            expires_at = claim.get("expires_at") or 0
            if expires_at and expires_at <= now:
                del self.claims[key]
                self._journal_locked("claim_expired", claim)

    def _claim_view_locked(self, claim: dict) -> dict:
        expires_at = claim.get("expires_at") or 0
        return {
            "key": claim["key"],
            "issue": claim["issue"],
            "phase": claim["phase"],
            "agent_id": claim["agent_id"],
            "header": claim["header"],
            "acquired_at": claim.get("acquired_at"),
            "expires_at": expires_at or None,
            "expires_in": max(0, int(expires_at - time.time())) if expires_at else None,
        }

    def acquire(self, header: P.Header, reason: str = "requested") -> dict:
        with self._lock:
            self._expire_locked()
            key = self._key(header)
            current = self.claims.get(key)
            if current and current["agent_id"] != header.agent_id:
                raise P.ProtocolError(
                    f"la issue #{header.issue} ya está en curso con {current['agent_id']} "
                    f"(fase {current['phase']}); caduca en "
                    f"{max(0, int((current.get('expires_at') or 0) - time.time()))} s",
                    status=409,
                    conflict=self._claim_view_locked(current),
                )

            now = time.time()
            claim = {
                "key": key,
                "agent_id": header.agent_id,
                "header": header.format(),
                "issue": header.issue,
                "phase": header.phase.value,
                "acquired_at": now,
                "expires_at": now + self.ttl if self.ttl > 0 else 0,
                "reason": reason,
            }
            renewed = current is not None
            self.claims[key] = claim
            self._journal_locked(
                "claim_renewed" if renewed else "claim_acquired",
                {**claim, "reason": reason},
            )
            self._save_locked()
            self.logger(
                f"bloqueo {'renovado' if renewed else 'tomado'}: "
                f"#{header.issue} {header.phase.value} por {header.agent_id}"
            )
            return self._claim_view_locked(claim)

    def release(self, header: P.Header, *, force: bool = False, reason: str = "released") -> dict | None:
        with self._lock:
            key = self._key(header)
            claim = self.claims.get(key)
            if not claim:
                return None
            if claim["agent_id"] != header.agent_id and not force:
                raise P.ProtocolError(
                    f"la issue #{header.issue} está en manos de {claim['agent_id']}; "
                    "usa --force si de verdad hay que liberarla",
                    status=409,
                    conflict=self._claim_view_locked(claim),
                )
            del self.claims[key]
            self._journal_locked("claim_released", {**claim, "reason": reason})
            self._save_locked()
            self.logger(f"bloqueo liberado: #{header.issue} {claim['phase']} ({reason})")
            return self._claim_view_locked(claim)

    def release_if_owned(self, header: P.Header, acquired_at: float, reason: str) -> dict | None:
        """Libera solo si el bloqueo sigue siendo el que tomamos nosotros.

        Evita que un despacho lento, cuyo bloqueo ya caducó y fue tomado por otro,
        le quite la issue a ese otro al terminar.
        """
        with self._lock:
            key = self._key(header)
            claim = self.claims.get(key)
            if not claim or claim.get("acquired_at") != acquired_at:
                return None
            del self.claims[key]
            self._journal_locked("claim_released", {**claim, "reason": reason})
            self._save_locked()
            return self._claim_view_locked(claim)

    def board_view(self) -> dict:
        with self._lock:
            self._expire_locked()
            claims = [self._claim_view_locked(c) for c in self.claims.values()]
            claims.sort(key=lambda item: (item["issue"], item["phase"]))
            return {
                "scope": self.scope,
                "ttl_seconds": self.ttl,
                "claims": claims,
                "agents": [self._agent_view(a) for a in self.agents.values()],
                "at": P.now_iso(),
            }

    # --------------------------------- agentes -------------------------------- #
    def _agent_view(self, agent: dict) -> dict:
        return {
            "agent_id": agent["agent_id"],
            "name": agent.get("name"),
            "url": agent.get("url"),
            "phases": agent.get("phases") or [],
            "online": bool(agent.get("online", True)),
            "last_seen": agent.get("last_seen"),
            "last_dispatch_at": agent.get("last_dispatch_at"),
        }

    def register(self, record: dict) -> dict:
        agent_id = record.get("agent_id")
        url = record.get("url")
        if not agent_id or not url:
            raise P.ProtocolError("el agente necesita 'agent_id' y 'url'")
        with self._lock:
            existing = self.agents.get(agent_id) or {}
            merged = {
                "agent_id": agent_id,
                "name": record.get("name") or existing.get("name") or agent_id,
                "url": url,
                "phases": record.get("phases") or existing.get("phases") or P.Phase.all(),
                "online": bool(record.get("online", True)),
                "last_seen": P.now_iso(),
                "last_dispatch_at": existing.get("last_dispatch_at"),
                "token": record.get("token") if record.get("token") is not None else existing.get("token"),
                "source": record.get("source", existing.get("source", "manual")),
            }
            self.agents[agent_id] = merged
            self._save_locked()
            return self._agent_view(merged)

    def mark_dispatched(self, agent_id: str) -> None:
        with self._lock:
            agent = self.agents.get(agent_id)
            if agent:
                agent["last_dispatch_at"] = time.time()
                self._save_locked()

    def pick_agent(self, phase: P.Phase, target: str | None, requester: str) -> dict:
        with self._lock:
            self._expire_locked()

            if target:
                agent = self._find_locked(target)
                if not agent:
                    raise P.ProtocolError(f"agente desconocido: {target}", status=404)
                return dict(agent)

            candidates = [
                agent
                for agent in self.agents.values()
                if phase.value in (agent.get("phases") or [])
            ]
            if not candidates:
                candidates = list(self.agents.values())
            if not candidates:
                raise P.ProtocolError(
                    "no hay agentes registrados; revisa --agents-file o usa --target",
                    status=503,
                )

            others = [agent for agent in candidates if agent["agent_id"] != requester]
            pool = others or candidates
            pool.sort(key=lambda agent: (agent.get("last_dispatch_at") or 0, agent["agent_id"]))
            return dict(pool[0])

    def _find_locked(self, key: str) -> dict | None:
        if key in self.agents:
            return self.agents[key]
        lowered = key.casefold()
        for agent in self.agents.values():
            if (agent.get("name") or "").casefold() == lowered:
                return agent
        for agent in self.agents.values():
            if agent.get("url", "").rstrip("/") == key.rstrip("/"):
                return agent
        return None

    def agents_view(self) -> list[dict]:
        with self._lock:
            return [self._agent_view(a) for a in self.agents.values()]

    def journal_view(self, limit: int) -> list[dict]:
        with self._lock:
            if limit <= 0:
                return list(self.journal)
            return list(self.journal[-limit:])


# --------------------------------------------------------------------------- #
# Fichero de agentes
# --------------------------------------------------------------------------- #
def load_agents_file(path: str | None, logger=print) -> list[dict]:
    if not path:
        return []
    if not os.path.exists(path):
        logger(f"aviso: no existe {path}; arranco sin agentes configurados")
        return []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        logger(f"error: no se pudo leer {path}: {exc}")
        return []

    if isinstance(data, dict):
        data = data.get("agents") or []

    entries: list[dict] = []
    for index, item in enumerate(data):
        if not isinstance(item, dict) or not item.get("url"):
            logger(f"aviso: entrada {index} de {path} sin 'url'; se ignora")
            continue
        try:
            host = urllib.parse.urlsplit(str(item["url"])).hostname
        except ValueError:
            host = None
        if not host:
            logger(f"aviso: entrada {index} de {path} con URL no válida; se ignora")
            continue
        entry = {
            "agent_id": item.get("agent_id") or P.agent_id_for_ip(host),
            "name": item.get("name") or item.get("agent_id") or host,
            "url": str(item["url"]).rstrip("/"),
            "phases": P.phases_from_csv(",".join(item["phases"])) if item.get("phases") else P.Phase.all(),
            "token": item.get("token"),
        }
        entries.append(entry)
    return entries


def refresh_agents(
    board: Board,
    entries: list[dict],
    *,
    timeout: float,
    fallback_token: str | None,
    logger=print,
) -> list[dict]:
    """Lee el Agent Card de cada agente para conocer su identificador real."""
    results: list[dict] = []
    for entry in entries:
        token = entry.get("token") or fallback_token
        try:
            card = P.get_json(entry["url"] + "/v1/card", token=token, timeout=timeout)
        except P.ProtocolError as exc:
            logger(f"aviso: {entry['url']} no responde ({exc.message}); queda como offline")
            results.append(
                board.register(
                    {
                        **entry,
                        "online": False,
                        "token": token,
                        "source": "config",
                    }
                )
            )
            continue
        results.append(
            board.register(
                {
                    "agent_id": card.get("agent_id") or entry["agent_id"],
                    "name": card.get("name") or entry["name"],
                    "url": entry["url"],
                    "phases": card.get("phases") or entry["phases"],
                    "online": True,
                    "token": token,
                    "source": "config",
                }
            )
        )
        logger(
            f"agente registrado: {card.get('name') or entry['name']} "
            f"({card.get('agent_id') or entry['agent_id']}) en {entry['url']}"
        )
    return results


# --------------------------------------------------------------------------- #
# Rutas HTTP
# --------------------------------------------------------------------------- #
def make_routes(
    board: Board,
    *,
    public_url: str,
    agent_timeout: float,
    fallback_token: str | None,
    configured: list[dict],
    logger=print,
):
    started_at = P.now_iso()

    def health(request: P.Request) -> tuple[int, dict]:
        return 200, {"status": "ok", "role": "orchestrator", "at": P.now_iso()}

    def card(request: P.Request) -> tuple[int, dict]:
        return 200, {
            "protocol": P.PROTOCOL_NAME,
            "version": P.PROTOCOL_VERSION,
            "role": "orchestrator",
            "url": public_url,
            "scope": board.scope,
            "phases": P.Phase.all(),
            "started_at": started_at,
            "agents": board.agents_view(),
        }

    def register(request: P.Request) -> tuple[int, dict]:
        payload = request.payload
        record = {
            "agent_id": payload.get("agent_id"),
            "name": payload.get("name"),
            "url": payload.get("url"),
            "phases": P.phases_from_csv(",".join(payload["phases"])) if payload.get("phases") else None,
            "online": True,
            "source": "register",
        }
        if not record["agent_id"] or not record["url"]:
            raise P.ProtocolError("faltan 'agent_id' o 'url'")
        return 200, {"agent": board.register(record)}

    def agents(request: P.Request) -> tuple[int, dict]:
        return 200, {"agents": board.agents_view()}

    def refresh(request: P.Request) -> tuple[int, dict]:
        return 200, {
            "agents": refresh_agents(
                board,
                configured,
                timeout=agent_timeout,
                fallback_token=fallback_token,
                logger=logger,
            )
        }

    def acquire(request: P.Request) -> tuple[int, dict]:
        header = P.Header.from_payload(request.payload)
        return 200, {"claim": board.acquire(header, reason=request.payload.get("reason") or "requested")}

    def release(request: P.Request) -> tuple[int, dict]:
        header = P.Header.from_payload(request.payload)
        force = bool(request.payload.get("force"))
        claim = board.release(header, force=force, reason="manual")
        if claim is None:
            raise P.ProtocolError("esa issue no estaba bloqueada", status=404)
        return 200, {"released": claim}

    def board_state(request: P.Request) -> tuple[int, dict]:
        return 200, board.board_view()

    def journal(request: P.Request) -> tuple[int, dict]:
        try:
            limit = int(request.query.get("limit", "50"))
        except ValueError:
            limit = 50
        return 200, {"events": board.journal_view(limit)}

    def dispatch(request: P.Request) -> tuple[int, dict]:
        payload = request.payload
        header = P.Header.from_payload(payload)

        prompt = payload.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise P.ProtocolError("falta 'prompt' (texto de la tarea)")
        context = payload.get("context") or {}
        if not isinstance(context, dict):
            raise P.ProtocolError("'context' debe ser un objeto JSON")

        claim = board.acquire(header, reason="dispatch")
        acquired_at = claim["acquired_at"]
        task_id = payload.get("task_id") or uuid.uuid4().hex
        agent: dict | None = None

        try:
            agent = board.pick_agent(header.phase, payload.get("target"), requester=header.agent_id)
            message = {
                **header.to_dict(),
                "to": agent["agent_id"],
                "prompt": prompt,
                "context": context,
                "task_id": task_id,
            }
            logger(f"despacho #{header.issue} {header.phase.value}: {header.agent_id} -> {agent['agent_id']}")
            result = P.post_json(
                agent["url"].rstrip("/") + "/v1/message",
                message,
                token=agent.get("token") or fallback_token,
                timeout=agent_timeout,
            )
        except P.ProtocolError as exc:
            board.release_if_owned(header, acquired_at, reason=f"error: {exc.message}")
            board.note("dispatch_failed", header, {"target": agent["agent_id"] if agent else None})
            raise
        except Exception as exc:  # noqa: BLE001 - siempre hay que liberar el bloqueo
            board.release_if_owned(header, acquired_at, reason=f"error inesperado: {exc}")
            board.note("dispatch_failed", header, {"target": agent["agent_id"] if agent else None})
            raise P.ProtocolError(f"fallo inesperado del despacho: {exc}", status=500) from None

        board.mark_dispatched(agent["agent_id"])
        released = board.release_if_owned(header, acquired_at, reason="completed")
        board.note("dispatch_completed", header, {"target": agent["agent_id"]})

        return 200, {
            "task_id": task_id,
            "claim": released or claim,
            "agent": board._agent_view(agent),
            "result": result,
        }

    return {
        ("GET", "/health"): health,
        ("GET", "/v1/card"): card,
        ("GET", "/v1/agents"): agents,
        ("GET", "/v1/board"): board_state,
        ("GET", "/v1/journal"): journal,
        ("POST", "/v1/agents/register"): register,
        ("POST", "/v1/agents/refresh"): refresh,
        ("POST", "/v1/claims"): acquire,
        ("POST", "/v1/claims/release"): release,
        ("POST", "/v1/dispatch"): dispatch,
    }


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Orquestador de agentes: reparte tareas y bloquea issues.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--host", default="0.0.0.0", help="interfaz de escucha (0.0.0.0 = toda la red)")
    parser.add_argument("--port", type=int, default=P.DEFAULT_PORT_ORCHESTRATOR)
    parser.add_argument("--public-url", default=None, help="URL con la que se anuncia el orquestador")
    parser.add_argument("--agents-file", default="agents.json", help="JSON con los agentes conocidos")
    parser.add_argument("--state-file", default="orchestrator_state.json", help="estado persistente")
    parser.add_argument(
        "--journal-file",
        default="orchestrator_journal.jsonl",
        help="historial de eventos (JSONL, se añade una línea por evento)",
    )
    parser.add_argument(
        "--scope",
        choices=("issue", "phase"),
        default="issue",
        help="bloqueo por issue (por defecto) o por (issue, fase)",
    )
    parser.add_argument("--ttl", type=int, default=1800, help="segundos de vida de un bloqueo; 0 = sin caducidad")
    parser.add_argument("--agent-timeout", type=float, default=300.0, help="espera máxima por agente")
    P.add_token_args(parser)
    parser.add_argument(
        "--agent-token",
        default=None,
        help="token que usa el orquestador al llamar a los agentes (por defecto, ninguno)",
    )
    parser.add_argument(
        "--agent-token-file",
        default=None,
        help="fichero con el token de los agentes",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        token = P.resolve_token(args.token, args.token_file)
        agent_token = P.resolve_token(args.agent_token, args.agent_token_file)
    except P.ProtocolError as exc:
        print(f"error: {exc.message}", file=sys.stderr)
        return 2

    def log(message: str) -> None:
        print(f"[orquestador] {message}", flush=True)

    board = Board(
        scope=args.scope,
        ttl=args.ttl,
        state_file=args.state_file,
        journal_file=args.journal_file,
        logger=log,
    )

    configured = load_agents_file(args.agents_file, logger=log)
    if configured:
        log(f"{len(configured)} agentes en {args.agents_file}")
        refresh_agents(
            board,
            configured,
            timeout=min(args.agent_timeout, 15.0),
            fallback_token=agent_token,
            logger=log,
        )
    else:
        log("sin agentes configurados; se pueden registrar con /v1/agents/register")

    public_url = args.public_url or f"http://{args.host}:{args.port}"
    routes = make_routes(
        board,
        public_url=public_url,
        agent_timeout=args.agent_timeout,
        fallback_token=agent_token,
        configured=configured,
        logger=log,
    )

    log(f"bloqueo por {'issue' if args.scope == 'issue' else 'issue+fase'}, ttl {args.ttl}s")
    log(f"estado en {args.state_file}; historial en {args.journal_file}")
    P.serve(
        routes,
        args.host,
        args.port,
        token=token,
        logger=log,
        server_name="orquestador",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
