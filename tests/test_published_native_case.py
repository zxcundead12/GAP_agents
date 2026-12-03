"""Integrity of a recorded example; these tests never call a live GAP service."""
import hashlib
import importlib.util
import json
import math
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
NATIVE = ROOT / 'examples/palyanovo/native'


def load(path):
    return json.loads(path.read_text(encoding='utf-8'))


class PublishedNativeCaseTests(unittest.TestCase):
    def test_published_evidence_hashes_and_paths_are_valid(self):
        result = load(NATIVE / 'export.json')
        self.assertTrue(result['evidence'])
        for item in result['evidence']:
            path = (NATIVE / item['path']).resolve()
            self.assertTrue(path.is_relative_to(NATIVE.resolve()))
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), item['sha256'])

    def test_recorded_phase_balances_and_closed_branch(self):
        result = load(NATIVE / 'export.json')
        self.assertFalse(result['field_calibrated'])
        for field in ('Qoil', 'Qwat', 'Qgas'):
            produced = sum(v[field] for name, v in result['well_results'].items() if name.startswith('PAL_'))
            tolerance = 1e-5 if field == 'Qgas' else 0.02
            self.assertTrue(math.isclose(produced, result['outlet_results'][field], rel_tol=2e-5, abs_tol=tolerance))
            self.assertEqual(result['well_results']['PAL_R_27'][field], 0)
        self.assertEqual(result['valve_disabled_states']['PAL_V22_1'], '1')
        self.assertEqual(result['flow_units']['Qoil'], 'STB/day')
        self.assertGreater(result['outlet_results']['Qoil'], 0)

    def test_recorded_geometry_dimensions_match_declared_units(self):
        result = load(NATIVE / 'export.json')
        self.assertEqual(len(result['physical_pipe_geometry']), 17)
        for pipe in result['physical_pipe_geometry'].values():
            self.assertAlmostEqual(pipe['length_m'], pipe['native']['Length'] * 0.3048, places=7)
            self.assertAlmostEqual(pipe['ID_mm'], pipe['native']['ID'] * 25.4, places=7)
            self.assertAlmostEqual(pipe['roughness_mm'], pipe['native']['Roughness'] * 25.4, places=7)
            self.assertGreater(pipe['ID_mm'], 0)

    def test_compiler_preserves_corridor_lengths_and_inline_valve_semantics(self):
        spec = importlib.util.spec_from_file_location('published_native_builder', ROOT / 'scripts/palyanovo_remote.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        case = load(ROOT / 'examples/palyanovo/reference/demo_case.json')
        plan = module.compile_plan(case)
        self.assertEqual(len(plan['physical_pipes']), 17)
        self.assertEqual(len(plan['pseudo_connectors']), 7)
        self.assertEqual(len(plan['inline_edges']), 10)
        pipes = plan['physical_pipes']
        self.assertEqual(pipes['PAL_S08a']['length_m'] + pipes['PAL_S08b']['length_m'], 350)
        self.assertEqual(pipes['PAL_S13']['from'], 'PAL_V16a_out')
        self.assertEqual(pipes['PAL_S05']['to'], 'PAL_V16_in')
        self.assertEqual(pipes['PAL_S15']['to'], 'PAL_Uz_3_in')

    def test_recorded_agent_result_and_native_export_correlate(self):
        result = load(NATIVE / 'export.json')
        agent = load(NATIVE / 'agent_result.json')
        integration = load(NATIVE / 'integration_result.json')
        self.assertEqual(agent['run_id'], result['agent_run_id'])
        self.assertEqual(agent['execution_status'], 'SUCCESS')
        self.assertTrue(agent['llm']['called'])
        self.assertEqual(agent['llm']['evidence'], 'real')
        self.assertEqual(float(integration['qoil']), result['outlet_results']['Qoil'])
        self.assertIn(result['native_solve_job_id'], integration['job_ids'])


if __name__ == '__main__':
    unittest.main()
