#!/usr/bin/env python3
"""PreToolUse hook: Gate check for checklist-gate plugin.

Reads hook input from stdin (JSON), evaluates gates defined in policy.json,
and outputs a structured JSON response (permissionDecision deny, additionalContext
or updatedInput). Silence with exit code 0 means the call passes.

Also intercepts gate-ack / gate-toggle / gate-pm commands and handles them internally
via updatedInput (no external CLI binary required).

Anything abnormal blocks the call when a gate that has require may apply.
"""

import functools
import json
import os
import re
import shlex
import sys
from typing import List, Optional

PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(PLUGIN_DIR, 'lib'))

from policy import (
    PolicyError, format_errors, gates_requiring, load_policy, parse_policy, parse_tool_pattern,
    policy_path,
)
from prompt_text import authored_text, cross_session_sender
from session_registry import config_dir, entries_named, entry_for_pid, entry_for_session
from shell_parse import OPAQUE, command_forms
from state import State, UserPrompt
from transcript import text_since_previous_human_prompt


def _user_text(prompt: UserPrompt) -> str:
    """The part of the prompt the user typed; empty for a prompt passed as a launch argument."""
    return '' if prompt.launch_arg else authored_text(prompt.prompt)


def _normalize_keyword_text(text: str) -> str:
    return text.replace(' ', '').lower()


def _contains_any(normalized_text: str, keywords: list) -> bool:
    return any(_normalize_keyword_text(kw) in normalized_text for kw in keywords)


_WORD_CHAR = r'[A-Za-z0-9_\-]'


def _keyword_matches(text: str, keywords: list):
    """Yield matches of keywords as standalone words ('web_push' does not mention 'push')."""
    for kw in keywords:
        kw = kw.strip()
        if not kw:
            continue
        body = r'\s*'.join(re.escape(part) for part in kw.split())
        prefix = rf'(?<!{_WORD_CHAR})' if re.match(_WORD_CHAR, kw[0]) else ''
        suffix = rf'(?!{_WORD_CHAR})' if re.match(_WORD_CHAR, kw[-1]) else ''
        yield from re.finditer(prefix + body + suffix, text, re.IGNORECASE)


def _mentions_any(text: str, keywords: list) -> bool:
    return any(True for _ in _keyword_matches(text, keywords))


_NEGATION_JA_WINDOW = 8
_NEGATION_EN_WINDOW = 12
# 'ません' alone, 'とめて' and bare 'ない' are left out: they hit polite approvals and 'まとめて'.
_NEGATION_JA = re.compile('|'.join([
    'しない', 'しなく', 'ないで', 'せず', '不要', 'いらない', 'やめ', 'まだ', '保留', '控え',
    '待っ', '待て', '待ち', '待機', '後で', '後回し',
    '禁止', 'ダメ(?!なら)', 'だめ(?!なら)', '駄目(?!なら)', 'NG(?![A-Za-z])', '不可',
    '(?<!問題)(?<!異論)(?<!異存)(?<!文句)なし', '(?<!問題)(?<!異論)(?<!異存)(?<!文句)無し',
    '中止', '見送', '止めて', 'やらない', '行わない', 'しません(?!か)', 'するな(?!ら)', '延期',
]))
# Word edges are ASCII-only so a Japanese keyword next to an English word still leaves a boundary.
_NEGATION_EN_EDGE_L = r'(?<![A-Za-z0-9_])'
_NEGATION_EN_EDGE_R = r'(?![A-Za-z0-9_])'
_NEGATION_EN_AROUND = re.compile(
    _NEGATION_EN_EDGE_L
    + r"(?:don['’]?t|do not|not|no|never|won['’]t|shouldn['’]t|hold off)"
    + _NEGATION_EN_EDGE_R,
    re.IGNORECASE,
)
# 'skip' and 'stop' are left out: they often sit near the keyword without stopping it.
_NEGATION_EN_BEFORE = re.compile(
    _NEGATION_EN_EDGE_L + r'(?:without|avoid)' + _NEGATION_EN_EDGE_R, re.IGNORECASE
)
_NEGATION_JA_AFFIRMED = re.compile(r'\s*[をは]?\s*(?:して|しておいて|しといて)[、,。．]')
_NEGATION_JA_DONE_THEN = re.compile(r'\s*(?:の|した)後で')


def _matches_from(pattern, text: str, lo: int, hi: int):
    """Matches of pattern against the whole text that start in [lo, hi)."""
    for pos in range(lo, min(hi, len(text))):
        m = pattern.match(text, pos)
        if m:
            yield m


def _starts_within(pattern, text: str, lo: int, hi: int) -> bool:
    return any(True for _ in _matches_from(pattern, text, lo, hi))


def _negated_mention(text: str, keywords: list) -> bool:
    """True if any mention of a keyword is negated ('push しないで', "don't push", 'push is not needed')."""
    for m in _keyword_matches(text, keywords):
        before_lo = max(0, m.start() - _NEGATION_EN_WINDOW)
        if any(
            n.end() <= m.start()
            for pat in (_NEGATION_EN_AROUND, _NEGATION_EN_BEFORE)
            for n in _matches_from(pat, text, before_lo, m.start())
        ):
            return True
        if _NEGATION_JA_AFFIRMED.match(text, m.end()):
            continue
        ja_lo = m.end()
        done_then = _NEGATION_JA_DONE_THEN.match(text, ja_lo)
        if done_then:
            ja_lo = done_then.end()
        if (
            _starts_within(_NEGATION_JA, text, ja_lo, m.end() + _NEGATION_JA_WINDOW)
            or _starts_within(_NEGATION_EN_AROUND, text, m.end(), m.end() + _NEGATION_EN_WINDOW)
        ):
            return True
    return False


def _authorizes(text: str, cfg: dict) -> bool:
    """True if text grants a user-prompt-match item under cfg's keywords."""
    match_keywords = cfg['match_keywords']
    if not _mentions_any(text, match_keywords):
        return False
    if _contains_any(_normalize_keyword_text(text), cfg.get('except_keywords', [])):
        return False
    return not _negated_mention(text, match_keywords)


# --- Policy access ---

_READ_ONLY_TOOLS = ('Read', 'Glob', 'Grep', 'Skill', 'ToolSearch')
_POLICY_WRITE_TOOLS = ('Edit', 'Write', 'MultiEdit')


