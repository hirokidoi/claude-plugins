"""Shared helpers: run the real hook scripts against a temporary data directory."""
import copy
import itertools
import json
import os
import subprocess
import sys
import tempfile
import unittest
from typing import List, Optional

PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(PLUGIN_DIR, 'lib'))
sys.path.insert(0, os.path.join(PLUGIN_DIR, 'scripts'))

from session_registry import config_dir
from state import State, _RETENTION_DAYS

SCRIPTS_DIR = os.path.join(PLUGIN_DIR, 'scripts')
GATE_CHECK = os.path.join(SCRIPTS_DIR, 'gate_check.py')
CONFIRM_RUN = os.path.join(SCRIPTS_DIR, 'confirm_run.py')
PROMPT_STORE = os.path.join(SCRIPTS_DIR, 'prompt_store.py')
SESSION_INIT = os.path.join(SCRIPTS_DIR, 'session_init.py')
VALIDATE_POLICY = os.path.join(SCRIPTS_DIR, 'validate_policy.py')
POLICY_EXAMPLE = os.path.join(PLUGIN_DIR, 'config', 'policy.json.example')
USER_POLICY = os.path.join(config_dir(), 'plugins', 'data', 'checklist-gate-doi', 'policy.json')
HOOK_TIMEOUT_SECONDS = 30
SESSION = 'sess-1'
DB_NAME = 'checklist-gate.sqlite'


class HookResult:
    def __init__(self, returncode: int, stdout: str, stderr: str) -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.output = json.loads(stdout) if stdout.strip() else None

    @property
    def hook(self) -> dict:
        return (self.output or {}).get('hookSpecificOutput', {})

    @property
    def denied(self) -> bool:
        return self.hook.get('permissionDecision') == 'deny'

    @property
    def reason(self) -> str:
        return self.hook.get('permissionDecisionReason', '')

    @property
    def context(self) -> str:
        return self.hook.get('additionalContext', '')

    def __repr__(self) -> str:
        return f'HookResult(rc={self.returncode}, stdout={self.stdout!r}, stderr={self.stderr!r})'


def config_dir_of(data_dir: str) -> str:
    """The Claude config directory the hooks see: always inside the test's own temporary tree."""
    return os.path.join(data_dir, 'claude-config')


def _env(data_dir: str) -> dict:
    return {
        **os.environ, 'CLAUDE_PLUGIN_DATA': data_dir, 'CLAUDE_CONFIG_DIR': config_dir_of(data_dir),
    }


def _hook_command(script: str) -> dict:
    """Popen arguments that start the hook under a parent shell named claude with no arguments,
    so the name search for the session process never reaches a real claude above the tests."""
    return {
        'args': ['claude', '-c', '"$0" "$@"; exit $?', sys.executable, script],
        'executable': '/bin/sh',
    }


def run_hook(script: str, hook_input, data_dir: str) -> HookResult:
    """Run a hook script with hook_input (dict, or str for raw stdin)."""
    stdin = hook_input if isinstance(hook_input, str) else json.dumps(hook_input)
    proc = subprocess.run(
        input=stdin, capture_output=True, text=True,
        env=_env(data_dir), timeout=HOOK_TIMEOUT_SECONDS, **_hook_command(script),
    )
    return HookResult(proc.returncode, proc.stdout, proc.stderr)


def run_hooks_parallel(script: str, hook_inputs: list, data_dir: str) -> List[HookResult]:
    """Start one process per input, hand them all their input at about the same time."""
    procs = [
        subprocess.Popen(
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, env=_env(data_dir), **_hook_command(script),
        )
        for _ in hook_inputs
    ]
    for proc, hook_input in zip(procs, hook_inputs):
        proc.stdin.write(json.dumps(hook_input))
    for proc in procs:
        proc.stdin.close()
        proc.stdin = None
    results = []
    try:
        for proc in procs:
            stdout, stderr = proc.communicate(timeout=HOOK_TIMEOUT_SECONDS)
            results.append(HookResult(proc.returncode, stdout, stderr))
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
    return results


_tool_use_ids = itertools.count(1)


def tool_call(tool_name: str, tool_input: dict, session_id: str = SESSION) -> dict:
    """A PreToolUse input with a tool_use_id of its own, as Claude Code sends."""
    return {
        'session_id': session_id, 'tool_name': tool_name, 'tool_input': tool_input,
        'tool_use_id': f'toolu_test_{next(_tool_use_ids)}',
    }


