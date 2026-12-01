"""Shared fixtures for the public rule lookup and local session brief."""

from __future__ import annotations

import json
import sqlite3
from uuid import uuid4

from alicebot_api.session_briefing import SESSION_BRIEF_CHAR_CAP, SESSION_BRIEF_LINE_CAP, brief_char_len
from alicebot_api.vnext_agent_keys import create_agent_key
from tests.support.rule_commit_contract import PAST, seed_state


TASK = "thermometer calibration"
LESSON = {"applies_when": TASK, "what_happened": "The scale drifted.", "do_instead": "Compare the reference."}
RULE = {"rule": "Use the calibration reference.", "reason": "The scale drifted."}
OUT = {"always": 0, "for_task": 0}
STATES = ("active", "superseded", "expired", "rejected", "archived", "private_only", "candidate", "needs_review")


def write(vault, block, *, caller="admin", kind="rule", **fields):
    code, response = vault.call("commit", {kind: block, **fields}, caller)
    assert vault.ok(code) and response["status"] == "committed", (code, response)
    return response["memory"]


def lookup(vault, caller="admin", **arguments):
    code, result = vault.call("alice_lessons", {"task": TASK, **arguments}, caller)
    assert vault.ok(code), (code, result)
    return result


def create_key(vault, name, profile, project):
    with vault.store() as store:
        user_id = vault.vault.user if hasattr(vault, "vault") else vault.harness.user_id
        _, vault.keys[name] = create_agent_key(
            store, user_id=user_id, agent_id=name, permission_profile=profile, project_scope=project,
        )


def ids(entries):
    return [entry["id"] for entry in entries]


def _change_state(vault, row, state):
    if state == "active":
        return
    patch = {"valid_to": PAST} if state == "expired" else {"status": state}
    if state == "needs_review":
        metadata = row["metadata_json"]
        patch["metadata_json"] = {**metadata, "agentic_memory": {
            **metadata["agentic_memory"], "status": "confirmation_required",
            "confirmation": {"status": "pending", "expires_at": "2099-01-01T00:00:00Z"},
        }}
    seed_state(vault, row["id"], **patch)


def check_rule_lesson_twins(vault, state, reader, *, scope, sensitivity, brief=None):
    if reader == "other":
        create_key(vault, "other", "project_scoped_agent", "beta")
    if reader == "named":
        vault.claims = lambda caller: {"agent_id": caller}
    keyed = bool(vault.keys)
    writer = "admin" if keyed else "owner"
    labels = {"project_scope": scope, "sensitivity": sensitivity}
    lesson = write(vault, LESSON, caller=writer, kind="lesson", **labels)
    _change_state(vault, lesson, state)
    before = lookup(vault, reader)
    before_brief = brief(reader) if brief is not None else None
    rule = write(vault, RULE, caller=writer, **labels)
    _change_state(vault, rule, state)
    found = lookup(vault, reader)
    lesson_visible = lesson["id"] in ids(found["lessons"])
    expect = state == "active" and reader != "other" and not (
        reader in {"scoped", "bound-admin"} and not scope or reader == "readonly" and sensitivity == "private"
    )
    assert lesson_visible == expect
    assert (rule["id"] in ids(found.get("rules", []))) == expect
    if not expect:
        assert found == before
    if brief is not None:
        text = brief(reader)
        shown = [line for line in text.splitlines() if line.startswith("**rule**")]
        assert bool(shown) == expect
        if not expect:
            assert text == before_brief
        if expect:
            assert found["rules_left_out"] == OUT
            assert json.loads(shown[0].split(": ", 1)[1]) == f'{RULE["rule"]} Reason: {RULE["reason"]}'


def check_rule_groups(vault):
    always = [write(vault, {**RULE, "rule": f"Reference marker {i:02}."}) for i in range(13)]
    conditional = [
        write(vault, {**RULE, "rule": f"Inspect the calibration dial {i}.", "paths": [f"fixture/dial-{i}.txt"]})
        for i in range(9)
    ]
    match_path = [f"fixture/dial-0.txt"]
    unrelated = write(vault, {
        "rule": "Photograph the tessellation.", "reason": "Identify the fabric pattern.", "applies_when": "Painting",
    })
    result = lookup(vault, paths=match_path, limit=1)
    assert result["count"] == 0 and result["lessons"] == []
    assert ids(result["rules"][:12]) == ids(always[:12])
    assert len(result["rules"]) == 20
    assert result["rules"][12]["id"] == conditional[0]["id"]
    assert set(ids(result["rules"][12:])) <= set(ids(conditional))
    assert unrelated["id"] not in ids(result["rules"])
    assert result["rules_left_out"] == {"always": 1, "for_task": 1}
    task_entry = result["rules"][12]
    assert set(task_entry) == {"id", "rule", "reason", "paths", "writer", "published"}
    assert task_entry["writer"] == {"id": "admin", "established": "verified_by_key"}
    assert task_entry["published"]["how"] == "committed"
    assert lookup(vault, paths=match_path, limit=10)["rules"] == result["rules"]