def _data_dir() -> str:
    return os.environ['CLAUDE_PLUGIN_DATA']


def _policy_for_command(label: str):
    """(policy, None) or (None, shell message) for gate-ack / gate-toggle."""
    try:
        policy = load_policy(policy_path(_data_dir()))
    except PolicyError as e:
        return None, _shell_message(
            f'[{label}] Error: policy.json is invalid:\n{format_errors(e.errors)}',
            error=True,
        )
    if policy is None:
        return None, _shell_message(
            f'[{label}] Error: policy.json not found. '
            'Ask the user to create it with the edit-config and apply-config skills.',
            error=True,
        )
    return policy, None


# --- Deny message ---


def _load_template(name: str) -> str:
    with open(os.path.join(PLUGIN_DIR, 'templates', name), encoding='utf-8') as f:
        return f.read()


def _fill(template: str, values: dict) -> str:
    """Substitute {name} placeholders in a single pass."""
    return re.sub(r'\{(\w+)\}', lambda m: values.get(m.group(1), m.group(0)), template)


def _build_deny_reason(
    gate_name: str,
    missing_items: list,
    ack_items_cfg: dict,
    pm_section: str = '',
) -> str:
    """Build deny reason text from template and missing ack items."""
    ack_bin = 'gate-ack'

    require_list = '\n'.join(f'  - {item}' for item in missing_items)

    ack_commands_lines = []
    exit_commands_lines = []
    hint_lines = []
    has_prompt_match = False
    for item in missing_items:
        cfg = ack_items_cfg[item]
        if cfg['type'] == 'user-prompt-match':
            has_prompt_match = True
            ack_commands_lines.append(
                f'  {ack_bin} {item} --prompt-id <N> --reason "<concrete justification>"'
            )
        else:
            ack_commands_lines.append(
                f'  {ack_bin} {item} --reason "<concrete justification>"'
            )
            exit_commands_lines.append(
                f'  {ack_bin} {item} --reason "Confirmed absent: <explain why>"'
            )
        if cfg['hint']:
            hint_lines.append(f'  {item}: {cfg["hint"]}')

    exit_section = ''
    if exit_commands_lines:
        exit_section = _fill(
            _load_template('deny-exit.txt'), {'exit_commands': '\n'.join(exit_commands_lines)}
        )
    prompt_match_section = _load_template('deny-prompt-match.txt') if has_prompt_match else ''

    result = _fill(_load_template('deny-reason.txt'), {
        'gate_name': gate_name,
        'require_list': require_list,
        'ack_commands': '\n'.join(ack_commands_lines),
        'ack_hint': '\n'.join(hint_lines),
        'exit_section': exit_section,
        'prompt_match_section': prompt_match_section,
        'pm_section': pm_section,
    })
    return re.sub(r'\n{3,}', '\n\n', result).strip() + '\n'


def _pm_section(state: State, session_id: str, items: list, ack_items_cfg: dict) -> str:
    """The deny-message part for a session in a PM link: SV side first, then PM side."""
    if not any(ack_items_cfg[item]['type'] == 'user-prompt-match' for item in items):
        return ''
    sections = []
    link = state.get_active_pm_link(session_id)
    if link is not None:
        sections.append(_fill(_load_template('deny-pm-relay.txt'), {'pm_name': link.pm_name}))
    if state.is_active_pm(session_id):
        sections.append(_load_template('deny-pm-own.txt'))
    return '\n'.join(section.strip() for section in sections)


# --- gate-ack / gate-toggle ---


def _shell_message(message: str, error: bool = False) -> str:
    """A shell command that prints message verbatim, with no expansion."""
    command = f"printf '%s\\n' {shlex.quote(message)}"
    return f'{command} >&2; false' if error else command


def _parse_gate_args(tokens: list, value_options: tuple, flag_options: tuple):
    """Split tokens into (positionals, options); an unknown option raises ValueError."""
    positionals: list = []
    options: dict = {}
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if token in value_options:
            if i + 1 >= len(tokens):
                raise ValueError(f'option "{token}" requires a value')
            options[token] = tokens[i + 1]
            i += 2
        elif token in flag_options:
            options[token] = True
            i += 1
        elif token.startswith('-') and len(token) > 1:
            raise ValueError(f'unknown option "{token}"')
        else:
            positionals.append(token)
            i += 1
    return positionals, options


def _first_word(command: str) -> str:
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    return os.path.basename(tokens[0]) if tokens else ''


def _handle_gate_command(
    command: str, head: str, session_id: str, state: State, tool_use_id: Optional[str]
) -> str:
    """Parse and handle gate-ack / gate-toggle / gate-pm commands internally."""
    try:
        tokens = shlex.split(command)
    except ValueError:
        return _shell_message(f'[{head}] Error: failed to parse command', error=True)
    if head == 'gate-ack':
        return _handle_gate_ack(tokens[1:], session_id, state, tool_use_id)
    if head == 'gate-pm':
        return _handle_gate_pm(tokens[1:], session_id, state, tool_use_id)
    return _handle_gate_toggle(tokens[1:], session_id, state, tool_use_id)


_NO_TOOL_USE_ID = (
    'Error: the hook input has no tool_use_id, so this cannot be recorded. '
    'Tell the user; the Claude Code version may be unsupported.'
)


