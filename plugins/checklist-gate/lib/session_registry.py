"""Read the session files Claude Code keeps in its config directory (sessions/<PID>.json)."""

import json
import os
import re
from typing import List, Optional

_SESSION_FILE = re.compile(r'(\d+)\.json')
_REQUIRED_TEXT_KEYS = ('sessionId', 'name', 'messagingSocketPath')


def config_dir() -> str:
    return os.environ.get('CLAUDE_CONFIG_DIR') or os.path.expanduser('~/.claude')


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def entry_for_pid(pid: int) -> Optional[dict]:
    """The live session entry for pid. Internal format: anything missing gives None."""
    try:
        pid = int(pid)
        path = os.path.join(config_dir(), 'sessions', f'{pid}.json')
        with open(path, encoding='utf-8') as f:
            entry = json.load(f)
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(entry, dict) or entry.get('pid') != pid or pid <= 0:
        return None
    for key in _REQUIRED_TEXT_KEYS:
        if not isinstance(entry.get(key), str) or not entry[key]:
            return None
    return entry if _alive(pid) else None


def _live_entries() -> List[dict]:
    try:
        names = os.listdir(os.path.join(config_dir(), 'sessions'))
    except OSError:
        return []
    entries = []
    for name in sorted(names):
        match = _SESSION_FILE.fullmatch(name)
        entry = entry_for_pid(int(match.group(1))) if match else None
        if entry is not None:
            entries.append(entry)
    return entries


def entry_for_session(session_id: str) -> Optional[dict]:
    """The live entry whose sessionId is session_id, when exactly one matches."""
    found = [e for e in _live_entries() if e['sessionId'] == session_id]
    return found[0] if len(found) == 1 else None


def entries_named(name: str) -> List[dict]:
    return [e for e in _live_entries() if e['name'] == name]
