"""Actual HTTP + stdio MCP round trip against local stubs, never the teacher API."""
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from unittest.mock import patch

from gap_agent.agent import EngineeringAgent
from gap_agent.llm import CompatibleLLM
from gap_integration.http_client import QOIL_TAG, qoil_tag_for_separator
from test_agent import task


class RemoteMCPWireTests(unittest.TestCase):
    def test_llm_http_to_agent_to_stdio_mcp_to_gap_http_and_cached_result(self):
        self.round_trip('Sep1')

    def test_selected_separator_is_forwarded_to_real_mcp_process(self):
        self.round_trip('PAL_Uz_3_in')

    def round_trip(self, separator):
        records = []
        selected_tag = qoil_tag_for_separator(separator)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def respond(self, status, value):
                raw = json.dumps(value).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def handle_request(self):
                raw = self.rfile.read(int(self.headers.get('Content-Length', 0)))
                body = json.loads(raw) if raw else None
                records.append((self.command, self.path, dict(self.headers), body))
                expected_key = 'llm-stub-key' if self.path == '/chat/completions' else 'gap-stub-token'
                if self.headers.get('Authorization') != 'Bearer ' + expected_key:
                    return self.respond(401, {'detail': 'wrong token'})
                if self.path == '/chat/completions':
                    return self.respond(200, {'choices': [{
                        'finish_reason': 'stop', 'message': {'content': json.dumps(task('solve'))}}]})
                if self.path == '/health':
                    return self.respond(200, {'api': 'ready', 'calculation_verified': True, 'apps': ['GAP']})
                if self.path == '/v1/session':
                    return self.respond(200, {'session_id': 'stub-session'})
                if self.headers.get('X-Session-Id') != 'stub-session':
                    return self.respond(403, {})
                if self.path == '/v1/model':
                    return self.respond(200, {'app': 'GAP'})
                if self.path == '/v1/jobs':
                    if body == {'op': 'run', 'command_id': 'solve_network'}:
                        return self.respond(202, {'job_id': 'solve-stub'})
                    if body == {'op': 'get', 'tag': 'GAP.MOD[0].SEP[$].Label'}:
                        return self.respond(202, {'job_id': 'inventory-stub'})
                    if body == {'op': 'get', 'tag': selected_tag}:
                        return self.respond(202, {'job_id': 'read-stub'})
                    return self.respond(400, {})
                if self.path == '/v1/jobs/solve-stub':
                    return self.respond(200, {'status': 'done'})
                if self.path == '/v1/jobs/inventory-stub':
                    return self.respond(200, {'status': 'done', 'result': {'value': 'Sep1|PAL_Uz_3_in|'}})
                if self.path == '/v1/jobs/read-stub':
                    return self.respond(200, {'status': 'done', 'result': {'value': 45.6}})
                self.respond(404, {})

            do_GET = do_POST = do_DELETE = handle_request

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        project = Path(__file__).resolve().parents[1]
        try:
            with tempfile.TemporaryDirectory(dir=project / 'work', prefix='remote-wire-') as folder:
                root = Path(folder)
                for package in ('gap_agent', 'gap_integration', 'gap_manifest'):
                    shutil.copytree(project / package, root / package, ignore=shutil.ignore_patterns('__pycache__'))
                base = 'http://127.0.0.1:' + str(server.server_port)
                with patch.dict(os.environ, {
                    'GAP_BACKEND': 'http', 'GAP_API_URL': base, 'GAP_API_TOKEN': 'gap-stub-token',
                    'GAP_REMOTE_SEPARATOR': separator,
                    'GAP_LLM_BASE_URL': base, 'GAP_LLM_MODEL': 'local-stub-not-real-llm',
                    'GAP_LLM_API_KEY': 'llm-stub-key', 'GAP_LLM_RESPONSE_FORMAT': 'json_object',
                    'GAP_LLM_DISABLED': '0',
                }):
                    agent = EngineeringAgent(root, llm=CompatibleLLM())
                    with redirect_stdout(io.StringIO()):
                        prepared = agent.request('Рассчитай Qoil существующей модели')
                        self.assertEqual(prepared['execution_status'], 'CONFIRMATION_REQUIRED', prepared)
                        self.assertEqual([r[1] for r in records], ['/chat/completions'])
                        run_id = prepared['run_id']
                        self.assertEqual(agent.approve(run_id, 'Student', prepared['plan']['sha256'])['execution_status'], 'SUCCESS')
                        result = agent.execute(run_id)
                        self.assertEqual(result['execution_status'], 'SUCCESS', result)
                        count = len(records)
                        self.assertEqual(agent.execute(run_id), result)
                        self.assertEqual(len(records), count)
                    artifact = json.loads(Path(result['artifacts']['integration_result']).read_text(encoding='utf-8'))
                    self.assertEqual(artifact['qoil'], 45.6)
                    expected_ids = ([] if separator == 'Sep1' else ['inventory-stub']) + ['solve-stub', 'read-stub']
                    self.assertEqual(artifact['job_ids'], expected_ids)
                    self.assertEqual(artifact['separator'], separator)
                    self.assertEqual(artifact['qoil_tag'], selected_tag)
                    self.assertTrue(any(r[0:2] == ('DELETE', '/v1/session') for r in records))
                    for path in (root / 'outputs').rglob('*.json*'):
                        content = path.read_text(encoding='utf-8')
                        self.assertNotIn('gap-stub-token', content)
                        self.assertNotIn('llm-stub-key', content)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == '__main__':
    unittest.main()
