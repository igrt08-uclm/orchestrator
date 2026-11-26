# Agentes repartidos por equipos (LAN / Tailscale)

Siete personas, un agente por ordenador, una issue compartida. Este repositorio
tiene los tres procesos necesarios para que los agentes se hablen, y un
orquestador que reparte el trabajo y **bloquea las issues que ya están en
curso** para que dos personas no hagan lo mismo a la vez.

Sin dependencias: solo Python 3.10 o superior. `pip install` no hace falta, y por
tanto también funciona en el portátil viejo que hace de orquestador.

## Los tres procesos

| Fichero | Papel | Dónde se ejecuta |
|---|---|---|
| `agent_server.py` | Servidor del agente. Expone el agente por HTTP y ejecuta el trabajo. | Uno por persona (7) |
| `orchestrator.py` | Reparte tareas, bloquea issues, guarda el historial. | Uno solo (el HP) |
| `agent_client.py` | Cliente para lanzar mensajes a mano o desde otro agente. | Donde haga falta |
| `tests/e2e.py` | Prueba de punta a punta con dos agentes y un orquestador. | Donde haga falta (una orden) |
| `protocol.py` | Cabecera, fases, identificadores y HTTP. | Librería de los tres |

```
        ┌──────────────────────┐
        │  orquestador :9000   │  ← HP, en la tailnet
        │  bloquea issues      │
        └───┬──────┬──────┬────┘
            │      │      │        POST /v1/dispatch
      ┌─────▼─┐ ┌──▼───┐ ┌▼──────┐
      │ ana   │ │bruno │ │ carla │   agent_server.py :8000
      │ :8000 │ │:8000 │ │ :8000 │
      └───────┘ └──────┘ └───────┘
```

Cada agente es servidor y cliente a la vez: atiende lo que le llega y puede
llamar a otros con `agent_client.py` sin pasar por el orquestador.

## El formato del mensaje

Todos los mensajes llevan una cabecera de una línea, con tres campos separados
por `|`:

```
<agent-id> | #<issue> | <fase>
```

Ejemplo real:

```
4f2b8c0e1d9a7b3c5e6f708192a3b4c5 | #42 | Implementation
```

- **agent-id**: se deriva de la IP del equipo (MD5, 32 caracteres hex). No hay
  que inventarlo: `python3 agent_client.py id --ip 100.64.0.11`.
- **issue**: número entero positivo, con `#`.
- **fase**: una de estas, sin abreviar:

  `Requirements` · `Analysis` · `Design` · `Implementation` · `Testing` · `Docs`

La cabecera viaja como texto y se vuelve a analizar en cada extremo con
`Header.parse`, así que el orquestador y los agentes interpretan lo mismo. Una
cabecera mal formada o una fase desconocida se rechazan con `400` y un mensaje
que dice qué se esperaba; nunca se adivina.

MD5 aquí solo acorta la IP: **no autentica nada**. La autenticación es el token
Bearer.

## Probarlo en local en dos minutos

Tres terminales, todo en `127.0.0.1`:

```bash
# 1) agente
python3 agent_server.py --ip 127.0.0.1 --agent-id ana --port 8000 \
    --phases Design --token agent-tk

# 2) orquestador (lee agents.json)
cat > agents.json <<'JSON'
{"agents": [{"name": "ana", "url": "http://127.0.0.1:8000", "phases": ["Design"]}]}
JSON
python3 orchestrator.py --port 9000 --token orq-tk --agent-token agent-tk

# 3) cliente
python3 agent_client.py dispatch --orchestrator http://127.0.0.1:9000 \
    --from-ip 127.0.0.1 --issue 42 --phase Design \
    --prompt "divide la issue en tareas" --token orq-tk
```

Para ver el estado y el historial:

```bash
python3 agent_client.py board   --orchestrator http://127.0.0.1:9000 --token orq-tk
python3 agent_client.py journal --orchestrator http://127.0.0.1:9000 --token orq-tk
```

