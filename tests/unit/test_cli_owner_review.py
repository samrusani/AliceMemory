"""The local owner command uses the existing queue, decisions and caller fences."""

from __future__ import annotations

from collections import Counter
import json
import re
import sqlite3
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from alicebot_api.mcp.registry import call_mcp_tool
from alicebot_api.mcp.types import MCPNotPermittedError, MCPReferenceNotFoundError, MCPRuntimeContext
from alicebot_api.onramp import bootstrap_database, main, sqlite_url_for_path
from alicebot_api.session_briefing import SESSION_BRIEF_CHAR_CAP, SESSION_BRIEF_FRAME, brief_char_len
from alicebot_api.sqlite_store import SQLiteVNextStore, sqlite_user_connection
from alicebot_api.vnext_agent_control import ALL_SENSITIVITY, PERMISSION_PROFILES
from alicebot_api.vnext_agent_keys import create_agent_key
from alicebot_api.vnext_derived_labels import with_derived_from


USER_ID = UUID("00000000-0000-4000-8000-000000000001")
OWNER_RECEIPT = "Waiting for owner review. The owner can approve or reject it using `alice-memory review`."
LESSON = {
    "applies_when": "checking a synthetic sensor calibration",
    "what_happened": "The calibration reference drifted.",
    "do_instead": "Compare it with the reference block first.",
}
FACT = {"title": "Calibration reference", "canonical_text": "A synthetic calibration reference drifted by one unit."}
PROJECT = {"domain": "project", "project_scope": ["alpha"], "sensitivity": "internal"}


