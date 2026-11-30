# TraceLens

TraceLens helps investigate an inventory request whose client received a timeout even though the transaction may have committed.

## Run locally

Run `python3 server.py` in this directory with Python 3.9+ and open <http://127.0.0.1:8765>. Simulate a timeout, refresh the incident list, and select the request ID. The investigation reads a separate evidence database. Its finding links to the recorded deduction. Replay the request in the simulation panel to see that stock stays unchanged.

The inventory transaction writes its events to the same database as the deduction. A background relay copies committed events to a second SQLite database and checkpoints them only after the receiver commits. A crash between receipt and checkpoint results in a repeated delivery, which the receiver deduplicates by event ID. Keep both local database files together.

## Reproduce the benchmark

Run `python3 benchmark.py` on macOS or Linux. It uses fresh temporary databases.

| Test | Local result |
| --- | --- |
| Same operation submitted 1,000 times with 32 workers | One deduction, 999 replay responses, stock 100 → 99 |
| Two worker kill/restart runs (before sending and after receiving but before acknowledging) | 200/200 source events matched at the receiver, 201 receive attempts, zero duplicate rows |
| Recovery time, p95 | 82.5 ms from relaunch to each event being recorded in the local evidence store in one run |

Latency depends on the host and disk. The test uses separate SQLite files on one machine. The current investigation uses evidence rules. The optional PostgreSQL source and local model evaluation are documented below.

## Reproduce the diagnosis evaluation

Run `python3 evaluate.py > evaluation-results.json`. The frozen generator creates 50 synthetic cases across three outcome families, with duplicate and shuffled deliveries. The baseline takes the highest-sequence status. The investigation instead checks whether a terminal transaction event exists.

| Approach | Correct state | Correctly left unknown |
| --- | --- | --- |
| Latest-status baseline | 30/50 | 15/15 |
| Transaction evidence rules | 50/50 | 15/15 |

These cases use variations of three templates. Their expected labels reflect the transaction evidence available to the investigator. The experiment verifies behavior on those scenarios and does not estimate production accuracy or measure any AI gain.

With an already installed and running local Ollama model, run `python3 evaluate.py --ollama-model MODEL_NAME > model-results.json` to evaluate model predictions on the exact same inputs. The evaluation records raw predictions, citation support and false confirmations. The model does not control retry advice in the app.

## Run with a separate HTTP collector

From this directory, start each service in its own terminal:

```sh
python3 collector.py --port 8767
python3 server.py --port 8768 --collector http://127.0.0.1:8767
```

Open <http://127.0.0.1:8768>. The application writes inventory and outbox events locally. The collector owns its evidence database. When the collector goes away, the outbox preserves unacknowledged events, the relay retries, and investigation queries return HTTP 503 until the collector is reachable again. Local demo storage is designed for a single event source per collector, with stable source and receiver files.

Run `python3 integration.py` to reproduce lost HTTP acknowledgment with two processes and temporary databases. The receiver commits the first event and drops the connection without responding. The test force-kills the sender and restarts it twice. The first restart drains the outbox. The second has nothing pending.

| Test | Verified local result |
| --- | --- |
| HTTP acknowledgment lost after receiver commit, followed by sender restart | 201 delivery attempts, 200/200 persisted events, zero duplicate rows, empty backlog at second restart. Restart to HTTP acknowledgement p95: 171.5 ms in one run |
| Different request IDs competing for 100 units at 32 workers | 250 submissions, 100 deductions, 150 rejected, final stock 0 |

The HTTP timing starts immediately before spawning the sender and ends when the sender receives the successful HTTP reply for each event. It includes process startup and queue drain, and is measured over all 200 replies on localhost. The event whose first reply was lost is counted when its replay is acknowledged.

## PostgreSQL source acceptance

Install the optional Python driver with `python3 -m pip install 'psycopg[binary]'` in a virtual environment. Set `TRACELENS_POSTGRES_DSN` to a DSN for a dedicated test database before running `server.py`, `benchmark.py`, or `integration.py`. The source creates and uses an isolated schema keyed by its database path. Test runs create schemas, so use a disposable database. The HTTP collector keeps its independent SQLite store.

With PostgreSQL 17 on Apple Silicon, 1,000 same-key submissions resulted in one deduction. With 250 different keys for 100 units, exactly 100 succeeded. The HTTP lost-acknowledgment test recovered 200/200 events in 201 attempts with zero duplicate rows, and its local restart-to-acknowledgment p95 was 231.3 ms in one run.

## Actual local model result

