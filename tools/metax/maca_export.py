"""Export a saved MACA JSONL capture to a Chrome/Perfetto trace.

This replaces the former SDK-free native exporter (the ``maca-export`` binary
with its ``libmaca-jsonl-source.so`` and ``libtracesmith-maca-backend.so``
shared objects). The check (:func:`quality.analyze`) and this exporter now read
the capture through one parser (:func:`quality.read_jsonl`) and share one record
set, so the trace can only ever contain records the check validated -- there is
no second parser that could accept a record the check rejected, and an invalid
interval is dropped here (the check counts it) instead of aborting the export.

The trace is assembled as text rather than through ``json.dumps`` so that
microsecond timestamps keep their nanosecond digits (a double cannot), matching
the fields :mod:`request_tracks` and :func:`step_summary.annotate_steps` write.
"""

import json
from collections import defaultdict
from dataclasses import dataclass, field, replace
from pathlib import Path

CLOCK = 'mcpti_timestamp_ns'
QUALITY_COUNTERS = ('errors', 'dropped', 'omitted', 'open_operations', 'open_apis')
SLICE_TYPES = ('api', 'operation', 'gpu')


class InvalidIntervalError(ValueError):
    """A record whose end precedes its start; counted by the check, skipped here."""


def _unsigned(value, message='Invalid MACA integer'):
    """Parse an unsigned integer written as a JSON number or a decimal string.

    64-bit values are written as decimal strings because JSON numbers lose
    precision above 2**53; a bare number is also accepted for smaller fields.
    """
    if isinstance(value, bool):
        raise ValueError(message)
    if isinstance(value, int):
        if value < 0:
            raise ValueError(message)
        return value
    if isinstance(value, str) and value and value.isascii() and value.isdecimal():
        return int(value)
    raise ValueError(message)


def _stringify(value):
    """Match the native adapter: strings pass through, everything else is JSON."""
    if isinstance(value, str):
        return value
    if value is True:
        return 'true'
    if value is False:
        return 'false'
    if value is None:
        return 'null'
    if isinstance(value, int):
        return str(value)
    return json.dumps(value, separators=(',', ':'), sort_keys=True)


@dataclass
class Event:
    name: str = ''
    timestamp: int = 0
    duration: int = 0
    thread_id: int = 0
    device_id: int = 0
    stream_id: int = 0
    correlation_id: int = 0
    metadata: dict = field(default_factory=dict)

    def attr(self, key):
        return self.metadata.get(key, '')

    @property
    def record_type(self):
        return self.metadata.get('maca.record_type', '')

    def clone(self):
        return replace(self, metadata=dict(self.metadata))


def _convert(row):
    """Build an event from one JSONL record (the native adapter's ``convert``)."""
    if 'clock' in row and row['clock'] != CLOCK:
        raise ValueError('Unknown record clock')
    record_type = row['type']
    event = Event()
    name = row.get('name', 'maca.' + record_type)
    if not isinstance(name, str):
        raise ValueError('Record name must be a string')
    event.name = name
    event.metadata['maca.record_type'] = record_type
    # Every field is also kept as metadata, so fields without a dedicated event
    # counterpart still reach the exporter as trace arguments.
    for key, value in row.items():
        event.metadata[key] = _stringify(value)
    if 'start_ns' in row:
        event.timestamp = _unsigned(row['start_ns'])
    if 'end_ns' in row:
        end = _unsigned(row['end_ns'])
        if end < event.timestamp:
            raise InvalidIntervalError('Record ends before it starts')
        event.duration = end - event.timestamp
    event.thread_id = _unsigned(row.get('tid', 0))
    event.device_id = _unsigned(row.get('device', 0))
    event.stream_id = _unsigned(row.get('stream', 0))
    event.correlation_id = _unsigned(row['correlation']) if 'correlation' in row else 0
    return event


