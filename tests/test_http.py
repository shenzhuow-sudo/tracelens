import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.request import urlopen
from collector import HttpEvidenceStore, handler_for as collector_handler
from delivery import EvidenceStore, deliver
from server import Inventory, handler_for

class HttpTests(unittest.TestCase):
    def run_server(self, handler):
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        def stop():
            server.shutdown()
            server.server_close()
            worker.join()
        self.addCleanup(stop)
        return 'http://127.0.0.1:' + str(server.server_port)

    def test_explanation_through_independent_collector(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Inventory(Path(directory) / 'source.db')
            store = EvidenceStore(Path(directory) / 'evidence.db')
            collector = HttpEvidenceStore(self.run_server(collector_handler(store)))
            source.submit('test', 1, True)
            deliver(source, collector)
            app = self.run_server(handler_for(source, collector))
            before = source.inspect('test')
            evidence = store.inspect('test')['evidence']
            class Model(BaseHTTPRequestHandler):
                def do_POST(self):
                    payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                    assert 'tools' not in payload
                    body = json.dumps({'response': json.dumps(dict(status='Committed',
                        explanation='A deduction was recorded.', citations=evidence))}).encode()
                    self.send_response(200)
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
            model = self.run_server(Model)
            with patch.dict(os.environ, {'TRACELENS_MODEL': 'fake', 'TRACELENS_OLLAMA_URL': model}):
                with urlopen(app + '/api/explanations/test') as response:
                    result = json.load(response)
                self.assertEqual(result['mode'], 'model')
                self.assertEqual(result['citations'], evidence)
            with patch.dict(os.environ, {'TRACELENS_MODEL': ''}):
                with urlopen(app + '/api/explanations/test') as response:
                    self.assertEqual(json.load(response)['mode'], 'rules')
            self.assertEqual(before, source.inspect('test'))
            with urlopen(app + '/') as response:
                self.assertIn(b'Explain evidence', response.read())
