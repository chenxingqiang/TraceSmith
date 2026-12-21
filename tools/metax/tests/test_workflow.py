"""Tests for the maca_profile.py check and record commands."""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
CLI = ROOT / 'tools/metax/maca_profile.py'
# `record` only needs an existing shared library to preload; no collector is involved.
PRELOAD = '/lib/x86_64-linux-gnu/libc.so.6'
SYNCHRONIZED = 'runtime_all_visible_devices_synchronized'


def records():
    return [
        {'type': 'metadata', 'pid': 123, 'clock': 'mcpti_timestamp_ns', 'start_ns': '1000'},
        {
            'type': 'api',
            'name': 'launch',
            'tid': 1,
            'context': 7,
            'correlation': 42,
            'start_ns': '1100',
            'end_ns': '1300',
        },
        {
            'type': 'gpu',
            'role': 'kernel',
            'name': 'kernel',
            'device': 0,
            'context': 7,
            'stream': 0,
            'correlation': 42,
            'start_ns': '1200',
            'end_ns': '1900',
        },
        {
            'type': 'quality',
            'errors': 0,
            'dropped': 0,
            'omitted': 0,
            'open_operations': 0,
            'open_apis': 0,
            'shutdown': SYNCHRONIZED,
        },
    ]


def without_api(rows):
    return [row for row in rows if row['type'] != 'api']


def jsonl(rows):
    return ''.join(json.dumps(row) + '\n' for row in rows)


def writer_script(rows, expect_api_mode=None):
    """A child program that writes `rows` where the collector would write its capture."""
    lines = ['import json, os']
    if expect_api_mode is not None:
        lines.append(f"assert os.environ['MACA_CAPTURE_API_MODE'] == {expect_api_mode!r}")
    lines += [
        f'rows = {rows!r}',
        "rows[0]['pid'] = os.getpid()",
        "path = os.environ['MACA_CAPTURE_PREFIX'] + '.' + str(os.getpid()) + '.jsonl'",
        "with open(path, 'w') as output:",
        "    output.write(''.join(json.dumps(row) + '\\n' for row in rows))",
    ]
    return '\n'.join(lines)


def record(output, code, *options, **kwargs):
    command = [
        sys.executable,
        str(CLI),
        'record',
        *options,
        '--library',
        PRELOAD,
        '--output',
        str(output),
        '--',
        sys.executable,
        '-c',
        code,
    ]
    return subprocess.run(command, capture_output=True, **kwargs)