def _handle_gate_ack(args: list, session_id: str, state: State, tool_use_id: Optional[str]) -> str:
    """Handle gate-ack command internally."""
    try:
        positionals, options = _parse_gate_args(
            args, ('--reason', '--prompt-id', '--pm-prompt-id', '--affirm'), ('--help-gates',)
        )
    except ValueError as e:
        return _shell_message(f'[gate-ack] Error: {e}', error=True)

    if '--help-gates' in options:
        if positionals:
            return _shell_message('[gate-ack] Error: --help-gates takes no item', error=True)
        return _handle_help_gates()

    if not positionals:
        return _shell_message('[gate-ack] Error: item is required', error=True)
    if len(positionals) > 1:
        return _shell_message(
            f'[gate-ack] Error: exactly one item is expected, got {len(positionals)}', error=True
        )
    item = positionals[0]
    reason = options.get('--reason')
    prompt_id_str = options.get('--prompt-id')
    pm_prompt_id_str = options.get('--pm-prompt-id')
    affirm_text = options.get('--affirm')
    if reason is None:
        return _shell_message('[gate-ack] Error: --reason is required', error=True)
    if prompt_id_str is not None and pm_prompt_id_str is not None:
        return _shell_message(
            '[gate-ack] Error: --prompt-id and --pm-prompt-id cannot be used together', error=True
        )

    policy, error = _policy_for_command('gate-ack')
    if error:
        return error

    ack_items = policy['ack_items']
    if item not in ack_items:
        available = ', '.join(sorted(ack_items.keys()))
        return _shell_message(
            f'[gate-ack] Error: unknown item "{item}". Available: {available}', error=True
        )

    cfg = ack_items[item]
    if pm_prompt_id_str is not None and cfg['type'] != 'user-prompt-match':
        return _shell_message(
            f'[gate-ack] Error: --pm-prompt-id is only for user-prompt-match items, '
            f'and {item} is a {cfg["type"]} item',
            error=True,
        )
    min_len = cfg['min_reason_length']
    if len(reason) < min_len:
        return _shell_message(
            f'[gate-ack] Error: reason too short ({len(reason)} chars). Minimum: {min_len}',
            error=True,
        )

    # --- deny-first check (all ack types) ---
    requiring_gates = gates_requiring(policy, item)
    has_prior_deny = any(
        state.has_deny(session_id, gn) for gn in requiring_gates
    )
    if not has_prior_deny:
        gate_list = ', '.join(f"'{g}'" for g in requiring_gates) if requiring_gates else '(none)'
        return _shell_message(
            f'[gate-ack] Rejected: no prior deny for gate(s) {gate_list}. '
            f'This is an opportunity to reconsider. '
            f'Retry the operation and follow the deny message to reflect on your action.',
            error=True,
        )

    item_type = cfg['type']
    stacked_reject = _shell_message(
        f'[gate-ack] Rejected: {item} is already acknowledged and not yet used. '
        f'Retry the operation instead of acknowledging again.',
        error=True,
    )
    if item_type == 'user-prompt-match':
        _expire_stale_prompt_acks(state, session_id, item, cfg)
    if item_type != 'session' and state.has_unconsumed_ack(session_id, item):
        return stacked_reject

    prompt_id = None
    if item_type == 'user-prompt-match':
        # --- user-prompt-match validation ---
        relay = pm_prompt_id_str is not None
        id_option = '--pm-prompt-id' if relay else '--prompt-id'
        id_str = pm_prompt_id_str if relay else prompt_id_str
        if id_str is None:
            return _shell_message(
                '[gate-ack] Error: --prompt-id is required for user-prompt-match items',
                error=True,
            )
        try:
            prompt_id = int(id_str)
        except ValueError:
            return _shell_message(
                f'[gate-ack] Error: {id_option} must be an integer, got "{id_str}"',
                error=True,
            )
        max_distance = cfg['max_prompt_distance']
        if relay:
            link = state.get_active_pm_link(session_id)
            if link is None:
                return _shell_message(
                    '[gate-ack] Rejected: this session is not linked to a PM session, so '
                    '--pm-prompt-id cannot be used. Cite a prompt of this session with --prompt-id.',
                    error=True,
                )
            owner_id = link.pm_session_id
            recent_ids = _recent_user_prompt_ids(state, owner_id, max_distance)
        else:
            owner_id = session_id
            recent_ids = _own_recent_prompt_ids(state, session_id, max_distance)
        rejection = _verify_prompt_grant(
            state, session_id, owner_id, prompt_id, item, cfg, policy, affirm_text,
            recent_ids, relay,
        )
        if rejection:
            return _shell_message(rejection, error=True)

    if not tool_use_id:
        return _shell_message(f'[gate-ack] {_NO_TOOL_USE_ID}', error=True)
    state.add_pending(
        session_id, tool_use_id, 'ack', item,
        {'type': item_type, 'reason': reason, 'prompt_id': prompt_id},
    )

    # NOTE: deny is NOT cleared here. It is cleared when the gate actually
    # passes (all required items satisfied). This allows gates with multiple
    # required items to accept all acks after a single deny.

    return _shell_message(f'[gate-ack] {item} acknowledged (type: {item_type})')


# Design value: how many of a PM session's latest prompts are looked through for the user's own.
_PM_PROMPT_SCAN_LIMIT = 50


def _recent_user_prompt_ids(state: State, session_id: str, distance: int) -> List[int]:
    """The latest `distance` prompts the user typed (messages from other sessions and launch
    arguments are not counted), newest first."""
    prompts = state.get_recent_prompts(session_id, _PM_PROMPT_SCAN_LIMIT)
    return [p.id for p in prompts if _user_text(p)][:distance]


def _own_recent_prompt_ids(state: State, session_id: str, distance: int) -> List[int]:
    """The recent prompts a session may cite for itself; a PM session counts only the user's own."""
    if state.is_active_pm(session_id):
        return _recent_user_prompt_ids(state, session_id, distance)
    return [p.id for p in state.get_recent_prompts(session_id, distance)]


def _squash(text: str) -> str:
    return re.sub(r'\s+', '', text).lower()


def _trusted_transcript_path(recorded: str, session_id: str) -> Optional[str]:
    """The recorded conversation path when it is the session's own record in the config directory."""
    projects = os.path.realpath(os.path.join(config_dir(), 'projects'))
    real = os.path.realpath(recorded)
    if os.path.basename(real) != f'{session_id}.jsonl' or not real.startswith(projects + os.sep):
        return None
    return real


def _output_quotes(state: State, pm_session_id: str, pm_prompt: UserPrompt, quote: str) -> bool:
    """True if the PM session's output since the user's previous prompt contains the quote."""
    recorded = state.get_transcript_path(pm_session_id)
    if not pm_prompt.prompt_uuid or not recorded or not _squash(quote):
        return False
    path = _trusted_transcript_path(recorded, pm_session_id)
    if path is None:
        return False
    text = text_since_previous_human_prompt(path, pm_prompt.prompt_uuid)
    return text is not None and _squash(quote) in _squash(text)