## Comprobarlo todo con una orden

```bash
python3 tests/e2e.py
```

Levanta dos agentes y un orquestador en puertos libres de `127.0.0.1`, con el
estado en un directorio temporal, y comprueba contra el sistema real: el reparto
por fase, el bloqueo de una issue, que otro agente reciba `409` y no pueda
liberarla sin `--force`, que un despacho rechazado no toque el bloqueo ajeno, que
un despacho fallido no deje la issue bloqueada, las cabeceras y fases inválidas,
el token y el historial. No necesita Tailscale, ni `curl`, ni red externa, y no
toca los ficheros del proyecto. Sale con código 0 si todo pasa.

## Montaje con las 7 personas

1. **Tailscale en los 7 equipos.** Cada uno anota su IP `100.x.y.z`
   (`tailscale ip -4`). Todos en la misma tailnet, o nodos compartidos; con
   nodos compartidos usa siempre la IP `100.x`, no el nombre de MagicDNS, que no
   resuelve entre cuentas distintas.
2. **Dos tokens, una vez.** Se generan y se reparten por un canal privado:

   ```bash
   openssl rand -hex 24 > token.txt        # entre los agentes y el orquestador
   openssl rand -hex 24 > orq-token.txt    # de los clientes al orquestador
   chmod 600 token.txt orq-token.txt
   ```

3. **Cada persona arranca su agente**, con su IP y las fases que atiende:

   ```bash
   python3 agent_server.py --ip 100.64.0.12 --name bruno \
       --phases Implementation --token-file token.txt \
       --handler examples.handler_ejemplo:handle
   ```

4. **El HP arranca el orquestador** con la lista de los 6 agentes (más él mismo,
   que también corre su `agent_server.py`):

   ```bash
   cp agents.example.json agents.json   # y pon las IP reales
   python3 orchestrator.py --port 9000 \
       --agents-file agents.json \
       --token-file orq-token.txt \
       --agent-token-file token.txt
   ```

   Al arrancar lee el Agent Card de cada agente y se queda con el identificador
   real que cada uno confirma; si alguno no responde, lo marca `offline` y sigue.

5. **Comprobar que se ven**:

   ```bash
   python3 agent_client.py agents --orchestrator http://100.64.0.10:9000 --token-file orq-token.txt
   ```

El orquestador escucha en `0.0.0.0:9000` por defecto, que es lo que permite que
los demás lo alcancen por la tailnet. Si solo quieres escuchar en la interfaz de
Tailscale, pásale `--host 100.64.0.10`.

## El HP como orquestador

Solo enruta y guarda un JSON: no necesita modelo ni RAM. Lo que sí conviene:

- **systemd con reinicio automático**: `systemd/orquestador.service`. Copia el
  proyecto a `/opt/orquestador`, el estado a `/var/lib/orquestador` y el token a
  `/etc/orquestador/token` con permisos `600`.
- **Ventilación**. Un portátil cerrado en una balda se apaga solo.
- **Arranque tras corte de luz**: activa en la BIOS la opción de encender al
  volver la corriente.
- Avisa al equipo de que la disponibilidad del orquestador es la del portátil.

```bash
sudo cp systemd/orquestador.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now orquestador
journalctl -u orquestador -f
```

## Qué bloquea exactamente el orquestador

| Ajuste | Por defecto | Qué hace |
|---|---|---|
| `--scope issue` | sí | Una persona por issue. Dos fases de la misma issue no van en paralelo. |
| `--scope phase` | | Una persona por `(issue, fase)`: Requirements y Docs de la misma issue pueden ir a la vez. |
| `--ttl 1800` | 1800 s | Un bloqueo caduca solo. Si un agente muere, la issue se libera sola. `0` = sin caducidad. |
| `--force` | | Libera un bloqueo ajeno (`claims/release`). Queda en el historial. |

Reglas:

