"""Handler de ejemplo: sustituye el cuerpo por la llamada a tu agente real.

Se carga con:

    python3 agent_server.py --ip 100.64.0.11 --handler examples.handler_ejemplo:handle

Contrato:
    handle(request) -> dict

`request` es un dict con:
    header    cabecera completa, ya validada: "<agent-id> | #42 | Implementation"
    agent_id  quién pide el trabajo
    issue     número entero
    phase     Requirements | Analysis | Design | Implementation | Testing | Docs
    prompt    texto de la tarea
    context   dict libre (rutas, ramas, enlaces a la issue...)
    task_id   identificador del despacho, para trazar

El dict devuelto debe tener, como mínimo, `output`. `status` es libre
("completed" por defecto) y `data` puede llevar lo que necesites devolver.
"""

from __future__ import annotations

import time


def handle(request: dict) -> dict:
    started = time.time()

    # Aquí va tu agente: leer el prompt, tocar el repositorio, llamar a un LLM, etc.
    output = (
        f"fase {request['phase']}, issue #{request['issue']}: {request['prompt']}"
    )

    return {
        "status": "completed",
        "output": output,
        "data": {
            "agent_id": request["agent_id"],
            "task_id": request.get("task_id"),
            "elapsed_ms": int((time.time() - started) * 1000),
        },
    }
