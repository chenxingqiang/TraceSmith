"""Attribute GPU activity to vLLM steps and add the result to an exported trace."""

import json
import re
from collections import Counter, defaultdict
from pathlib import Path

from request_tracks import encode_request_event, request_participants, request_track_events


def integer(value):
    if type(value) is int and 0 <= value < 2**64:
        return value
    if isinstance(value, str) and value and value.isascii() and value.isdecimal():
        n = int(value)
        if n < 2**64:
            return n
    raise ValueError('Expected exact unsigned 64-bit integer')


def _interval_metrics(spans, origin):
    if not spans:
        return {
            'gpu_start_ns': None,
            'gpu_end_ns': None,
            'gpu_span_ns': None,
            'gpu_busy_ns': 0,
            'gpu_sum_ns': 0,
            'gpu_gap_ns': 0,
        }
    spans = sorted(spans)
    first = spans[0][0]
    right = first
    busy = 0
    for start, end in spans:
        busy += max(0, end - max(start, right))
        right = max(right, end)
    return {
        'gpu_start_ns': first - origin,
        'gpu_end_ns': right - origin,
        'gpu_span_ns': right - first,
        'gpu_busy_ns': busy,
        'gpu_sum_ns': sum(end - start for start, end in spans),
        'gpu_gap_ns': right - first - busy,
    }


def summarize_steps(active, origin, api_mode):
    operations = {}
    steps = {}
    apis = defaultdict(list)
    for row, start, end in active:
        if row['type'] == 'operation':
            operation = integer(row.get('id', 0))
            if not operation:
                continue
            if operation in operations:
                raise ValueError('Duplicate operation id')
            operations[operation] = row
            if 'vllm.step' in row or 'vllm.phase' in row:
                steps[operation] = dict(
                    operation_id=str(operation),
                    name=row.get('name', ''),
                    phase=row.get('vllm.phase', 'unknown'),
                    step=row.get('vllm.step'),
                    scheduled_tokens=row.get('vllm.scheduled_tokens'),
                    cpu_start_ns=start - origin,
                    cpu_end_ns=end - origin,
                    cpu_span_ns=end - start,
                    **request_participants(row),
                )
        elif row['type'] == 'api':
            correlation = integer(row.get('correlation', 0))
            if correlation and row.get('context') is not None:
                apis[integer(row['context']), correlation].append((row, start))

    # Reject parent cycles up front, whether or not GPU events get attributed.
    parents = {operation: integer(row.get('parent', 0)) for operation, row in operations.items()}
    validated = set()
    for operation in operations:
        path = set()
        while operation in operations and operation not in validated:
            if operation in path:
                raise ValueError('Invalid operation parent cycle')
            path.add(operation)
            operation = parents[operation]
        validated.update(path)

    def step_for_operation(operation):
        seen = set()
        while operation:
            if operation in seen:
                raise ValueError('Invalid operation parent cycle')
            seen.add(operation)
            if operation not in operations:
                return None, 'unknown_operation'
            if operation in steps:
                return operation, None
            operation = integer(operations[operation].get('parent', 0))
        return None, 'outside_step'

    attributed = defaultdict(list)
    missing = Counter()
    for row, start, end in active:
        if row['type'] != 'gpu':
            continue
        if api_mode == 'none':
            missing['not_collected'] += 1
            continue
        key = integer(row['context']), integer(row['correlation'])
        candidates = [r for r, t in apis.get(key, []) if t <= start]
        if len(candidates) != 1:
            missing['missing_api' if not candidates else 'ambiguous_api'] += 1
            continue
        operation, reason = step_for_operation(integer(candidates[0].get('operation', 0)))
        if reason:
            missing[reason] += 1
        else:
            attributed[operation].append((row, start, end))

    for operation, step in steps.items():
        events = attributed[operation]
        step.update(_interval_metrics([(s, e) for _, s, e in events], origin))
        step.update(
            gpu_events=len(events),
            gpu_by_role=dict(Counter(r.get('role', 'unknown') for r, _, _ in events)),
            devices=[],
        )
        for device in sorted({integer(r['device']) for r, _, _ in events}):
            spans = [(s, e) for r, s, e in events if integer(r['device']) == device]
            step['devices'].append(
                dict(device=device, gpu_events=len(spans), **_interval_metrics(spans, origin))
            )
        step['association_status'] = 'correlated_activity' if events else 'no_correlated_activity'
        if api_mode == 'none':
            step.update({key: None for key in step if key.startswith('gpu_')})
            step.update(association_status='not_collected', devices=[])
    return {
        'origin_ns_exact': str(origin),
        'api_mode': api_mode,
        'attributed_gpu_events': sum(map(len, attributed.values())),
        'unattributed_gpu_by_reason': dict(missing),
        'steps': sorted(steps.values(), key=lambda step: step['cpu_start_ns']),
    }


