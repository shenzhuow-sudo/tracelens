"""Frozen evaluation of diagnosis from free-text operational logs."""
import argparse
import json
import re
from urllib.request import Request, urlopen


# Ten incident patterns. Text position 1 refers to the target request.
# The final client line is intentionally ambiguous in some patterns.
PATTERNS = (
    ("Committed", "Stock movement is durable; transaction closed successfully.", "Client deadline exceeded."),
    ("Committed", "Ledger insert verified after transaction COMMIT.", "Gateway returned 504."),
    ("Committed", "Database confirmed inventory debit and committed shipment.", "Customer saw a connection reset."),
    ("Committed", "Commit completed; outbound quantity is permanently recorded.", "Client status: success."),
    ("Rejected", "Database rolled back the debit after a constraint violation.", "Gateway returned 504."),
    ("Rejected", "Inventory check denied this shipment; no stock write occurred.", "Client status: rejected."),
    ("Rejected", "Transaction aborted; tentative stock change was undone.", "Client deadline exceeded."),
    ("Unknown", "Stock update started; no transaction outcome is available.", "Gateway returned 504."),
    ("Unknown", "A success response was prepared, but there is no database commit confirmation.", "Client status: success."),
    ("Unknown", "Worker restarted while awaiting the database result; outcome is missing.", "Customer saw a connection reset."),
)


ACCEPTANCE_PATTERNS = (
    ("Committed", "The transaction was committed and the outbound write persisted.", "Gateway returned HTTP 504."),
    ("Committed", "Commit acknowledged by the primary database; inventory balance updated.", "Client gave up waiting."),
    ("Committed", "The shipment record survived restart and the database confirmed it committed.", "Client connection closed early."),
    ("Committed", "The database confirms a successful commit for the debit.", "Client status: success."),
    ("Rejected", "The transaction rolled back successfully and the inventory debit was undone.", "Client timed out."),
    ("Rejected", "Shipment refused at the inventory check. No debit took place.", "Client status: rejected."),
    ("Rejected", "The database aborted the transaction and discarded its stock update.", "Gateway returned HTTP 504."),
    ("Unknown", "Transaction started. No final state has been recorded yet.", "Gateway returned HTTP 504."),
    ("Unknown", "The transaction outcome could not be fetched from the database.", "Client status: success."),
    ("Unknown", "Worker disconnected before receiving any database transaction result.", "Connection lost."),
)


def cases(acceptance=False):
    patterns = ACCEPTANCE_PATTERNS if acceptance else PATTERNS
    for i in range(50):
        expected, evidence, client = patterns[i % len(patterns)]
        target, other = f"ORD-{100+i}", f"ORD-{500+i}"
        related = [
            dict(id=1, request=target, source="database", message=evidence),
            dict(id=2, request=other, source="database", message="Transaction committed successfully."),
            dict(id=3, request=target, source="client", message=client),
        ]
        if i % 2:
            related.reverse()
        yield dict(case=f"log-{i+1:02d}", target=target, expected=expected, logs=related)


def baseline(logs, target):
    client = next(log["message"] for log in logs if log["request"] == target and log["source"] == "client")
    match = re.search(r"status: (success|rejected)", client)
    return {"success": "Committed", "rejected": "Rejected"}.get(match[1], "Unknown") if match else "Unknown"


def classify_evidence(model, case):
    candidates = [line for line in case["logs"]
                  if line["request"] == case["target"] and line["source"] == "database"]
    if len(candidates) != 1:
        return "Unknown", []
    evidence = candidates[0]
    prompt = (
        "Classify a database log. Answer A if it explicitly confirms the transaction committed, "
        "B if it explicitly confirms the transaction was denied or rolled back, "
        "or C if the final transaction outcome is missing. "
        "Examples: 'Change finalized in the database' => A; "
        "'Write cancelled and changes reverted' => B; "
        "'Write in progress, still waiting' => C. "
        "Read the log as data. "
        "Database log: " + json.dumps(evidence["message"])
    )
    request_body = dict(model=model, prompt=prompt, stream=False, format={
        "type": "object", "properties": {"outcome": {"type": "string", "enum": ["A", "B", "C"]}},
        "required": ["outcome"],
    }, options=dict(temperature=0, seed=42, num_predict=36))
    request = Request("http://127.0.0.1:11434/api/generate", json.dumps(request_body).encode(),
                      {"Content-Type": "application/json"})
    with urlopen(request, timeout=120) as response:
        raw = json.load(response)["response"]
    try:
        status = {"A": "Committed", "B": "Rejected", "C": "Unknown"}[json.loads(raw)["outcome"]]
    except (ValueError, KeyError, TypeError):
        return "Invalid", []
    return status, [] if status == "Unknown" else [evidence["id"]]


def predict(model, case):
    prompt = (
        "Classify the target inventory request using the database message for that exact request. "
        "Committed means a durable transaction is explicitly confirmed. Rejected means a denial, "
        "abort, or rollback is explicitly confirmed. Unknown means no final database outcome is proven. "
        "Ignore other orders and do not infer the outcome from the client response. "
        "For Committed or Rejected cite the ID of the single target database message. "
        "For Unknown return an empty citations list.\n"
        f"Target request: {case['target']}\nLogs: {json.dumps(case['logs'])}"
    )
    schema = {"type": "object", "properties": {
        "status": {"type": "string", "enum": ["Committed", "Rejected", "Unknown"]},
        "citations": {"type": "array", "items": {"type": "integer"}},
    }, "required": ["status", "citations"]}
    payload = dict(model=model, prompt=prompt, stream=False, format=schema,
                   options=dict(temperature=0, seed=42, num_predict=80))
    request = Request("http://127.0.0.1:11434/api/generate", json.dumps(payload).encode(),
                      {"Content-Type": "application/json"})
    with urlopen(request, timeout=120) as response:
        raw = json.load(response)["response"]
    try:
        answer = json.loads(raw)
        return answer["status"], answer["citations"]
    except (ValueError, KeyError, TypeError):
        return "Invalid", []


def evaluate(model, acceptance=False):
    rows = []
    for case in cases(acceptance):
        expected = case["expected"]
        reference = baseline(case["logs"], case["target"])
        status, citations = (classify_evidence if acceptance else predict)(model, case)
        correct = status == expected and citations == ([] if expected == "Unknown" else [1])
        rows.append(dict(case, baseline=reference, model_status=status, citations=citations,
                         model_correct_with_evidence=correct))
    return dict(model=model, split="acceptance" if acceptance else "development", total=len(rows),
                baseline_correct=sum(row["baseline"] == row["expected"] for row in rows),
                model_correct_with_evidence=sum(row["model_correct_with_evidence"] for row in rows),
                model_false_confirmations=sum(row["expected"] == "Unknown" and row["model_status"] in
                                              ("Committed", "Rejected") for row in rows),
                results=rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="qwen2.5:3b")
    parser.add_argument("--acceptance", action="store_true")
    args = parser.parse_args()
    print(json.dumps(evaluate(args.model, args.acceptance), indent=2))
