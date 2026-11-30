import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from io import BytesIO
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from assistant import explain
from server import Inventory
from delivery import EvidenceStore, deliver

class AssistantTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.source = Inventory(Path(self.temp.name) / 'source.db')
        self.store = EvidenceStore(Path(self.temp.name) / 'evidence.db')
        self.source.submit('sample', 1, True)
        deliver(self.source, self.store)
        self.snapshot = self.store.inspect('sample')
        self.env = patch.dict(os.environ, {'TRACELENS_MODEL': 'test-model'})
        self.env.start()
        self.addCleanup(self.env.stop)

    def response(self, **updates):
        answer = dict(status='Committed', explanation='The recorded deduction committed.',
                      citations=self.snapshot['evidence'])
        answer.update(updates)
        return BytesIO(json.dumps({'response': json.dumps(answer)}).encode())

    def test_valid_explanation_does_not_write_inventory(self):
        before = self.source.inspect('sample')
        with patch('assistant.urlopen', return_value=self.response()) as call:
            result = explain(self.snapshot)
        self.assertEqual(result['mode'], 'model')
        self.assertEqual(before, self.source.inspect('sample'))
        self.assertEqual(result['advice'], self.snapshot['advice'])
        payload = json.loads(call.call_args.args[0].data)
        self.assertNotIn('tools', payload)

    def test_foreign_citation_rejected(self):
        with patch('assistant.urlopen', return_value=self.response(citations=[999])):
            self.assertEqual(explain(self.snapshot)['mode'], 'rules')

    def test_status_override_rejected(self):
        with patch('assistant.urlopen', return_value=self.response(status='Rejected')):
            self.assertEqual(explain(self.snapshot)['status'], 'Committed')

    def test_empty_citations_rejected(self):
        with patch('assistant.urlopen', return_value=self.response(citations=[])):
            self.assertEqual(explain(self.snapshot)['mode'], 'rules')

    def test_bad_json_falls_back(self):
        with patch('assistant.urlopen', return_value=BytesIO(b'not json')):
            self.assertEqual(explain(self.snapshot)['mode'], 'rules')

    def test_connection_failure_falls_back(self):
        with patch('assistant.urlopen', side_effect=OSError('offline')):
            self.assertEqual(explain(self.snapshot)['mode'], 'rules')

    def test_unknown_never_calls_model(self):
        with patch('assistant.urlopen') as call:
            result = explain(self.store.inspect('missing'))
        call.assert_not_called()
        self.assertEqual(result['status'], 'Unknown')

    def test_disabled_never_calls_model(self):
        with patch.dict(os.environ, {'TRACELENS_MODEL': ''}), patch('assistant.urlopen') as call:
            self.assertEqual(explain(self.snapshot)['mode'], 'rules')
        call.assert_not_called()

    def test_wrong_shape_falls_back(self):
        with patch('assistant.urlopen', return_value=self.response(explanation=['bad'])):
            self.assertEqual(explain(self.snapshot)['mode'], 'rules')

if __name__ == '__main__':
    unittest.main()
