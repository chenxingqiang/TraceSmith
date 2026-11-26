"""Collector lifecycle tests against a stub MCPTI; no SDK or GPU is needed."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as N

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'integrations/maca/python'))


@unittest.skipUnless(shutil.which('g++'), 'C++ compiler unavailable')
class CollectorLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix='maca-lifecycle-')
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.output = Path(cls.temporary.name)
        fixture = ROOT / 'integrations/maca/collector/tests'
        include = ROOT / 'integrations/maca/collector/include'
        # The collector dlopens libmcruntime.so at start; an empty library is enough.
        subprocess.run(
            [
                'g++',
                '-shared',
                '-fPIC',
                '-x',
                'c++',
                '-',
                '-o',
                str(cls.output / 'libmcruntime.so'),
            ],
            input='int test_runtime;',
            text=True,
            check=True,
            capture_output=True,
        )
        cls.binary = cls.output / 'lifecycle'
        subprocess.run(
            [
                'g++',
                '-std=c++17',
                '-pthread',
                '-I' + str(fixture),
                '-I' + str(include),
                str(ROOT / 'integrations/maca/collector/src/capture.cpp'),
                str(fixture / 'lifecycle.cpp'),
                '-ldl',
                '-Wl,--wrap=calloc,--wrap=free,--wrap=pthread_mutex_lock',
                '-o',
                str(cls.binary),
            ],
            check=True,
            capture_output=True,
            text=True,
        )

    def run_case(self, mode, stdin=None):
        env = dict(os.environ, LD_LIBRARY_PATH=str(self.output))
        env.pop('MACA_CAPTURE_PREFIX', None)
        result = subprocess.run(
            [str(self.binary), mode],
            env=env,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_full_api_capture(self):
        self.run_case('api_full')

    def test_minimal_mode_keeps_launch_and_handles_null_exit_name(self):
        self.run_case('api_minimal')

    def test_gpu_only_mode_keeps_markers_and_activity(self):
        self.run_case('api_none')

    def test_invalid_api_mode_fails_before_output_or_subscription(self):
        self.run_case('api_invalid')

    def test_stop_drains_admitted_callback_before_quality(self):
        self.run_case('drain')

    def test_concurrent_stop_closes_once(self):
        self.run_case('concurrent_stop')

    def test_late_callback_does_not_reach_sink(self):
        self.run_case('late_callback')

    def test_failed_initialization_releases_sink(self):
        self.run_case('init_failure')

    def test_stop_drains_buffer_request_before_quality(self):
        self.run_case('request_drain')

    def test_fork_during_start_rejects_inherited_capture(self):
        self.run_case('fork_start')

    def test_failed_unsubscribe_can_be_retried(self):
        self.run_case('unsubscribe_failure')

    def test_request_annotations_fit_collector_field_limit(self):
        from vllm_step_metadata import RequestAliases, step_metadata

        for count in (64, 65):
            with self.subTest(count=count):
                tokens = {str(i): 1 for i in range(count)}
                new = [N(req_id=key, num_prompt_tokens=1, num_computed_tokens=0) for key in tokens]
                scheduler = N(
                    num_scheduled_tokens=tokens,
                    total_num_scheduled_tokens=count,
                    scheduled_new_reqs=new,
                    scheduled_cached_reqs=N(req_ids=[], num_computed_tokens=[]),
                )
                metadata = step_metadata(
                    scheduler, N(requests={}), request_aliases=RequestAliases()
                )
                metadata['vllm.step'] = 1
                data = ''.join(f'{key}\t{value}\n' for key, value in metadata.items())
                self.run_case('annotations', stdin=data)
