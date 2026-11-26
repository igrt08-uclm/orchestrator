# Agent orchestrator for a private network

A small, dependency-free toolkit for running one AI agent per machine. Agents
talk to each other over HTTP, and a single orchestrator routes work and **locks
the issues that are already in progress**, so two agents don't duplicate effort.

Python 3.10 or newer. Nothing to install: no SDK, no framework, no packages.

## What runs where

| File | Role | Runs |
|---|---|---|
| `agent_server.py` | Agent server. Exposes the agent over HTTP and runs the work. | One per machine |
| `orchestrator.py` | Dispatches tasks, locks issues, keeps the journal. | Exactly one |
| `agent_client.py` | Client for sending messages by hand or from another agent. | Anywhere |
| `tests/e2e.py` | End-to-end test with two agents and an orchestrator. | Anywhere, one command |
| `protocol.py` | Header, phases, agent IDs and HTTP. | Shared by the three |

```
        ┌──────────────────────┐
        │  orchestrator :9000  │
        │  dispatch + locks    │
        └───┬──────┬──────┬────┘
            │      │      │        POST /v1/dispatch
      ┌─────▼─┐ ┌──▼───┐ ┌▼──────┐
      │  A    │ │  B   │ │  C    │   agent_server.py :8000
      │ :8000 │ │:8000 │ │ :8000 │
      └───────┘ └──────┘ └───────┘
```

Every agent is both server and client: it answers incoming messages and can call
other agents with `agent_client.py` without going through the orchestrator.

## Message format

Every message carries a one-line header with three fields separated by `|`:

```
<agent-id> | #<issue> | <phase>
```

A real example:

```
4f2b8c0e1d9a7b3c5e6f708192a3b4c5 | #42 | Implementation
```

- **agent-id**: derived from the machine's address (MD5, 32 hex characters).
  No need to invent one: `python3 agent_client.py id --ip 10.0.0.11`.
- **issue**: positive integer, written with `#`.
- **phase**: one of these, spelled out:

  `Requirements` · `Analysis` · `Design` · `Implementation` · `Testing` · `Docs`

The header travels as text and is parsed again at every hop with `Header.parse`,
so the orchestrator and the agents always read the same thing. A malformed
header or an unknown phase is rejected with `400` and a message saying what was
expected; nothing is guessed.

MD5 only shortens the address here: it **authenticates nothing**. Authentication
is the bearer token.

## Quick start

Three terminals, everything on `127.0.0.1`:

```bash
# 1) agent
python3 agent_server.py --ip 127.0.0.1 --name agent-a --port 8000 \
    --phases Design --token agent-tk

# 2) orchestrator (reads agents.json)
cat > agents.json <<'JSON'
{"agents": [{"name": "agent-a", "url": "http://127.0.0.1:8000", "phases": ["Design"]}]}
JSON
python3 orchestrator.py --port 9000 --token orq-tk --agent-token agent-tk

# 3) client
python3 agent_client.py dispatch --orchestrator http://127.0.0.1:9000 \
    --from-ip 127.0.0.1 --issue 42 --phase Design \
    --prompt "break the issue into tasks" --token orq-tk
```

To inspect state and history:

```bash
python3 agent_client.py board   --orchestrator http://127.0.0.1:9000 --token orq-tk
python3 agent_client.py journal --orchestrator http://127.0.0.1:9000 --token orq-tk
```

## Test everything with one command

```bash
python3 tests/e2e.py
```

It starts two agents and an orchestrator on free loopback ports, with all state
in a temporary directory, and checks the real system: phase routing, issue
locking, the `409` another agent gets, forced release, that a rejected dispatch
doesn't touch someone else's lock, that a failed dispatch doesn't leave the issue
locked, malformed headers and phases, tokens and the journal. No VPN, no `curl`,
no network access, and it doesn't write to the project. Exits 0 when everything
passes.

## Deploying across machines

1. **Network.** Every agent must be able to reach the orchestrator, and the
   orchestrator must be able to reach every agent. That can be the same LAN, a
   WireGuard tunnel, Tailscale, or any network where the addresses are stable
   enough to write down. Prefer plain IPs over DNS names: some VPN setups don't
   resolve names across accounts, and the address also feeds the agent ID.
2. **Two tokens, generated once** and shared over a private channel:

   ```bash
   openssl rand -hex 24 > token.txt        # agents <-> orchestrator
   openssl rand -hex 24 > orq-token.txt    # clients -> orchestrator
   chmod 600 token.txt orq-token.txt
   ```

3. **Start one agent per machine**, with its own address and the phases it
   handles:

   ```bash
   python3 agent_server.py --ip 10.0.0.12 --name agent-b \
       --phases Implementation --token-file token.txt \
       --handler examples.handler_ejemplo:handle
   ```