def post_call(call: dict) -> dict:
    """The PostToolUse input Claude Code sends after the call ran without error."""
    return {**call, 'hook_event_name': 'PostToolUse', 'tool_response': {}}


def bash_call(command: str, session_id: str = SESSION) -> dict:
    return tool_call('Bash', {'command': command}, session_id)


def assert_denied(result: HookResult, *substrings: str) -> None:
    assert result.returncode == 0, result
    assert result.denied, f'expected deny: {result}'
    for s in substrings:
        assert s in result.reason, f'{s!r} not in deny reason: {result.reason}'


def assert_passed_silently(result: HookResult) -> None:
    """Exit 0 with no output at all (a crash that happens to exit 0 would leave stderr)."""
    assert result.returncode == 0, result
    assert result.stdout == '' and result.stderr == '', f'expected silence: {result}'


def assert_context(result: HookResult, substring: str) -> None:
    assert result.returncode == 0 and not result.denied, f'expected a pass with context: {result}'
    assert substring in result.context, f'{substring!r} not in context: {result.context}'


def spawn_sleeper() -> subprocess.Popen:
    """A live process whose pid stands for a session's process; end it to make the session dead."""
    return subprocess.Popen(['sleep', str(HOOK_TIMEOUT_SECONDS * 4)])


def write_session_entry(data_dir: str, pid: int, session_id: str, name: str, **extra) -> dict:
    """sessions/<pid>.json in the test's config directory."""
    entry = {
        'pid': pid, 'sessionId': session_id, 'name': name, 'cwd': '/repo',
        'messagingSocketPath': socket_path_of(data_dir, pid), 'entrypoint': 'cli',
        **extra,
    }
    sessions = os.path.join(config_dir_of(data_dir), 'sessions')
    os.makedirs(sessions, exist_ok=True)
    with open(os.path.join(sessions, f'{pid}.json'), 'w', encoding='utf-8') as f:
        json.dump(entry, f)
    return entry


def socket_path_of(data_dir: str, pid: int) -> str:
    return os.path.join(config_dir_of(data_dir), 'sockets', f'{pid}.sock')


def peer_message(data_dir: str, pid: int, name: str, body: str) -> str:
    """The prompt text a receiving session gets for a message from another session."""
    return (
        f'<cross-session-message from="uds:{socket_path_of(data_dir, pid)}" from-name="{name}" '
        f'from-mode="default">\n{body}\n</cross-session-message>'
    )


def transcript_path_of(data_dir: str, session_id: str) -> str:
    return os.path.join(config_dir_of(data_dir), 'projects', 'proj', f'{session_id}.jsonl')