def _verify_prompt_grant(
    state: State, session_id: str, owner_id: str, prompt_id: int, item: str, cfg: dict,
    policy: dict, affirm_text: Optional[str], recent_ids: List[int], relay: bool,
) -> Optional[str]:
    """Rejection message unless the user's prompt grants the item; owner_id is the session that
    holds the prompt (the PM session when relay)."""
    where = 'of the linked PM session' if relay else 'for this session'
    # 1. Prompt existence check
    user_prompt = state.get_user_prompt(prompt_id, owner_id)
    if user_prompt is None:
        return f'[gate-ack] Error: prompt_id {prompt_id} not found in user prompts {where}.'

    # 2. Prompt distance check
    max_distance = cfg['max_prompt_distance']
    if prompt_id not in recent_ids:
        oldest_msg = f' (oldest valid: {min(recent_ids)})' if recent_ids else ''
        scope = 'prompts the user typed in the PM session' if relay else 'prompts'
        return (
            f'[gate-ack] Error: prompt_id {prompt_id} is too old. '
            f'Only the last {max_distance} {scope} are valid{oldest_msg}.'
        )

    # 3. One prompt authorizes one operation
    if state.has_ack_for_prompt(session_id, item, prompt_id):
        return (
            f'[gate-ack] Rejected: prompt_id {prompt_id} has already been used for {item}. '
            f'Ask the user again.'
        )

    # 4. A prompt passed as a launch argument was not typed by the user
    if user_prompt.launch_arg:
        return (
            f'[gate-ack] Rejected: prompt_id {prompt_id} was passed to the session as a launch '
            f'argument, not typed by the user. Ask the user to say it in the session.'
        )

    # 5. Keyword validation (--affirm aware)
    unified_reject = (
        '[gate-ack] Rejected: insufficient grounds for authorization. '
        'Re-confirm with the user and gather the necessary context before retrying.'
    )
    prompt_text = _user_text(user_prompt)

    if affirm_text is not None:
        # --- Affirm flow ---
        affirm_keywords = policy['affirm_keywords']
        if not affirm_keywords:
            return (
                '[gate-ack] Rejected: --affirm is unavailable because affirm_keywords '
                'is empty in policy.json.'
            )
        if not _mentions_any(prompt_text, affirm_keywords):
            return unified_reject
        checked_text = affirm_text
    else:
        checked_text = prompt_text

    if not _authorizes(checked_text, cfg):
        return unified_reject
    if relay and affirm_text is not None and not _output_quotes(
        state, owner_id, user_prompt, affirm_text
    ):
        return (
            '[gate-ack] Rejected: the PM session record does not show that text between the '
            "user's previous prompt and this reply. Ask the user to answer after the PM has "
            'finished responding, or to say the approval in words.'
        )
    return None


# --- gate-pm ---

_PM_ROLE_WORDS = ['SV', 'PM']


def _optional_policy() -> Optional[dict]:
    try:
        return load_policy(policy_path(_data_dir()))
    except PolicyError:
        return None


def _handle_gate_pm(
    args: list, session_id: str, state: State, tool_use_id: Optional[str]
) -> str:
    """Handle gate-pm join / leave / status internally."""
    try:
        positionals, options = _parse_gate_args(
            args, ('--prompt-id', '--pm-prompt-id', '--affirm', '--pm-name'), ()
        )
    except ValueError as e:
        return _shell_message(f'[gate-pm] Error: {e}', error=True)
    if len(positionals) != 1:
        return _shell_message('[gate-pm] Error: subcommand required (join/leave/status)', error=True)
    subcmd = positionals[0]
    if subcmd in ('leave', 'status'):
        if options:
            return _shell_message(f'[gate-pm] Error: {subcmd} takes no options', error=True)
        if subcmd == 'leave':
            if state.leave_pm_link(session_id):
                return _shell_message('[gate-pm] left the PM link')
            return _shell_message('[gate-pm] this session has no PM link')
        return _shell_message(_pm_status(state, session_id))
    if subcmd != 'join':
        return _shell_message(f'[gate-pm] Error: unknown subcommand "{subcmd}"', error=True)
    return _shell_message(*_pm_join(options, session_id, state, tool_use_id))


def _pm_status(state: State, session_id: str) -> str:
    link = state.get_active_pm_link(session_id)
    lines = []
    if link is None:
        lines.append('[gate-pm] This session has no PM link.')
    else:
        lines.append(
            f'[gate-pm] PM: {link.pm_name} (session {link.pm_session_id}), via {link.via}, '
            f'since {link.joined_at}'
        )
    if state.is_active_pm(session_id):
        lines.append('[gate-pm] Other sessions are linked to this session as their PM.')
    return '\n'.join(lines)


