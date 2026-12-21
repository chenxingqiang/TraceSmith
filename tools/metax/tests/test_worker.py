import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'integrations/maca/python'))


class Function:
    """Stands in for a ctypes function: callable and accepts argtypes/restype."""

    def __init__(self, call=lambda *args: 0):
        self.call = call

    def __call__(self, *args):
        return self.call(*args)


def fake_library(**overrides):
    functions = {
        'maca_capture_start': Function(),
        'maca_capture_stop': Function(),
        'maca_capture_push': Function(lambda name: 1),
        'maca_capture_pop': Function(),
        'maca_capture_annotate': Function(),
    }
    functions.update({name: Function(call) for name, call in overrides.items()})
    return SimpleNamespace(**functions)


def fake_torch(synchronize=lambda: None):
    return {'torch': SimpleNamespace(cuda=SimpleNamespace(synchronize=synchronize))}


class WorkerTests(unittest.TestCase):
    def load(self):
        path = ROOT / 'integrations/maca/python/tracesmith_maca_worker.py'
        spec = importlib.util.spec_from_file_location('worker_module', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_stop_restores_runner_and_closes_on_sync_failure(self):
        m = self.load()
        calls = []

        def original():
            pass

        def fail():
            raise RuntimeError('sync failed')

        library = SimpleNamespace(maca_capture_stop=lambda: calls.append('stop') or 0)
        worker = SimpleNamespace(
            model_runner=SimpleNamespace(execute_model=lambda: None),
            _maca_capture_state={'original': original, 'library': library, 'steps': 1},
        )
        with patch.dict(sys.modules, fake_torch(fail)):
            with self.assertRaisesRegex(RuntimeError, 'sync failed'):
                m.stop_worker_capture(worker)
        self.assertIs(worker.model_runner.execute_model, original)
        self.assertEqual(calls, ['stop'])
        self.assertFalse(hasattr(worker, '_maca_capture_state'))

    def test_second_window_is_rejected(self):
        m = self.load()
        worker = SimpleNamespace(_maca_capture_used=True)
        with self.assertRaisesRegex(RuntimeError, 'one capture window'):
            m.start_worker_capture(worker, 'missing.so', 'unused')

    def test_step_metadata_forwarded_without_extra_sync(self):
        m = self.load()
        calls = []
        fields = {}
        lib = fake_library(
            maca_capture_push=lambda name: calls.append(name) or 1,
            maca_capture_annotate=lambda token, key, value: fields.update(
                {key.decode(): value.decode()}
            )
            or 0,
        )
        request = SimpleNamespace(req_id='private', prompt_token_ids=[1, 2], num_computed_tokens=0)
        scheduler = SimpleNamespace(
            num_scheduled_tokens={'private': 2},
            total_num_scheduled_tokens=2,
            scheduled_new_reqs=[request],
            scheduled_cached_reqs=SimpleNamespace(req_ids=[], num_computed_tokens=[]),
        )

        def original(scheduler_output):
            return scheduler_output

        worker = SimpleNamespace(model_runner=SimpleNamespace(execute_model=original, requests={}))
        with (
            patch.dict(sys.modules, fake_torch(lambda: calls.append('sync'))),
            patch.object(m.ctypes, 'CDLL', return_value=lib),
        ):
            m.start_worker_capture(worker, 'library', 'unused')
            result = worker.model_runner.execute_model(scheduler_output=scheduler)
        self.assertIs(result, scheduler)
        self.assertEqual(fields['vllm.phase'], 'prefill')
        self.assertEqual(fields['vllm.num_requests'], '1')
        self.assertEqual(calls.count('sync'), 1)
        self.assertNotIn('private', str(fields))

    def test_invalid_request_tracks_rejected_before_capture(self):
        m = self.load()
        worker = SimpleNamespace()
        with patch.dict(m.os.environ, {'MACA_CAPTURE_REQUEST_TRACKS': 'invalid'}):
            with self.assertRaisesRegex(ValueError, 'must be 0 or 1'):
                m.start_worker_capture(worker, 'unused', 'unused')

    def test_collector_without_annotate_rejected_before_capture(self):
        m = self.load()
        worker = SimpleNamespace(model_runner=SimpleNamespace(execute_model=lambda: None))
        lib = fake_library()
        del lib.maca_capture_annotate
        with (
            patch.dict(sys.modules, fake_torch()),
            patch.object(m.ctypes, 'CDLL', return_value=lib),
        ):
            with self.assertRaisesRegex(RuntimeError, 'rebuild libmaca-capture'):
                m.start_worker_capture(worker, 'old.so', 'unused')
        self.assertFalse(getattr(worker, '_maca_capture_used', False))

    def test_marker_cleanup_does_not_mask_workload_error(self):
        m = self.load()
        popped = []

        def original(*args, **kwargs):
            raise ValueError('original workload')

        worker = SimpleNamespace(model_runner=SimpleNamespace(execute_model=original, requests={}))
        lib = fake_library(maca_capture_pop=lambda token: popped.append(token) or 1)
        with (
            patch.dict(sys.modules, fake_torch()),
            patch.object(m.ctypes, 'CDLL', return_value=lib),
        ):
            m.start_worker_capture(worker, 'new.so', 'unused')
            with (
                self.assertLogs(level='ERROR'),
                self.assertRaisesRegex(ValueError, 'original workload'),
            ):
                worker.model_runner.execute_model(None)
        self.assertEqual(popped, [1])