def write_transcript(path: str, rows: list, raw_lines: Optional[List[str]] = None) -> str:
    """A conversation record: one JSON row per line (raw_lines are appended as they are)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        for row in rows:
            f.write(json.dumps(row) + '\n')
        for line in raw_lines or []:
            f.write(line + '\n')
    return path


def human_row(prompt_uuid: str, text: str = 'x') -> dict:
    return {
        'type': 'user', 'promptId': prompt_uuid, 'origin': {'kind': 'human'},
        'message': {'role': 'user', 'content': text},
    }


def assistant_row(text: str, sidechain: bool = False) -> dict:
    return {
        'type': 'assistant', 'isSidechain': sidechain,
        'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': text}]},
    }


def peer_row(prompt_uuid: str) -> dict:
    return {
        'type': 'user', 'promptId': prompt_uuid, 'origin': {'kind': 'peer'},
        'message': {'role': 'user', 'content': 'report'},
    }


def tool_result_row(prompt_uuid: str) -> dict:
    return {
        'type': 'user', 'promptId': prompt_uuid,
        'message': {'role': 'user', 'content': [{'type': 'tool_result', 'content': 'ok'}]},
    }


def attachment_row(attachment_type: str, origin_kind: str) -> dict:
    return {
        'type': 'attachment',
        'attachment': {'type': attachment_type, 'origin': {'kind': origin_kind}},
    }


def example_policy() -> dict:
    with open(POLICY_EXAMPLE, encoding='utf-8') as f:
        return json.load(f)


def gate_of(policy: dict, name: str) -> dict:
    return next(g for g in policy['gates'] if g['name'] == name)


def write_policy(data_dir: str, policy) -> str:
    """Write policy (dict, or str for raw text) as policy.json."""
    path = os.path.join(data_dir, 'policy.json')
    with open(path, 'w', encoding='utf-8') as f:
        f.write(policy if isinstance(policy, str) else json.dumps(policy))
    return path


class HookTestCase(unittest.TestCase):
    """A data directory with the bundled example policy, a DB and one session."""

    policy: Optional[dict] = None

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = os.path.realpath(self._tmp.name)
        self.policy = self.make_policy()
        write_policy(self.data_dir, self.policy)
        self.state = State(os.path.join(self.data_dir, DB_NAME))
        self.state.init_schema()
        self.state.touch_session(SESSION, '/repo')
        self.config_dir = config_dir_of(self.data_dir)
        self._sleepers: List[subprocess.Popen] = []

    def tearDown(self) -> None:
        for proc in self._sleepers:
            proc.kill()
            proc.wait()
        self.state.close()
        self._tmp.cleanup()

    def live_session(self, session_id: str, name: str) -> subprocess.Popen:
        """A session with a live process and a sessions/<pid>.json entry."""
        proc = spawn_sleeper()
        self._sleepers.append(proc)
        write_session_entry(self.data_dir, proc.pid, session_id, name)
        return proc

    def peer_message(self, proc: subprocess.Popen, name: str, body: str) -> str:
        return peer_message(self.data_dir, proc.pid, name, body)

    def make_policy(self) -> dict:
        return copy.deepcopy(example_policy())

    def gate(self, command_or_call, session_id: str = SESSION) -> HookResult:
        if isinstance(command_or_call, dict):
            return run_hook(GATE_CHECK, command_or_call, self.data_dir)
        return run_hook(GATE_CHECK, bash_call(command_or_call, session_id), self.data_dir)

    def gate_tool(self, tool_name: str, tool_input: dict) -> HookResult:
        return run_hook(GATE_CHECK, tool_call(tool_name, tool_input), self.data_dir)

    def add_prompt(self, text: str, session_id: str = SESSION, **record) -> int:
        return self.state.add_user_prompt(session_id, text, **record)

    def confirm(self, call: dict) -> HookResult:
        """PostToolUse for a call that ran without error."""
        return run_hook(CONFIRM_RUN, post_call(call), self.data_dir)

    def run_call(self, command_or_call) -> HookResult:
        """A call that the hook let through and that then ran: PreToolUse, then PostToolUse."""
        call = command_or_call if isinstance(command_or_call, dict) else bash_call(command_or_call)
        result = self.gate(call)
        if not result.denied:
            confirmed = self.confirm(call)
            assert confirmed.returncode == 0 and confirmed.stderr == '', confirmed
        return result

    def shell_command(self, command: str) -> str:
        """The command after the hook rewrote a gate-ack / gate-toggle call."""
        result = self.gate(command)
        assert result.returncode == 0 and result.stderr == '', result
        return result.hook['updatedInput']['command']

    def gate_command(self, command: str, confirm: bool = True, session_id: str = SESSION) -> str:
        """Run a gate-ack / gate-toggle / gate-pm command as Claude Code does: hook rewrite, bash,
        then PostToolUse when bash exited 0 (confirm=False: the call was stopped after the hook)."""
        call = bash_call(command, session_id)
        result = self.gate(call)
        assert result.returncode == 0 and result.stderr == '', result
        proc = subprocess.run(
            ['bash', '-c', result.hook['updatedInput']['command']], capture_output=True,
            text=True, cwd=self.data_dir, timeout=HOOK_TIMEOUT_SECONDS,
        )
        output = proc.stdout + proc.stderr
        if confirm and proc.returncode == 0:
            confirmed = self.confirm(call)
            assert confirmed.returncode == 0 and confirmed.stderr == '', confirmed
            output += confirmed.context
        return output

    def deny_then_ack(
        self, gate_name: str, command: str, item: str, session_id: str = SESSION, **ack_args
    ) -> str:
        """Provoke a deny (deny-first), then ack the item."""
        assert_denied(self.gate(command, session_id), gate_name)
        args = ''.join(f' --{k.replace("_", "-")} {v}' for k, v in ack_args.items())
        return self.gate_command(
            f'gate-ack {item}{args} --reason xxxxxxxxxxxxxxxxxxxxxxxx', session_id=session_id
        )

    def unconsumed(self, item: str, session_id: str = SESSION) -> int:
        row = self.state._get_conn().execute(
            'SELECT COUNT(*) FROM acks WHERE session_id = ? AND item = ? AND consumed_at IS NULL',
            (session_id, item),
        ).fetchone()
        return row[0]


PM_SESSION = 'pm-sess'
PM_NAME = 'app-pm'
SV_NAME = 'app-a1'
PUSH_ITEM = 'user_authorized_push'
REASON = 'x' * 40


class PmHookTestCase(HookTestCase):
    """The default session as an SV (named SV_NAME) and a second session as its PM (PM_NAME), both
    with a live process and a sessions/<pid>.json entry."""

    def setUp(self) -> None:
        super().setUp()
        self.state.touch_session(PM_SESSION, '/pm')
        self.pm_proc = self.live_session(PM_SESSION, PM_NAME)
        self.sv_proc = self.live_session(SESSION, SV_NAME)

    def pm_says(self, text: str, **record) -> int:
        """A prompt the user typed in the PM session."""
        return self.add_prompt(text, PM_SESSION, **record)

    def invitation(self, body: str = '参加してください') -> int:
        """A message from the PM arriving in the SV session as a prompt."""
        return self.add_prompt(self.peer_message(self.pm_proc, PM_NAME, body))

    def join(self, args: str, **kwargs) -> str:
        return self.gate_command(f'gate-pm join {args}', **kwargs)

    def join_by_invitation(self, pm_text: str = f'{SV_NAME} を SV にして') -> str:
        n = self.pm_says(pm_text)
        s = self.invitation()
        return self.join(f'--prompt-id {s} --pm-prompt-id {n}')

    def link(self) -> None:
        output = self.join_by_invitation()
        assert 'accepted' in output and self.state.get_active_pm_link(SESSION), output

    def relay_ack(self, args: str, session_id: str = SESSION) -> str:
        return self.gate_command(f'gate-ack {PUSH_ITEM} {args} --reason {REASON}', session_id=session_id)


# --- DB rows for housekeeping tests ---

AGED_TIME = '2000-01-01T00:00:00+00:00'
TABLES = tuple(sorted(_RETENTION_DAYS))


def seed_session(state: State, session_id: str, started_at: str, last_active_at: Optional[str] = None) -> None:
    state._get_conn().execute(
        'INSERT INTO sessions (session_id, started_at, cwd, last_active_at) VALUES (?, ?, ?, ?)',
        (session_id, started_at, '/repo', last_active_at),
    )
    state._get_conn().commit()


def seed_row(state: State, table: str, session_id: str, timestamp: str) -> None:
    """One row in table for the session; tables without a time column ignore the timestamp."""
    sql = {
        'user_prompts': ('(session_id, prompt, created_at)', (session_id, 'p', timestamp)),
        'gate_toggles': ('(session_id, gate_name, enabled, updated_at)', (session_id, 'g', 1, timestamp)),
        'gate_denies': ('(session_id, gate_name, created_at)', (session_id, 'g', timestamp)),
        'session_checks': ('(session_id, item, reason, checked_at)', (session_id, 'i', 'r', timestamp)),
        'acks': ('(session_id, item, reason, created_at)', (session_id, 'i', 'r', timestamp)),
        'nudge_firings': ('(session_id, nudge_name, prompt_id)', (session_id, 'n', 1)),
        'gate_passes': ('(session_id, gate_name, prompt_id)', (session_id, 'g', 1)),
        'pending_effects': (
            '(session_id, tool_use_id, kind, name, payload, created_at)',
            (session_id, 't', 'k', 'n', '{}', timestamp),
        ),
        'pm_links': (
            '(session_id, pm_session_id, pm_name, via, sv_prompt_id, joined_at)',
            (session_id, 'pm', 'pm-name', 'offer', 1, timestamp),
        ),
    }[table]
    columns, values = sql
    marks = ', '.join('?' for _ in values)
    state._get_conn().execute(f'INSERT INTO {table} {columns} VALUES ({marks})', values)
    state._get_conn().commit()


def seed_all_rows(state: State, session_id: str, timestamp: str) -> None:
    for table in TABLES:
        seed_row(state, table, session_id, timestamp)


def row_counts(state: State, session_id: str) -> dict:
    conn = state._get_conn()
    counts = {
        table: conn.execute(
            f'SELECT COUNT(*) FROM {table} WHERE session_id = ?', (session_id,)
        ).fetchone()[0]
        for table in TABLES
    }
    counts['sessions'] = conn.execute(
        'SELECT COUNT(*) FROM sessions WHERE session_id = ?', (session_id,)
    ).fetchone()[0]
    return counts