def render_steps(summary):
    lines = [
        '# vLLM step summary',
        '',
        'Capture accepted: `'
        + str(summary.get('capture_accepted', 'unknown'))
        + '`; completion: `'
        + summary.get('completion_status', 'unknown')
        + '`.',
        '',
        'GPU columns cover the activity correlated with each step. GPU busy is the union of '
        'those intervals.',
        '',
        '| Step | Phase | CPU span, ms | GPU span, ms | GPU busy, ms | GPU events | Association |',
        '| --- | --- | ---: | ---: | ---: | ---: | --- |',
    ]

    def milliseconds(value):
        return 'unknown' if value is None else f'{value / 1e6:.6f}'

    for step in summary['steps']:
        lines.append(
            '| '
            + ' | '.join(
                [
                    str(step['step'] or step['operation_id']),
                    str(step['phase']).replace('|', '\\|').replace('\n', ' '),
                    milliseconds(step['cpu_span_ns']),
                    milliseconds(step['gpu_span_ns']),
                    milliseconds(step['gpu_busy_ns']),
                    str(step['gpu_events']) if step['gpu_events'] is not None else 'unknown',
                    step['association_status'],
                ]
            )
            + ' |'
        )
    lines += [
        '',
        'Unattributed GPU events: `'
        + json.dumps(summary['unattributed_gpu_by_reason'], sort_keys=True)
        + '`',
        '',
    ]
    return '\n'.join(lines)


def annotate_steps(path, summary):
    """Add step summary arguments and request tracks to an exported trace.

    The file is patched in place rather than parsed and rewritten, so the
    timestamps written by the exporter keep their nanosecond digits.
    """
    if not summary['steps']:
        return
    path = Path(path)
    text = path.read_text()
    # The exporter writes traceEvents first. Events are decoded one at a time
    # only to find the step markers and the offsets to insert at.
    prefix = re.match(r'\s*\{\s*"traceEvents"\s*:\s*\[', text)
    if prefix is None:
        raise ValueError('Expected native traceEvents array')
    decoder = json.JSONDecoder()
    steps = {s['operation_id']: s for s in summary['steps']}
    insertions = []
    maximum_pid = 0
    position = prefix.end()
    while True:
        while text[position].isspace():
            position += 1
        if text[position] == ']':
            break
        start = position
        event, position = decoder.raw_decode(text, position)
        maximum_pid = max(maximum_pid, int(event.get('pid', 0)))
        if event.get('cat') == 'cpu.operation' and event.get('ph') == 'X':
            step = steps.get(str(event.get('args', {}).get('id')))
            if step is not None:
                additions = {'step_summary.association_status': step['association_status']}
                for key in (
                    'cpu_span_ns',
                    'gpu_span_ns',
                    'gpu_busy_ns',
                    'gpu_gap_ns',
                    'gpu_sum_ns',
                ):
                    value = step[key]
                    additions['step_summary.' + key[:-3] + '_ms'] = (
                        None if value is None else value / 1e6
                    )
                additions['step_summary.gpu_events'] = step['gpu_events']
                member = start + 1
                while True:
                    while text[member].isspace():
                        member += 1
                    key, end = decoder.raw_decode(text, member)
                    member = end
                    while text[member].isspace():
                        member += 1
                    if text[member] != ':':
                        raise ValueError('Invalid native event member')
                    member += 1
                    while text[member].isspace():
                        member += 1
                    value, end = decoder.raw_decode(text, member)
                    if key == 'args':
                        if any(k.startswith('step_summary.') for k in value):
                            raise ValueError('Step summary arguments already present')
                        insertion = (',' if value else '') + json.dumps(
                            additions, separators=(',', ':')
                        )[1:-1]
                        insertions.append((end - 1, insertion))
                        break
                    member = end
                    while text[member].isspace():
                        member += 1
                    if text[member] != ',':
                        raise ValueError('Missing native event arguments')
                    member += 1
        while text[position].isspace():
            position += 1
        if text[position] == ',':
            position += 1
        elif text[position] != ']':
            raise ValueError('Invalid native trace event separator')
    derived = request_track_events(summary, maximum_pid + 1)
    if derived:
        insertions.append((position, ',' + ','.join(encode_request_event(e) for e in derived)))
    temporary = path.with_name(path.name + '.steps.tmp')
    with temporary.open('x') as output:
        previous = 0
        for position, addition in insertions:
            output.write(text[previous:position])
            output.write(addition)
            previous = position
        output.write(text[previous:])
    temporary.replace(path)
