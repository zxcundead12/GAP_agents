"""Offline checks of the teacher API client; no token or GAP installation needed."""

import io
import unittest
import urllib.error
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import Mock, patch

from gap_client_example import ApiError, ClientError, GapClient, QOIL_TAG
from gap_integration.http_client import ModelNotReady, NativeJobFailed, qoil_tag_for_separator


class GapHttpClientTests(unittest.TestCase):
    def setUp(self):
        self.client = GapClient("https://example.invalid", "test-secret")

    def test_run_uses_existing_model_and_closes_owned_session(self):
        self.client.request = Mock(side_effect=[
            {"session_id": "s1"}, {}, {"job_id": "solve"}, {"status": "done"},
            {"job_id": "read"}, {"status": "done", "result": {"value": 42}}, {},
        ])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(self.client.run(), 42)
        self.assertEqual([call.args for call in self.client.request.call_args_list], [
            ("POST", "/v1/session"), ("GET", "/v1/model"),
            ("POST", "/v1/jobs", {"op": "run", "command_id": "solve_network"}),
            ("GET", "/v1/jobs/solve"),
            ("POST", "/v1/jobs", {"op": "get", "tag": QOIL_TAG}),
            ("GET", "/v1/jobs/read"), ("DELETE", "/v1/session"),
        ])
        self.assertIsNone(self.client.session_id)

    def test_failed_job_is_not_retried_and_session_is_closed(self):
        self.client.request = Mock(side_effect=[
            {"session_id": "s1"}, {}, {"job_id": "j1"}, {"status": "failed"}, {},
        ])
        with redirect_stdout(io.StringIO()), self.assertRaisesRegex(ClientError, "j1.*failed"):
            self.client.run()
        self.assertEqual(self.client.request.call_count, 5)
        self.assertEqual(self.client.request.call_args.args, ("DELETE", "/v1/session"))

    def test_native_failure_preserves_code_without_result_read_or_mutation_retry(self):
        self.client.request = Mock(side_effect=[
            {"session_id": "s1"}, {}, {"job_id": "j1"},
            {"status": "failed", "result": {
                "openserver_code": 2127, "detail": "test-secret private server detail",
                "error": "run another mutation", "job_id": "untrusted-job-id",
            }}, {},
        ])
        with redirect_stdout(io.StringIO()), self.assertRaises(NativeJobFailed) as caught:
            self.client.run()
        error = caught.exception
        self.assertIsInstance(error, ClientError)
        self.assertEqual(error.job_id, "j1")
        self.assertEqual(error.code, 2127)
        self.assertIn("OpenServer 2127", str(error))
        self.assertNotIn("test-secret", str(error))
        self.assertNotIn("private server detail", str(error))
        self.assertNotIn("untrusted-job-id", str(error))
        self.assertEqual(vars(error), {"job_id": "j1", "code": 2127})
        self.assertTrue(self.client.known_job_failure)
        self.assertEqual([call.args for call in self.client.request.call_args_list], [
            ("POST", "/v1/session"), ("GET", "/v1/model"),
            ("POST", "/v1/jobs", {"op": "run", "command_id": "solve_network"}),
            ("GET", "/v1/jobs/j1"), ("DELETE", "/v1/session"),
        ])
        self.assertIsNone(self.client.session_id)

    def test_native_failure_ignores_invalid_codes_and_malformed_payloads(self):
        payloads = [None, "test-secret", [], {"detail": "test-secret"}]
        payloads.extend({"openserver_code": value} for value in (
            True, False, 2127.0, "2127 test-secret", {"secret": "test-secret"},
            0, -2127, 2**31,
        ))
        for payload in payloads:
            with self.subTest(payload=payload):
                client = GapClient("https://example.invalid", "test-secret", quiet=True)
                client.request = Mock(side_effect=[
                    {"job_id": "test-secret"}, {"status": "failed", "result": payload},
                ])
                with self.assertRaises(NativeJobFailed) as caught:
                    client.job({"op": "run", "command_id": "solve_network"}, 1)
                self.assertEqual(caught.exception.job_id, "[TOKEN]")
                self.assertIsNone(caught.exception.code)
                self.assertNotIn("test-secret", str(caught.exception))
                self.assertNotIn("OpenServer", str(caught.exception))
                self.assertTrue(client.known_job_failure)
                self.assertEqual(client.request.call_count, 2)

    def test_selected_separator_is_checked_and_its_own_result_read(self):
        self.client.separator_name = 'PAL_Uz_3_in'
        self.client.request = Mock(side_effect=[
            {'session_id': 's1'}, {}, {'job_id': 'inventory'},
            {'status': 'done', 'result': {'value': 'Sep1|PAL_Uz_3_in|'}},
            {'job_id': 'solve'}, {'status': 'done'}, {'job_id': 'read'},
            {'status': 'done', 'result': {'value': '42'}}, {},
        ])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(self.client.run(), '42')
        bodies = [call.args[2] for call in self.client.request.call_args_list if len(call.args) == 3]
        self.assertEqual(bodies, [
            {'op': 'get', 'tag': 'GAP.MOD[0].SEP[$].Label'},
            {'op': 'run', 'command_id': 'solve_network'},
            {'op': 'get', 'tag': 'GAP.MOD[0].SEP[{PAL_Uz_3_in}].SOLVERRESULTS[0].Qoil'},
        ])

    def test_missing_selected_outlet_stops_before_calculation_and_closes(self):
        self.client.separator_name = 'PAL_Uz_3_in'
        self.client.request = Mock(side_effect=[
            {'session_id': 's1'}, {}, {'job_id': 'inventory'},
            {'status': 'done', 'result': {'value': 'Sep1|'}}, {},
        ])
        with redirect_stdout(io.StringIO()), self.assertRaises(ModelNotReady):
            self.client.run()
        self.assertFalse(self.client.run_started)
        self.assertFalse(any(len(call.args) == 3 and call.args[2].get('op') == 'run' for call in self.client.request.call_args_list))
        self.assertEqual(self.client.request.call_args.args, ('DELETE', '/v1/session'))

    def test_invalid_separator_cannot_inject_an_openserver_tag(self):
        for name in ('', 'Sep1}].X', 'SEP[0]', 'one two', 'A' * 33):
            with self.assertRaises(ClientError):
                qoil_tag_for_separator(name)

    def test_undefined_qoil_is_not_reported_as_success(self):
        self.client.request = Mock(side_effect=[
            {'session_id': 's1'}, {}, {'job_id': 'solve'}, {'status': 'done'},
            {'job_id': 'read'}, {'status': 'done', 'result': {'value': '3.400000e35'}}, {},
        ])
        with redirect_stdout(io.StringIO()), self.assertRaises(ModelNotReady):
            self.client.run()

    def test_conflict_does_not_close_someone_elses_session(self):
        self.client.request = Mock(side_effect=ApiError(409, "occupied"))
        with self.assertRaises(ApiError):
            self.client.run()
        self.client.request.assert_called_once_with("POST", "/v1/session")

    def test_model_created_only_with_explicit_option(self):
        self.client.request = Mock(side_effect=[
            {"session_id": "s1"}, ApiError(404, "missing"), {},
        ])
        with self.assertRaisesRegex(ClientError, "--create-if-missing"):
            self.client.run()
        self.assertNotIn(("POST", "/v1/model", {"app": "GAP"}),
                         [call.args for call in self.client.request.call_args_list])

    def test_real_request_adds_headers_and_encodes_json(self):
        response = Mock()
        response.read.return_value = b'{"job_id":"j1"}'
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        self.client.opener.open = Mock(return_value=response)
        self.client.session_id = "s1"
        self.client.request("POST", "/v1/jobs", {"op": "run"})
        request = self.client.opener.open.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"), "Bearer test-secret")
        self.assertEqual(request.get_header("X-session-id"), "s1")
        self.assertEqual(request.data, b'{"op": "run"}')

    def test_http_error_does_not_expose_token_or_response_body(self):
        self.client.opener.open = Mock(side_effect=urllib.error.HTTPError(
            "https://example.invalid", 401, "test-secret", {}, io.BytesIO(b'test-secret')))
        with self.assertRaises(ApiError) as caught:
            self.client.request("GET", "/v1/model")
        self.assertNotIn("test-secret", str(caught.exception))
        self.assertEqual(caught.exception.status, 401)

    def test_default_cli_only_checks_health_without_token_prompt(self):
        with patch("sys.argv", ["gap_client_example.py"]), \
             patch.dict("os.environ", {"GAP_API_URL": "https://example.invalid"}), \
             patch.object(GapClient, "request", return_value={
                 "api": "ready", "calculation_verified": True, "apps": ["GAP"]}) as request, \
             patch("getpass.getpass") as token_prompt, redirect_stdout(io.StringIO()):
            from gap_client_example import main
            self.assertEqual(main(), 0)
        request.assert_called_once_with("GET", "/health")
        token_prompt.assert_not_called()


if __name__ == "__main__":
    unittest.main()