def _pm_join(options: dict, session_id: str, state: State, tool_use_id: Optional[str]):
    """(message, error) for gate-pm join; holds the link write until PostToolUse on success."""
    def reject(text: str):
        return f'[gate-pm] Rejected: {text}', True

    def error(text: str):
        return f'[gate-pm] Error: {text}', True

    invite = '--pm-prompt-id' in options
    offer = '--pm-name' in options
    if '--prompt-id' not in options:
        return error('--prompt-id is required (the prompt of this session that grounds the join)')
    if invite == offer:
        return error('give either --pm-prompt-id (invitation) or --pm-name (offer)')
    if '--affirm' in options and not invite:
        return error('--affirm is only for an invitation')
    try:
        sv_prompt_id = int(options['--prompt-id'])
        pm_prompt_id = int(options['--pm-prompt-id']) if invite else None
    except ValueError:
        return error('--prompt-id and --pm-prompt-id must be integers')

    recent = [p.id for p in state.get_recent_prompts(session_id, _INSTRUCTION_PROMPT_DISTANCE)]
    sv_prompt = state.get_user_prompt(sv_prompt_id, session_id)
    if sv_prompt is None or sv_prompt_id not in recent:
        return reject(
            f'prompt_id {sv_prompt_id} is not one of the last {_INSTRUCTION_PROMPT_DISTANCE} '
            'prompts of this session.'
        )
    own = entry_for_session(session_id)
    if own is None:
        return reject('this session was not found in the session registry.')

    if invite:
        sender = cross_session_sender(sv_prompt.prompt)
        if sender is None:
            return reject('the cited prompt is not a message from another session.')
        socket_path, pid, from_name = sender
        pm_entry = entry_for_pid(pid)
        if (
            pm_entry is None
            or os.path.normpath(pm_entry['messagingSocketPath']) != os.path.normpath(socket_path)
            or not from_name or pm_entry['name'] != from_name
        ):
            return reject('the sender of the cited message was not found in the session registry.')
        pm_name = pm_entry['name']
        cited_id = pm_prompt_id
    else:
        if cross_session_sender(sv_prompt.prompt) is not None or not _user_text(sv_prompt):
            return reject('the cited prompt must be text the user typed in this session.')
        pm_name = options['--pm-name']
        named = entries_named(pm_name)
        if len(named) != 1:
            return reject(f'{len(named)} live sessions are named "{pm_name}"; exactly one is needed.')
        pm_entry = named[0]
        cited_id = sv_prompt_id
    pm_session_id = pm_entry['sessionId']
    if pm_session_id == session_id:
        return reject('a session cannot be its own PM.')
    if state.pm_join_cites(session_id, cited_id):
        return reject(f'prompt_id {cited_id} has already been used to join a PM.')

    if invite:
        pm_prompt = state.get_user_prompt(pm_prompt_id, pm_session_id)
        recent_pm = _recent_user_prompt_ids(state, pm_session_id, _INSTRUCTION_PROMPT_DISTANCE)
        if pm_prompt is None or pm_prompt_id not in recent_pm:
            return reject(
                f'pm prompt_id {pm_prompt_id} is not one of the last '
                f'{_INSTRUCTION_PROMPT_DISTANCE} prompts the user typed in the PM session.'
            )
        text = _user_text(pm_prompt)
        if '--affirm' in options:
            policy = _optional_policy()
            affirm_keywords = policy['affirm_keywords'] if policy else []
            if not affirm_keywords:
                return reject('--affirm is unavailable because affirm_keywords is empty.')
            quote = options['--affirm']
            if not (
                _mentions_any(text, affirm_keywords)
                and _names_role_and(quote, own['name'])
                and _output_quotes(state, pm_session_id, pm_prompt, quote)
            ):
                return reject('the PM prompt does not ground the invitation.')
        elif not _names_role_and(text, own['name']):
            return reject('the PM prompt does not ground the invitation.')
    elif not _names_role_and(_user_text(sv_prompt), pm_name):
        return reject('the cited prompt does not name the PM and a role.')

    if not tool_use_id:
        return f'[gate-pm] {_NO_TOOL_USE_ID}', True
    state.add_pending(
        session_id, tool_use_id, 'pm_join', pm_name,
        {
            'pm_session_id': pm_session_id, 'pm_name': pm_name, 'via': 'invite' if invite else 'offer',
            'sv_prompt_id': sv_prompt_id, 'pm_prompt_id': pm_prompt_id,
        },
    )
    return f'[gate-pm] join accepted (PM: {pm_name}). It takes effect after this command runs.', False


def _names_role_and(text: str, name: str) -> bool:
    """True if text mentions a role word without negating it and mentions name."""
    return _authorizes(text, {'match_keywords': _PM_ROLE_WORDS}) and _mentions_any(text, [name])


def _handle_gate_toggle(
    args: list, session_id: str, state: State, tool_use_id: Optional[str]
) -> str:
    """Handle gate-toggle command internally."""
    try:
        remaining, options = _parse_gate_args(args, ('--prompt-id',), ())
    except ValueError as e:
        return _shell_message(f'[gate-toggle] Error: {e}', error=True)
    prompt_id_str = options.get('--prompt-id')

    if not remaining:
        return _shell_message('[gate-toggle] Error: subcommand required (on/off/list)', error=True)
    if len(remaining) > 2:
        return _shell_message(
            f'[gate-toggle] Error: too many arguments ({len(remaining)})', error=True
        )

    subcmd = remaining[0]

    policy, error = _policy_for_command('gate-toggle')
    if error:
        return error

    gates = policy['gates']
    gate_names = [g['name'] for g in gates]

    if subcmd in ('on', 'off'):
        if len(remaining) < 2:
            return _shell_message('[gate-toggle] Error: gate name required', error=True)
        gate_name = remaining[1]
        if gate_name not in gate_names:
            available = ', '.join(sorted(gate_names))
            return _shell_message(
                f'[gate-toggle] Error: unknown gate "{gate_name}". Available: {available}',
                error=True,
            )
        enabled = subcmd == 'on'
        gate = next(g for g in gates if g['name'] == gate_name)
        if not enabled and gate['block']:
            return _shell_message(
                f'[gate-toggle] Rejected: {gate_name} is a block gate, so it cannot be turned off '
                f'for a session. Only the user can change it, in policy-source.md.',
                error=True,
            )
        if enabled and not gate['enabled']:
            return _shell_message(
                f'[gate-toggle] Rejected: {gate_name} is disabled in policy.json, so it cannot be '
                f'turned on for a session. Enable it in policy-source.md and run apply-config.',
                error=True,
            )
        if enabled:
            state.set_gate_toggle(session_id, gate_name, enabled=True)
        else:
            rejection = _verify_toggle_off(state, session_id, gate_name, prompt_id_str)
            if rejection:
                return _shell_message(rejection, error=True)
            if not tool_use_id:
                return _shell_message(f'[gate-toggle] {_NO_TOOL_USE_ID}', error=True)
            state.add_pending(session_id, tool_use_id, 'toggle_off', gate_name, {})
        action = 'enabled' if enabled else 'disabled'
        return _shell_message(f'[gate-toggle] {gate_name} {action} for this session')

    elif subcmd == 'list':
        toggles = state.list_gate_toggles(session_id)
        toggle_map = {t.gate_name: t.enabled for t in toggles}
        lines = [f'[gate-toggle] Gate states for session {session_id}:']
        for gate in gates:
            name = gate['name']
            if gate['block'] and gate['enabled']:
                status = 'ON'
                label = 'block'
            elif name in toggle_map:
                status = 'ON' if toggle_map[name] else 'OFF'
                label = 'toggled'
            else:
                status = 'ON' if gate['enabled'] else 'OFF'
                label = 'default'
            lines.append(f'  {name}: {status} ({label})')
        return _shell_message('\n'.join(lines))

    else:
        return _shell_message(f'[gate-toggle] Error: unknown subcommand "{subcmd}"', error=True)


_TOGGLE_OFF_KEYWORDS = ['off', 'オフ', '外して', '外す', '無効', 'disable', 'gate-off']
_GATE_WORDS = ['ゲート', 'gate', 'gate-off']
_APPLY_CONFIG_KEYWORDS = ['設定', '反映', 'apply-config']
_INSTRUCTION_PROMPT_DISTANCE = 3


