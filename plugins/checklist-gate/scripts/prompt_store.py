#!/usr/bin/env python3
"""UserPromptSubmit hook: Record user prompts for checklist-gate plugin.

Stores each user prompt in the user_prompts table and outputs the
prompt_id via additionalContext so the agent can reference it in
gate-ack --prompt-id.
"""

import json
import os
import sys
from typing import Optional

PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(PLUGIN_DIR, 'lib'))

from launch_args import session_launch_args
from prompt_text import is_system_only
from session_registry import entry_for_session
from state import State


def _is_launch_arg(session_id: str, prompt: str) -> bool:
    """True if the prompt equals an argument the session's process was launched with."""
    try:
        entry = entry_for_session(session_id)
        args = session_launch_args(entry['pid'] if entry else None)
    except Exception as e:
        print(f'[prompt_store] Could not read launch arguments: {e}', file=sys.stderr)
        return False
    text = prompt.strip()
    return bool(args) and any(arg.strip() == text for arg in args)


def _text_or_none(value) -> Optional[str]:
    return value if isinstance(value, str) and value else None


def main() -> None:
    raw = sys.stdin.read()
    try:
        hook_input = json.loads(raw)
    except json.JSONDecodeError:
        sys.exit(0)

    session_id = hook_input.get('session_id', '')
    prompt = hook_input.get('prompt', '')

    if not session_id or not prompt or is_system_only(prompt):
        sys.exit(0)

    # --- 1. Record user prompt ---
    state = State()
    state.init_schema()
    try:
        prompt_id = state.add_user_prompt(
            session_id, prompt,
            launch_arg=_is_launch_arg(session_id, prompt),
            prompt_uuid=_text_or_none(hook_input.get('prompt_id')),
            transcript_path=_text_or_none(hook_input.get('transcript_path')),
        )
    finally:
        state.close()

    # --- 2. Output additionalContext with prompt_id ---
    response = {
        'hookSpecificOutput': {
            'hookEventName': 'UserPromptSubmit',
            'additionalContext': f'[checklist-gate: prompt_id={prompt_id}]',
        }
    }
    json.dump(response, sys.stdout)
    sys.exit(0)


if __name__ == '__main__':
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:
        print(f'[prompt_store] Error: {e}', file=sys.stderr)
        sys.exit(0)
