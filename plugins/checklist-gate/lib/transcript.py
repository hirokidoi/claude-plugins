"""Read the assistant's text from a conversation record (jsonl)."""

import json
from typing import List, Optional


def _origin_kind(container: dict) -> Optional[str]:
    origin = container.get('origin')
    return origin.get('kind') if isinstance(origin, dict) else None


def _assistant_texts(row: dict) -> Optional[List[str]]:
    """The text blocks of an assistant row; None when the row has no readable message."""
    message = row.get('message')
    content = message.get('content') if isinstance(message, dict) else None
    if isinstance(content, str):
        return [content]
    if not isinstance(content, list):
        return None
    texts = []
    for block in content:
        if not isinstance(block, dict):
            return None
        if block.get('type') == 'text' and isinstance(block.get('text'), str):
            texts.append(block['text'])
    return texts


def text_since_previous_human_prompt(path: str, prompt_uuid: str) -> Optional[str]:
    """The assistant text between the user's previous own prompt and the prompt prompt_uuid.

    Internal format: anything unexpected gives None."""
    collected: List[str] = []
    try:
        with open(path, encoding='utf-8') as f:
            for line in f:
                if not line.strip():
                    continue
                row = json.loads(line)
                if not isinstance(row, dict):
                    return None
                if row.get('isSidechain') is True:
                    continue
                kind = row.get('type')
                if kind == 'assistant':
                    texts = _assistant_texts(row)
                    if texts is None:
                        return None
                    collected.extend(texts)
                elif kind == 'user' and _origin_kind(row) == 'human':
                    if row.get('promptId') == prompt_uuid:
                        return '\n'.join(collected)
                    collected = []
                elif kind == 'attachment':
                    attachment = row.get('attachment')
                    if not isinstance(attachment, dict):
                        return None
                    if (
                        attachment.get('type') == 'queued_command'
                        and _origin_kind(attachment) == 'human'
                    ):
                        collected = []
    except (OSError, ValueError):
        return None
    return None
