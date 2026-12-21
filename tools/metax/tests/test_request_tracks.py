import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from request_tracks import request_participants  # noqa: E402


class RequestTrackTests(unittest.TestCase):
    def row(self, **changes):
        participant = {'phase': 'decode', 'prefill_tokens': 0, 'decode_tokens': 1, 'unknown_tokens': 0}
        participant.update(changes)
        return {
            'vllm.request_capture_status': 'complete',
            'vllm.request.1': json.dumps(participant),
        }

    def test_unrecognized_fields_are_rejected(self):
        with self.assertRaises(ValueError):
            request_participants(self.row(raw_request_id='secret'))

    def test_noncanonical_alias_is_rejected(self):
        row = self.row()
        row['vllm.request.01'] = row.pop('vllm.request.1')
        with self.assertRaises(ValueError):
            request_participants(row)

    def test_negative_omissions_are_rejected(self):
        row = self.row()
        row['vllm.request_omitted'] = '-1'
        with self.assertRaises(ValueError):
            request_participants(row)

    def test_complete_participation_must_cover_scheduled_tokens(self):
        row = self.row()
        row['vllm.scheduled_tokens'] = '17'
        with self.assertRaises(ValueError):
            request_participants(row)

    def test_row_without_participation_is_not_collected(self):
        self.assertEqual(request_participants({})['request_capture_status'], 'not_collected')

    def test_partial_visible_tokens_cannot_exceed_batch(self):
        row = self.row(decode_tokens=100)
        row.update(
            {
                'vllm.request_capture_status': 'partial',
                'vllm.request_omitted': '1',
                'vllm.scheduled_tokens': '1',
            }
        )
        with self.assertRaises(ValueError):
            request_participants(row)
