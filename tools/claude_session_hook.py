#!/usr/bin/env python3
"""
Claude Code Stop hook for sending session events to the memory system.

Finds the current turn (from last user message) and uploads those events.
Server deduplicates by event UUID.

Usage:
    Configure in ~/.claude/settings.json:

    {
      "hooks": {
        "Stop": [
          {
            "hooks": [{"type": "command", "command": "python /path/to/claude_session_hook.py"}]
          }
        ]
      }
    }

Environment variables:
    MEMORY_API_URL: Base URL
    MEMORY_API_TOKEN: Bearer token for authentication
"""

import json
import os
import socket
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen

API_URL = os.environ.get("MEMORY_API_URL", "")
API_TOKEN = os.environ.get("MEMORY_API_TOKEN", "")


def send_batch(session_id, cwd, events):
    """Send events to the batch ingest API."""
    endpoint = f"{API_URL.rstrip('/')}/sessions/ingest/batch"

    payload = {
        "session_id": session_id,
        "cwd": cwd,
        "source": socket.gethostname(),
        "events": events,
    }

    request = Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {API_TOKEN}",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    with urlopen(request, timeout=30) as response:
        return json.load(response)


def normalize_event(raw):
    """Normalize a transcript event, whose keys Claude Code writes in camelCase, for the API."""
    message = raw.get("message")
    if isinstance(message, str):
        message = {"text": message}

    return {
        "uuid": raw["uuid"],
        "parent_uuid": raw.get("parentUuid"),
        "timestamp": raw.get("timestamp", datetime.now(timezone.utc).isoformat()),
        "type": raw.get("type", "unknown"),
        "user_type": raw.get("userType"),
        "message": message,
        "is_meta": raw.get("isMeta", False),
        "is_sidechain": raw.get("isSidechain", False),
        "cwd": raw.get("cwd"),
        "session_id": raw.get("sessionId"),
        "version": raw.get("version"),
        "git_branch": raw.get("gitBranch"),
    }


def is_real_user_message(event):
    """Check if event is a real user message (not a tool_result)."""
    # Meta events (caveats, skill bodies) are injected, not typed.
    if event.get("type") != "user" or event.get("isMeta"):
        return False

    message = event.get("message", {})
    content = message.get("content", [])

    # tool_result events have content like [{"type": "tool_result", ...}]
    if isinstance(content, list) and content:
        first_block = content[0] if content else {}
        if isinstance(first_block, dict) and first_block.get("type") == "tool_result":
            return False

    return True


def find_current_turn(events):
    """Find events from the last real user message onwards (the current turn).

    Skips tool_result messages which also have type="user" but are part of
    the tool execution flow, not a new user turn.
    """
    last_user_idx = -1
    for i in range(len(events) - 1, -1, -1):
        if is_real_user_message(events[i]):
            last_user_idx = i
            break

    if last_user_idx == -1:
        return events

    return events[last_user_idx:]


def upload_current_turn(session_id, cwd, transcript_path):
    """Read transcript and upload the current turn."""
    if not API_URL or not API_TOKEN:
        return

    transcript = Path(transcript_path).expanduser()
    if not transcript.exists():
        return

    # Parse all events
    events = []
    for line in transcript.read_text().strip().split("\n"):
        if line.strip():
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue

    if not events:
        return

    # Get current turn and normalize
    current_turn = find_current_turn(events)
    # The server dedupes on uuid; bookkeeping lines (summaries) have none.
    normalized = [normalize_event(e) for e in current_turn if e.get("uuid")]

    # Send as batch. This is fire-and-forget telemetry: a network timeout,
    # connection error, or malformed response must never break the session.
    try:
        send_batch(session_id, cwd, normalized)
    except Exception as exc:
        # Non-fatal, but log to stderr so a send_batch bug (TypeError from a
        # refactor, AttributeError, etc.) is diagnosable rather than silently
        # eaten. KeyboardInterrupt/SystemExit derive from BaseException and
        # still propagate, so the session can always be interrupted.
        print(f"claude_session_hook: telemetry send failed: {exc}", file=sys.stderr)


def main():
    try:
        hook_input = json.load(sys.stdin)
    except json.JSONDecodeError:
        sys.exit(0)

    session_id = hook_input.get("session_id")
    transcript_path = hook_input.get("transcript_path")
    cwd = hook_input.get("cwd", "")

    if session_id and transcript_path:
        upload_current_turn(session_id, cwd, transcript_path)

    sys.exit(0)


if __name__ == "__main__":
    main()