4. **Start the orchestrator** with the list of agents:

   ```bash
   cp agents.example.json agents.json   # fill in the real addresses
   python3 orchestrator.py --port 9000 \
       --agents-file agents.json \
       --token-file orq-token.txt \
       --agent-token-file token.txt
   ```

   On startup it fetches every agent's Agent Card and keeps the identifier the
   agent itself confirms. If one doesn't answer, it is marked `offline` and the
   orchestrator keeps going.

5. **Check that they see each other**:

   ```bash
   python3 agent_client.py agents \
       --orchestrator http://10.0.0.10:9000 --token-file orq-token.txt
   ```

Both servers listen on `0.0.0.0` by default, which is what makes them reachable
over the network. Restrict that with `--host <address>` if the machine has
interfaces that shouldn't be exposed.

## Running the orchestrator as a service

The orchestrator only routes and writes a JSON file; it needs no model and very
little memory. `systemd/orquestador.service` is a template: it expects the code
in `/opt/orquestador`, state in `/var/lib/orquestador` and tokens in
`/etc/orquestador` with mode `600`.

```bash
sudo cp systemd/orquestador.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now orquestador
journalctl -u orquestador -f
```

`Restart=always` brings it back after a crash or a power cut. Keep in mind that
while the orchestrator is down nobody dispatches; the state on disk means it
resumes where it left off. If the host is a machine that gets powered off at
night, schedule the work accordingly or move the orchestrator somewhere that
stays on.

## What exactly gets locked

| Setting | Default | Effect |
|---|---|---|
| `--scope issue` | yes | One agent per issue. Two phases of the same issue don't run in parallel. |
| `--scope phase` | | One agent per `(issue, phase)`: Requirements and Docs of the same issue can run together. |
| `--ttl 1800` | 1800 s | A lock expires on its own. If an agent dies, the issue frees itself. `0` = never expires. |
| `--force` | | Release someone else's lock (`claims/release`). It is recorded in the journal. |

Rules:

- Re-locking with the same agent-id **renews** it (not a conflict).
- Any other agent gets `409` with who holds it and how many seconds remain.
- A dispatch takes the lock, calls the agent and releases it **always**: on
  success, on failure and on timeout. If the lock expired while the agent was
  still working and someone else took it, the slow dispatch won't steal it back.
- Everything (acquisitions, renewals, releases, expirations, dispatches) goes to
  the journal: `orchestrator_journal.jsonl` and `GET /v1/journal`.

## Plugging in a real agent

`--handler module:function` loads the agent's brain. The contract lives in
`examples/handler_ejemplo.py`:

```python
def handle(request: dict) -> dict:
    # request: header, agent_id, issue, phase, prompt, context, task_id
    return {"status": "completed", "output": "...", "data": {"anything": 1}}
```

That's where your code goes: read the prompt, touch the repository, call a model.
If the handler raises, the agent answers `500` with the reason and the
orchestrator releases the issue.

## HTTP API

Agent (`agent_server.py`):

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | liveness (no token) |
| GET | `/v1/card` | Agent Card: id, name, phases, URL |
| POST | `/v1/message` | receives a message with a header |

Orchestrator (`orchestrator.py`):

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | liveness (no token) |
| GET | `/v1/card` | its own description plus the agents |
| GET | `/v1/board` | issues currently locked |
| GET | `/v1/journal?limit=50` | event history |
| POST | `/v1/claims` | lock an issue |
| POST | `/v1/claims/release` | release it |
| POST | `/v1/dispatch` | dispatch a task |
| POST | `/v1/agents/register` | register an agent by hand |
| POST | `/v1/agents/refresh` | re-read the Agent Cards |

Client commands: `id`, `card`, `send`, `dispatch`, `claim`, `release`, `board`,
`agents`, `journal`, `register`, `refresh`. Run `python3 agent_client.py -h`.

## Security

- **Bearer token required** on agents and orchestrator (`--token-file` is better
  than `--token`, which ends up in shell history). Being inside a VPN is not a
  substitute for the token.
- Never expose these ports to the internet. Keep them on the private network or
  the tunnel, and use firewall rules or ACLs to allow only the orchestrator to
  reach the agents' port and only your team to reach the orchestrator.
- Tokens stay out of the repository (`.gitignore` covers `token.txt`,
  `agent-token.txt`, `*.token` and `.env`).

## Limits, stated plainly

- **Not pure A2A.** The shape is the same (Agent Card, messages with a header,
  tasks and results) but it is implemented here without `a2a-sdk`: the SDK
  doesn't provide issue locking or phase routing, and its API changes often.
  `GET /v1/card` and `POST /v1/message` are the place to put an adapter if you
  ever need to interoperate with external agents.
- **No application-level encryption**: traffic is protected by the tunnel or the
  network, not by this code.
- **The orchestrator is a single point of failure.** State survives in
  `orchestrator_state.json`, so it resumes after a restart, but while it is down
  nothing is dispatched.
- **Locks are cooperative.** An agent can call another directly with `send` and
  bypass the orchestrator. The normal flow is `dispatch`.
