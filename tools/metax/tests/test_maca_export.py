"""Unit tests for the Python Perfetto exporter (ported from export_test.cpp)."""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from maca_export import Event, render_trace  # noqa: E402

ORIGIN = 1793591836483388150


def make_event(record_type, start, duration, context='7'):
    event = Event()
    event.name = record_type + ' quote" newline\n'
    event.timestamp = ORIGIN + start
    event.duration = duration
    event.thread_id = 23
    event.device_id = 0
    event.stream_id = 2
    event.correlation_id = 42
    event.metadata = {
        'maca.record_type': record_type,
        'maca.session': 'A',
        'maca.origin_ns': str(ORIGIN),
        'context': context,
        'role': 'kernel',
    }
    return event


def export_trace(events):
    return json.loads(render_trace(events))['traceEvents']


def count_flows(events):
    return sum(event.get('ph') == 'f' for event in export_trace(events))


def rejects(events):
    try:
        render_trace(events)
    except ValueError:
        return True
    return False


class MacaExportTests(unittest.TestCase):
    def test_slices_and_flows(self):
        cpu = make_event('api', 1000, 2000)
        gpu = make_event('gpu', 1500, 719)
        cpus = gpus = flows = 0
        for event in export_trace([cpu, gpu]):
            if event.get('cat') == 'cpu.api':
                self.assertEqual(event['ph'], 'X')
                self.assertEqual(event['ts'], 1.0)
                cpus += 1
            if event.get('cat') == 'gpu.kernel':
                self.assertEqual(event['dur'], 0.719)
                gpus += 1
            if event.get('ph') in ('s', 'f'):
                self.assertIsInstance(event['id'], int)
                flows += 1
        self.assertEqual((cpus, gpus, flows), (1, 1, 2))

    def test_flows_need_unique_api_call(self):
        cpu = make_event('api', 1000, 2000)
        gpu = make_event('gpu', 1500, 719)

        # A different context or session is a different correlation scope.
        self.assertEqual(count_flows([cpu, make_event('gpu', 1500, 719, '8')]), 0)
        other_session = make_event('gpu', 1500, 719)
        other_session.metadata['maca.session'] = 'B'
        self.assertEqual(count_flows([cpu, other_session]), 0)
        no_context = make_event('gpu', 1500, 719)
        del no_context.metadata['context']
        self.assertEqual(count_flows([cpu, no_context]), 0)

        # Two candidate API calls: no flow is drawn.
        self.assertEqual(count_flows([cpu, make_event('api', 1000, 2000), gpu]), 0)

        # One API call with two GPU children, as in a graph launch.
        self.assertEqual(count_flows([cpu, gpu, make_event('gpu', 2300, 200)]), 2)

    def test_overlapping_slices_use_separate_lanes(self):
        cpu = make_event('api', 1000, 2000)
        gpu = make_event('gpu', 1500, 719)
        overlap = make_event('gpu', 1600, 800)
        lanes = [
            event['tid'] for event in export_trace([cpu, gpu, overlap])
            if event.get('cat') == 'gpu.kernel'
        ]
        self.assertEqual(len(lanes), 2)
        self.assertNotEqual(lanes[0], lanes[1])

    def test_metadata_becomes_arguments(self):
        copy = make_event('gpu', 4000, 500)
        copy.metadata['role'] = 'memcpy'
        copy.metadata['src_memory_kind_name'] = 'pageable'
        copy.metadata['dst_memory_kind_name'] = 'device'
        copy.metadata['graph_node_id_exact'] = '9007199254740993'
        step = make_event('operation', 3500, 1500)
        step.metadata['vllm.phase'] = 'mixed'
        step.metadata['vllm.num_requests'] = '2'
        step.metadata['vllm.scheduled_tokens'] = '17'

        found_copy = found_step = False
        for event in export_trace([copy, step]):
            args = event.get('args', {})
            if 'src_memory_kind_name' in args:
                self.assertEqual(args['src_memory_kind_name'], 'pageable')
                self.assertEqual(args['graph_node_id_exact'], '9007199254740993')
                found_copy = True
            if 'vllm.phase' in args:
                self.assertEqual(args['vllm.phase'], 'mixed')
                self.assertEqual(args['vllm.scheduled_tokens'], '17')
                found_step = True
        self.assertTrue(found_copy and found_step)

    def test_invalid_input_is_rejected(self):
        gpu = make_event('gpu', 1500, 719)

        # Events from other backends have no MACA record type.
        foreign = make_event('gpu', 1500, 719)
        foreign.metadata = {}
        self.assertTrue(rejects([gpu, foreign]))

        trailing = make_event('gpu', 1500, 719)
        trailing.metadata['maca.origin_ns'] = '123trailing'
        self.assertTrue(rejects([trailing]))
        negative = make_event('gpu', 1500, 719)
        negative.metadata['maca.origin_ns'] = '-1'
        self.assertTrue(rejects([negative]))


if __name__ == '__main__':
    unittest.main()
