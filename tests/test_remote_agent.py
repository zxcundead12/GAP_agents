"""Offline remote workflow: synthetic LLM and HTTP responses, no real API calls."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from gap_agent.agent import EngineeringAgent
from gap_agent.contracts import AgentTask
from gap_agent.llm import CompatibleLLM
from gap_agent.settings import configure, load_env
from gap_integration.http_client import GapClient, ClientError, ModelNotReady, NativeJobFailed
from gap_integration.http_service import RemoteGapService
from test_agent import SyntheticLLM, task


class RemoteAgentTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.environment = patch.dict(os.environ, {
            'GAP_BACKEND': 'http', 'GAP_API_URL': 'https://example.invalid',
            'GAP_API_TOKEN': 'teacher-test-token'}, clear=True)
        self.environment.start()
        self.client = GapClient('https://example.invalid', 'teacher-test-token', quiet=True)
        self.client.health = Mock(return_value={'api': 'ready'})
        self.client.run = Mock(return_value=123.5)
        self.service = RemoteGapService(self.root, client_factory=lambda *args, **kw: self.client)
        self.calls = []

        class Gateway:
            def call(gateway, name, arguments):
                self.calls.append(name)
                return {
                    'gap_remote_prepare_solve': self.service.prepare,
                    'gap_remote_execute': self.service.execute,
                    'gap_remote_health': self.service.health,
                }[name](**arguments)
        self.agent = EngineeringAgent(self.root, SyntheticLLM(task('solve')), Gateway())

    def tearDown(self):
        self.environment.stop()
        self.temporary.cleanup()

    def prepare_approve(self):
        prepared = self.agent.request('Рассчитай учебную модель и прочитай Qoil')
        self.assertEqual(prepared['execution_status'], 'CONFIRMATION_REQUIRED', prepared)
        approved = self.agent.approve(prepared['run_id'], 'Student', prepared['plan']['sha256'])
        self.assertEqual(approved['execution_status'], 'SUCCESS', approved)
        return prepared['run_id']

    def test_end_to_end_confirmation_result_artifact_and_no_duplicate(self):
        prepared = self.agent.request('Рассчитай Qoil')
        run_id = prepared['run_id']
        self.assertEqual(self.agent.execute(run_id)['execution_status'], 'CONFIRMATION_REQUIRED')
        self.client.run.assert_not_called()
        self.agent.approve(run_id, 'Student', prepared['plan']['sha256'])
        result = self.agent.execute(run_id)
        self.assertEqual(result['execution_status'], 'SUCCESS', result)
        artifact = json.loads(Path(result['artifacts']['integration_result']).read_text(encoding='utf-8'))
        self.assertEqual(artifact['qoil'], 123.5)
        self.assertIsNone(artifact['units'])
        self.assertEqual(self.agent.execute(run_id), result)
        self.client.run.assert_called_once_with(create_if_missing=False, wait_seconds=60)
        content = ''.join(p.read_text(encoding='utf-8') for p in (self.root / 'outputs').rglob('*.json'))
        self.assertNotIn('teacher-test-token', content)

    def test_prepare_does_not_use_http_and_includes_exact_jobs(self):
        result = self.agent.request('Посчитай дебит нефти')
        self.assertEqual(result['plan']['actions']['job_count'], 2)
        self.client.health.assert_not_called()
        self.client.run.assert_not_called()

    def test_changed_endpoint_or_account_invalidates_approval(self):
        prepared = self.agent.request('Посчитай Qoil')
        os.environ['GAP_API_TOKEN'] = 'different-account'
        result = self.agent.approve(prepared['run_id'], 'Student', prepared['plan']['sha256'])
        self.assertEqual(result['execution_status'], 'CONFIRMATION_REQUIRED')
        self.client.run.assert_not_called()

    def test_selected_outlet_is_in_exact_plan_and_change_invalidates_approval(self):
        os.environ['GAP_REMOTE_SEPARATOR'] = 'PAL_Uz_3_in'
        prepared = self.agent.request('Рассчитай наш участок')
        self.assertEqual(prepared['plan']['actions']['separator'], 'PAL_Uz_3_in')
        self.assertEqual(prepared['plan']['actions']['job_count'], 3)
        self.assertIn('SEP[{PAL_Uz_3_in}]', prepared['plan']['actions']['jobs'][-1]['tag'])
        os.environ['GAP_REMOTE_SEPARATOR'] = 'Sep1'
        rejected = self.agent.approve(prepared['run_id'], 'Student', prepared['plan']['sha256'])
        self.assertEqual(rejected['execution_status'], 'CONFIRMATION_REQUIRED')
        self.client.run.assert_not_called()

    def test_selected_outlet_is_exposed_as_validated_llm_context(self):
        os.environ['GAP_REMOTE_SEPARATOR'] = 'PAL_Uz_3_in'
        self.assertEqual(self.agent.context()['remote_result_separator'], 'PAL_Uz_3_in')
        os.environ['GAP_REMOTE_SEPARATOR'] = 'Sep1}].RUN()'
        self.assertIsNone(self.agent.context()['remote_result_separator'])

    def test_known_missing_outlet_is_not_an_unknown_calculation_outcome(self):
        os.environ['GAP_REMOTE_SEPARATOR'] = 'PAL_Uz_3_in'
        run_id = self.prepare_approve()
        self.client.job_attempted = True
        self.client.run_started = False
        self.client.run.side_effect = ModelNotReady('Selected outlet is absent')
        result = self.agent.execute(run_id)
        self.assertEqual(result['execution_status'], 'NOT_READY', result)

    def test_remote_topology_requests_are_blocked(self):
        for operation in ('build', 'smoke', 'export'):
            self.agent.llm = SyntheticLLM(task(operation, model_path='test.gap' if operation == 'export' else None))
            self.assertEqual(self.agent.request('Создай схему')['execution_status'], 'OUT_OF_SCOPE')
        self.assertFalse(self.calls)

    def test_timeout_is_cached_and_blocks_new_plan_until_manual_review(self):
        first = self.prepare_approve()
        self.client.job_attempted = True
        self.client.run.side_effect = ClientError('timeout')
        self.assertEqual(self.agent.execute(first)['execution_status'], 'TIMEOUT')
        self.agent.execute(first)
        self.assertEqual(self.client.run.call_count, 1)
        second = self.prepare_approve()
        self.assertEqual(self.agent.execute(second)['execution_status'], 'NOT_READY')
        self.assertEqual(self.agent.acknowledge(first, 'Student', 'Checked teacher job status')['execution_status'], 'SUCCESS')
        self.client.run.side_effect = None
        self.assertEqual(self.agent.execute(second)['execution_status'], 'SUCCESS')
        self.assertEqual(self.client.run.call_count, 2)

    def test_native_failure_is_saved_with_code_and_never_reported_as_flow(self):
        run_id = self.prepare_approve()
        self.client.run_started = True
        self.client.known_job_failure = True
        self.client.job_ids = ['failed-solve-job']
        self.client.run.side_effect = NativeJobFailed('failed-solve-job', 2127)
        result = self.agent.execute(run_id)
        self.assertEqual(result['execution_status'], 'API_ERROR', result)
        self.assertIn('2127', result['message'])
        artifact = json.loads(Path(result['artifacts']['integration_result']).read_text(encoding='utf-8'))
        self.assertEqual(artifact['native_error'], 2127)
        self.assertEqual(artifact['failed_job_id'], 'failed-solve-job')
        self.assertNotIn('qoil', artifact)
        self.assertEqual(self.agent.execute(run_id), result)
        self.client.run.assert_called_once()

    def test_remote_service_requires_its_own_matching_receipt(self):
        prepared = self.service.prepare()
        self.assertEqual(self.service.execute(prepared['plan_id'])['execution_status'], 'CONFIRMATION_REQUIRED')
        self.assertEqual(self.service.execute(prepared['plan_id'], 'made-up')['execution_status'], 'CONFIRMATION_REQUIRED')
        self.client.run.assert_not_called()

    def test_remote_task_cannot_select_a_local_model(self):
        with self.assertRaises(ValueError):
            AgentTask.parse(task('solve', model_path='other.gap'), self.root)


class RemoteSettingsTests(unittest.TestCase):
    def test_visible_configuration_saves_ignored_env_and_loads_without_printing_secrets(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {}, clear=True):
            output = io.StringIO()
            with patch('builtins.input', side_effect=[
                '', '', 'llm-local-key', 'https://example.invalid', 'gap-local-token'
            ]), redirect_stdout(output):
                configure(folder, show_secrets=True)
            self.assertNotIn('llm-local-key', output.getvalue())
            self.assertNotIn('gap-local-token', output.getvalue())
            os.environ.clear()
            load_env(folder)
            self.assertEqual(os.environ['GAP_LLM_API_KEY'], 'llm-local-key')
            self.assertEqual(os.environ['GAP_LLM_MODEL'], 'deepseek/deepseek-v4-pro-0813')
            self.assertEqual(os.environ['GAP_BACKEND'], 'http')
            os.environ['GAP_API_TOKEN'] = 'shell-token'
            load_env(folder)
            self.assertEqual(os.environ['GAP_API_TOKEN'], 'shell-token')

    def test_routerai_payload_uses_json_mode_and_generic_key(self):
        response = Mock()
        response.read.return_value = json.dumps({'choices': [{
            'finish_reason': 'stop', 'message': {'content': json.dumps(task('solve'))}
        }]}).encode()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        opener = Mock()
        opener.open.return_value = response
        with patch.dict(os.environ, {
            'GAP_LLM_BASE_URL': 'https://routerai.ru/api/v1',
            'GAP_LLM_MODEL': 'deepseek/deepseek-v4-pro-0813',
            'GAP_LLM_API_KEY': 'llm-test-key', 'GAP_LLM_RESPONSE_FORMAT': 'json_object'
        }, clear=True), patch('gap_agent.llm.request.build_opener', return_value=opener):
            result = CompatibleLLM().parse('Рассчитай Qoil', {'gap_backend': 'http'})
        self.assertEqual(result['operation'], 'solve')
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, 'https://routerai.ru/api/v1/chat/completions')
        self.assertEqual(request.get_header('Authorization'), 'Bearer llm-test-key')
        self.assertEqual(json.loads(request.data)['response_format'], {'type': 'json_object'})
        self.assertNotIn('teacher-test-token', request.data.decode())


if __name__ == '__main__':
    unittest.main()