class WorkflowTests(unittest.TestCase):
    def invoke(self, rows):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        source = root / 'capture.jsonl'
        source.write_text(jsonl(rows))
        result = subprocess.run(
            [
                sys.executable,
                str(CLI),
                'check',
                str(source),
                '--output',
                str(root / 'quality.json'),
            ],
            capture_output=True,
            text=True,
        )
        return result, json.loads((root / 'quality.json').read_text())

    def test_gpu_only_capture_accepted(self):
        rows = without_api(records())
        rows[0]['api_mode'] = 'none'
        r, q = self.invoke(rows)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(q['matched_gpu'], 0)
        self.assertEqual(q['unmatched_gpu'], 1)
        self.assertEqual(q['correlation_status'], 'not_collected')

    def test_missing_api_rows_rejected_unless_mode_none(self):
        for mode in ('full', 'minimal', 'invalid', None):
            rows = without_api(records())
            if mode is not None:
                rows[0]['api_mode'] = mode
            r, q = self.invoke(rows)
            self.assertNotEqual(r.returncode, 0)
            self.assertFalse(q['accepted'])
        rows = records()
        rows[0]['api_mode'] = 'none'
        r, q = self.invoke(rows)
        self.assertFalse(q['accepted'])
        self.assertIn('API', q['error'])

    def test_record_passes_api_mode_and_requires_matching_metadata(self):
        for actual in ('none', 'full'):
            rows = without_api(records())
            rows[0]['api_mode'] = actual
            rows[-1]['shutdown'] = SYNCHRONIZED
            code = writer_script(rows, expect_api_mode='none')
            with tempfile.TemporaryDirectory() as d:
                output = Path(d) / 'out'
                r = record(output, code, '--api-mode', 'none')
                self.assertTrue((output / 'run.json').exists(), r.stderr)
                report = json.loads((output / 'run.json').read_text())
                self.assertEqual(report['api_mode'], 'none')
                self.assertEqual(report['accepted'], actual == 'none')

    def test_clean_capture_and_kernel_summary(self):
        r, q = self.invoke(records())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(q['gpu_events'], 1)
        self.assertEqual(q['matched_gpu'], 1)
        self.assertEqual(q['gpu_busy_ns_by_device'], {'0': 700})
        self.assertEqual(q['kernels'][0]['total_ns'], 700)

    def test_capture_without_gpu_events_rejected(self):
        r, q = self.invoke([row for row in records() if row['type'] != 'gpu'])
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(q['accepted'])

    def test_loss_and_missing_quality_fail(self):
        missing_quality = records()[:-1]
        dropped = records()
        dropped[-1]['dropped'] = 1
        for rows in (missing_quality, dropped):
            r, q = self.invoke(rows)
            self.assertNotEqual(r.returncode, 0)
            self.assertFalse(q['accepted'])

    def test_reversed_gpu_interval_rejected(self):
        rows = records()
        rows[2]['end_ns'] = '1199'
        r, q = self.invoke(rows)
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(q['accepted'])
        self.assertEqual(q['invalid_intervals'], 1)
        self.assertEqual(q['source_quality']['errors'], 0)

    def test_ambiguous_parent_fails(self):
        rows = records()
        rows.insert(1, dict(rows[1]))
        r, q = self.invoke(rows)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(q['ambiguous_gpu'], 1)

    def test_malformed_clock_and_timestamp_fail(self):
        for key, value in [('clock', 'unknown'), ('start_ns', '1trailing')]:
            rows = records()
            rows[0][key] = value
            r, q = self.invoke(rows)
            self.assertNotEqual(r.returncode, 0)
            self.assertFalse(q['accepted'])

    def test_graph_fanout_and_union(self):
        rows = records()
        rows.insert(3, dict(rows[2], start_ns='1500', end_ns='2200'))
        r, q = self.invoke(rows)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(q['matched_gpu'], 2)
        self.assertEqual(q['gpu_busy_ns_by_device'], {'0': 1000})

    def test_zero_correlation_is_unmatched(self):
        rows = records()
        rows[1]['correlation'] = rows[2]['correlation'] = 0
        r, q = self.invoke(rows)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(q['unmatched_gpu'], 1)

    def test_per_record_clock_must_match(self):
        rows = records()
        rows[2]['clock'] = 'unknown'
        r, q = self.invoke(rows)
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(q['accepted'])

    def export(self, rows):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        source = root / 'capture.jsonl'
        source.write_text(jsonl(rows))
        output = root / 'export'
        result = subprocess.run(
            [sys.executable, str(CLI), 'export', str(source), str(output)],
            capture_output=True,
            text=True,
        )
        return result, output

    def test_export_rejects_incomplete_captures(self):
        # A capture with no GPU work is exported but not accepted; one missing
        # its metadata record or its clock fails validation and is not exported.
        no_clock = records()
        no_clock[0].pop('clock')
        variants = [records()[:1] + records()[-1:], records()[-1:], no_clock]
        for rows in variants:
            with self.subTest(rows=rows):
                result, _ = self.export(rows)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)

    def test_completion_unknown_without_shutdown_record(self):
        rows = records()
        rows[-1].pop('shutdown')
        r, q = self.invoke(rows)
        self.assertEqual(q['completion_status'], 'unknown_caller_must_synchronize')
        self.assertFalse(q['accepted'])

    def test_truncated_final_line_kept_as_incomplete(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        source = root / 'capture.jsonl'
        # A worker that crashed mid-write leaves complete records and a partial
        # final line. The complete records are analyzed; the capture is marked
        # incomplete rather than unreadable, so export can still recover it.
        source.write_text(jsonl(records()) + '{"type": "api", "name": "lau')
        result = subprocess.run(
            [sys.executable, str(CLI), 'check', str(source), '--output', str(root / 'quality.json')],
            capture_output=True,
            text=True,
        )
        q = json.loads((root / 'quality.json').read_text())
        self.assertNotIn('error', q)
        self.assertTrue(q['truncated'])
        self.assertEqual(q['gpu_events'], 1)
        self.assertFalse(q['accepted'])
        self.assertEqual(result.returncode, 2)

    def test_malformed_middle_line_fails_whole_capture(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        source = root / 'capture.jsonl'
        # A blank line between records is corruption, not a truncated tail: the
        # capture is rejected so later, unvalidated records cannot be recovered.
        text = jsonl(records())
        after_first = text.index('\n') + 1
        source.write_text(text[:after_first] + '\n' + text[after_first:])
        result = subprocess.run(
            [sys.executable, str(CLI), 'check', str(source), '--output', str(root / 'quality.json')],
            capture_output=True,
            text=True,
        )
        q = json.loads((root / 'quality.json').read_text())
        self.assertIn('error', q)
        self.assertFalse(q['truncated'])
        self.assertFalse(q['accepted'])
        self.assertEqual(result.returncode, 2)

    def test_request_attribute_validated_on_non_step_record(self):
        # A request annotation on an operation that is not a step record is still
        # schema-checked, so a rejected attribute cannot reach the exported
        # trace (which copies record fields verbatim).
        rows = records()
        rows.insert(
            3,
            dict(
                type='operation',
                id=5,
                name='op',
                context=7,
                start_ns='1150',
                end_ns='1250',
                **{
                    'vllm.request_capture_status': 'complete',
                    'vllm.request.99999': json.dumps(
                        {'prefill_tokens': 0, 'decode_tokens': 1, 'unknown_tokens': 0, 'phase': 'decode'}
                    ),
                },
            ),
        )
        r, q = self.invoke(rows)
        self.assertIn('error', q)
        self.assertIn('alias', q['error'])
        self.assertFalse(q['accepted'])
        self.assertEqual(r.returncode, 2)

    def test_record_requires_synchronized_shutdown(self):
        for verified in (False, True):
            rows = records()
            if not verified:
                rows[-1].pop('shutdown')
            with tempfile.TemporaryDirectory() as d:
                output = Path(d) / 'out'
                r = record(output, writer_script(rows))
                report = json.loads((output / 'run.json').read_text())
                self.assertEqual(report['accepted'], verified, r.stderr)

    def test_timeout_kills_worker_even_when_leader_exits(self):
        with tempfile.TemporaryDirectory() as d:
            pidfile = Path(d) / 'worker.pid'
            output = Path(d) / 'out'
            # The forked worker ignores SIGTERM, so only SIGKILL of the group stops it.
            code = '\n'.join(
                [
                    'import os, signal, time',
                    'if os.fork() == 0:',
                    '    signal.signal(signal.SIGTERM, signal.SIG_IGN)',
                    f"    open({str(pidfile)!r}, 'w').write(str(os.getpid()))",
                    'time.sleep(60)',
                ]
            )
            worker = None

            def alive():
                try:
                    return Path(f'/proc/{worker}/stat').read_text().split()[2] != 'Z'
                except FileNotFoundError:
                    return False

            try:
                r = record(output, code, '--timeout', '1', timeout=10)
                worker = int(pidfile.read_text())
                self.assertNotEqual(r.returncode, 0)
                deadline = time.monotonic() + 2
                while alive() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertFalse(alive(), 'Worker survived process group cleanup')
            finally:
                if worker:
                    try:
                        os.kill(worker, signal.SIGKILL)
                    except ProcessLookupError:
                        pass

    def test_existing_output_not_overwritten(self):
        with tempfile.TemporaryDirectory() as d:
            output = Path(d) / 'out'
            output.mkdir()
            marker = output / 'keep'
            marker.write_text('preserve')
            r = record(output, 'raise SystemExit(0)')
            self.assertNotEqual(r.returncode, 0)
            self.assertEqual(marker.read_text(), 'preserve')

    def test_child_failure_and_no_capture_are_reported(self):
        for code in (0, 7):
            with tempfile.TemporaryDirectory() as d:
                output = Path(d) / 'out'
                r = record(output, f'raise SystemExit({code})')
                self.assertNotEqual(r.returncode, 0)
                q = json.loads((output / 'run.json').read_text())
                self.assertEqual(q['returncode'], code)
                self.assertFalse(q['accepted'])


if __name__ == '__main__':
    unittest.main()
