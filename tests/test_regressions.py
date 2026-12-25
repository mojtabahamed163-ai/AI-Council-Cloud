import asyncio
import os
import tempfile
import unittest
from pathlib import Path

_TMP = tempfile.TemporaryDirectory()
os.environ['DATA_DIR'] = _TMP.name

import app


class FakeResponse:
    def __init__(self, status_code=200):
        self.status_code = status_code
        self.is_error = status_code >= 400
        self.request = object()

    def json(self):
        return {'choices': [{'message': {'content': 'ok'}}]}

    @property
    def text(self):
        return 'error'


class FakeClient:
    def __init__(self, statuses=None):
        self.statuses = list(statuses or [200])
        self.calls = []

    async def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return FakeResponse(self.statuses.pop(0) if self.statuses else 200)


class CouncilRegressions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app.init_db()

    def test_turn_log_excludes_prior_task_history(self):
        history = [
            {'role': 'user', 'text': 'old prompt'},
            {'role': 'gemini', 'text': 'old answer'},
            {'role': 'gpt', 'text': 'old review'},
            {'role': 'user', 'text': 'new prompt'},
            {'role': 'gemini', 'text': 'new proposal'},
        ]
        log = app.build_turn_log(history, 'gpt', 'new review')
        self.assertEqual([entry['text'] for entry in log], ['new proposal', 'new review'])

    def test_github_token_uses_models_inference_endpoint(self):
        app.set_values({'openai_key': 'ghp_test_token'})
        client = FakeClient()
        asyncio.run(app.request_second(client, [], {}))
        self.assertEqual(client.calls[0][0], 'https://models.inference.ai.azure.com/chat/completions')
        self.assertEqual(client.calls[0][1]['json']['model'], 'gpt-4o-mini')
        self.assertEqual(client.calls[0][1]['headers']['Authorization'], 'Bearer ghp_test_token')

    def test_openai_429_uses_github_environment_fallback(self):
        old_token = os.environ.get('GITHUB_MODELS_TOKEN')
        os.environ['GITHUB_MODELS_TOKEN'] = 'github_pat_fallback'
        app.set_values({'openai_key': 'sk_test_openai'})
        client = FakeClient([429, 200])
        try:
            asyncio.run(app.request_second(client, [], {}))
        finally:
            if old_token is None:
                os.environ.pop('GITHUB_MODELS_TOKEN', None)
            else:
                os.environ['GITHUB_MODELS_TOKEN'] = old_token
        self.assertEqual([call[0] for call in client.calls], [
            'https://api.openai.com/v1/chat/completions',
            'https://models.inference.ai.azure.com/chat/completions',
        ])


if __name__ == '__main__':
    unittest.main()