[Recorded evaluation](ollama-evaluation-results.json), Qwen2.5 1.5B via Ollama at temperature zero, same 50 synthetic incidents: latest-status baseline 30/50, transaction evidence rules 50/50, model 15/50. The model returned Unknown on every case. The 84% AI target was not met. These templates directly expose structured evidence to the rules, so any future claim of AI benefit requires a separate frozen benchmark where the model can add value, such as interpreting unstructured operational logs.

## Free-text diagnosis acceptance

Run `python3 evaluate_logs.py --acceptance --model qwen2.5:3b` with the local model running. The pipeline selects the database line for the target order, asks Qwen2.5 3B to classify its text, and attaches the ID of that line to decisive classifications. The expected answer and citation are scored together. The baseline reads the target client's final status and returns Unknown when it sees no explicit success or rejection.

The [acceptance report](log-acceptance-results.json) records 50/50 correct with evidence, compared with 20/50 for the client-status baseline. All 15 cases without conclusive evidence remained Unknown. This exceeds the project targets of 42/50 and +16 percentage points against the baseline used for this suite.

The acceptance dataset comprises 10 synthetic log patterns with five variations each. Its text differs from the development set. The development run before order filtering and prompt changes is saved in [log-development-results.json](log-development-results.json) (29/50 with the 3B model). These experiments do not measure production accuracy or establish an advantage over a stronger parser using the same database text. The app still uses its deterministic evidence rules. Model evaluation is a separate local CLI workflow.

## Transaction integrity and reconciliation

Run `python3 transaction_checks.py` for SQLite, or use the same PostgreSQL configuration described above. The suite injects a database trigger failure at the commit-event insert, after the stock update and request result insert have been attempted. It checks that all three writes roll back and the same key can subsequently succeed. It also races 200 submissions with two quantities on a single idempotency key. One payload makes a single deduction, 99 matching requests replay it and 100 conflicting requests are rejected. Insufficient-stock responses are also recorded and replayed, including an HTTP 409 status for identical retries.

Run `python3 reconcile.py` against the demonstration source to compare stock to the opening balance minus recorded deductions and check that every committed operation has exactly one deduction event. The checker reads a consistent snapshot and exits nonzero on discrepancies. The acceptance test intentionally introduces a stock discrepancy, a missing event and an orphan event to verify detection.

## GitHub Actions and Docker (added 2026-11-29)

Place this directory's contents at the repository root. `.github/workflows/ci.yml`
runs on pushes, PRs and manual dispatch: assistant unit tests, transaction checks,
concurrency/crash benchmark, lost-HTTP-ack integration, and Docker smoke tests.
A local workflow file does not establish a successful hosted Actions run.

With Docker Desktop/Engine and Compose v2 installed:

```sh
docker compose up --build -d --wait
python3 tests/container_smoke.py
docker compose down
```

Open http://localhost:8765. The application and independent collector run as
non-root users with separate persistent volumes. Only the app port is published,
on localhost. This default stack uses SQLite. `down` preserves data; `down -v`
deletes demo volumes. The smoke test consumes one stock unit. This is a local
demo server, not a hardened public deployment.

## Optional read-only model explanation

Find an incident and click **Explain evidence**. Rule-based status and retry
advice remain authoritative. The model receives only matching terminal events;
it has no inventory writer, database credentials or executable tools. Responses
must preserve status and reference allowlisted event IDs. Text is rendered as
text, not HTML. Citation checks do not prove every generated sentence is true:
the UI labels explanations as advisory and links their source events.

For an installed model with Ollama already running:

```sh
TRACELENS_MODEL=qwen2.5:3b python3 server.py
```

The default endpoint is http://127.0.0.1:11434; override it with
`TRACELENS_OLLAMA_URL`. For Docker Desktop use
`TRACELENS_MODEL=qwen2.5:3b docker compose up --build -d --wait`.
The host model must accept Docker connections via host.docker.internal. On Linux,
a loopback-only Ollama listener may not be reachable from the container. Do not
expose an unauthenticated model endpoint publicly.

Missing configuration, unknown outcomes, invalid output or an unavailable model
produce a labelled rule-based fallback. Requests have a 20-second timeout and
bounded response size. Existing CLI classifier evaluation numbers do not measure
this new UI assistant. Its unit tests use mocked responses, not a real model.

Local checks:

```sh
python3 -m unittest discover -s tests -v
python3 transaction_checks.py
python3 benchmark.py
python3 integration.py
```

Docker and Ollama were not available in the implementation environment. Container
execution, live-model explanation quality and hosted Actions success remain
unverified until those environments are run.
