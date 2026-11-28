# TraceLens

A local incident investigation demo for inventory operations with ambiguous outcomes.

Run `python3 server.py` from this directory and open <http://127.0.0.1:8765>. Click **Simulate post-commit timeout**, then **Replay same request**. The simulation commits a deduction before returning an intentional HTTP 504. The replay returns the persisted result, and the timeline shows one deduction.

This milestone runs on Python 3.9+ and SQLite with no third-party dependencies. The demo is bound to localhost and persists its stock and timeline to `demo.sqlite3`. The gateway timeout is modeled as an HTTP response. Process-crash testing, an independent event receiver and PostgreSQL are later milestones described in [PROJECT_GOALS.md](PROJECT_GOALS.md).
