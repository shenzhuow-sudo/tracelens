"""Exercise the running Compose stack with fresh IDs, including persisted replay."""
import json
import time
import uuid
from urllib.request import Request, urlopen
from urllib.error import HTTPError

def request(path, payload=None):
    body = None if payload is None else json.dumps(payload).encode()
    try:
        response = urlopen(Request('http://127.0.0.1:8765' + path, body,
                                   {'Content-Type': 'application/json'}), timeout=25)
    except HTTPError as error:
        response = error
    with response:
        return response.status, json.load(response)

key = str(uuid.uuid4())
payload = dict(id=key, quantity=1, simulateTimeout=True)
assert request('/api/outbound', payload)[0] == 504
for attempt in range(50):
    code, evidence = request('/api/incidents/' + key)
    if code == 200 and evidence['status'] == 'Committed':
        break
    time.sleep(.1)
else:
    raise AssertionError('Evidence relay did not deliver')
before = request('/api/operations/' + key)[1]
code, explanation = request('/api/explanations/' + key)
assert code == 200 and explanation['status'] == 'Committed'
assert explanation['citations'] == evidence['evidence']
assert request('/api/operations/' + key)[1] == before
payload['simulateTimeout'] = False
code, result = request('/api/outbound', payload)
assert code == 200 and result['replayed']
assert request('/api/operations/' + key)[1]['stock'] == before['stock']
print('HTTP smoke passed: timeout, evidence relay, read-only explanation, idempotent replay')