def _verify_toggle_off(
    state: State, session_id: str, gate_name: str, prompt_id_str: Optional[str]
) -> Optional[str]:
    """Return a rejection message unless a recent user prompt asks to turn the gate off."""
    usage = f'gate-toggle off {gate_name} --prompt-id <N>'
    if prompt_id_str is None:
        return (
            f'[gate-toggle] Rejected: turning a gate off requires the user\'s instruction. '
            f'Run "{usage}" citing the prompt in which the user asked for it.'
        )
    try:
        prompt_id = int(prompt_id_str)
    except ValueError:
        return f'[gate-toggle] Error: --prompt-id must be an integer, got "{prompt_id_str}"'
    user_prompt = state.get_user_prompt(prompt_id, session_id)
    recent_ids = [p.id for p in state.get_recent_prompts(session_id, _INSTRUCTION_PROMPT_DISTANCE)]
    if user_prompt is None or prompt_id not in recent_ids:
        return (
            f'[gate-toggle] Rejected: prompt_id {prompt_id} is not one of the last '
            f'{_INSTRUCTION_PROMPT_DISTANCE} user prompts.'
        )
    text = _user_text(user_prompt)
    if not (
        _authorizes(text, {'match_keywords': _TOGGLE_OFF_KEYWORDS})
        and _mentions_any(text, [gate_name] + _GATE_WORDS)
    ):
        return (
            '[gate-toggle] Rejected: the cited prompt does not ask to turn the gate off. '
            'Ask the user before disabling a gate.'
        )
    return None


def _handle_help_gates() -> str:
    """Handle gate-ack --help-gates internally."""
    policy, error = _policy_for_command('gate-ack')
    if error:
        return error

    lines = ['=== Ack Items ===']
    for name, cfg in policy['ack_items'].items():
        lines.append(f'  {name}')
        lines.append(f'    type: {cfg["type"]}')
        lines.append(f'    min_reason_length: {cfg["min_reason_length"]}')
        if cfg['hint']:
            lines.append(f'    hint: {cfg["hint"]}')
    lines.append('')
    lines.append('=== Gates ===')
    for gate in policy['gates']:
        status = 'enabled' if gate['enabled'] else 'disabled'
        lines.append(f'  {gate["name"]} ({status})')
        lines.append(f'    description: {gate["description"]}')
        if gate['require']:
            lines.append(f'    require: {", ".join(gate["require"])}')
        if gate['block']:
            lines.append('    block: cannot be acked or turned off')

    return _shell_message('\n'.join(lines))


# --- Hook responses ---


def _deny_output(reason: str) -> dict:
    return {
        'hookSpecificOutput': {
            'hookEventName': 'PreToolUse',
            'permissionDecision': 'deny',
            'permissionDecisionReason': reason,
        }
    }


def _block_reason(blocking: list, unreadable: bool) -> str:
    lines = [f'[checklist-gate: {gate["name"]} blocked] {gate["message"]}' for gate in blocking]
    lines.append(
        'This gate blocks the operation unconditionally: gate-ack and gate-toggle cannot lift it. '
        'Follow the message above, and do not rewrite the command to get around the gate.'
    )
    if unreadable:
        lines.append(
            'The gate could not read the command (for example, an unclosed quote), so it was '
            'treated as matching. If the command does not do this, rewrite it in a plainer form.'
        )
    return '\n'.join(lines)


def _nudge_output(message: str) -> dict:
    return {
        'hookSpecificOutput': {
            'hookEventName': 'PreToolUse',
            'additionalContext': message,
        }
    }


def _updated_input_output(tool_input: dict, new_command: str) -> dict:
    """Replace the Bash command with new_command."""
    updated = dict(tool_input)
    updated['command'] = new_command
    return {
        'hookSpecificOutput': {
            'hookEventName': 'PreToolUse',
            'updatedInput': updated,
        }
    }


# --- Matching ---

_TOOL_ALIASES = {'Monitor': 'Bash', 'NotebookEdit': 'Edit'}
_SHELL_TOOLS = ('Bash', 'Monitor')
_PATH_KEYS = ('file_path', 'notebook_path', 'path')


@functools.lru_cache(maxsize=None)
def _glob_regex(glob: str):
    """'*' is the only wildcard; case-insensitive; a trailing ' *' also matches no arguments."""
    tail = ''
    if glob.endswith(' *'):
        glob, tail = glob[:-2], '(?: .*)?'
    body = ''.join('.*' if ch == '*' else re.escape(ch) for ch in glob)
    return re.compile(body + tail, re.IGNORECASE | re.DOTALL)


def _glob_match(value: str, glob: str) -> bool:
    return _glob_regex(glob).fullmatch(value) is not None


def _value_groups(tool_name: str, tool_input: dict) -> List[List[str]]:
    """Candidate strings to match: one group per simple command for shell tools, else one group."""
    if tool_name in _SHELL_TOOLS:
        command = tool_input.get('command', '')
        forms = command_forms(command if isinstance(command, str) else '')
        return [list(form) for form in forms] or [['']]
    values = [
        os.path.normpath(tool_input[key]) for key in _PATH_KEYS
        if isinstance(tool_input.get(key), str)
    ]
    if isinstance(tool_input.get('pattern'), str):
        values.append(tool_input['pattern'])
    if tool_name == 'Workflow' and isinstance(tool_input.get('name'), str):
        values.append(tool_input['name'])
    return [values]


def _matches_pattern(pattern: str, tool_name: str, group: List[str]) -> bool:
    """Check a Tool(glob) pattern against the tool (or its alias) and one group of values."""
    pat_glob = parse_tool_pattern(pattern)[1]
    if not _tool_matches(pattern, tool_name):
        return False
    if pat_glob == '*':
        return True
    return any(_glob_match(value, pat_glob) for value in group)


def _matches_any(patterns: list, tool_name: str, group: List[str]) -> bool:
    return any(_matches_pattern(p, tool_name, group) for p in patterns)


def _tool_matches(pattern: str, tool_name: str) -> bool:
    pat_tool = parse_tool_pattern(pattern)[0]
    names = [tool_name] + ([_TOOL_ALIASES[tool_name]] if tool_name in _TOOL_ALIASES else [])
    return any(_glob_match(name, pat_tool) for name in names)


