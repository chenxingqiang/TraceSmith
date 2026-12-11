"""Run the vLLM example's orchestration against a fake vllm module."""

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]


class VllmExampleTests(unittest.TestCase):
    def run_example(
        self,
        args=(),
        workload_error=False,
        cleanup_error=False,
        diagnostic_error=False,
        short_output=False,
    ):
        spec = importlib.util.spec_from_file_location(
            'vllm_capture_example', ROOT / 'examples/metax/vllm_capture.py'
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        events = []
        config = {}

        class FakeLLM:
            def __init__(self, **kwargs):
                config.update(kwargs)
                for name, variable in [
                    ('api_mode', 'MACA_CAPTURE_API_MODE'),
                    ('request_tracks', 'MACA_CAPTURE_REQUEST_TRACKS'),
                ]:
                    events.append(name + '=' + os.environ.get(variable, 'missing'))
                self.calls = 0

            def generate(self, prompts, sampling, **kwargs):
                self.calls += 1
                events.append('generate')
                if self.calls == 2 and workload_error:
                    raise ValueError('primary workload failure')
                count = 1 if short_output and self.calls == 2 else sampling.max_tokens
                completion = SimpleNamespace(token_ids=list(range(count)))
                return [SimpleNamespace(outputs=[completion]) for _ in prompts]

            def collective_rpc(self, name, args=()):
                events.append(name)
                if name == 'maca_stop_capture' and cleanup_error:
                    raise RuntimeError('secondary cleanup failure')
                return [
                    {'pid': 100 + i, 'status': 'stopped'}
                    for i in range(config['tensor_parallel_size'])
                ]

        fake = SimpleNamespace(
            LLM=FakeLLM, SamplingParams=lambda **kwargs: SimpleNamespace(**kwargs)
        )
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        output = Path(temporary.name) / 'run'
        argv = [
            'vllm_capture.py',
            '--model',
            'local-model',
            '--library',
            'collector.so',
            '--output',
            str(output),
            *args,
        ]
        original_write = Path.write_text

        def write(path, *args, **kwargs):
            if diagnostic_error and path.name == 'failure.json':
                raise OSError('No space left on device')
            return original_write(path, *args, **kwargs)

        with (
            patch.dict(sys.modules, {'vllm': fake}),
            patch.object(sys, 'argv', argv),
            patch.object(Path, 'write_text', write),
        ):
            try:
                module.main()
            except BaseException as error:
                return output, config, events, error
        return output, config, events, None

    def test_api_mode_set_before_worker_creation(self):
        output, config, events, error = self.run_example(['--api-mode', 'none'])
        self.assertIsNone(error, str(error))
        self.assertIn('api_mode=none', events)
        self.assertNotIn('api_mode', config)
        self.assertEqual(json.loads((output / 'config.json').read_text())['api_mode'], 'none')

    def test_api_mode_defaults_to_minimal_for_tensor_parallel(self):
        single, _, _, err1 = self.run_example(['--tensor-parallel-size', '1'])
        self.assertIsNone(err1, str(err1))
        self.assertEqual(
            json.loads((single / 'config.json').read_text())['api_mode'], 'full'
        )
        parallel, _, _, err2 = self.run_example(['--tensor-parallel-size', '2'])
        self.assertIsNone(err2, str(err2))
        self.assertEqual(
            json.loads((parallel / 'config.json').read_text())['api_mode'], 'minimal'
        )

    def test_request_tracks_set_before_worker_creation(self):
        output, config, events, error = self.run_example(['--request-tracks'])
        self.assertIsNone(error, str(error))
        self.assertIn('request_tracks=1', events)
        self.assertNotIn('request_tracks', config)
        self.assertTrue(json.loads((output / 'config.json').read_text())['request_tracks'])

    def test_workload_error_survives_cleanup_failure(self):
        output, _, events, error = self.run_example(workload_error=True, cleanup_error=True)
        self.assertIsInstance(error, ValueError)
        self.assertEqual(str(error), 'primary workload failure')
        self.assertIn('maca_stop_capture', events)
        self.assertTrue((output / 'started.json').is_file())
        failures = json.loads((output / 'failure.json').read_text())
        self.assertEqual(failures['primary']['type'], 'ValueError')
        self.assertEqual(failures['cleanup']['type'], 'RuntimeError')

    def test_no_capture_runs_same_workload_without_subscriber(self):
        output, config, events, error = self.run_example(
            ['--tensor-parallel-size', '2', '--no-capture']
        )
        self.assertIsNone(error, str(error))
        self.assertEqual(config['tensor_parallel_size'], 2)
        self.assertNotIn('maca_start_capture', events)
        self.assertNotIn('maca_stop_capture', events)
        result = json.loads((output / 'workload.json').read_text())
        self.assertFalse(result['capture_enabled'])
        self.assertEqual(result['generated_tokens'], [8, 8])
        self.assertGreaterEqual(result['elapsed_s'], 0)

    def test_success_records_worker_identities(self):
        output, _, _, error = self.run_example(['--tensor-parallel-size', '2'])
        self.assertIsNone(error, str(error))
        result = json.loads((output / 'workload.json').read_text())
        self.assertEqual(len(result['started']), 2)
        self.assertEqual(len(result['stopped']), 2)

    def test_workload_error_survives_diagnostic_write_failure(self):
        _, _, _, error = self.run_example(
            workload_error=True, cleanup_error=True, diagnostic_error=True
        )
        self.assertIsInstance(error, ValueError)
        self.assertEqual(str(error), 'primary workload failure')

    def test_short_output_is_primary_error_when_cleanup_also_fails(self):
        output, _, _, error = self.run_example(short_output=True, cleanup_error=True)
        self.assertIsInstance(error, RuntimeError)
        self.assertIn('Workload output count mismatch', str(error))
        failures = json.loads((output / 'failure.json').read_text())
        self.assertIn('Workload output count mismatch', failures['primary']['message'])
        self.assertIn('secondary cleanup failure', failures['cleanup']['message'])
