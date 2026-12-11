import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as N

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'integrations/maca/python'))
from vllm_step_metadata import RequestAliases, step_metadata  # noqa: E402


def new_request(req_id, prompt_tokens):
    return N(req_id=req_id, num_prompt_tokens=prompt_tokens, num_computed_tokens=0)


class StepMetadataTests(unittest.TestCase):
    def scheduler(self, tokens, new=(), cached=None):
        return N(
            num_scheduled_tokens=tokens,
            total_num_scheduled_tokens=sum(tokens.values()),
            scheduled_new_reqs=list(new),
            scheduled_cached_reqs=cached or N(req_ids=[], num_computed_tokens=[]),
        )

    def test_new_prefill(self):
        request = N(req_id='secret', prompt_token_ids=[1] * 8, num_computed_tokens=0)
        m = step_metadata(self.scheduler({'secret': 4}, [request]), N(requests={}))
        self.assertEqual(m['vllm.phase'], 'prefill')
        self.assertEqual(m['vllm.prefill_tokens'], 4)
        self.assertEqual(m['vllm.num_requests'], 1)
        self.assertNotIn('secret', str(m))

    def test_chunked_cached_prefill(self):
        s = self.scheduler({'a': 3}, cached=N(req_ids=['a'], num_computed_tokens=[4]))
        m = step_metadata(s, N(requests={'a': N(num_prompt_tokens=12)}))
        self.assertEqual(m['vllm.phase'], 'prefill')

    def test_decode_with_multiple_scheduled_tokens(self):
        s = self.scheduler({'a': 3}, cached=N(req_ids=['a'], num_computed_tokens=[12]))
        m = step_metadata(s, N(requests={'a': N(num_prompt_tokens=12)}))
        self.assertEqual(m['vllm.phase'], 'decode')
        self.assertEqual(m['vllm.decode_tokens'], 3)

    def test_mixed(self):
        s = self.scheduler(
            {'a': 4, 'b': 1},
            [N(req_id='a', prompt_token_ids=[1] * 8, num_computed_tokens=0)],
            N(req_ids=['b'], num_computed_tokens=[12]),
        )
        m = step_metadata(s, N(requests={'b': N(num_prompt_tokens=12)}))
        self.assertEqual(m['vllm.phase'], 'mixed')
        self.assertEqual(m['vllm.num_requests'], 2)

    def test_missing_request_state_is_unknown(self):
        s = self.scheduler({'a': 1}, cached=N(req_ids=['a'], num_computed_tokens=[12]))
        m = step_metadata(s, N(requests={}))
        self.assertEqual(m['vllm.phase'], 'unknown')
        self.assertEqual(m['vllm.unknown_requests'], 1)

    def test_unsupported(self):
        m = step_metadata(None, N())
        self.assertEqual(m['vllm.metadata_status'], 'unsupported_scheduler_output')

    def test_idle(self):
        self.assertEqual(step_metadata(self.scheduler({}), N())['vllm.phase'], 'idle')

    def test_inconsistent_total(self):
        s = self.scheduler({'a': 2})
        s.total_num_scheduled_tokens = 100
        m = step_metadata(s, N())
        self.assertEqual(m['vllm.phase'], 'unknown')
        self.assertEqual(m['vllm.metadata_status'], 'inconsistent_counts')

    def test_request_aliases_track_phase_without_raw_ids(self):
        aliases = RequestAliases()
        first = self.scheduler(
            {'secret-short': 64, 'secret-long': 64},
            [new_request('secret-short', 64), new_request('secret-long', 512)],
        )
        m = step_metadata(first, N(requests={}), request_aliases=aliases)
        self.assertEqual(json.loads(m['vllm.request.1'])['phase'], 'prefill')
        second = self.scheduler(
            {'secret-short': 1, 'secret-long': 127},
            cached=N(req_ids=['secret-short', 'secret-long'], num_computed_tokens=[64, 64]),
        )
        requests = {
            'secret-short': N(num_prompt_tokens=64),
            'secret-long': N(num_prompt_tokens=512),
        }
        m = step_metadata(second, N(requests=requests), request_aliases=aliases)
        self.assertEqual(m['vllm.phase'], 'mixed')
        self.assertEqual(
            json.loads(m['vllm.request.1']),
            {'phase': 'decode', 'prefill_tokens': 0, 'decode_tokens': 1, 'unknown_tokens': 0},
        )
        self.assertEqual(json.loads(m['vllm.request.2'])['prefill_tokens'], 127)
        self.assertEqual(m['vllm.request_capture_status'], 'complete')
        self.assertNotIn('secret', str(m))
        self.assertTrue(all(len(str(value).encode()) <= 512 for value in m.values()))

    def test_participants_beyond_limit_are_counted_as_omitted(self):
        tokens = {str(i): 1 for i in range(65)}
        s = self.scheduler(tokens, [new_request(key, 1) for key in tokens])
        m = step_metadata(s, N(requests={}), request_aliases=RequestAliases())
        self.assertEqual(sum(key.startswith('vllm.request.') for key in m), 16)
        self.assertEqual(m['vllm.request_capture_status'], 'partial')
        self.assertEqual(m['vllm.request_omitted'], 49)
        self.assertEqual(m['vllm.num_requests'], 65)

    def test_new_request_gets_fresh_alias_when_omitted_from_step(self):
        aliases = RequestAliases()
        self.assertEqual(aliases.resolve('reused'), 1)
        tokens = {str(i): 1 for i in range(64)}
        tokens['reused'] = 1
        first = self.scheduler(tokens, [new_request(key, 1) for key in tokens])
        step_metadata(first, N(requests={}), request_aliases=aliases)
        second = self.scheduler(
            {'reused': 1}, cached=N(req_ids=['reused'], num_computed_tokens=[1])
        )
        m = step_metadata(
            second, N(requests={'reused': N(num_prompt_tokens=1)}), request_aliases=aliases
        )
        self.assertNotIn('vllm.request.1', m)
        self.assertIn('vllm.request.66', m)

    def test_alias_limit_does_not_recycle_old_aliases(self):
        aliases = RequestAliases()
        for i in range(4096):
            self.assertEqual(aliases.resolve(str(i)), i + 1)
        self.assertIsNone(aliases.resolve('overflow'))
        self.assertIsNone(aliases.resolve('0', is_new=True))
        self.assertEqual(aliases.resolve('1'), 2)

    def test_new_request_gets_fresh_alias_when_step_counts_invalid(self):
        aliases = RequestAliases()
        self.assertEqual(aliases.resolve('reused'), 1)
        first = self.scheduler({'reused': 1}, [new_request('reused', 1)])
        first.total_num_scheduled_tokens = 2
        step_metadata(first, N(requests={}), request_aliases=aliases)
        second = self.scheduler(
            {'reused': 1}, cached=N(req_ids=['reused'], num_computed_tokens=[1])
        )
        m = step_metadata(
            second, N(requests={'reused': N(num_prompt_tokens=1)}), request_aliases=aliases
        )
        self.assertIn('vllm.request.2', m)