def _gate_applies(trigger: dict, tool_name: str, tool_input: dict) -> bool:
    """A shell call applies if any one simple command matches and is not excepted."""
    for group in _value_groups(tool_name, tool_input):
        if OPAQUE in group:
            if any(_tool_matches(p, tool_name) for p in trigger['patterns']):
                return True
            continue
        if _matches_any(trigger['patterns'], tool_name, group) and not _matches_any(
            trigger['except_patterns'], tool_name, group
        ):
            return True
    return False


# --- policy.json protection ---


def _targets_policy(tool_name: str, tool_input: dict, data_dir: str) -> bool:
    if tool_name not in _POLICY_WRITE_TOOLS:
        return False
    path = tool_input.get('file_path')
    if not isinstance(path, str) or not path:
        return False
    target = os.path.realpath(os.path.expanduser(path))
    return target.lower() == os.path.realpath(policy_path(data_dir)).lower()


def _policy_write_rejection(
    state: State, session_id: str, tool_name: str, tool_input: dict, data_dir: str
) -> Optional[str]:
    """Reason to block a write to policy.json, or None when the user asked for apply-config."""
    asked = False
    for prompt in state.get_recent_prompts(session_id, _INSTRUCTION_PROMPT_DISTANCE):
        text = _user_text(prompt)
        if _mentions_any(text, _APPLY_CONFIG_KEYWORDS):
            asked = _authorizes(text, {'match_keywords': _APPLY_CONFIG_KEYWORDS})
            break
    if not asked:
        return (
            '[checklist-gate] policy.json is protected. It may be written only by apply-config, '
            'at the user\'s request. Ask the user to request it.'
        )
    if tool_name == 'Write':
        content = tool_input.get('content')
        try:
            parse_policy(content if isinstance(content, str) else '')
        except PolicyError as e:
            return (
                '[checklist-gate] The content is not a valid policy.json:\n'
                f'{format_errors(e.errors)}\nFix it and write again.'
            )
    return None


# --- Gate evaluation ---


def _expire_stale_prompt_acks(state: State, session_id: str, item: str, cfg: dict) -> None:
    """Mark unconsumed acks whose prompt fell out of max_prompt_distance as used."""
    distance = cfg['max_prompt_distance']
    own = _own_recent_prompt_ids(state, session_id, distance)
    state.expire_prompt_acks_before(session_id, item, session_id, min(own) if own else None)
    allowed = [session_id]
    link = state.get_active_pm_link(session_id)
    if link is not None:
        relayed = _recent_user_prompt_ids(state, link.pm_session_id, distance)
        state.expire_prompt_acks_before(
            session_id, item, link.pm_session_id, min(relayed) if relayed else None
        )
        allowed.append(link.pm_session_id)
    state.expire_prompt_acks_citing_other(session_id, item, allowed)


def _check_ack(
    state: State,
    session_id: str,
    item: str,
    ack_items_cfg: dict,
) -> bool:
    """Check if an ack item is satisfied."""
    cfg = ack_items_cfg[item]
    item_type = cfg['type']
    if item_type == 'session':
        return state.has_session_check(session_id, item)
    if item_type == 'user-prompt-match':
        _expire_stale_prompt_acks(state, session_id, item, cfg)
    return state.has_unconsumed_ack(session_id, item)


def _find_auto_authorization(
    state: State, session_id: str, item: str, cfg: dict,
    passing_now: set, latest_prompt_id: Optional[int],
) -> Optional[int]:
    """The prompt_id that authorizes item without gate-ack, or None. Writes nothing."""
    after_gate = cfg['auto_authorize_after_gate']
    if not after_gate:
        return None
    if after_gate in passing_now:
        pass_prompt_id = latest_prompt_id
    else:
        pass_prompt_id = state.get_gate_pass_prompt_id(session_id, after_gate)
    if pass_prompt_id is None:
        return None
    for prompt in state.get_recent_prompts(session_id, cfg['max_prompt_distance']):
        text = _user_text(prompt)
        if not _mentions_any(text, cfg['match_keywords']):
            continue
        if (
            not _authorizes(text, cfg)
            or state.has_ack_for_prompt(session_id, item, prompt.id)
            or pass_prompt_id < prompt.id
            or state.was_pm_since(session_id, prompt.created_at)
        ):
            return None
        return prompt.id
    return None