def check_rule_proof_and_replacement(vault, brief=None):
    previous = write(vault, RULE)
    with vault.store() as store:
        unproven = store.create_memory({
            "memory_key": f"fixture.unproven.{uuid4()}", "memory_type": "procedure",
            "title": "Synthetic unproven rule", "canonical_text": "The synthetic proof is missing.",
            "value": {"rule": RULE}, "status": "active", "domain": "project", "sensitivity": "public",
        }, actor_type="user")
    assert str(unproven["id"]) not in ids(lookup(vault)["rules"])
    assert ids(lookup(vault)["rules"]) == [previous["id"]]
    successor = write(vault, {"rule": "Compare the replacement fixture.", "reason": "It has a new scale.", "replaces": previous["id"]})
    assert ids(lookup(vault)["rules"]) == [successor["id"]]
    if brief is not None:
        assert successor["value"]["rule"]["rule"] in brief("admin")
        assert previous["value"]["rule"]["rule"] not in brief("admin")
    code, response = vault.call("manage", {"action": "expire", "memory_id": successor["id"], "reason": "Fixture removed."})
    assert vault.ok(code), (code, response)
    assert "rules" not in lookup(vault)
    if brief is not None:
        assert "**rule**" not in brief("admin")


def check_many_hidden_rules(vault, brief=None):
    create_key(vault, "reader", "read_only_agent", "alpha")
    first = write(vault, RULE, project_scope=["alpha"], sensitivity="public")
    second = write(vault, {**RULE, "rule": "Compare the synthetic reference."}, project_scope=["alpha"], sensitivity="public")
    before = lookup(vault, "reader")
    before_brief = brief("reader") if brief is not None else None
    extras = [
        write(vault, {**RULE, "rule": f"Check extra reference {number}."}, project_scope=["alpha"], sensitivity="public")
        for number in range(11)
    ]
    with_omission = lookup(vault, "reader")
    assert with_omission["rules_left_out"] == {"always": 1, "for_task": 0}
    brief_with_omission = brief("reader") if brief is not None else None
    if brief_with_omission is not None:
        assert "Always rules left out: 1." in brief_with_omission
    older_ids = []
    for number in range(300):
        memory = write(vault, {
            "rule": f"Synthetic marker {number}.", "reason": "A test value.",
        }, project_scope=["beta"] if number % 2 else ["alpha"], sensitivity="private")
        if number < 150:
            older_ids.append(memory["id"])
    with vault.store() as store:
        # Place half of the published fixtures before the visible pair and half after it.
        if isinstance(store.conn, sqlite3.Connection):
            store.conn.executemany("UPDATE memories SET created_at = ? WHERE id = ?", [(PAST, mid) for mid in older_ids])
        else:
            store.conn.execute("UPDATE memories SET created_at = %s WHERE id = ANY(%s::uuid[])", (PAST, older_ids))
    assert lookup(vault, "reader") == with_omission
    if brief is not None:
        assert brief("reader") == brief_with_omission
    for memory in extras:
        _change_state(vault, memory, "expired")
    answer = lookup(vault, "reader")
    assert answer == before
    assert ids(answer["rules"]) == [first["id"], second["id"]]
    assert answer["rules_left_out"] == OUT
    if brief is not None:
        text = brief("reader")
        assert text == before_brief
        assert "**rule**" in text and "Synthetic marker" not in text
        assert "Always rules left out:" not in text and "Rules may be missing." not in text


def check_brief_size(vault, brief, *, doubled=False, extra=False, reserve=0):
    writer = "synthetic-writer-" + "a" * 103 if doubled else None
    for index in range(13 if extra else 12):
        total = 333 if index < 11 else 337
        letter = chr(ord("A") + index)
        if doubled:
            rule = letter + "🔧" * 164
            reason = "🔍" * (total - len(rule))
        else:
            rule = f"Read fixture {letter}."
            body = "The fixture uses the same calibration reference. "
            reason = ((body * 12)[:total - len(rule) - 1] + ".")
        fields = {"agent_id": writer, "permission_profile": "trusted_local_agent"} if writer else {}
        write(vault, {"rule": rule, "reason": reason}, caller="owner", **fields)
    answer = lookup(vault, "owner")
    entries = answer["rules"]
    assert len(entries) == 12
    assert sum(len(row["rule"]) + len(row["reason"]) for row in entries) == 4_000
    text = brief("owner", reserve=reserve)
    lines = [line for line in text.splitlines() if line.startswith("**rule**")]
    assert brief_char_len(text) <= SESSION_BRIEF_CHAR_CAP - 1 - reserve
    assert all(brief_char_len(line) <= SESSION_BRIEF_LINE_CAP for line in lines)
    assert 0 < len(lines) <= 12
    for line, entry in zip(lines, entries):
        assert json.loads(line.split(": ", 1)[1]) == f'{entry["rule"]} Reason: {entry["reason"]}'
    left = len(entries) - len(lines) + answer["rules_left_out"]["always"]
    assert ("Always rules left out:" in text) == bool(left)
    if left:
        assert f"Always rules left out: {left}." in text
    if not doubled and not reserve:
        assert len(lines) == 12
    elif doubled or reserve:
        assert len(lines) < 12
    return len(lines), left, brief_char_len(text)
