"""Prompts passed as launch arguments are marked: prompt_store.py runs under real shells whose
arguments carry the prompt, with a sessions/<PID>.json entry as Claude Code writes it."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

from tests.hook_harness import (
    DB_NAME, HOOK_TIMEOUT_SECONDS, PLUGIN_DIR, PROMPT_STORE, _env, spawn_sleeper,
    write_session_entry,
)
from state import State

SESSION_ID = 'sess-launch'
_WAIT_THEN_RUN = (
    'while [ ! -e "$GATE_TEST_READY" ]; do sleep 0.02; done; '
    '"$GATE_TEST_PYTHON" "$GATE_TEST_TARGET" <"$GATE_TEST_STDIN"; exit $?'
)
# Starts the inner shell the way a renamed launch would, under an outer process named claude whose
# own arguments carry no launch elements (they come through the environment)
_OUTER = (
    'import json, os, subprocess, sys\n'
    'launch = json.loads(os.environ["GATE_TEST_LAUNCH"])\n'
    'inner = subprocess.Popen(\n'
    '    [os.environ["GATE_TEST_ARGV0"], "-c", os.environ["GATE_TEST_SCRIPT"]] + launch,\n'
    '    executable="/bin/sh")\n'
    'print(inner.pid, flush=True)\n'
    'sys.exit(inner.wait())\n'
)


class _LaunchCase(unittest.TestCase):

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = os.path.realpath(self._tmp.name)
        self._sleepers: list = []

    def tearDown(self) -> None:
        for proc in self._sleepers:
            proc.kill()
            proc.wait()
        self._tmp.cleanup()

    def _env(self, stdin_text: str, target: str, ready: str) -> dict:
        stdin_path = os.path.join(self.data_dir, 'stdin.txt')
        with open(stdin_path, 'w', encoding='utf-8') as f:
            f.write(stdin_text)
        return {
            **_env(self.data_dir), 'GATE_TEST_READY': ready, 'GATE_TEST_STDIN': stdin_path,
            'GATE_TEST_PYTHON': sys.executable, 'GATE_TEST_TARGET': target,
        }

    def run_session(
        self, launch: list, target: str, stdin_text: str = '', argv0: str = 'claude',
        entry: str = 'own',
    ) -> str:
        """Run target under a shell named argv0 with the launch elements as its arguments, and
        return its stdout. The shell sits under a process named claude with no launch elements,
        which also keeps the name search away from a real claude above the tests.

        entry: 'own' (an entry for the shell's pid), 'foreign' (an entry for a live process that
        is not an ancestor) or 'none'."""
        ready = os.path.join(self.data_dir, 'ready')
        env = {
            **self._env(stdin_text, target, ready), 'GATE_TEST_LAUNCH': json.dumps(launch),
            'GATE_TEST_SCRIPT': _WAIT_THEN_RUN, 'GATE_TEST_ARGV0': argv0,
        }
        proc = subprocess.Popen(
            ['claude', '-c', '"$GATE_TEST_PYTHON" -c "$GATE_TEST_OUTER"; exit $?'],
            executable='/bin/sh', env={**env, 'GATE_TEST_OUTER': _OUTER},
            stdout=subprocess.PIPE, text=True,
        )
        session_pid = int(proc.stdout.readline())
        if entry == 'foreign':
            other = spawn_sleeper()
            self._sleepers.append(other)
            session_pid = other.pid
        if entry != 'none':
            write_session_entry(self.data_dir, session_pid, SESSION_ID, 'sess-name')
        open(ready, 'w').close()
        out, _ = proc.communicate(timeout=HOOK_TIMEOUT_SECONDS)
        self.assertEqual(proc.returncode, 0)
        return out


class TestLaunchArgsOfTheSessionProcess(_LaunchCase):
    """session_launch_args against processes with arguments of known shape."""

    def _write_target(self) -> str:
        path = os.path.join(self.data_dir, 'print_args.py')
        code = (
            'import json, os, sys\n'
            f'sys.path.insert(0, {os.path.join(PLUGIN_DIR, "lib")!r})\n'
            'from session_registry import entry_for_session\n'
            'from launch_args import session_launch_args\n'
            'entry = entry_for_session("sess-launch")\n'
            'print(json.dumps(session_launch_args(entry["pid"] if entry else None)))\n'
        )
        with open(path, 'w') as f:
            f.write(code)
        return path

    def test_returns_the_elements_after_the_first_with_their_boundaries(self):
        out = self.run_session(['  行1\n行2 日本語 ', 'second'], self._write_target())
        args = json.loads(out)
        self.assertEqual(args[:2], ['-c', _WAIT_THEN_RUN])
        self.assertEqual(args[2:], ['  行1\n行2 日本語 ', 'second'])

    def test_without_an_entry_the_nearest_claude_named_ancestor_is_used(self):
        out = self.run_session(['elem'], self._write_target(), entry='none')
        self.assertIn('elem', json.loads(out))

    def test_without_an_entry_other_names_are_not_found(self):
        out = self.run_session(['elem'], self._write_target(), entry='none', argv0='renamed')
        self.assertNotIn('elem', json.loads(out))

    def test_an_entry_for_a_process_that_is_not_an_ancestor_gives_none(self):
        out = self.run_session(['elem'], self._write_target(), entry='foreign')
        self.assertIsNone(json.loads(out))


class TestPromptStoreMarksLaunchArguments(_LaunchCase):

    def store(self, prompt: str, launch: list, **kwargs) -> bool:
        """Record the prompt under a session launched with the arguments; its launch_arg mark."""
        hook_input = json.dumps({'session_id': SESSION_ID, 'prompt': prompt})
        self.run_session(launch, PROMPT_STORE, hook_input, **kwargs)
        state = State(os.path.join(self.data_dir, DB_NAME))
        try:
            return state.get_recent_prompts(SESSION_ID, 1)[0].launch_arg
        finally:
            state.close()

    def test_a_prompt_equal_to_an_argument_is_marked(self):
        self.assertTrue(self.store('fix and push', ['fix and push']))

    def test_a_prompt_that_is_not_an_argument_is_not_marked(self):
        self.assertFalse(self.store('push して', ['fix and push']))

    def test_a_prompt_that_is_only_part_of_an_argument_is_not_marked(self):
        self.assertFalse(self.store('push', ['fix and push']))
        self.assertFalse(self.store('fix and push', ['push']))

    def test_newlines_japanese_and_surrounding_spaces_still_match(self):
        element = '  行1\n行2 日本語 '
        self.assertTrue(self.store('行1\n行2 日本語', [element]))
        self.assertTrue(self.store(' \n 行1\n行2 日本語 ', [element]))
        self.assertTrue(self.store(element, ['行1\n行2 日本語']))

    def test_a_renamed_launch_is_found_through_the_entry_even_under_a_claude_named_process(self):
        self.assertTrue(self.store('fix and push', ['fix and push'], argv0='renamed'))

    def test_an_entry_for_a_process_that_is_not_an_ancestor_marks_nothing(self):
        self.assertFalse(self.store('fix and push', ['fix and push'], entry='foreign'))

    def test_without_an_entry_a_claude_named_ancestor_is_searched(self):
        self.assertTrue(self.store('fix and push', ['fix and push'], entry='none'))

    def test_without_an_entry_a_renamed_launch_is_not_found(self):
        self.assertFalse(self.store('fix and push', ['fix and push'], entry='none', argv0='renamed'))

    def test_a_blank_element_never_marks_a_prompt(self):
        self.assertFalse(self.store('push して', ['   ', 'x']))


if __name__ == '__main__':
    unittest.main()
