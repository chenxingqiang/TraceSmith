"""Check one JSONL capture file and summarize its GPU activity."""

import json
from collections import Counter, defaultdict
from pathlib import Path

from maca_export import check_renderable
from request_tracks import request_participants
from step_summary import integer, summarize_steps


def decode_jsonl(data):
    """Decode capture bytes to rows, tolerating only an incomplete final line.

    Decode one line at a time: a capture truncated mid-write can end partway
    through a multi-byte character, which a whole-file decode would reject
    outright. Only an incomplete final line is recoverable -- its complete
    predecessors are kept and ``truncated`` is returned True. A malformed or
    blank line before the end is corruption and raises.

    Returns ``(rows, truncated)``.
    """
    raw_lines = data.split(b'\n')
    if raw_lines and raw_lines[-1] == b'':
        raw_lines.pop()
    rows = []
    truncated = False
    for index, raw in enumerate(raw_lines):
        try:
            rows.append(json.loads(raw.decode('utf-8')))
        except (UnicodeDecodeError, json.JSONDecodeError):
            if index == len(raw_lines) - 1:
                truncated = True
                break
            raise
    return rows, truncated


def read_jsonl(path):
    """Read one snapshot of a capture file and decode it (see decode_jsonl)."""
    return decode_jsonl(Path(path).read_bytes())


def _new_report(truncated=False):
    return {
        'accepted': False,
        'gpu_events': 0,
        'matched_gpu': 0,
        'unmatched_gpu': 0,
        'ambiguous_gpu': 0,
        'before_window': 0,
        'cross_boundary': 0,
        'invalid_intervals': 0,
        'truncated': truncated,
    }


def analyze_bytes(data):
    """Decode and validate one snapshot of capture bytes.

    Returns ``(report, rows)``. A malformed line before the end makes decoding
    fail; that becomes ``report['error']`` and ``rows`` is None. Otherwise the
    check (:func:`analyze_rows`) and the exporter (:mod:`maca_export`) operate
    on the one returned list of rows, so the export command hashes, validates
    and renders the same bytes rather than re-reading the file, and the exporter
    never emits a record the check did not validate.
    """
    try:
        rows, truncated = decode_jsonl(data)
    except ValueError as error:  # JSONDecodeError and UnicodeDecodeError
        report = _new_report()
        report['error'] = str(error)
        return report, None
    return analyze_rows(rows, truncated), rows


def analyze(path):
    """Validate a capture file (the check command). Reads the file once."""
    return analyze_bytes(Path(path).read_bytes())[0]