def build_events(rows):
    """Convert records to events, threading session/origin state as the adapter
    does: the single metadata record names the capture window, and every record
    carries that session and origin. The quality record is delivered last."""
    events = []
    quality_event = None
    session = ''
    origin = ''
    invalid_intervals = 0
    for row in rows:
        record_type = row.get('type')
        try:
            event = _convert(row)
        except InvalidIntervalError:
            # The check (quality.analyze) counts this; keep the rest of the
            # capture rather than aborting the whole export.
            invalid_intervals += 1
            continue
        if record_type == 'metadata':
            if row.get('clock') != CLOCK:
                raise ValueError('Missing capture clock')
            origin = str(_unsigned(row['start_ns']))
            session = str(_unsigned(row['pid'])) + ':' + origin
        if session:
            event.metadata['maca.session'] = session
        if origin:
            event.metadata['maca.origin_ns'] = origin
        if record_type == 'quality':
            # Offline replay never overflows a queue or fails to parse (the
            # check already parsed every line), so the adapter counters are 0.
            event.metadata['adapter_dropped'] = '0'
            event.metadata['adapter_errors'] = '0'
            quality_event = event
            continue
        events.append(event)
    if quality_event is not None:
        # Records skipped for a reversed interval are a real loss; surface the
        # count in the trace's quality event (it degrades export.quality) so
        # someone inspecting the trace alone sees it, not just quality.json.
        quality_event.metadata['export.invalid_intervals'] = str(invalid_intervals)
        events.append(quality_event)
    return events


def _scoped(event):
    # Correlation id 0 means the record was never correlated. The context must be
    # an unsigned integer to be a correlation scope; an absent or explicitly null
    # context (stringified to '' or 'null') is unscoped -- matching the check,
    # which keys on integer(context) and treats a null context as None.
    context = event.attr('context')
    return (
        event.correlation_id != 0
        and event.attr('maca.session') != ''
        and context.isascii()
        and context.isdecimal()
    )


def _correlation_key(event):
    # Normalize context to an integer (so "07" and 7 are the same scope), exactly
    # as the check does; comparing the raw strings would miss matches the check
    # reports and draw no flow for them. Only called on scoped events, whose
    # context the check has already validated as an unsigned integer.
    return (event.attr('maca.session'), _unsigned(event.attr('context')), event.correlation_id)


def correlated_gpu(events):
    """Yield (api, gpu) for every GPU record whose launching API call is unique.

    Correlation ids are unique only within one session and GPU context. A GPU
    record with more than one candidate API call (e.g. a graph launch seen from
    two calls) is skipped.
    """
    apis = defaultdict(list)
    for event in events:
        if event.record_type == 'api' and _scoped(event):
            apis[_correlation_key(event)].append(event)
    for event in events:
        if event.record_type != 'gpu' or not _scoped(event):
            continue
        parent = None
        matches = 0
        for candidate in apis.get(_correlation_key(event), ()):
            if candidate.timestamp <= event.timestamp:
                parent = candidate
                matches += 1
        if matches == 1:
            yield parent, event


def _annotate_triton(events):
    """Copy the Triton autotune decision from the Python marker onto the kernel
    it launched, so the selected configuration is also visible on the GPU slice.

    The decision always lives on the CPU ``Triton.autotune <kernel>`` operation;
    this GPU-slice copy only happens when the device kernel symbol MCPTI reports
    equals the Python function name the marker was built from -- a deliberate
    filter so an unrelated kernel launched in the same operation is not
    annotated. A mismatch fails safe: nothing is attached and the decision stays
    on the CPU marker. Whether the device symbol equals the function name must be
    confirmed on hardware.
    """
    operations = {}
    for event in events:
        if event.record_type == 'operation' and (
            event.attr('user.triton.cache_hit') == 'true'
            or event.attr('user.triton.source') == 'fixed'
        ):
            operations.setdefault((event.attr('maca.session'), event.attr('id')), event)
    if not operations:
        return
    for api, gpu in correlated_gpu(events):
        marker = operations.get((api.attr('maca.session'), api.attr('operation')))
        if marker is None or marker.name != 'Triton.autotune ' + gpu.name:
            continue
        for key, value in marker.metadata.items():
            if key.startswith('user.triton.'):
                gpu.metadata.setdefault(key, value)


def _session_ranks(events):
    """The vLLM rank of each session, or '' when its markers disagree."""
    ranks = {}
    for event in events:
        if event.record_type != 'operation':
            continue
        rank = event.attr('vllm.rank')
        session = event.attr('maca.session')
        if not rank or not session:
            continue
        if session not in ranks:
            ranks[session] = rank
        elif ranks[session] != rank:
            ranks[session] = ''
    return ranks


def _capture_origin(events):
    origin = None
    for event in events:
        value = event.attr('maca.origin_ns')
        if value:
            candidate = _unsigned(value, 'Invalid MACA timestamp: ' + value)
        elif event.timestamp:
            candidate = event.timestamp
        else:
            continue
        origin = candidate if origin is None else min(origin, candidate)
    return origin


