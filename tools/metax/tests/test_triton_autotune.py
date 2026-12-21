import json
import sys
import tempfile
import unittest
from itertools import product
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'integrations/maca/python'))
from triton_autotune import AutotuneObserver  # noqa: E402


class ObserverTests(unittest.TestCase):
    def test_startup_decision_reused_in_window(self):
        for disk_hit, selector in product((False, True), ('other, <lambda>', '*')):
            with (
                self.subTest(disk_hit=disk_hit, selector=selector),
                tempfile.TemporaryDirectory() as directory,
            ):
                self.check_observer(disk_hit, selector, Path(directory))

    def check_observer(self, disk_hit, selector, directory):
        class Config:
            kwargs = {'BK': 32}
            num_warps, num_stages, num_ctas = 4, 2, 1

        class Autotuner:
            base_fn = staticmethod(lambda: None)
            configs = [Config(), Config()]
            arg_names, keys = ['q'], []
            cache_results = True

            def check_disk_cache(self):
                return disk_hit

            def run(self, q):
                if ('bf16',) not in self.cache:
                    self.check_disk_cache()
                    self.cache[('bf16',)] = self.configs[0]
                    self.configs_timings = {self.configs[0]: [0.5], self.configs[1]: [float('inf')]}
                self.best_config = self.cache[('bf16',)]
                return q

        module = ModuleType('triton.runtime.autotuner')
        module.Autotuner = Autotuner
        with patch.dict(sys.modules, {module.__name__: module}):
            observer = AutotuneObserver(selector)

        # A decision made before the capture window opens.
        tuner = Autotuner()
        tuner.cache = {}
        tuner.run(SimpleNamespace(dtype='bf16', shape=(1, 64)))

        fields = {}
        lib = SimpleNamespace(
            maca_capture_push=lambda _: 1,
            maca_capture_pop=lambda _: 0,
            maca_capture_annotate=lambda _, key, value: fields.update({key: value}) or 0,
        )
        observer.start(lib, directory / 'capture', rank=0)
        q = SimpleNamespace(dtype='bf16', shape=(1, 16383))
        for _ in range(2):
            self.assertIs(tuner.run(q), q)
        record = json.loads(observer.path.read_text())
        self.assertEqual(record['rank'], 0)
        self.assertEqual(fields[b'user.triton.rank'], b'0')
        self.assertEqual(json.loads(fields[b'user.triton.key']), ['bf16'])
        self.assertEqual(record['source'], 'disk' if disk_hit else 'benchmark')
        self.assertEqual(record['tuning_shapes'], None if disk_hit else {'q': [1, 64]})
        self.assertEqual(record['timings'][1][1], [None])
        self.assertEqual(fields[b'user.triton.cache_hit'], b'true')
        self.assertEqual(fields[b'user.triton.current.q'], b'[1,16383]')

        def other():
            pass

        second = Autotuner()
        second.base_fn = other
        second.cache = {}
        second.run(q)
        kernels = [json.loads(line)['kernel'] for line in observer.path.read_text().splitlines()]
        self.assertEqual(kernels, ['<lambda>', 'other'])

        # A single candidate configuration is reported as fixed.
        second.configs = [second.configs[0]]
        second.run(q)
        fixed = json.loads(observer.path.read_text().splitlines()[-1])
        self.assertEqual(fixed['source'], 'fixed')
        self.assertIsNone(fixed['key'])
        self.assertEqual(fixed['timings'], [])

        def unlisted():
            pass

        third = Autotuner()
        third.base_fn = unlisted
        third.cache = {}
        self.assertIs(third.run(q), q)
        self.assertEqual(third in observer.decisions, selector == '*')
