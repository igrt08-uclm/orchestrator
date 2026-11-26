#!/usr/bin/env python3
"""Prueba de punta a punta: una sola orden, sin tocar nada del sistema.

    python3 tests/e2e.py

Levanta dos agentes y un orquestador en puertos libres de 127.0.0.1, con estado
en un directorio temporal, y comprueba con peticiones reales:

  - el agent-id derivado de la IP y el Agent Card
  - el reparto por fase (el orquestador elige a quien tiene esa fase)
  - el bloqueo de una issue y los conflictos 409, incluido que un despacho
    rechazado NO libere el bloqueo de otro
  - la liberación forzada, las cabeceras mal formadas y el token
  - que un despacho fallido no deje la issue bloqueada
  - el historial de eventos

No necesita Tailscale, ni curl, ni red externa. Sale con código 0 si todo pasa.
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYTHON = sys.executable

ORQ_TOKEN = "token-del-orquestador"
AGENT_TOKEN = "token-de-los-agentes"

fallos: list[str] = []
total = 0


# --------------------------------------------------------------------------- #
# Utilidades
# --------------------------------------------------------------------------- #
def check(descripcion: str, esperado, obtenido) -> None:
    global total
    total += 1
    if esperado == obtenido:
        print(f"PASS {descripcion}")
    else:
        fallos.append(f"{descripcion}: esperaba {esperado!r}, obtuve {obtenido!r}")
        print(f"FAIL {descripcion}: esperaba {esperado!r}, obtuve {obtenido!r}")


def puerto_libre() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def http(
    method: str,
    url: str,
    payload: dict | None = None,
    token: str | None = None,
    timeout: float = 30.0,
) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", "replace")
            return response.status, json.loads(body) if body.strip() else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, {"error": body}


def esperar(url: str, intentos: int = 100) -> bool:
    for _ in range(intentos):
        try:
            if http("GET", url + "/health", timeout=1)[0] == 200:
                return True
        except (urllib.error.URLError, ConnectionError):
            pass
        time.sleep(0.1)
    return False


def cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [PYTHON, "agent_client.py", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )


def cli_json(*args: str) -> dict:
    resultado = cli(*args)
    if resultado.returncode != 0:
        raise AssertionError(f"el cliente falló: {resultado.stderr.strip()}")
    return json.loads(resultado.stdout)


def arrancar(nombre: str, argumentos: list[str], log: Path) -> subprocess.Popen:
    handle = log.open("w", encoding="utf-8")
    return subprocess.Popen(
        [PYTHON, *argumentos],
        cwd=ROOT,
        stdout=handle,
        stderr=subprocess.STDOUT,
        text=True,
    )


# --------------------------------------------------------------------------- #
# Comprobaciones
# --------------------------------------------------------------------------- #
def comprobar(uno: str, dos: str, orq: str) -> None:
    # 1. Identificador y Agent Card
    identidad = cli_json("id", "--ip", "100.64.0.11")
    check("el agent-id es un MD5 de 32 hex", 32, len(identidad["agent_id"]))

    estado, tarjeta = http("GET", uno + "/v1/card", token=AGENT_TOKEN)
    check("Agent Card del agente uno", (200, "uno"), (estado, tarjeta.get("name")))

    # 2. Autenticación
    check("el orquestador rechaza sin token", 401, http("GET", orq + "/v1/board")[0])
    check("el orquestador rechaza un token malo", 401, http("GET", orq + "/v1/board", token="malo")[0])
    check("el agente rechaza sin token", 401, http("POST", uno + "/v1/message", {"header": "x | #1 | Design", "prompt": "x"})[0])
    check("el health no pide token", 200, http("GET", orq + "/health")[0])

    # 3. Reparto por fase: agente-uno (Design) pide Implementation
    resultado = cli_json(
        "dispatch",
        "--orchestrator", orq,
        "--from-id", "agente-uno",
        "--issue", "42",
        "--phase", "Implementation",
        "--prompt", "implementa el parser",
        "--token", ORQ_TOKEN,
    )
    check("el despacho va a quien tiene la fase", "agente-dos", resultado["agent"]["agent_id"])
    check("el agente responde", "completed", resultado["result"]["task"]["status"])

    estado, panel = http("GET", orq + "/v1/board", token=ORQ_TOKEN)
    check("el bloqueo se libera al terminar", [], panel["claims"])
    check("el orquestador conoce a los dos agentes", 2, len(panel["agents"]))

    # 4. Bloqueo de una issue y conflictos
    check(
        "claim de la issue 7",
        0,
        cli("claim", "--orchestrator", orq, "--from-id", "agente-uno",
            "--issue", "7", "--phase", "Design", "--token", ORQ_TOKEN).returncode,
    )
    ajeno = cli(
        "claim", "--orchestrator", orq, "--from-id", "agente-dos",
        "--issue", "7", "--phase", "Testing", "--token", ORQ_TOKEN,
    )
    check("otro agente no puede tomar la issue", 1, ajeno.returncode)
    check(
        "el conflicto dice quién la tiene",
        True,
        "ya está en curso con agente-uno" in ajeno.stderr,
    )

    # 5. Un despacho rechazado no debe tocar el bloqueo ajeno
    estado, cuerpo = http(
        "POST", orq + "/v1/dispatch",
        {"header": "agente-dos | #7 | Testing", "prompt": "x"},
        token=ORQ_TOKEN,
    )
    check("el despacho sobre una issue bloqueada se rechaza", 409, estado)
    check(
        "el rechazo explica el conflicto",
        True,
        "ya está en curso con agente-uno" in cuerpo.get("error", ""),
    )
    _, panel = http("GET", orq + "/v1/board", token=ORQ_TOKEN)
    check(
        "el bloqueo de agente-uno sigue intacto",
        [("agente-uno", 7, "Design")],
        [(c["agent_id"], c["issue"], c["phase"]) for c in panel["claims"]],
    )

    # 6. Liberación: no se puede quitar a otro sin --force
    sin_permiso = cli(
        "release", "--orchestrator", orq, "--from-id", "agente-dos",
        "--issue", "7", "--phase", "Design", "--token", ORQ_TOKEN,
    )
    check("no se libera el bloqueo ajeno", 1, sin_permiso.returncode)
    check(
        "la liberación forzada funciona",
        0,
        cli("release", "--orchestrator", orq, "--from-id", "agente-dos",
            "--issue", "7", "--phase", "Design", "--force", "--token", ORQ_TOKEN).returncode,
    )
    _, panel = http("GET", orq + "/v1/board", token=ORQ_TOKEN)
    check("el panel queda vacío", [], panel["claims"])

    # 7. Cabeceras y cuerpos inválidos
    casos = [
        ("falta la cabecera", {}, 400),
        ("cabecera sin campos", {"header": "sin-cabecera", "prompt": "x"}, 400),
        ("fase inventada", {"header": "agente-uno | #42 | Inventada", "prompt": "x"}, 400),
        ("issue sin almohadilla", {"header": "agente-uno | 42 | Design", "prompt": "x"}, 400),
        ("falta el prompt", {"header": "agente-uno | #43 | Design"}, 400),
    ]
    for descripcion, payload, esperado in casos:
        estado, _ = http("POST", orq + "/v1/dispatch", payload, token=ORQ_TOKEN)
        check(f"{descripcion} se rechaza", esperado, estado)

    # 8. Destino desconocido: 404 y sin dejar la issue bloqueada
    estado, _ = http(
        "POST", orq + "/v1/dispatch",
        {"header": "agente-uno | #44 | Design", "prompt": "x", "target": "nadie"},
        token=ORQ_TOKEN,
    )
    check("un destino desconocido devuelve 404", 404, estado)
    _, panel = http("GET", orq + "/v1/board", token=ORQ_TOKEN)
    check("el despacho fallido libera la issue", [], panel["claims"])

    # 9. El agente no acepta mensajes dirigidos a otro
    estado, _ = http(
        "POST", uno + "/v1/message",
        {"header": "agente-uno | #45 | Design", "to": "agente-dos", "prompt": "x"},
        token=AGENT_TOKEN,
    )
    check("un mensaje para otro agente se rechaza", 409, estado)

    # 10. Historial
    eventos = {
        evento["event"]
        for evento in http("GET", orq + "/v1/journal?limit=200", token=ORQ_TOKEN)[1]["events"]
    }
    for esperado in ("claim_acquired", "claim_released", "dispatch_completed", "dispatch_failed"):
        check(f"el historial registra {esperado}", True, esperado in eventos)


# --------------------------------------------------------------------------- #
# Arranque y parada
# --------------------------------------------------------------------------- #
def main() -> int:
    with tempfile.TemporaryDirectory(prefix="e2e-agentes-") as temporal:
        tmp = Path(temporal)
        puertos = {nombre: puerto_libre() for nombre in ("uno", "dos", "orq")}
        uno = f"http://127.0.0.1:{puertos['uno']}"
        dos = f"http://127.0.0.1:{puertos['dos']}"
        orq = f"http://127.0.0.1:{puertos['orq']}"

        (tmp / "agents.json").write_text(
            json.dumps(
                {
                    "agents": [
                        {"name": "uno", "url": uno, "phases": ["Design"]},
                        {"name": "dos", "url": dos, "phases": ["Implementation"]},
                    ]
                }
            ),
            encoding="utf-8",
        )

        logs = {nombre: tmp / f"{nombre}.log" for nombre in ("uno", "dos", "orq")}
        procesos: list[subprocess.Popen] = []

        print(f"levantando agentes en {uno} y {dos}, orquestador en {orq}")
        try:
            procesos.append(
                arrancar(
                    "uno",
                    ["agent_server.py", "--ip", "127.0.0.1", "--agent-id", "agente-uno",
                     "--name", "uno", "--host", "127.0.0.1", "--port", str(puertos["uno"]),
                     "--phases", "Design", "--token", AGENT_TOKEN],
                    logs["uno"],
                )
            )
            procesos.append(
                arrancar(
                    "dos",
                    ["agent_server.py", "--ip", "127.0.0.1", "--agent-id", "agente-dos",
                     "--name", "dos", "--host", "127.0.0.1", "--port", str(puertos["dos"]),
                     "--phases", "Implementation", "--token", AGENT_TOKEN],
                    logs["dos"],
                )
            )
            time.sleep(0.3)
            procesos.append(
                arrancar(
                    "orq",
                    ["orchestrator.py", "--host", "127.0.0.1", "--port", str(puertos["orq"]),
                     "--agents-file", str(tmp / "agents.json"),
                     "--state-file", str(tmp / "state.json"),
                     "--journal-file", str(tmp / "journal.jsonl"),
                     "--token", ORQ_TOKEN, "--agent-token", AGENT_TOKEN, "--ttl", "600"],
                    logs["orq"],
                )
            )

            if not all(esperar(url) for url in (uno, dos, orq)):
                print("FAIL los procesos no responden en /health")
                fallos.append("los procesos no responden en /health")
            else:
                print("los tres procesos responden; empiezan las comprobaciones\n")
                comprobar(uno, dos, orq)
        finally:
            for proceso in procesos:
                proceso.terminate()
            for proceso in procesos:
                try:
                    proceso.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proceso.kill()

            if fallos:
                for nombre, ruta in logs.items():
                    if ruta.exists():
                        print(f"\n--- últimas líneas de {nombre} ---")
                        print("\n".join(ruta.read_text(encoding="utf-8").splitlines()[-20:]))

    print()
    if fallos:
        print(f"{len(fallos)} de {total} comprobaciones fallaron:")
        for fallo in fallos:
            print(f"  - {fallo}")
        return 1

    print(f"{total} comprobaciones, todo OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