def _evaluate_gates(
    policy: dict, applicable: list, session_id: str, tool_use_id: Optional[str]
) -> Optional[dict]:
    """Evaluate the gates that apply against the DB; returns the hook response or None."""
    ack_items_cfg = policy['ack_items']
    pass_tracked_gates = {
        cfg['auto_authorize_after_gate']
        for cfg in ack_items_cfg.values()
        if cfg.get('auto_authorize_after_gate')
    }
    state = State()
    try:
        state.init_schema()
        nudge_messages = []
        nudge_firings = []
        passing_gates = []
        latest_prompt_id = state.get_latest_prompt_id(session_id)

        for gate in applicable:
            gate_name = gate['name']
            if not state.is_gate_enabled(session_id, gate_name):
                continue

            require = gate['require']

            # Nudge gate: no require acks, has message → inject context once per turn.
            # Recorded only after every gate has passed, so a denied call does not use it up.
            message = gate['message']
            if not require and message:
                # prompt_id=None cannot be stored in nudge_firings, so we pass silently.
                if latest_prompt_id is not None and not state.was_nudge_fired_this_turn(
                    session_id, gate_name, latest_prompt_id
                ):
                    nudge_firings.append(gate_name)
                    nudge_messages.append(message)
                continue

            missing = [
                item for item in require
                if not _check_ack(state, session_id, item, ack_items_cfg)
            ]

            still_missing = []
            granted = []
            passing_now = {name for name, _, _ in passing_gates}
            for item in missing:
                cfg = ack_items_cfg[item]
                auto_prompt_id = None
                if cfg['type'] == 'user-prompt-match':
                    auto_prompt_id = _find_auto_authorization(
                        state, session_id, item, cfg, passing_now, latest_prompt_id
                    )
                if auto_prompt_id is None:
                    still_missing.append(item)
                else:
                    granted.append((item, auto_prompt_id, cfg['auto_authorize_after_gate']))

            if still_missing:
                # Record deny for deny-first enforcement
                state.record_deny(session_id, gate_name)
                return _deny_output(_build_deny_reason(
                    gate_name, still_missing, ack_items_cfg,
                    _pm_section(state, session_id, still_missing, ack_items_cfg),
                ))

            passing_gates.append((gate_name, require, granted))

        # Consume only after every gate has passed, and atomically against parallel calls
        to_consume = [
            (gate_name, item)
            for gate_name, require, granted in passing_gates
            for item in require
            if ack_items_cfg[item]['type'] in ('consumable', 'user-prompt-match')
            and item not in {g[0] for g in granted}
        ]
        grants = [
            (item, prompt_id, f'auto-authorized: prompt_id={prompt_id}, {after_gate} passed afterwards')
            for _, _, granted in passing_gates
            for item, prompt_id, after_gate in granted
        ]
        if (to_consume or grants) and not state.consume_acks(
            session_id, [item for _, item in to_consume], grants
        ):
            # A parallel call used an ack first: deny the gate that now lacks it
            for gate_name, require, granted in passing_gates:
                granted_items = {item for item, _, _ in granted}
                lacking = [
                    item for item in require
                    if item not in granted_items and not _check_ack(state, session_id, item, ack_items_cfg)
                ] + [
                    item for item, prompt_id, _ in granted
                    if state.has_ack_for_prompt(session_id, item, prompt_id)
                ]
                if lacking:
                    state.record_deny(session_id, gate_name)
                    return _deny_output(_build_deny_reason(
                        gate_name, lacking, ack_items_cfg,
                        _pm_section(state, session_id, lacking, ack_items_cfg),
                    ))
            gate_name, require, _ = passing_gates[0]
            state.record_deny(session_id, gate_name)
            return _deny_output(_build_deny_reason(
                gate_name, require, ack_items_cfg,
                _pm_section(state, session_id, require, ack_items_cfg),
            ))

        for gate_name, _, granted in passing_gates:
            for item, prompt_id, _ in granted:
                nudge_messages.append(
                    f'[checklist-gate: {gate_name}] {item} auto-authorized by prompt_id={prompt_id}'
                )

        for gate_name, _, _ in passing_gates:
            state.clear_deny(session_id, gate_name)
            if gate_name in pass_tracked_gates and latest_prompt_id is not None and tool_use_id:
                state.add_pending(
                    session_id, tool_use_id, 'gate_pass', gate_name, {'prompt_id': latest_prompt_id}
                )
        for gate_name in nudge_firings:
            state.record_nudge_firing(session_id, gate_name, latest_prompt_id)

        if nudge_messages:
            return _nudge_output('\n'.join(nudge_messages))
        return None
    finally:
        state.close()


def _handle_gate_command_call(
    tool_input: dict, head: str, session_id: str, tool_use_id: Optional[str]
) -> dict:
    """Run gate-ack / gate-toggle; any failure becomes an error message for the agent."""
    state = None
    try:
        state = State()
        state.init_schema()
        result = _handle_gate_command(tool_input['command'], head, session_id, state, tool_use_id)
    except Exception as e:
        result = _shell_message(
            f'[checklist-gate] Error: {type(e).__name__}: {e}. Retry the command.', error=True
        )
    finally:
        if state is not None:
            state.close()
    return _updated_input_output(tool_input, result)


def _decide(ctx: dict) -> Optional[dict]:
    """The hook response for this call; ctx['must_block'] tells main how to treat an exception."""
    hook_input = json.loads(sys.stdin.read())
    if not isinstance(hook_input, dict):
        raise ValueError('hook input is not a JSON object')
    session_id = hook_input.get('session_id', '')
    tool_name = hook_input.get('tool_name', '')
    tool_input = hook_input.get('tool_input', {})
    if not isinstance(tool_input, dict):
        raise ValueError('tool_input is not a JSON object')
    tool_use_id = hook_input.get('tool_use_id')
    if not isinstance(tool_use_id, str):
        tool_use_id = None

    # --- 1. gate-ack / gate-toggle command interception (handled internally) ---
    if tool_name == 'Bash' and isinstance(tool_input.get('command'), str):
        head = _first_word(tool_input['command'])
        if head in ('gate-ack', 'gate-toggle', 'gate-pm'):
            return _handle_gate_command_call(tool_input, head, session_id, tool_use_id)

    # --- 2. policy.json protection ---
    data_dir = _data_dir()
    protected_write = False
    if _targets_policy(tool_name, tool_input, data_dir):
        state = State()
        try:
            state.init_schema()
            rejection = _policy_write_rejection(state, session_id, tool_name, tool_input, data_dir)
        finally:
            state.close()
        if rejection:
            return _deny_output(rejection)
        protected_write = True

    # --- 3. Load policy ---
    try:
        policy = load_policy(policy_path(data_dir))
    except PolicyError as e:
        if protected_write or tool_name in _READ_ONLY_TOOLS:
            return None
        return _deny_output(
            '[checklist-gate] policy.json is invalid, so every tool except read-only ones is '
            'blocked until it is fixed:\n'
            f'{format_errors(e.errors)}\n'
            'Ask the user to run apply-config, or to fix policy-source.md / policy.json.'
        )
    if policy is None:
        return None

    # --- 4. Which gates apply (no DB needed) ---
    applicable = [
        gate for gate in policy['gates']
        if gate['enabled'] and _gate_applies(gate['trigger'], tool_name, tool_input)
    ]
    if not applicable:
        return None
    blocking = [gate for gate in applicable if gate['block']]
    if blocking:
        unreadable = any(OPAQUE in group for group in _value_groups(tool_name, tool_input))
        return _deny_output(_block_reason(blocking, unreadable))
    ctx['must_block'] = any(gate['require'] for gate in applicable)

    # --- 5. Evaluate against the DB ---
    return _evaluate_gates(policy, applicable, session_id, tool_use_id)


def main() -> None:
    ctx = {'must_block': True}
    try:
        try:
            response = _decide(ctx)
        except Exception as e:
            if not ctx['must_block']:
                return
            response = _deny_output(
                f'[checklist-gate] Internal error ({type(e).__name__}: {e}). '
                'This call was blocked because a gate may apply. '
                'Please retry the same operation; if it keeps failing, tell the user.'
            )
        if response is not None:
            print(json.dumps(response))
            sys.stdout.flush()
    except BaseException as e:
        print(f'[gate_check] Error: could not report the decision: {e}', file=sys.stderr)
        sys.stderr.flush()
        # Skip the interpreter's final stdout flush, which would fail again and exit 120
        os._exit(2)


if __name__ == '__main__':
    main()