def _quality_status(quality, crossed_boundary):
    status = 'clean'
    for key in QUALITY_COUNTERS:
        value = quality.attr(key)
        if value == '':
            if status == 'clean':
                status = 'unknown'
        elif value != '0':
            status = 'degraded'
    for key in ('adapter_dropped', 'adapter_errors', 'export.invalid_intervals'):
        value = quality.attr(key)
        if value and value != '0':
            status = 'degraded'
    return 'degraded' if crossed_boundary else status


def _rebase_to_capture_start(events, origin):
    """Drop records that started before the capture window, rebase timestamps to
    the capture start, and place the quality record at the end of the trace."""
    before = defaultdict(int)
    crossed = defaultdict(int)
    last = origin
    kept = []
    for event in events:
        record_type = event.record_type
        session = event.attr('maca.session')
        begin = event.attr('maca.origin_ns')
        boundary = _unsigned(begin) if begin else origin
        if record_type not in ('metadata', 'quality'):
            # Use the same window rule as the check: a record ending at or before
            # the capture start is before the window; one starting before it (but
            # ending after) crosses the boundary. Both are dropped and counted.
            end = event.timestamp + event.duration
            if end <= boundary:
                before[session] += 1
                continue
            if event.timestamp < boundary:
                crossed[session] += 1
                continue
            last = max(last, end)
        # Keep the capture values; the fields below are rewritten for display.
        event.metadata['trace.timestamp_ns'] = str(event.timestamp)
        event.metadata['trace.duration_ns'] = str(event.duration)
        event.metadata['trace.device_id'] = str(event.device_id)
        event.metadata['trace.stream_id'] = str(event.stream_id)
        kept.append(event)
    for event in kept:
        record_type = event.record_type
        if record_type == 'metadata':
            event.timestamp = max(origin, event.timestamp)
        elif record_type == 'quality':
            session = event.attr('maca.session')
            event.timestamp = last
            event.metadata['export.before_window'] = str(before[session])
            event.metadata['export.cross_boundary'] = str(crossed[session])
            event.metadata['export.quality'] = _quality_status(event, crossed[session] != 0)
        event.timestamp -= origin
    kept.sort(key=lambda event: event.timestamp)  # Python's sort is stable.
    return kept


def _assign_tracks(events, ranks):
    """Assign a display pid per process and a tid per overlap lane. Chrome JSON
    nests slices by pid/tid, so overlapping slices of one logical track are
    spread over numbered display lanes."""
    processes = {}
    tracks = {}
    lane_ends = {}
    next_pid = 1000000
    next_tid = 1
    for event in events:
        record_type = event.record_type
        session = event.attr('maca.session')
        device = event.attr('trace.device_id')

        process = 'MACA ' + session + (' GPU ' + device if record_type == 'gpu' else ' CPU')
        rank = ranks.get(session, '')
        if rank:
            process += ' / rank ' + rank
            event.metadata.setdefault('vllm.rank', rank)

        if record_type == 'gpu':
            track = (
                'GPU ' + device + ' / context ' + event.attr('context')
                + ' / stream ' + event.attr('trace.stream_id')
            )
        elif record_type in ('api', 'operation'):
            track = 'CPU thread ' + str(event.thread_id) + ' / ' + record_type
        else:
            track = 'Capture metadata and quality'

        key = process + '\n' + track
        ends = lane_ends.setdefault(key, [])
        lane = 0
        while lane < len(ends) and ends[lane] > event.timestamp:
            lane += 1
        if lane == len(ends):
            ends.append(0)
        ends[lane] = event.timestamp + event.duration

        if process not in processes:
            processes[process] = next_pid
            next_pid += 1
        if (key, lane) not in tracks:
            tracks[(key, lane)] = next_tid
            next_tid += 1
        event.device_id = processes[process]
        event.stream_id = tracks[(key, lane)]
        event.metadata['display.process_name'] = process
        event.metadata['display.track_name'] = track + ' / display lane ' + str(lane)


def prepare_events(events):
    # Work on copies so rebasing and track assignment never mutate the caller's
    # events (the native exporter took its input by value).
    events = [event.clone() for event in events]
    _validate_clocks(events)
    origin = _capture_origin(events)
    if origin is None:
        return events
    ranks = _session_ranks(events)
    events = _rebase_to_capture_start(events, origin)
    _assign_tracks(events, ranks)
    _annotate_triton(events)
    return events


def _validate_clocks(events):
    for event in events:
        if event.record_type == '':
            raise ValueError('Event was not produced by the MACA capture backend')
        clock = event.attr('clock')
        if clock and clock != CLOCK:
            raise ValueError('Unsupported MACA clock domain: ' + clock)