class ReviewVault:
    def __init__(self, path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.path = path
        self.patch = monkeypatch
        self.context = MCPRuntimeContext(sqlite_url_for_path(path), USER_ID)

    def key(self, name: str, profile: str = "trusted_local_agent", project: str | None = None) -> str:
        with sqlite_user_connection(self.path, USER_ID) as connection:
            _, key = create_agent_key(
                SQLiteVNextStore(connection, USER_ID), user_id=USER_ID, agent_id=name,
                permission_profile=profile, project_scope=project,
            )
        return key

    def call(self, name: str, arguments: dict, key: str | None = None) -> dict:
        with self.patch.context() as patch:
            if key is None:
                patch.delenv("ALICE_AGENT_API_KEY", raising=False)
            else:
                patch.setenv("ALICE_AGENT_API_KEY", key)
            return call_mcp_tool(self.context, name=name, arguments=arguments)

    def cli(self, *args: str) -> int:
        return main([*args, "--db", str(self.path), "--user-id", str(USER_ID)])

    def copy(self, name: str) -> ReviewVault:
        output = ReviewVault(self.path.with_name(name), self.patch)
        with sqlite3.connect(self.path) as original, sqlite3.connect(output.path) as copy:
            original.backup(copy)
        return output


@pytest.fixture
def vault(tmp_path, monkeypatch):
    monkeypatch.setenv("ALICE_PROJECT_DIR", str(tmp_path))
    monkeypatch.setenv("ALICE_MCP_FULL_TOOLS", "1")
    for name in ("ALICE_AGENT_API_KEY", "ALICE_EMBEDDINGS_BASE_URL", "ALICE_EMBEDDINGS_MODEL", "ALICE_MEMORY_PERSONA"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "memory.db"
    bootstrap_database(path, user_id=USER_ID, user_email="synthetic@example.invalid")
    return ReviewVault(path, monkeypatch)


CASES = [
    ("tool-fact", {**FACT, "source_type": "tool_output"}, True, True),
    ("tool-lesson", {"lesson": LESSON, "source_type": "tool_output"}, True, True),
    ("web", {**FACT, "source_type": "web_page"}, True, True),
    ("low", {**FACT, "confidence": 0.4}, True, True),
    ("proposal", {"lesson": LESSON}, True, True),
    ("confirmation", {**FACT, "confidence": 0.7}, False, False),
    ("observation-fact", {**FACT, "source_type": "agent_observation"}, False, True),
    ("observation-lesson", {"lesson": LESSON, "source_type": "agent_observation"}, False, True),
    ("ordinary-lesson", {"lesson": LESSON}, False, True),
]


def _snapshot(path: Path) -> dict[str, list[dict]]:
    database = sqlite3.connect(path)
    database.row_factory = sqlite3.Row
    try:
        tables = [row[0] for row in database.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")]
        return {
            name: [dict(row) for row in database.execute('SELECT * FROM "' + name.replace('"', '""') + '"')]
            for name in tables
        }
    finally:
        database.close()


def _new_rows(before: list[dict], after: list[dict]) -> list[dict]:
    prior = Counter(repr(row) for row in before)
    new = []
    for row in after:
        token = repr(row)
        if prior[token]:
            prior[token] -= 1
        else:
            new.append(row)
    return new


def _delta(before: dict, after: dict) -> dict:
    assert before.keys() == after.keys()
    return {
        name: (_new_rows(after[name], rows), _new_rows(rows, after[name]))
        for name, rows in before.items() if rows != after[name]
    }


_TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)")
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def _normalise(row: dict) -> str:
    fields = dict(row)
    for name, value in row.items():
        if name.endswith("_json") and isinstance(value, str):
            fields[name] = json.loads(value)
    # Event integrity digests cover the marker, ids and times we normalise.
    fields.pop("integrity_hash", None)
    payload = json.dumps(fields, default=str, sort_keys=True)
    return _UUID.sub("<id>", _TIMESTAMP.sub("<time>", payload))


def _clear_marker(delta: dict) -> int:
    removed = 0
    for table, column in (("memory_revisions", "metadata_json"), ("event_log", "payload_json")):
        for row in delta.get(table, ([], []))[1]:
            fields = json.loads(row[column])
            if fields.pop("decision_channel", None) == "cli":
                row[column] = json.dumps(fields, sort_keys=True, separators=(",", ":"))
                removed += 1
    return removed


def _same_delta(ours: dict, tool: dict) -> None:
    assert ours.keys() == tool.keys()
    for name, sides in ours.items():
        for got, expected in zip(sides, tool[name], strict=True):
            assert Counter(map(_normalise, got)) == Counter(map(_normalise, expected)), name


@pytest.mark.parametrize(("case", "payload", "listed_keyless", "listed_keyed"), CASES, ids=[row[0] for row in CASES])
@pytest.mark.parametrize("keyed", [False, True])
@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_review_forms_and_decision_match_the_tool(
    vault, capsys, monkeypatch, case, payload, listed_keyless, listed_keyed, keyed, decision,
):
    """Guard edit: send a fixed reason from the command instead of the supplied reason."""

    has_lesson = "lesson" in payload
    profile = "memory_proposal_agent" if case == "proposal" else "trusted_local_agent"
    author = vault.key("draft-writer", profile) if keyed else None
    args = {**PROJECT, "confidence": 0.96, **payload}
    if not keyed:
        args.update(agent_id="draft-writer", permission_profile=profile)
    write = vault.call("alice_memory_commit", args, author)
    memory_id = write["memory"]["id"]
    waiting = write["memory"]["status"] in {"candidate", "needs_review"}
    listed = listed_keyed if keyed else listed_keyless

    if keyed:
        reader = vault.key("reader")
        admin = vault.key("admin", "admin_agent")
        with pytest.raises(MCPNotPermittedError):
            vault.call("alice_memory_review", {"status": "pending_review"})
        with pytest.raises(MCPNotPermittedError):
            vault.call("alice_memory_correct", {"review_item_id": memory_id, "action": decision})
        if waiting:
            error = MCPReferenceNotFoundError if has_lesson else MCPNotPermittedError
            with pytest.raises(error):
                vault.call("alice_memory_correct", {"review_item_id": memory_id, "action": decision}, reader)
            # An ambient agent key is never used to authenticate the owner CLI.
            monkeypatch.setenv("ALICE_AGENT_API_KEY", reader)
    else:
        admin = None
    tool_list = vault.call("alice_memory_review", {"status": "pending_review"}, admin)["items"]
    assert [row["id"] for row in tool_list] == ([memory_id] if listed else [])
    assert vault.cli("review", "list", "--json") == 0
    rows = json.loads(capsys.readouterr().out)
    assert [{k: row[k] for k in item} for row, item in zip(rows, tool_list, strict=True)] == tool_list

    assert vault.cli("review", "list", "--json", "--all") == 0
    all_rows = json.loads(capsys.readouterr().out)
    assert [item["id"] for item in all_rows] == ([memory_id] if waiting else [])
    if not waiting:
        assert vault.cli("review", "show", memory_id) == 1
        assert capsys.readouterr().err == "No waiting memory with that ID.\n"
        return
    item = all_rows[0]
    assert item["kind"] == ("lesson" if has_lesson else "fact")
    assert item["writer"] == {
        "id": "draft-writer", "established": "verified_by_key" if keyed else "declared_on_keyless_install",
    }
    assert item["reasons"]
    if case == "confirmation":
        assert item["confirmation_deadline"] == write["confirmation"]["expires_at"]
    assert vault.cli("review", "show", memory_id, "--json") == 0
    memory = json.loads(capsys.readouterr().out)["memory"]
    assert memory["canonical_text"] == item["canonical_text"]
    assert memory["writer"] == item["writer"]

    other = vault.copy("via-tool.db")
    before = _snapshot(vault.path)
    reason = "The calibration evidence was checked."
    assert vault.cli("review", decision, memory_id, "--reason", reason, "--json") == 0
    actual = json.loads(capsys.readouterr().out)
    # A resolved, identity-free local owner context is also the control on a
    # keyed vault, where the public tool correctly refuses an unnamed caller.
    if keyed:
        other.context = MCPRuntimeContext(
            other.context.database_url, USER_ID, agent_identity_resolved=True,
        )
        from alicebot_api.mcp.review import _vnext_memory_correct
        tool_answer = _vnext_memory_correct(other.context, {
            "review_item_id": memory_id, "action": decision, "reason": reason,
        })
    else:
        tool_answer = other.call("alice_memory_correct", {
            "review_item_id": memory_id, "action": decision, "reason": reason,
        })
    assert actual["memory"]["status"] == tool_answer["memory"]["status"] == (
        "active" if decision == "approve" else "rejected"
    )
    cli_delta = _delta(before, _snapshot(vault.path))
    tool_delta = _delta(before, _snapshot(other.path))
    assert _clear_marker(cli_delta) == 2
    _same_delta(cli_delta, tool_delta)
    revisions = cli_delta["memory_revisions"][1]
    assert any(row["actor_type"] == "user" and row["actor_id"] is None and row["reason"] == reason
               for row in revisions)

    if has_lesson:
        found = vault.call("alice_lessons", {"task": LESSON["applies_when"]}, admin)["lessons"]
        assert any(str(lesson["id"]) == memory_id for lesson in found) == (decision == "approve")


def test_unknown_active_and_decided_ids_have_one_refusal_and_no_writes(vault, capsys):
    """Guard edit: change the shared refusal sentence for a missing or non-waiting row."""

    active = vault.call("alice_memory_commit", FACT)["memory"]["id"]
    candidate = vault.call("alice_memory_commit", {**FACT, "source_type": "web_page"})["memory"]["id"]
    assert vault.cli("review", "reject", candidate, "--reason", "Evidence did not support the draft.") == 0
    assert capsys.readouterr().out == f"Rejected {candidate}.\n"
    before = _snapshot(vault.path)
    for memory_id in (str(uuid4()), active, candidate):
        for command in ("show", "approve", "reject"):
            reason_args = ["--reason", "Reviewed."] if command == "reject" else []
            assert vault.cli("review", command, memory_id, *reason_args) == 1
            assert capsys.readouterr() == ("", "No waiting memory with that ID.\n")
            assert _snapshot(vault.path) == before


def test_review_brief_counts_only_the_default_queue_and_stays_within_the_cap(vault, capsys, monkeypatch):
    """Guard edit: omit the waiting line when rendering the brief."""

    assert vault.cli("brief") == 0
    assert "Waiting for owner review" not in capsys.readouterr().out
    writer = vault.key("writer")
    reader = vault.key("reader", "project_scoped_agent", "alpha")
    matching_admin = vault.key("matching-admin", "admin_agent", "alpha")
    other_admin = vault.key("other-admin", "admin_agent", "beta")
    admin = vault.key("admin", "admin_agent")
    vault.call("alice_memory_commit", {**FACT, **PROJECT, "source_type": "tool_output"}, writer)
    vault.call("alice_memory_commit", {**PROJECT, "lesson": LESSON}, writer)
    vault.call("alice_memory_commit", {**FACT, **PROJECT, "confidence": 0.7}, writer)
    assert vault.cli("brief") == 0
    assert capsys.readouterr().out == ""
    for key, count in ((reader, 1), (matching_admin, 2), (other_admin, 0), (admin, 2)):
        assert vault.call("alice_memory_review", {"status": "pending_review"}, key)["count"] == count
        monkeypatch.setenv("ALICE_AGENT_API_KEY", key)
        assert vault.cli("brief") == 0
        output = capsys.readouterr().out
        assert ("Waiting for owner review" in output) == bool(count)
        if count:
            assert f"Waiting for owner review: {count}. The owner can run `alice-memory review`." in output
        assert "calibration reference drifted" not in output
        assert "reference block first" not in output

    # Fill exactly 9,500 units including the final newline and the review line.
    notice = "Waiting for owner review: 2. The owner can run `alice-memory review`."
    base = brief_char_len(f"{SESSION_BRIEF_FRAME}\n{notice}\n")
    fact_overhead = brief_char_len('**fact**: ""\n')
    long_text_size = 1440
    remainder = 9500 - base - 6 * (fact_overhead + long_text_size) - fact_overhead
    for number, size in enumerate([long_text_size, remainder, *([long_text_size] * 6)]):
        prefix = f"Calibration note {number} "
        text = prefix + "x" * (size - len(prefix))
        vault.call("alice_memory_commit", {**PROJECT, "title": f"Long note {number}", "canonical_text": text}, admin)
    assert vault.cli("brief") == 0
    output = capsys.readouterr().out
    assert output.count("**fact**: ") == 7
    assert notice in output
    assert brief_char_len(output) == SESSION_BRIEF_CHAR_CAP == 9500


@pytest.mark.parametrize("mode", ["full", "compact"])
@pytest.mark.parametrize(("name", "kind"), [
    ("alice_memory_commit", "fact"), ("alice_memory_commit", "lesson"), ("alice_vnext_commit_memory", "fact"),
])
def test_waiting_receipt_names_local_owner_review_on_each_sqlite_commit_name(vault, monkeypatch, mode, name, kind):
    """Guard edit: change the SQLite review location in the waiting receipt."""

    monkeypatch.setenv("ALICE_MCP_COMMIT_RESULT", mode)
    monkeypatch.setenv("ALICE_LEGACY_SURFACES", "1")
    monkeypatch.setenv("ALICE_MCP_LEGACY_TOOLS", "1")
    body = FACT if kind == "fact" else {"lesson": LESSON}
    args = {**body, "source_type": "web_page", "idempotency_key": "commit-waiting"}
    for replay in (False, True):
        answer = vault.call(name, args)
        assert answer["status"] == "review_required"
        assert answer["receipt"] == OWNER_RECEIPT
        assert answer.get("idempotent_replay", False) is replay


def test_bare_review_listing_prints_writer_reason_and_text(vault, capsys):
    """Guard edit: omit the preview from the plain list line."""

    answer = vault.call("alice_memory_commit", {**FACT, "source_type": "tool_output"})
    assert vault.cli("review") == 0
    line = capsys.readouterr().out
    assert line.splitlines() == [line.rstrip("\n")]
    assert all(fragment in line for fragment in (
        answer["memory"]["id"], "fact", '"owner" (declared_on_keyless_install)',
        "non_direct_source_requires_review", FACT["canonical_text"],
    ))


def test_owner_list_includes_all_levels_with_restricted_previews(vault, capsys):
    """Guard edit: ask for only internal rows from the owner list."""

    restricted = {"confidential", "regulated", "sacred"}
    candidates: dict[str, dict] = {}
    confirmations: dict[str, dict] = {}
    for level in ALL_SENSITIVITY:
        for waiting_confirmation in (False, True):
            kind = "lesson" if level in restricted and not waiting_confirmation else "fact"
            label = f"{level}-{'confirmation' if waiting_confirmation else 'candidate'}"
            title = f"Synthetic title {label}"
            body = (
                {"lesson": {**{field: f"Synthetic {field} {label}" for field in LESSON}, "paths": [f"notes/{label}.md"]}}
                if kind == "lesson" else {"canonical_text": f"Synthetic fact text {label}"}
            )
            args = {"title": title, "sensitivity": level, **body}
            if waiting_confirmation:
                args["confidence"] = 0.7
                result = vault.call("alice_memory_commit", args)
                assert result["status"] == "confirmation_required"
                destination = confirmations
            else:
                result = vault.call("alice_memory_commit", {**args, "source_type": "web_page"})
                assert result["status"] == "review_required"
                destination = candidates
            destination[result["memory"]["id"]] = {"level": level, "kind": kind, "record": result}

    default_ids = {identifier for identifier, row in candidates.items() if row["level"] not in restricted}
    tool_items = vault.call("alice_memory_review", {"status": "pending_review"})["items"]
    assert {item["id"] for item in tool_items} == default_ids

    for args, expected in (((), candidates), (("list",), candidates), (("list", "--all"), candidates | confirmations)):
        assert vault.cli("review", *args) == 0
        plain = capsys.readouterr().out
        assert vault.cli("review", *args, "--json") == 0
        raw_json = capsys.readouterr().out
        parsed = json.loads(raw_json)
        assert [line.split()[0] for line in plain.splitlines()] == [item["id"] for item in parsed]
        assert {item["id"] for item in parsed} == expected.keys()
        lines = dict(zip((item["id"] for item in parsed), plain.splitlines(), strict=True))
        if "--all" not in args:
            visible = [item for item in parsed if item["id"] in default_ids]
            assert [{k: row[k] for k in tool} for row, tool in zip(visible, tool_items, strict=True)] == tool_items
        for item in parsed:
            details = expected[item["id"]]
            level = details["level"]
            if level not in restricted:
                continue
            result = details["record"]
            memory = result["memory"]
            expected_item = {
                "id": memory["id"], "writer": {"id": "owner", "established": "declared_on_keyless_install"},
                "sensitivity": level, "kind": details["kind"], "text_withheld": True,
                "reasons": result["policy_decision"]["reasons"],
            }
            if item["id"] in confirmations:
                expected_item["confirmation_deadline"] = result["confirmation"]["expires_at"]
            assert item == expected_item
            line = lines[item["id"]]
            assert all(value in line for value in (details["kind"], '"owner"', *item["reasons"], f"sensitivity={level}", "[text withheld]"))
            if item["id"] in confirmations:
                assert item["confirmation_deadline"] in line
            lesson = result.get("lesson", {})
            for secret in (memory["title"], memory["canonical_text"], *lesson.values(), *lesson.get("paths", [])):
                if isinstance(secret, str) and secret:
                    assert secret not in plain
                    assert json.dumps(secret)[1:-1] not in raw_json
            assert vault.cli("review", "show", item["id"], "--json") == 0
            shown = json.loads(capsys.readouterr().out)["memory"]
            assert [json.loads(shown[field]) for field in ("title", "canonical_text")] == [
                memory["title"], memory["canonical_text"],
            ]
            if details["kind"] == "lesson":
                assert shown["value"]["lesson"] == memory["value"]["lesson"]


def test_review_brief_counts_all_matching_default_rows(vault, capsys, monkeypatch):
    """Guard edit: cap the review count at the queue tool's page size."""

    for level in ("confidential", "regulated", "sacred"):
        result = vault.call("alice_memory_commit", {**FACT, **PROJECT, "sensitivity": level, "source_type": "web_page"})
        assert result["status"] == "review_required"
    assert vault.cli("brief") == 0
    assert "Waiting for owner review" not in capsys.readouterr().out

    for number in range(28):
        result = vault.call("alice_memory_commit", {
            **FACT, **PROJECT, "title": f"Calibration note {number}", "source_type": "web_page",
            "project_scope": ["alpha" if number < 23 else "beta"],
        })
        assert result["status"] == "review_required"
    assert vault.call("alice_memory_review", {"status": "pending_review"})["count"] == 20
    assert vault.cli("brief") == 0
    assert "Waiting for owner review: 28. The owner can run `alice-memory review`." in capsys.readouterr().out

    for profile in PERMISSION_PROFILES:
        key = vault.key(f"alpha-{profile}", profile, "alpha")
        monkeypatch.setenv("ALICE_AGENT_API_KEY", key)
        assert vault.call("alice_memory_review", {"status": "pending_review"}, key)["count"] == 20
        assert vault.call("alice_memory_review", {"status": "pending_review", "limit": 50}, key)["count"] == 23
        assert vault.cli("brief") == 0
        assert "Waiting for owner review: 23. The owner can run `alice-memory review`." in capsys.readouterr().out


def test_owner_list_reports_the_effective_level_of_a_withheld_derived_row(vault, capsys):
    """Guard edit: label a withheld derived row with its stored level."""

    with sqlite_user_connection(vault.path, USER_ID) as connection:
        store = SQLiteVNextStore(connection, USER_ID)
        source = store.create_source({"source_type": "note", "content_hash": "fixture-note", "sensitivity": "confidential"})
        row = store.create_memory({
            **FACT, "memory_key": "synthetic-copy", "sensitivity": "public", "status": "candidate",
            "metadata_json": with_derived_from({}, {"sources": [source]}),
        })
        # Simulate a stored label from before the source's current label was enforced on writes.
        connection.execute("UPDATE memories SET sensitivity = ? WHERE id = ?", ("public", str(row["id"])))
    assert vault.call("alice_memory_review", {"status": "pending_review"})["items"] == []
    assert vault.cli("review", "--json") == 0
    output = capsys.readouterr().out
    assert FACT["canonical_text"] not in output
    assert FACT["title"] not in output
    item, = json.loads(output)
    assert item["id"] == str(row["id"])
    assert item["text_withheld"] is True
    assert item["sensitivity"] == "confidential"
