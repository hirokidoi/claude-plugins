"""Unit tests for lib/session_registry.py (sessions/<PID>.json of a temporary config directory)."""
import json
import os
import stat
import subprocess
import tempfile
import unittest

from tests.hook_harness import spawn_sleeper
from session_registry import entries_named, entry_for_pid, entry_for_session


class _RegistryCase(unittest.TestCase):

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.config = os.path.realpath(self._tmp.name)
        self._saved = os.environ.get('CLAUDE_CONFIG_DIR')
        os.environ['CLAUDE_CONFIG_DIR'] = self.config
        self.sessions = os.path.join(self.config, 'sessions')
        os.makedirs(self.sessions)
        self._procs: list = []

    def tearDown(self) -> None:
        for proc in self._procs:
            proc.kill()
            proc.wait()
        if self._saved is None:
            del os.environ['CLAUDE_CONFIG_DIR']
        else:
            os.environ['CLAUDE_CONFIG_DIR'] = self._saved
        self._tmp.cleanup()

    def live(self) -> subprocess.Popen:
        proc = spawn_sleeper()
        self._procs.append(proc)
        return proc

    def write(self, file_pid: int, **fields) -> None:
        """sessions/<file_pid>.json; a field given as ... is left out."""
        entry = {
            'pid': file_pid, 'sessionId': f'sid-{file_pid}', 'name': f'name-{file_pid}',
            'messagingSocketPath': f'/s/{file_pid}.sock', **fields,
        }
        entry = {k: v for k, v in entry.items() if v is not ...}
        with open(os.path.join(self.sessions, f'{file_pid}.json'), 'w', encoding='utf-8') as f:
            json.dump(entry, f)


class TestEntryForPid(_RegistryCase):

    def test_live_entry_is_returned(self):
        proc = self.live()
        self.write(proc.pid)
        entry = entry_for_pid(proc.pid)
        self.assertEqual(entry['sessionId'], f'sid-{proc.pid}')

    def test_dead_process_gives_none(self):
        proc = self.live()
        self.write(proc.pid)
        proc.kill()
        proc.wait()
        self.assertIsNone(entry_for_pid(proc.pid))

    def test_pid_that_differs_from_the_file_name_gives_none(self):
        proc = self.live()
        self.write(proc.pid, pid=proc.pid + 1)
        self.assertIsNone(entry_for_pid(proc.pid))

    def test_missing_or_empty_fields_give_none(self):
        proc = self.live()
        for field in ('sessionId', 'name', 'messagingSocketPath'):
            for value in (..., '', 5):
                with self.subTest(field=field, value=value):
                    self.write(proc.pid, **{field: value})
                    self.assertIsNone(entry_for_pid(proc.pid))

    def test_no_file_and_broken_file_give_none(self):
        proc = self.live()
        self.assertIsNone(entry_for_pid(proc.pid))
        with open(os.path.join(self.sessions, f'{proc.pid}.json'), 'w') as f:
            f.write('{broken')
        self.assertIsNone(entry_for_pid(proc.pid))
        with open(os.path.join(self.sessions, f'{proc.pid}.json'), 'w') as f:
            f.write('[]')
        self.assertIsNone(entry_for_pid(proc.pid))

    def test_pid_is_never_taken_from_text(self):
        self.assertIsNone(entry_for_pid('../../etc/passwd'))


class TestEntryForSession(_RegistryCase):

    def test_finds_the_entry_with_the_session_id(self):
        a, b = self.live(), self.live()
        self.write(a.pid, sessionId='sess-a')
        self.write(b.pid, sessionId='sess-b')
        self.assertEqual(entry_for_session('sess-b')['pid'], b.pid)
        self.assertIsNone(entry_for_session('sess-c'))

    def test_two_live_entries_with_the_same_session_id_give_none(self):
        a, b = self.live(), self.live()
        self.write(a.pid, sessionId='same')
        self.write(b.pid, sessionId='same')
        self.assertIsNone(entry_for_session('same'))

    def test_a_dead_duplicate_does_not_hide_the_live_entry(self):
        a, b = self.live(), self.live()
        self.write(a.pid, sessionId='same')
        self.write(b.pid, sessionId='same')
        a.kill()
        a.wait()
        self.assertEqual(entry_for_session('same')['pid'], b.pid)

    def test_key_file_is_never_opened(self):
        proc = self.live()
        self.write(proc.pid, sessionId='sess-a')
        key = os.path.join(self.sessions, f'{proc.pid}.key')
        with open(key, 'w') as f:
            f.write('secret')
        os.chmod(key, 0)
        try:
            self.assertEqual(entry_for_session('sess-a')['pid'], proc.pid)
        finally:
            os.chmod(key, stat.S_IRUSR | stat.S_IWUSR)

    def test_other_file_names_are_skipped(self):
        proc = self.live()
        for name in ('notes.json', f'{proc.pid}.json.bak', f'x{proc.pid}.json'):
            with open(os.path.join(self.sessions, name), 'w') as f:
                json.dump({'pid': proc.pid, 'sessionId': 'sess-a', 'name': 'n',
                           'messagingSocketPath': '/s/1.sock'}, f)
        self.assertIsNone(entry_for_session('sess-a'))

    def test_no_sessions_folder(self):
        os.rmdir(self.sessions)
        self.assertIsNone(entry_for_session('x'))
        self.assertEqual(entries_named('x'), [])


class TestEntriesNamed(_RegistryCase):

    def test_lists_the_live_entries_with_the_name(self):
        a, b, c = self.live(), self.live(), self.live()
        self.write(a.pid, name='shared')
        self.write(b.pid, name='shared')
        self.write(c.pid, name='other')
        b.kill()
        b.wait()
        self.assertEqual([e['pid'] for e in entries_named('shared')], [a.pid])


class TestConfigDir(unittest.TestCase):

    def test_falls_back_to_the_default_directory_without_the_variable(self):
        from session_registry import config_dir
        saved = os.environ.pop('CLAUDE_CONFIG_DIR', None)
        try:
            self.assertEqual(config_dir(), os.path.expanduser('~/.claude'))
        finally:
            if saved is not None:
                os.environ['CLAUDE_CONFIG_DIR'] = saved


if __name__ == '__main__':
    unittest.main()
