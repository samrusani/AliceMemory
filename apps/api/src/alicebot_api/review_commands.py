"""The local owner's command-line view of the shared memory review handlers."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping
from typing import cast
from uuid import UUID

from alicebot_api.mcp.review import _vnext_memory_correct, _vnext_memory_review
from alicebot_api.mcp.types import MCPReferenceNotFoundError, MCPRuntimeContext, MCPToolError
from alicebot_api.onramp import resolve_db_path, sqlite_url_for_path
from alicebot_api.vnext_agent_control import ALL_SENSITIVITY


_NOT_WAITING = "No waiting memory with that ID."
_NO_WAITING = "No memories waiting for review."


def _refuse(message: str = _NOT_WAITING) -> int:
    print(message, file=sys.stderr)
    return 1


def _list_line(item: Mapping[str, object]) -> str:
    writer = cast(Mapping[str, str], item["writer"])
    reasons = cast(list[str], item["reasons"])
    deadline = item.get("confirmation_deadline")
    timing = f"  deadline={json.dumps(deadline)}" if deadline else ""
    if item.get("text_withheld") is True:
        preview = f'sensitivity={item["sensitivity"]}  [text withheld]'
    else:
        text = str(item.get("canonical_text") or "")
        preview = json.dumps(text[:96] + ("..." if len(text) > 96 else ""))
    return (
        f'{item["id"]}  {item["kind"]}  {json.dumps(writer["id"])} ({writer["established"]})'
        f'  {json.dumps(", ".join(str(reason) for reason in reasons))}{timing}  {preview}'
    )


def run_review(args: argparse.Namespace) -> int:
    path = resolve_db_path(data_dir=args.data_dir, db=args.db)
    context = MCPRuntimeContext(
        database_url=sqlite_url_for_path(path),
        user_id=args.user_id,
        # Like the other local owner commands, this operates directly on the
        # vault under the OS user's standing, independent of agent keys.
        agent_identity_resolved=True,
    )
    command = args.review_command or "list"
    if command == "list":
        items: list[Mapping[str, object]] = []
        if path.is_file():
            result = _vnext_memory_review(
                context, {"status": "pending_review", "sensitivity_allowed": list(ALL_SENSITIVITY)},
                owner_cli=True, include_confirmations=args.all,
            )
            items = cast(list[Mapping[str, object]], result["items"])
        if args.json:
            print(json.dumps(items, sort_keys=True))
        elif items:
            for item in items:
                print(_list_line(item))
        else:
            print(_NO_WAITING)
        return 0

    try:
        memory_id = str(UUID(args.memory_id))
    except ValueError:
        return _refuse()
    if not path.is_file():
        return _refuse()

    arguments: dict[str, object] = {"review_item_id": memory_id}
    try:
        if command == "show":
            result = _vnext_memory_review(context, arguments, owner_cli=True)
            print(json.dumps(result["review"], sort_keys=True, indent=None if args.json else 2))
            return 0
        if command == "reject" and not args.reason.strip():
            return _refuse("A reason is required to reject a memory.")
        arguments.update(action=command, reason=args.reason)
        result = _vnext_memory_correct(context, arguments, owner_cli=True)
    except MCPReferenceNotFoundError:
        return _refuse()
    except MCPToolError as exc:
        return _refuse(" ".join(str(exc).splitlines()))

    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        verb = "Approved" if command == "approve" else "Rejected"
        print(f"{verb} {memory_id}.")
    return 0