- Repetir el bloqueo con el mismo agent-id lo **renueva** (no es un conflicto).
- Otro agente recibe `409` con quién lo tiene y cuántos segundos quedan.
- Un despacho toma el bloqueo, llama al agente y lo libera **siempre**: al
  terminar, al fallar y al agotarse el tiempo. Si el bloqueo caducó mientras el
  agente trabajaba y otro lo tomó, el despacho lento no se lo quita.
- Todo (altas, renovaciones, liberaciones, caducidades, despachos) va al
  historial: `orchestrator_journal.jsonl` y `GET /v1/journal`.

## Conectar vuestros agentes de verdad

`--handler modulo:funcion` carga el cerebro del agente. El contrato está en
`examples/handler_ejemplo.py`:

```python
def handle(request: dict) -> dict:
    # request: header, agent_id, issue, phase, prompt, context, task_id
    return {"status": "completed", "output": "...", "data": {"lo_que_sea": 1}}
```

Ahí dentro va lo vuestro: leer el prompt, tocar el repositorio, llamar a un LLM.
Si el handler lanza una excepción, el agente responde `500` con el motivo y el
orquestador libera la issue.

## Endpoints

Agente (`agent_server.py`):

| Método | Ruta | Uso |
|---|---|---|
| GET | `/health` | vivo (sin token) |
| GET | `/v1/card` | Agent Card: id, nombre, fases, URL |
| POST | `/v1/message` | recibe un mensaje con cabecera |

Orquestador (`orchestrator.py`):

| Método | Ruta | Uso |
|---|---|---|
| GET | `/health` | vivo (sin token) |
| GET | `/v1/card` | su propia descripción y los agentes |
| GET | `/v1/board` | issues bloqueadas ahora mismo |
| GET | `/v1/journal?limit=50` | historial |
| POST | `/v1/claims` | bloquear una issue |
| POST | `/v1/claims/release` | liberarla |
| POST | `/v1/dispatch` | repartir una tarea |
| POST | `/v1/agents/register` | registrar un agente a mano |
| POST | `/v1/agents/refresh` | releer los Agent Cards |

Órdenes del cliente: `id`, `card`, `send`, `dispatch`, `claim`, `release`,
`board`, `agents`, `journal`, `register`, `refresh`. `python3 agent_client.py -h`.

## Seguridad

- **Token Bearer obligatorio** en agentes y orquestador (`--token-file`, mejor
  que `--token`, que queda en el historial del shell). Estar dentro de la VPN no
  sustituye al token.
- No expongas estos puertos a Internet: la tailnet es el perímetro.
- Los tokens no van al repositorio (`.gitignore` cubre `token.txt`,
  `agent-token.txt`, `*.token`, `.env`).
- Con ACLs de Tailscale, abre solo el `9000` del orquestador al resto y el
  `8000` de cada agente al orquestador.

## Crear el repositorio

```bash
git init -b main
git add .
git commit -m "Orquestador de agentes con cabecera, bloqueo de issues y reparto por fases"
gh repo create orquestador --private --source=. --push   # o créalo en la web y añade el remoto
```

## Límites, dichos claros

- **No es A2A puro.** La forma es la misma (Agent Card, mensajes con cabecera,
  tareas y resultados) pero implementada aquí sin `a2a-sdk`: el
  SDK no trae ni el bloqueo de issues ni el reparto por fases, y su API cambia a
  menudo. Si más adelante queréis interoperar con agentes de fuera, `GET
  /v1/card` y `POST /v1/message` son el sitio donde meter un adaptador.
- **Sin cifrado propio**: el tráfico va cifrado por WireGuard/Tailscale, no por
  la aplicación.
- **El orquestador es un punto único de fallo.** Con 7 personas es aceptable,
  pero si el HP se cae nadie reparte. El estado sobrevive en
  `orchestrator_state.json`, así que al volver sigue donde estaba.
- Los bloqueos son de buena fe: un agente puede llamar a otro directamente con
  `send` saltándose el orquestador. Para el flujo normal, usad `dispatch`.
