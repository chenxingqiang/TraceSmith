"""Per-request tracks derived from vLLM step annotations.

A request track shows the batches a request took part in. The GPU window of a
batch is shared by all of its requests.
"""

import json

TOKEN_FIELDS = ('prefill_tokens', 'decode_tokens', 'unknown_tokens')
REQUEST_PREFIX = 'vllm.request.'
# The only keys allowed in the vllm.request* namespace besides the participation
# objects (vllm.request.<alias>). Any other key with that prefix is rejected so
# nothing unvalidated in this namespace is copied verbatim into a shared trace.
REQUEST_NAMESPACE = 'vllm.request'
REQUEST_STATUS_FIELDS = ('vllm.request_capture_status', 'vllm.request_omitted')


def _count(value):
    if type(value) is int and 0 <= value < 2**64:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        parsed = int(value)
        if parsed < 2**64:
            return parsed
    raise ValueError('Invalid request participation count')


def request_participants(row):
    fields = {key: value for key, value in row.items() if key.startswith(REQUEST_PREFIX)}
    for key in row:
        if (
            key.startswith(REQUEST_NAMESPACE)
            and not key.startswith(REQUEST_PREFIX)
            and key not in REQUEST_STATUS_FIELDS
        ):
            raise ValueError('Unknown request-participation attribute: ' + key)
    status = row.get('vllm.request_capture_status', 'not_collected')
    omitted = _count(row.get('vllm.request_omitted', 0))
    if (
        status not in ('not_collected', 'complete', 'partial')
        or len(fields) > 16
        or (status == 'not_collected' and (fields or omitted))
        or (status == 'complete' and omitted)
    ):
        raise ValueError('Invalid request participation status')
    requests = []
    for key, value in fields.items():
        alias = key[len(REQUEST_PREFIX) :]
        if (
            not alias.isascii()
            or not alias.isdecimal()
            or not 1 <= int(alias) <= 4096
            or alias != str(int(alias))
        ):
            raise ValueError('Invalid request alias')
        participant = json.loads(value)
        if not isinstance(participant, dict):
            raise ValueError('Invalid request participation object')
        if set(participant) != set(TOKEN_FIELDS) | {'phase'}:
            raise ValueError('Unsupported request participation attributes')
        counts = [participant.get(key) for key in TOKEN_FIELDS]
        if any(type(n) is not int or not 0 <= n < 2**64 for n in counts):
            raise ValueError('Invalid request token counts')
        prefill, decode, unknown = counts
        phase = (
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
        if participant.get('phase') != phase or (status == 'complete' and unknown):
            raise ValueError('Inconsistent request participation phase')
        # Only the validated fields are exported.
        requests.append(dict(request_alias=alias, phase=phase, **dict(zip(TOKEN_FIELDS, counts))))
    if status != 'not_collected':
        if 'vllm.num_requests' in row and len(requests) + omitted != _count(
            row['vllm.num_requests']
        ):
            raise ValueError('Request participation count differs from batch')
        for key in TOKEN_FIELDS + ('scheduled_tokens',):
            expected = row.get('vllm.' + key)
            actual = sum(
                sum(r[k] for k in TOKEN_FIELDS) if key == 'scheduled_tokens' else r[key]
                for r in requests
            )
            if expected is not None:
                expected = _count(expected)
                if actual > expected or (omitted == 0 and actual != expected):
                    raise ValueError('Request participation tokens differ from batch')
    return {
        'requests': sorted(requests, key=lambda r: int(r['request_alias'])),
        'request_capture_status': status,
        'request_omitted': omitted,
    }


def request_track_events(summary, first_pid):
    """Build trace events with one process group per request alias."""
    events = []
    processes = {}
    tracks = {}
    ends = {}
    for step in summary['steps']:
        for participant in step.get('requests', []):
            alias = participant['request_alias']
            if alias not in processes:
                processes[alias] = first_pid + len(processes)
                events.append(
                    {
                        'ph': 'M',
                        'name': 'process_name',
                        'pid': processes[alias],
                        'args': {'name': 'Request ' + alias + ' / scheduled participation'},
                    }
                )
            spans = [('cpu_schedule', step['cpu_start_ns'], step['cpu_end_ns'])]
            if step['gpu_start_ns'] is not None:
                spans.append(('gpu_batch', step['gpu_start_ns'], step['gpu_end_ns']))
            for basis, start, end in spans:
                lane_ends = ends.setdefault((alias, basis), [])
                lane = next(
                    (i for i, right in enumerate(lane_ends) if right <= start), len(lane_ends)
                )
                if lane == len(lane_ends):
                    lane_ends.append(0)
                lane_ends[lane] = end
                track_key = alias, basis, lane
                if track_key not in tracks:
                    tracks[track_key] = len(tracks) + 1
                    title = 'CPU scheduling' if basis == 'cpu_schedule' else 'Shared GPU batch'
                    events.append(
                        {
                            'ph': 'M',
                            'name': 'thread_name',
                            'pid': processes[alias],
                            'tid': tracks[track_key],
                            'args': {'name': title + ' / display lane ' + str(lane)},
                        }
                    )
                args = dict(
                    participant,
                    batch_operation_id=step['operation_id'],
                    shared_batch=True,
                    timing_basis=(
                        'cpu_operation_span'
                        if basis == 'cpu_schedule'
                        else 'correlated_gpu_batch_window'
                    ),
                    phase_source='scheduler_output.v1',
                    request_capture_status=step['request_capture_status'],
                )
                events.append(
                    {
                        'ph': 'X',
                        'cat': 'derived.request_' + basis,
                        'name': participant['phase'] + ' / batch ' + step['operation_id'],
                        'pid': processes[alias],
                        'tid': tracks[track_key],
                        'ts_ns': start,
                        'dur_ns': end - start,
                        'args': args,
                    }
                )
    return events


def encode_request_event(event):
    """Serialize an event with microsecond timestamps that keep nanosecond digits."""
    if event['ph'] != 'X':
        return json.dumps(event, separators=(',', ':'))

    def microseconds(ns):
        whole, fraction = divmod(ns, 1000)
        return str(whole) + '.' + str(fraction).zfill(3)

    fields = {key: value for key, value in event.items() if key not in ('ts_ns', 'dur_ns')}
    return (
        json.dumps(fields, separators=(',', ':'))[:-1]
        + ',"ts":'
        + microseconds(event['ts_ns'])
        + ',"dur":'
        + microseconds(event['dur_ns'])
        + '}'
    )