def analyze_rows(rows, truncated=False):
    """Validate already-decoded capture rows."""
    report = _new_report(truncated)
    try:
        # Every record must be an object with a string type; a record missing it
        # would otherwise be silently ignored here and then crash the exporter.
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get('type'), str):
                raise ValueError('Record missing type')
        if any('clock' in r and r['clock'] != 'mcpti_timestamp_ns' for r in rows):
            raise ValueError('Conflicting record clock')
        metadata = [r for r in rows if r.get('type') == 'metadata']
        if len(metadata) != 1 or metadata[0].get('clock') != 'mcpti_timestamp_ns':
            raise ValueError('Expected one process/window in mcpti_timestamp_ns clock')
        api_mode = metadata[0].get('api_mode', 'full')
        if api_mode not in ('full', 'minimal', 'none'):
            raise ValueError('Invalid API mode')
        if api_mode == 'none' and any(r.get('type') == 'api' for r in rows):
            raise ValueError('API rows contradict GPU-only mode')
        report.update(
            api_mode=api_mode,
            correlation_status='not_collected' if api_mode == 'none' else 'validated_when_accepted',
        )
        # The exporter copies record fields into the trace verbatim, so every
        # request-participation annotation that could reach it must be schema
        # checked. summarize_steps only checks step records, so validate the
        # annotation on every record that carries one -- any type, with or
        # without step markers -- and a malformed or rejected request attribute
        # fails the whole capture instead of leaking into a shared trace.
        for row in rows:
            if isinstance(row, dict) and any(key.startswith('vllm.request') for key in row):
                request_participants(row)
        origin = integer(metadata[0]['start_ns'])
        pid = integer(metadata[0]['pid'])
        report.update(pid=pid, origin_ns_exact=str(origin), clock='mcpti_timestamp_ns')
        qualities = [r for r in rows if r.get('type') == 'quality']
        fields = ('errors', 'dropped', 'omitted', 'open_operations', 'open_apis')
        quality = qualities[0] if len(qualities) == 1 else {}
        clean = bool(quality) and all(
            type(quality.get(k)) is int and quality[k] == 0 for k in fields
        )
        report['completion_status'] = (
            'runtime_synchronized'
            if quality.get('shutdown') == 'runtime_all_visible_devices_synchronized'
            else 'unknown_caller_must_synchronize'
        )
        report['source_quality'] = quality
        report['quality_status'] = 'clean' if clean else 'unknown_or_degraded'
        active = []
        apis = defaultdict(list)

        def key(row):
            if row.get('context') is None or row.get('correlation') is None:
                return None
            corr = integer(row['correlation'])
            return (integer(row['context']), corr) if corr else None

        for row in rows:
            if row.get('type') not in ('api', 'gpu', 'operation'):
                continue
            start, end = integer(row['start_ns']), integer(row['end_ns'])
            if end < start:
                report['invalid_intervals'] += 1
                continue
            if end <= origin:
                report['before_window'] += 1
                continue
            if start < origin:
                report['cross_boundary'] += 1
                continue
            active.append((row, start, end))
            if row['type'] == 'api' and key(row) is not None:
                apis[key(row)].append(start)
        intervals = defaultdict(list)
        kernels = defaultdict(list)
        roles = Counter()
        operations = []
        for row, start, end in active:
            if row['type'] == 'operation':
                operations.append({'name': row.get('name', ''), 'duration_ns': end - start})
            if row['type'] != 'gpu':
                continue
            role = row.get('role')
            if not isinstance(role, str) or not role:
                raise ValueError('GPU record requires a role')
            report['gpu_events'] += 1
            roles[role] += 1
            integer(row['context'])
            integer(row['stream'])
            integer(row['correlation'])
            parent = key(row)
            matches = sum(t <= start for t in apis[parent]) if parent is not None else 0
            report[
                'matched_gpu'
                if matches == 1
                else 'unmatched_gpu'
                if matches == 0
                else 'ambiguous_gpu'
            ] += 1
            intervals[str(integer(row['device']))].append((start, end))
            if row.get('role') == 'kernel':
                kernels[row.get('name', 'unknown')].append(end - start)
        busy = {}
        for device, spans in intervals.items():
            total = 0
            right = 0
            for start, end in sorted(spans):
                total += max(0, end - max(start, right))
                right = max(right, end)
            busy[device] = total
        report.update(
            gpu_by_role=dict(roles),
            gpu_busy_ns_by_device=busy,
            gpu_sum_ns_by_device={
                d: sum(e - s for s, e in spans) for d, spans in intervals.items()
            },
            kernels=sorted(
                [
                    {
                        'name': n,
                        'count': len(v),
                        'total_ns': sum(v),
                        'mean_ns': sum(v) / len(v),
                        'min_ns': min(v),
                        'max_ns': max(v),
                    }
                    for n, v in kernels.items()
                ],
                key=lambda r: r['total_ns'],
                reverse=True,
            ),
            operations=operations,
        )
        report['step_summary'] = summarize_steps(active, origin, api_mode)
        # Accept a capture only if the exporter can also render it: this parses
        # every renderer-consumed field (name, timestamps, tid/device/stream/
        # correlation) with the exporter's own rules, so a value the check would
        # otherwise ignore cannot be accepted here and then crash the export.
        check_renderable(rows)
        report['accepted'] = (
            clean
            and not report['truncated']
            and report['completion_status'] == 'runtime_synchronized'
            and report['gpu_events'] > 0
            and not any(report[k] for k in ('invalid_intervals', 'cross_boundary'))
            and (api_mode == 'none' or not (report['unmatched_gpu'] or report['ambiguous_gpu']))
        )
        report['step_summary'].update(
            capture_accepted=report['accepted'],
            quality_status=report['quality_status'],
            completion_status=report['completion_status'],
        )
    except (ValueError, KeyError, TypeError, AttributeError, OSError) as e:
        report['error'] = str(e)
    return report
