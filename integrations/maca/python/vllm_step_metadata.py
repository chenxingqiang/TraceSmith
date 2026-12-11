"""Step annotations derived from a vLLM V1 SchedulerOutput.

Only counts and phases are exported. Prompts, token IDs and request IDs are not.
"""

from numbers import Integral
import json


class RequestAliases:
    """Map request IDs to small integers that are exported in their place."""

    def __init__(self):
        self._aliases = {}
        self._next_alias = 1

    def resolve(self, request_id, is_new=False):
        if is_new:
            self._aliases.pop(request_id, None)
        if request_id not in self._aliases:
            if self._next_alias > 4096:
                return None
            self._aliases[request_id] = self._next_alias
            self._next_alias += 1
        return self._aliases[request_id]


def _phase(prefill, decode, unknown):
    return (
        'unknown'
        if unknown
        else 'mixed'
        if prefill and decode
        else 'prefill'
        if prefill
        else 'decode'
        if decode
        else 'idle'
    )


def _count(value):
    return (
        int(value)
        if isinstance(value, Integral) and not isinstance(value, bool) and value >= 0
        else None
    )


def _prompt_length(request):
    count = _count(getattr(request, 'num_prompt_tokens', None))
    if count is not None:
        return count
    tokens = getattr(request, 'prompt_token_ids', None)
    return len(tokens) if isinstance(tokens, (list, tuple)) else None


def step_metadata(scheduler, runner, *, request_aliases=None):
    result = {
        'vllm.phase': 'unknown',
        'vllm.metadata_source': 'scheduler_output.v1',
        'vllm.metadata_status': 'unsupported_scheduler_output',
    }
    # A reused request ID gets a new alias even if the rest of the step is rejected.
    new = {r.req_id: r for r in getattr(scheduler, 'scheduled_new_reqs', ())}
    if request_aliases is not None:
        result.update({'vllm.request_capture_status': 'partial', 'vllm.request_omitted': 0})
        for key in new:
            request_aliases.resolve(key, is_new=True)
    scheduled = getattr(scheduler, 'num_scheduled_tokens', None)
    if not isinstance(scheduled, dict) or any(_count(n) is None for n in scheduled.values()):
        return result
    scheduled = {key: int(n) for key, n in scheduled.items() if n}
    total = sum(scheduled.values())
    result.update({'vllm.num_requests': len(scheduled), 'vllm.scheduled_tokens': total})
    if request_aliases is not None:
        result['vllm.request_omitted'] = len(scheduled)
    declared = _count(getattr(scheduler, 'total_num_scheduled_tokens', None))
    if declared is not None and declared != total:
        result['vllm.metadata_status'] = 'inconsistent_counts'
        return result
    cached = getattr(scheduler, 'scheduled_cached_reqs', None)
    ids = getattr(cached, 'req_ids', ())
    computed = getattr(cached, 'num_computed_tokens', ())
    prior = dict(zip(ids, computed)) if len(ids) == len(computed) else {}
    requests = getattr(runner, 'requests', {})
    prefill = decode = unknown = prefill_reqs = decode_reqs = unknown_reqs = 0
    participant_count = omitted = 0

    def participant(key, prompt, generated, missing):
        nonlocal participant_count, omitted
        if request_aliases is None:
            return
        # The collector accepts 32 fields per operation: 15 fixed ones plus 16 participants.
        if participant_count >= 16:
            omitted += 1
            return
        alias = request_aliases.resolve(key)
        if alias is None:
            omitted += 1
            return
        result[f'vllm.request.{alias}'] = json.dumps(
            {
                'phase': _phase(prompt, generated, missing),
                'prefill_tokens': prompt,
                'decode_tokens': generated,
                'unknown_tokens': missing,
            },
            separators=(',', ':'),
        )
        participant_count += 1

    for key, n in scheduled.items():
        request = new.get(key) if key in new else requests.get(key)
        length = _prompt_length(request)
        done = _count(
            getattr(request, 'num_computed_tokens', None) if key in new else prior.get(key)
        )
        if length is None or done is None:
            unknown += n
            unknown_reqs += 1
            participant(key, 0, 0, n)
            continue
        prompt = min(n, max(length - done, 0))
        prefill += prompt
        decode += n - prompt
        prefill_reqs += prompt > 0
        decode_reqs += n > prompt
        participant(key, prompt, n - prompt, 0)
    result.update(
        {
            'vllm.prefill_tokens': prefill,
            'vllm.decode_tokens': decode,
            'vllm.unknown_tokens': unknown,
            'vllm.prefill_requests': prefill_reqs,
            'vllm.decode_requests': decode_reqs,
            'vllm.unknown_requests': unknown_reqs,
            'vllm.new_requests': sum(key in new for key in scheduled),
            'vllm.metadata_status': 'partial' if unknown else 'complete',
        }
    )
    result['vllm.phase'] = _phase(prefill, decode, unknown)
    if request_aliases is not None:
        result['vllm.request_capture_status'] = 'partial' if omitted or unknown else 'complete'
        result['vllm.request_omitted'] = omitted
    return result
