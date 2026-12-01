"""Unit tests for lib/transcript.py: the assistant text since the user's previous own prompt."""
import os
import tempfile
import unittest

from tests.hook_harness import (
    assistant_row, attachment_row, human_row, peer_row, tool_result_row, write_transcript,
)
from transcript import text_since_previous_human_prompt


class _TranscriptCase(unittest.TestCase):

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self._tmp.name, 'rec.jsonl')

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def since(self, rows: list, uuid: str = 'now', raw_lines=None):
        write_transcript(self.path, rows, raw_lines)
        return text_since_previous_human_prompt(self.path, uuid)


class TestSegments(_TranscriptCase):

    def test_text_between_the_previous_human_prompt_and_this_one(self):
        rows = [
            human_row('p0'), assistant_row('table A'),
            human_row('p1'), assistant_row('table B'), assistant_row('Shall I proceed?'),
            human_row('now'),
        ]
        text = self.since(rows)
        self.assertIn('Shall I proceed?', text)
        self.assertIn('table B', text)
        self.assertNotIn('table A', text)

    def test_text_before_the_previous_human_prompt_is_out_of_range(self):
        rows = [human_row('p0'), assistant_row('old table'), human_row('p1'), human_row('now')]
        self.assertNotIn('old table', self.since(rows))

    def test_rows_that_are_not_the_users_own_do_not_split_the_range(self):
        rows = [
            human_row('p0'), assistant_row('the table'),
            peer_row('p1'), assistant_row('a reply to the report'),
            tool_result_row('p1'), assistant_row('after a tool'),
            {'type': 'user', 'promptId': 'p2', 'message': {'role': 'user', 'content': '/exit'}},
            attachment_row('task_notification', 'task-notification'),
            attachment_row('queued_command', 'task-notification'),
            assistant_row('last words'),
            human_row('now'),
        ]
        text = self.since(rows)
        for expected in ('the table', 'a reply to the report', 'after a tool', 'last words'):
            self.assertIn(expected, text)

    def test_a_prompt_typed_while_working_splits_the_range(self):
        rows = [
            human_row('p0'), assistant_row('the table'),
            attachment_row('queued_command', 'human'),
            assistant_row('working on it'),
            human_row('now'),
        ]
        text = self.since(rows)
        self.assertNotIn('the table', text)
        self.assertIn('working on it', text)

    def test_sidechain_rows_are_skipped(self):
        rows = [
            human_row('p0'), assistant_row('main text'),
            assistant_row('subagent text', sidechain=True),
            {**human_row('side'), 'isSidechain': True},
            human_row('now'),
        ]
        text = self.since(rows)
        self.assertIn('main text', text)
        self.assertNotIn('subagent text', text)

    def test_tool_use_blocks_are_not_text(self):
        row = {
            'type': 'assistant',
            'message': {'content': [
                {'type': 'tool_use', 'name': 'Bash', 'input': {}},
                {'type': 'text', 'text': 'visible'},
            ]},
        }
        self.assertEqual(self.since([human_row('p0'), row, human_row('now')]), 'visible')

    def test_empty_range_is_an_empty_string(self):
        self.assertEqual(self.since([human_row('p0'), human_row('now')]), '')


class TestUnreadable(_TranscriptCase):

    def test_prompt_not_found(self):
        self.assertIsNone(self.since([human_row('p0'), assistant_row('x')], uuid='absent'))

    def test_a_prompt_that_is_not_human_is_not_found(self):
        self.assertIsNone(self.since([assistant_row('x'), peer_row('now')]))
        self.assertIsNone(self.since([assistant_row('x'), tool_result_row('now')]))

    def test_broken_line_before_the_prompt(self):
        write_transcript(self.path, [human_row('p0')], ['{not json'])
        self.assertIsNone(text_since_previous_human_prompt(self.path, 'now'))

    def test_row_that_is_not_an_object(self):
        write_transcript(self.path, [], ['[1, 2]'])
        self.assertIsNone(text_since_previous_human_prompt(self.path, 'now'))

    def test_assistant_row_without_a_message(self):
        self.assertIsNone(self.since([{'type': 'assistant'}, human_row('now')]))

    def test_missing_file(self):
        self.assertIsNone(text_since_previous_human_prompt(self.path + '.none', 'now'))

    def test_binary_content(self):
        with open(self.path, 'wb') as f:
            f.write(b'\xff\xfe\x00')
        self.assertIsNone(text_since_previous_human_prompt(self.path, 'now'))


if __name__ == '__main__':
    unittest.main()
