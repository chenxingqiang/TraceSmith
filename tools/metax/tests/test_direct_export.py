"""End-to-end export of saved JSONL captures through the Python exporter."""

import json
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
LARGE = '9007199254740993'  # 2**53 + 1, not representable as a double


def fixture(loss=0):
    return [
        {'type': 'metadata', 'pid': 12, 'clock': 'mcpti_timestamp_ns', 'start_ns': '1000'},
        {
            'type': 'api',
            'name': 'launch',
            'tid': 1,
            'operation': '1',
            'context': 7,
            'correlation': 42,
            'start_ns': '1100',
            'end_ns': '1300',
        },
        dict(
            type='operation',
            name='step',
            tid=1,
            id='1',
            parent='0',
            start_ns='1050',
            end_ns='2000',
            **{'vllm.phase': 'mixed', 'vllm.scheduled_tokens': '17'},
        ),
        {
            'type': 'gpu',
            'role': 'memcpy',
            'name': 'copy',
            'device': 0,
            'context': 7,
            'stream': 0,
            'correlation': 42,
            'start_ns': '1200',
            'end_ns': '1900',
            'copy_direction': 'h2d',
            'bytes_exact': LARGE,
            'src_memory_kind_name': 'pinned',
            'dst_memory_kind_name': 'device',
            'graph_node_id_exact': LARGE,
        },
        {
            'type': 'quality',
            'errors': 0,
            'dropped': loss,
            'omitted': 0,
            'open_operations': 0,
            'open_apis': 0,
            'shutdown': 'runtime_all_visible_devices_synchronized',
        },
    ]


def without_api(rows):
    rows = [row for row in rows if row['type'] != 'api']
    rows[0]['api_mode'] = 'none'
    return rows


def participant(phase, prefill=0, decode=0, **extra):
    return json.dumps(
        dict(phase=phase, prefill_tokens=prefill, decode_tokens=decode, unknown_tokens=0, **extra)
    )


