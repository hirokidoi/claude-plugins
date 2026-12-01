"""Strip harness-attached blocks from recorded user prompts."""

import os
import re
from typing import Optional, Tuple

SYSTEM_TAGS = ('task-notification', 'system-reminder')
NON_AUTHORED_TAGS = SYSTEM_TAGS + (
    'ide_opened_file', 'ide_selection', 'pasted_content', 'cross-session-message',
)


def strip_tags(prompt: str, tags: tuple, to_end_if_unclosed: bool = True) -> str:
    """Remove <tag ...>...</tag ...> blocks; optionally an unclosed block to the end."""
    names = '|'.join(re.escape(t) for t in tags)
    closed = re.compile(rf'<({names})\b[^>]*>.*?</\1\b[^>]*>', re.DOTALL)
    stripped = closed.sub('', prompt)
    if to_end_if_unclosed:
        stripped = re.sub(rf'<({names})\b[^>]*>.*\Z', '', stripped, flags=re.DOTALL)
    return stripped.strip()


def is_system_only(prompt: str) -> bool:
    return strip_tags(prompt, SYSTEM_TAGS, to_end_if_unclosed=False) == ''


def authored_text(prompt: str) -> str:
    """The part of the prompt the user typed themselves."""
    return strip_tags(prompt, NON_AUTHORED_TAGS)


_SENDER_TAG = re.compile(r'<cross-session-message\b([^>]*)>')
_ATTRIBUTE = re.compile(r'([\w-]+)="([^"]*)"')
_SOCKET_FILE = re.compile(r'(\d+)\.sock')


def cross_session_sender(prompt: str) -> Optional[Tuple[str, int, Optional[str]]]:
    """(socket path, pid, from-name) from the opening tag the prompt starts with, or None."""
    tag = _SENDER_TAG.match(prompt.lstrip())
    if tag is None:
        return None
    attributes = dict(_ATTRIBUTE.findall(tag.group(1)))
    source = attributes.get('from', '')
    if not source.startswith('uds:'):
        return None
    path = source[len('uds:'):]
    match = _SOCKET_FILE.fullmatch(os.path.basename(path))
    if match is None:
        return None
    return path, int(match.group(1)), attributes.get('from-name')