def _escape(value):
    out = []
    for ch in value:
        code = ord(ch)
        if ch == '"':
            out.append('\\"')
        elif ch == '\\':
            out.append('\\\\')
        elif ch == '\n':
            out.append('\\n')
        elif ch == '\r':
            out.append('\\r')
        elif ch == '\t':
            out.append('\\t')
        elif code < 0x20:
            out.append('\\u%04x' % code)
        else:
            out.append(ch)
    return ''.join(out)


def _microseconds(ns):
    """Trace viewers take microseconds; keep the nanosecond digits as a fraction."""
    whole, fraction = divmod(ns, 1000)
    return str(whole) + '.' + str(fraction).zfill(3)


def _write_event(event):
    record_type = event.record_type
    is_slice = record_type in SLICE_TYPES
    if record_type == 'gpu':
        category = 'gpu.' + event.attr('role')
    elif is_slice:
        category = 'cpu.' + record_type
    else:
        category = 'maca.' + record_type
    parts = [
        '{"name":"', _escape(event.name),
        '","cat":"', _escape(category),
        '","ph":"', ('X' if is_slice else 'i'),
        '","ts":', _microseconds(event.timestamp),
        ',"pid":', str(event.device_id),
        ',"tid":', str(event.stream_id),
    ]
    if is_slice:
        parts.append(',"dur":' + _microseconds(event.duration))
    else:
        parts.append(',"s":"t"')
    parts.append(',"args":{')
    # Sorted keys give a deterministic order, matching the native std::map.
    parts.append(
        ','.join(
            '"%s":"%s"' % (_escape(key), _escape(value))
            for key, value in sorted(event.metadata.items())
        )
    )
    parts.append('}}')
    return ''.join(parts)


def _write_track_names(events):
    parts = []
    processes = set()
    tracks = set()
    for event in events:
        if event.device_id not in processes:
            processes.add(event.device_id)
            parts.append(
                '{"ph":"M","name":"process_name","pid":%d,"args":{"name":"%s"}}'
                % (event.device_id, _escape(event.attr('display.process_name')))
            )
        if (event.device_id, event.stream_id) not in tracks:
            tracks.add((event.device_id, event.stream_id))
            parts.append(
                '{"ph":"M","name":"thread_name","pid":%d,"tid":%d,"args":{"name":"%s"}}'
                % (event.device_id, event.stream_id, _escape(event.attr('display.track_name')))
            )
    return parts


def _write_flows(events):
    parts = []
    flow_id = 0
    for api, gpu in correlated_gpu(events):
        flow_id += 1
        for endpoint, is_start in ((api, True), (gpu, False)):
            flow = (
                '{"name":"CPU to GPU","cat":"maca.flow","ph":"%s","id":%d,"scope":"maca.cpu_gpu"'
                ',"ts":%s,"pid":%d,"tid":%d'
                % (
                    's' if is_start else 'f',
                    flow_id,
                    _microseconds(endpoint.timestamp),
                    endpoint.device_id,
                    endpoint.stream_id,
                )
            )
            if not is_start:
                flow += ',"bp":"e"'
            parts.append(flow + '}')
    return parts


def render_trace(events):
    """Serialize prepared events to a Chrome/Perfetto trace document."""
    events = prepare_events(events)
    parts = _write_track_names(events)
    parts += [_write_event(event) for event in events]
    parts += _write_flows(events)
    return '{"traceEvents":[\n' + ',\n'.join(parts) + '\n],"displayTimeUnit":"ns"}\n'


def check_renderable(rows):
    """Raise if the rows cannot be converted and prepared for rendering.

    The check (quality.analyze_rows) calls this so that a capture is accepted
    only if the exporter can also render it: any field the renderer consumes
    (name, timestamps, tid/device/stream/correlation, the capture origin) is
    parsed here with the same rules the export uses. Rendering after a
    successful prepare only formats already-validated values, so it cannot fail.
    """
    events = prepare_events(build_events(rows))
    # Also exercise correlation: prepare_events only runs it when there are
    # Triton markers, but the renderer builds CPU->GPU flows for every capture.
    for _ in correlated_gpu(events):
        pass


def export_rows(rows, trace_path):
    """Build and write a Perfetto trace from already-decoded capture rows.

    The caller passes the same rows it validated, so the export never re-reads
    (or re-parses) the capture file. The returned dict reports the number of
    events written and whether the trace contains any GPU activity.
    """
    events = build_events(rows)
    has_gpu = any(event.record_type == 'gpu' for event in events)
    Path(trace_path).write_text(render_trace(events))
    return {'events': len(events), 'has_gpu': has_gpu}