class DirectExportTests(unittest.TestCase):
    def run_export(self, rows):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        source = root / 'capture.jsonl'
        source.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        output = root / 'export'
        command = [
            sys.executable,
            str(ROOT / 'tools/metax/maca_profile.py'),
            'export',
            str(source),
            str(output),
        ]
        return subprocess.run(command, capture_output=True, text=True), output

    def export_events(self, rows, **json_options):
        result, out = self.run_export(rows)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        trace = json.loads((out / 'trace.perfetto.json').read_text(), **json_options)
        return trace['traceEvents'], out

    def test_export_keeps_step_and_memcpy_fields(self):
        events, _ = self.export_events(fixture())
        args = [event['args'] for event in events if event.get('ph') == 'X']
        self.assertTrue(
            any(
                a.get('vllm.phase') == 'mixed' and a.get('vllm.scheduled_tokens') == '17'
                for a in args
            )
        )
        self.assertTrue(
            any(
                a.get('src_memory_kind_name') == 'pinned' and a.get('graph_node_id_exact') == LARGE
                for a in args
            )
        )

    def test_triton_config_requires_cached_call_and_correlated_kernel(self):
        # The GPU kernel name is set equal to the Python function name on purpose:
        # that equality is the join's premise. This exercises the join logic; the
        # premise itself (that MCPTI reports the bare function name for a Triton
        # kernel) must be confirmed on real hardware.
        cases = [
            ('true', 42, 'chunk_o', True),
            ('false', 42, 'chunk_o', False),
            ('true', 43, 'chunk_o', False),
            ('true', 42, 'other', False),
        ]
        for hit, correlation, name, expected in cases:
            with self.subTest(hit=hit, correlation=correlation, name=name):
                rows = fixture()
                rows[2].update(
                    name='Triton.autotune chunk_o',
                    **{
                        'user.triton.cache_hit': hit,
                        'user.triton.decision': '7',
                        'user.triton.key': '[24]',
                        'vllm.rank': '0',
                    },
                )
                rows[3].update(role='kernel', name=name, correlation=correlation)
                result, out = self.run_export(rows)
                # An uncorrelated kernel makes the capture rejected but still exported.
                self.assertEqual(
                    result.returncode, 0 if correlation == 42 else 2, result.stdout + result.stderr
                )
                events = json.loads((out / 'trace.perfetto.json').read_text())['traceEvents']
                gpu = next(e for e in events if e.get('cat') == 'gpu.kernel')
                self.assertEqual(gpu['args'].get('vllm.rank'), '0')
                self.assertEqual(gpu['args'].get('user.triton.key'), '[24]' if expected else None)
                self.assertEqual(gpu['args'].get('user.triton.decision'), '7' if expected else None)

    def test_step_summary_files_and_perfetto_arguments(self):
        events, out = self.export_events(fixture())
        self.assertTrue((out / 'steps.json').is_file())
        step = json.loads((out / 'steps.json').read_text())['steps'][0]
        self.assertEqual(step['cpu_span_ns'], 950)
        self.assertEqual(step['gpu_busy_ns'], 700)
        self.assertIn('0.000700', (out / 'steps.md').read_text())
        marker = next(e for e in events if e.get('cat') == 'cpu.operation')
        self.assertEqual(marker['args']['step_summary.cpu_span_ms'], 0.00095)
        self.assertEqual(marker['args']['step_summary.gpu_busy_ms'], 0.0007)
        gpu = next(e for e in events if e.get('cat') == 'gpu.memcpy')
        self.assertEqual((gpu['ts'], gpu['dur']), (0.2, 0.7))
        self.assertFalse(any(key.startswith('step_summary.') for key in gpu['args']))

    def test_gpu_only_export_has_activity_markers_but_no_flows(self):
        events, out = self.export_events(without_api(fixture()))
        quality = json.loads((out / 'quality.json').read_text())
        self.assertEqual(quality['correlation_status'], 'not_collected')
        self.assertEqual(quality['matched_gpu'], 0)
        self.assertTrue(any(e.get('cat') == 'gpu.memcpy' for e in events))
        self.assertTrue(any(e.get('cat') == 'cpu.operation' for e in events))
        self.assertFalse(any(e.get('ph') in ('s', 'f', 't') for e in events))
        self.assertTrue((out / 'steps.json').is_file())
        summary = json.loads((out / 'steps.json').read_text())
        self.assertIsNone(summary['steps'][0]['gpu_busy_ns'])

    def test_capture_with_loss_is_exported_but_rejected(self):
        result, out = self.run_export(fixture(3))
        self.assertEqual(result.returncode, 2)
        self.assertFalse(json.loads((out / 'manifest.json').read_text())['accepted'])
        self.assertTrue((out / 'trace.perfetto.json').exists())

    def test_record_without_type_is_rejected_not_exported(self):
        rows = fixture()
        rows.insert(1, {})  # a record with no type must not slip past the check
        result, out = self.run_export(rows)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertFalse((out / 'trace.perfetto.json').exists())
        self.assertIn('error', json.loads((out / 'manifest.json').read_text()))

    def test_renderer_consumed_fields_validated_before_accept(self):
        # Fields the renderer parses (a non-string name, a non-numeric tid) must
        # fail the check, not pass it and then crash export without a manifest.
        for patch in ({'name': None}, {'tid': 'x'}):
            with self.subTest(patch=patch):
                rows = fixture()
                rows[1].update(patch)
                result, out = self.run_export(rows)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertFalse((out / 'trace.perfetto.json').exists())
                self.assertIn('error', json.loads((out / 'manifest.json').read_text()))

    def test_unknown_request_namespace_key_is_rejected(self):
        rows = fixture()
        rows[2]['vllm.request_extra'] = 'leak'  # vllm.request* but not a checked field
        result, out = self.run_export(rows)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertFalse((out / 'trace.perfetto.json').exists())

    def test_null_api_context_is_unscoped_not_a_crash(self):
        rows = fixture()
        # An extra API call with an explicitly null context must be treated as
        # unscoped (like an absent context), not crash flow generation.
        rows.insert(2, {
            'type': 'api', 'name': 'launch2', 'tid': 1, 'operation': '1',
            'context': None, 'correlation': 99, 'start_ns': '1100', 'end_ns': '1300',
        })
        events, out = self.export_events(rows)
        self.assertTrue(json.loads((out / 'manifest.json').read_text())['accepted'])
        # The valid matched copy keeps its flow; the null-context call has none.
        self.assertEqual(sum(e.get('ph') == 'f' for e in events), 1)
        self.assertTrue(any(e.get('cat') == 'cpu.api' and e.get('name') == 'launch2' for e in events))

    def test_gpu_record_without_role_is_rejected(self):
        rows = fixture()
        del rows[3]['role']  # a GPU record must name its role, or the category is 'gpu.'
        result, out = self.run_export(rows)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertFalse((out / 'trace.perfetto.json').exists())

    def test_string_and_int_context_correlate_consistently(self):
        rows = fixture()
        rows[1]['context'] = '07'  # API context as a zero-padded string
        rows[3]['context'] = 7     # GPU context as an int: the same scope
        events, out = self.export_events(rows)
        self.assertEqual(json.loads((out / 'quality.json').read_text())['matched_gpu'], 1)
        self.assertEqual(sum(e.get('ph') == 'f' for e in events), 1)

    def test_zero_duration_event_at_origin_counted_consistently(self):
        rows = fixture()
        # start == end == origin: before the window for the check, so it must
        # also be dropped by the exporter rather than appearing in the trace.
        rows.insert(4, {
            'type': 'gpu', 'role': 'kernel', 'name': 'k0', 'device': 0, 'context': 7, 'stream': 0,
            'correlation': 0, 'start_ns': '1000', 'end_ns': '1000',
        })
        events, out = self.export_events(rows)
        self.assertEqual(json.loads((out / 'quality.json').read_text())['gpu_events'], 1)
        self.assertEqual(sum(e.get('cat', '').startswith('gpu.') for e in events), 1)

    def test_invalid_interval_skipped_but_flagged_in_trace(self):
        rows = fixture()
        # A GPU record whose end precedes its start is dropped from the export,
        # counted by the check, and flagged on the trace's quality event so the
        # loss is visible to someone reading the trace alone.
        rows.insert(4, dict(rows[3], start_ns='1900', end_ns='1200'))
        result, out = self.run_export(rows)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads((out / 'quality.json').read_text())['invalid_intervals'], 1)
        events = json.loads((out / 'trace.perfetto.json').read_text())['traceEvents']
        marker = next(e for e in events if e.get('cat') == 'maca.quality')
        self.assertEqual(marker['args']['export.invalid_intervals'], '1')
        self.assertEqual(marker['args']['export.quality'], 'degraded')
        self.assertEqual(sum(e.get('cat') == 'gpu.memcpy' for e in events), 1)

    def test_request_tracks_reuse_shared_gpu_window(self):
        rows = fixture()
        rows[2].update(
            {
                'vllm.request_capture_status': 'complete',
                'vllm.request.1': participant('decode', decode=1),
                'vllm.request.2': participant('prefill', prefill=16),
            }
        )
        events, _ = self.export_events(rows)
        shared = [e for e in events if e.get('cat') == 'derived.request_gpu_batch']
        self.assertEqual(len(shared), 2)
        self.assertEqual({e['name'] for e in shared}, {'prefill / batch 1', 'decode / batch 1'})
        self.assertTrue(all((e['ts'], e['dur']) == (0.2, 0.7) for e in shared))
        self.assertEqual(sum(e.get('cat') == 'gpu.memcpy' for e in events), 1)
        self.assertTrue(all(e['args']['shared_batch'] for e in shared))

    def test_gpu_only_request_tracks_use_cpu_schedule(self):
        rows = without_api(fixture())
        rows[1].update(
            {
                'vllm.request_capture_status': 'partial',
                'vllm.request_omitted': '1',
                'vllm.request.1': participant('decode', decode=1),
            }
        )
        events, _ = self.export_events(rows)
        self.assertEqual(sum(e.get('cat') == 'derived.request_cpu_schedule' for e in events), 1)
        self.assertFalse(any(e.get('cat') == 'derived.request_gpu_batch' for e in events))

    def test_request_extra_attributes_rejected_before_native_export(self):
        rows = fixture()
        rows[2].update(
            {
                'vllm.request_capture_status': 'complete',
                'vllm.request.1': participant('decode', decode=17, raw_request_id='secret'),
            }
        )
        result, out = self.run_export(rows)
        self.assertEqual(result.returncode, 2)
        self.assertFalse((out / 'trace.perfetto.json').exists())

    def test_request_tracks_keep_exact_native_microseconds(self):
        rows = fixture()
        start = 10000000000001001
        rows[3].update(start_ns=str(start), end_ns=str(start + 719))
        rows[2].update(
            {
                'vllm.request_capture_status': 'complete',
                'vllm.request.1': participant('decode', decode=17),
            }
        )
        events, _ = self.export_events(rows, parse_float=Decimal)
        native = next(e for e in events if e.get('cat') == 'gpu.memcpy')
        derived = next(e for e in events if e.get('cat') == 'derived.request_gpu_batch')
        self.assertEqual(derived['ts'], native['ts'])
        self.assertEqual(derived['dur'], native['dur'])
