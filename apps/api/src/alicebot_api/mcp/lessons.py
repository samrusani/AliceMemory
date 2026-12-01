"""Published lesson lookup through the recall memory fence."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import fnmatch
from heapq import nlargest
from itertools import groupby, islice
import json
import logging
from pathlib import Path
import sqlite3
from collections.abc import Mapping

from alicebot_api.db import user_read_snapshot_connection
from alicebot_api.credential_floor import RATIONALE_WITHHELD_PLACEHOLDER, carries_credential_material
from alicebot_api.project_view import ProjectView
from alicebot_api.json_bounds import loads_stored
from alicebot_api.recall_framing import memory_writer, with_result_framing
from alicebot_api.vnext_agent_control import ALL_SENSITIVITY, AgentIdentity, PolicyDecision, evaluate_agent_policy, resource_project_scope
from alicebot_api.vnext_derived_labels import is_redacted_row
from alicebot_api.vnext_event_log import append_event
from alicebot_api.vnext_json import json_safe
from alicebot_api.vnext_label_guard import LabelGuard, admit_loaded, label_read_scope, sensitivity_ceiling
from alicebot_api.vnext_lifecycle import default_memory_decision_reason
from alicebot_api.vnext_memory_commit import (
    LessonBlock,
    RuleBlock,
    VNextMemoryCommitValidationError,
    _lesson_block_from_payload,
    _lesson_paths,
    _rule_block_from_payload,
    _utc_now,
)
from alicebot_api.vnext_project_scope import is_global_scope
from alicebot_api.vnext_retrieval import VNextRetrievalService, _parse_timestamp, reciprocal_rank_fusion
from alicebot_api.vnext_source_fence import SourceReadFence
from alicebot_api.vnext_stores.postgres import lessons as postgres_lessons
from alicebot_api.vnext_stores.sqlite import lessons as sqlite_lessons

from .arguments import _parse_int, _parse_required_text
from .policy import _agent_identity_from_arguments, _mcp_agent_policy_preflight
from .runtime import _is_sqlite_backend, _sqlite_path_from_url, _vnext_store_context
from .types import MCPArgumentError, MCPRuntimeContext


logger = logging.getLogger(__name__)
SIMILAR_LESSON_LIMIT = 3
ALWAYS_RULE_LIMIT = 12
TASK_RULE_LIMIT = 8
RULE_GROUP_CHAR_LIMIT = 4_000

LESSON_OUTCOME_WINDOW = timedelta(days=7)
LESSON_OUTCOME_UPDATED_MARGIN = timedelta(hours=1)
LESSON_OUTCOME_DETAIL_LIMIT = 3
LESSON_OUTCOME_APPLIES_WHEN_CHARS = 160
LESSON_OUTCOME_REASON_CHARS = 300
LESSON_OUTCOME_CUT_MARK = "…"

_UNPUBLISHED_DECISIONS = {
    "rejected": {
        ("rejected", "memory_correct_reject"),
        ("rejected", "memory_review_reject"),
        ("rejected", "agentic_memory_confirm_reject"),
        ("rejected", "agentic_memory_confirmation_expired"),
    },
    "private_only": {("edited", "memory_review_private")},
    "superseded": {
        ("archived", "agentic_memory_forget"),
        ("superseded", "agentic_memory_undo"),
        ("superseded", "agentic_memory_consolidation_supersede"),
    },
}


class _RevisionView:
    def __init__(self, store, grouped):
        self.store, self.grouped = store, grouped

    def list_revisions(self, memory_id):
        return self.grouped.get(str(memory_id), [])

    def list_events(self, **kwargs):
        return self.store.list_events(**kwargs)


@dataclass
class _RuleSelection:
    published: list[tuple[Mapping[str, object], RuleBlock, dict[str, object]]] = field(default_factory=list)
    incomplete: bool = False


def _stored_block(row, name):
    value = row.get("value")
    block = value.get(name) if isinstance(value, Mapping) else None
    return block if isinstance(block, Mapping) else None


def _path_matches(paths, entries):
    return any(
        fnmatch.fnmatchcase(path.removeprefix("./"), entry.removeprefix("./")) for path in paths for entry in entries
    )


def _writer_can_publish(row):
    metadata = row.get("metadata_json", row.get("lesson_metadata_raw"))
    if isinstance(metadata, str):
        metadata = loads_stored(metadata)
    agentic = metadata.get("agentic_memory") if isinstance(metadata, Mapping) else None
    identity = agentic.get("agent_identity") if isinstance(agentic, Mapping) else None
    if identity is None:
        return row.get("created_by_agent_id") is None and not (
            isinstance(metadata, Mapping) and metadata.get("agent_id")
        )
    return isinstance(identity, Mapping) and (
        identity.get("permission_profile") == "admin_agent"
        or (isinstance(agentic, Mapping) and agentic.get("keyless_lesson_publishing_standing") is True)
    )


def _publication(row, revisions, *, rules_only=False):
    value = row.get("value")
    block_key = "rule" if rules_only else "lesson"
    lesson = value.get(block_key) if isinstance(value, Mapping) else None
    for revision in revisions:
        published_lesson = revision.get(f"publication_{block_key}")
        if isinstance(published_lesson, str):
            try:
                published_lesson = json.loads(published_lesson)
            except ValueError:
                continue
        if not isinstance(lesson, Mapping) or published_lesson != lesson:
            continue
        action, kind = revision.get("action"), revision.get("revision_type")
        if action == "agentic_memory_commit" and kind == "created" and _writer_can_publish(row):
            how = "committed"
        elif action == "agentic_memory_confirm_confirm" and kind == "promoted" and _writer_can_publish(row):
            how = "confirmed"
        elif (
            action in {"memory_correct_approve", "memory_review_accept", "memory_review_promote"} and kind == "promoted"
        ):
            how = "approved"
        else:
            continue
        actor_type = revision.get("actor_type")
        if actor_type not in {"agent", "user"}:
            continue
        actor = revision.get("actor_id") if actor_type == "agent" else "owner"
        if not actor or not revision.get("created_at"):
            continue
        return {"by": str(actor), "at": json_safe(revision["created_at"]), "how": how}
    return None


def _cut_outcome_note(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit - len(LESSON_OUTCOME_CUT_MARK)] + LESSON_OUTCOME_CUT_MARK


def _outcome_reason(revision: Mapping[str, object]) -> str | None:
    reason = revision.get("reason")
    action = revision.get("action")
    if (
        not isinstance(reason, str) or not reason.strip()
        or reason == default_memory_decision_reason(str(action))
        # Consolidation writes its own per-member reason and takes no reason for this lesson.
        or action == "agentic_memory_consolidation_supersede"
        or reason == RATIONALE_WITHHELD_PLACEHOLDER
        or carries_credential_material(reason)
    ):
        return None
    return _cut_outcome_note(reason, LESSON_OUTCOME_REASON_CHARS)


def _lesson_outcomes(store, *, identity: AgentIdentity, domains, sensitivity, projects) -> dict[str, object] | None:
    now = _utc_now()
    cutoff = now - LESSON_OUTCOME_WINDOW
    updated_since = cutoff - LESSON_OUTCOME_UPDATED_MARGIN
    if isinstance(store.conn, sqlite3.Connection):
        rows = sqlite_lessons.select_lesson_outcome_rows(
            store, writer=identity.agent_id, projects=projects, updated_since=updated_since,
        )
    else:
        rows = postgres_lessons.select_lesson_outcome_rows(store, writer=identity.agent_id, updated_since=updated_since)
    admitted = admit_loaded(
        store, kind="memory", rows=rows, domains=domains, sensitivity_allowed=sensitivity,
        projects=projects, identity=identity,
    )
    visible = [row for row in admitted if not is_redacted_row(row)]
    waiting = sum(row["status"] == "candidate" for row in visible)
    timed = {str(row["id"]): row for row in visible if row["status"] != "candidate"}
    published = 0
    unpublished: list[tuple[datetime, str, str, Mapping[str, object]]] = []
    if timed:
        batch = store.stream_lesson_revisions(list(timed), include_reason=True)
        for memory_id, group in groupby(batch, key=lambda revision: str(revision["memory_id"])):
            row = timed[memory_id]
            revisions = list(group)
            status = row["status"]
            if status == "active":
                publication = _publication(row, revisions)
                at = _parse_timestamp(publication["at"]) if publication else None
                published += int(at is not None and cutoff <= at <= now)
                continue
            actions = _UNPUBLISHED_DECISIONS.get(status, set())
            decision = next(
                (rev for rev in reversed(revisions) if (rev.get("revision_type"), rev.get("action")) in actions),
                None,
            )
            if decision is None:
                continue
            at = _parse_timestamp(decision.get("created_at"))
            applies_when = row["value"]["lesson"].get("applies_when")
            if at is not None and cutoff <= at <= now and isinstance(applies_when, str):
                unpublished.append((at, memory_id, applies_when, decision))
    if not (waiting or published or unpublished):
        return None
    result: dict[str, object] = {
        "waiting": waiting,
        "published_in_last_7_days": published,
        "not_published_in_last_7_days": len(unpublished),
    }
    if unpublished:
        newest = nlargest(LESSON_OUTCOME_DETAIL_LIMIT, unpublished, key=lambda item: (item[0], item[1]))
        result["not_published"] = [
            {
                "id": memory_id,
                "applies_when": _cut_outcome_note(applies_when, LESSON_OUTCOME_APPLIES_WHEN_CHARS),
                "reason": _outcome_reason(decision),
                "at": json_safe(decision["created_at"]),
            }
            for _at, memory_id, applies_when, decision in newest
        ]
    return result


def _publication_batches(rows, size, *, include_rules):
    if size is None:
        yield list(rows)
        return
    groups = (group for _, group in groupby(rows, lambda row: _stored_block(row, "lesson") is not None)) if include_rules else (rows,)
    for group in groups:
        while batch := list(islice(group, size)):
            yield batch


def _select_published_lessons(store, *, domains, sensitivity, projects, limit, order, scan_state=None, rules=None):
    """Select readable published lesson rows in the caller's requested order."""
    from alicebot_api.sqlite_store import SQLiteVNextStore
    from alicebot_api.vnext_stores.postgres.lessons import stream_lesson_memories as stream_postgres_lessons
    from alicebot_api.vnext_stores.sqlite.lessons import stream_lesson_memories

    lazy_metadata = not LabelGuard.for_filters(store, domains, sensitivity, projects).active
    rule_options = {"include_rule_blocks": True} if rules is not None else {}
    if order is None:
        if isinstance(store.conn, sqlite3.Connection):
            rows = stream_lesson_memories(
                store, domains=domains, sensitivity=sensitivity, projects=projects, lazy_metadata=lazy_metadata, **rule_options,
            )
        else:
            rows = stream_postgres_lessons(
                store, domains=domains, sensitivity=sensitivity, projects=projects, lazy_metadata=lazy_metadata, **rule_options,
            )
        batch_size = 64
    else:
        global_option = {"exclude_global_domains": ()} if "~global" in projects and isinstance(store, SQLiteVNextStore) else {}
        rows = iter(store.list_memories(
            status="active", memory_types=("procedure",), domains=domains,
            sensitivity_allowed=sensitivity, projects=projects, include_expired=False,
            lessons_only=True, lesson_projection=True, lesson_lazy_metadata=lazy_metadata,
            **global_option, **rule_options,
        ))
        batch_size = None
    grouped: dict[str, list[dict[str, object]]] = {}
    choices = []
    examined = 0
    rules_examined = 0
    limit_reached = False
    if scan_state is not None:
        scan_state["limit_reached"] = False
    try:
        for batch in _publication_batches(rows, batch_size, include_rules=rules is not None):
            if not batch:
                break
            batch = admit_loaded(
                store, kind="memory", rows=batch, domains=domains, sensitivity_allowed=sensitivity, projects=projects
            )
            rule_index = {}
            if rules is not None:
                lesson_batch = []
                for row in batch:
                    # Preserve the lesson match when a historic row has both blocks.
                    if _stored_block(row, "lesson") is not None:
                        lesson_batch.append(row)
                        continue
                    block = _stored_block(row, "rule")
                    if block is None:
                        continue
                    if order is None and rules_examined >= 256:
                        rules.incomplete = True
                        continue
                    rules_examined += 1
                    rule_index[str(row["id"])] = (row, block)
                batch = lesson_batch
            if order is None:
                remaining = 256 - examined
                if len(batch) > remaining:
                    limit_reached = True
                    if scan_state is not None:
                        scan_state["limit_reached"] = True
                    batch = batch[:remaining]
                examined += len(batch)
                candidates = []
                for row in batch:
                    block = _stored_block(row, "lesson")
                    if block is not None:
                        candidates.append((row, block, False, False, 0.0))
            elif batch or rules is None:
                candidates = order(batch)
            else:
                candidates = []
            indexed = {str(row["id"]): (row, block, matched_path, matched_text, score)
                       for row, block, matched_path, matched_text, score in candidates}
            if rule_index:
                revisions = store.stream_lesson_revisions([*rule_index, *indexed], include_rule_blocks=True)
            elif rules is not None and not indexed and not batch:
                # The extra block filter found no publication to check.
                if batch_size is None or limit_reached:
                    break
                continue
            else:
                revisions = store.stream_lesson_revisions(list(indexed))
            try:
                for mid, group in groupby(revisions, key=lambda rev: str(rev.get("memory_id"))):
                    records = list(group)
                    if rules is not None and mid in rule_index:
                        row, block = rule_index[mid]
                        try:
                            rule = _rule_block_from_payload(block)
                        except VNextMemoryCommitValidationError:
                            continue
                        publication = _publication(row, records, rules_only=True)
                        if publication is not None:
                            grouped[mid] = records
                            rules.published.append((row, rule, publication))
                        continue
                    row, block, matched_path, matched_text, score = indexed[mid]
                    try:
                        lesson = _lesson_block_from_payload(block)
                    except VNextMemoryCommitValidationError:
                        continue
                    publication = _publication(row, records)
                    if publication is not None:
                        grouped[mid] = records
                        choices.append((row, lesson, publication, matched_path, matched_text, score))
                        if len(choices) == limit:
                            break
            finally:
                close = getattr(revisions, "close", None)
                if callable(close):
                    close()
            if len(choices) == limit or batch_size is None or limit_reached:
                break
    finally:
        close = getattr(rows, "close", None)
        if callable(close):
            close()
    return choices, grouped


def _matched_lesson_entries(
    store, *, identity: AgentIdentity | None, decision: PolicyDecision, task: str,
    paths: tuple[str, ...], limit: int, exclude_id: str | None = None,
    rule_entries: list[dict[str, object]] | None = None,
):
    domains = list(decision.effective_domains)
    sensitivity = list(decision.effective_sensitivity_allowed)
    projects = tuple(decision.effective_project_scope)
    fence = SourceReadFence.for_identity(identity)
    match_reason: dict[str, str] = {}

    def order(rows, *, rules_only=False):
        if exclude_id is not None:
            rows = [row for row in rows if str(row["id"]) != exclude_id]
        service = VNextRetrievalService(store)
        amount = max(1, len(rows))
        candidate_ids = frozenset(str(row["id"]) for row in rows)
        fts, fts_source = service._memory_fts_rows(
            query=task,
            domains=domains,
            sensitivity_allowed=sensitivity,
            limit=amount,
            memory_types=("procedure",),
            projects=projects,
            lessons_only=True,
            read_fence=fence,
            lesson_admitted_ids=candidate_ids,
            **({"rules_only": True} if rules_only else {}),
        )
        vector, status = service._memory_vector_rows(
            query=task,
            domains=domains,
            sensitivity_allowed=sensitivity,
            limit=amount,
            memory_types=("procedure",),
            projects=projects,
            lessons_only=True,
            label_refill=fence.entity_read_fenced,
            lesson_admitted_ids=candidate_ids,
        )
        if exclude_id is not None:
            match_reason.update((str(row["id"]), "vector") for row in vector)
            word_reason = "some_words" if fts_source.endswith("_or_fallback") else "all_words"
            match_reason.update((str(row["id"]), word_reason) for row in fts)
        if status == "enabled":
            ranks = {
                str(row.get("id")): score
                for row, score, _ in reciprocal_rank_fusion({"fts": fts, "vector": vector})
            }
        else:
            ranks = {
                str(row.get("id")): float(score) if isinstance(score, (int, float)) else 0.0
                for row in fts
                for score in (row.get("fts_score"),)
            }
        candidates = []
        for row in rows:
            value = row.get("value")
            block = value.get("rule" if rules_only else "lesson") if isinstance(value, Mapping) else None
            if not isinstance(block, Mapping):
                continue
            mid = str(row["id"])
            entries = block.get("paths")
            path_entries = [" ".join(entry.split()) for entry in entries if isinstance(entry, str)] if isinstance(entries, list) else []
            matched_path = _path_matches(paths, path_entries)
            matched_text = mid in ranks
            if matched_path or matched_text:
                candidates.append((row, block, matched_path, matched_text, ranks.get(mid, 0.0)))
        candidates.sort(key=lambda item: str(item[0]["id"]))
        candidates.sort(key=lambda item: str(item[0].get("created_at") or ""), reverse=True)
        candidates.sort(key=lambda item: item[4], reverse=True)
        candidates.sort(key=lambda item: (not item[2], not item[3]))
        return candidates

    selected_rules = _RuleSelection() if rule_entries is not None else None
    choices, grouped = _select_published_lessons(
        store, domains=domains, sensitivity=sensitivity, projects=projects, limit=limit, order=order, rules=selected_rules,
    )
    rule_choices = []
    if selected_rules is not None and selected_rules.published:
        always = [choice for choice in selected_rules.published if not (choice[1].applies_when or choice[1].paths)]
        always.sort(key=lambda choice: (choice[0]["created_at"], str(choice[0]["id"])))
        conditional = {
            str(choice[0]["id"]): choice for choice in selected_rules.published if choice[1].applies_when or choice[1].paths
        }
        matches = order([choice[0] for choice in conditional.values()], rules_only=True) if conditional else []
        rule_choices = always + [conditional[str(row["id"])] for row, *_ in matches]
    full_rows = store.get_memories_by_ids([str(row["id"]) for row, *_ in (*choices, *rule_choices)])
    full_rows = admit_loaded(
        store, kind="memory", rows=full_rows, domains=domains, sensitivity_allowed=sensitivity, projects=projects
    )
    full_by_id = {str(row["id"]): row for row in full_rows}
    view = _RevisionView(store, grouped)
    if rule_entries is not None and rule_choices:
        rule_entries.extend(_rule_records(rule_choices, full_by_id, view, for_brief=False))
    result = [
        {
            "id": str(row["id"]),
            "applies_when": lesson.applies_when,
            "what_happened": lesson.what_happened,
            "do_instead": lesson.do_instead,
            "paths": list(lesson.paths),
            "writer": memory_writer(view, full_by_id[str(row["id"])]),
            "published": publication,
        }
        for row, lesson, publication, _path, _text, _score in choices
        if str(row["id"]) in full_by_id
    ]
    if exclude_id is not None:
        paths_matched = {str(row["id"]) for row, _, _, matched_path, _, _ in choices if matched_path}
        return [
            {
                "id": item["id"],
                "applies_when": _cut_outcome_note(str(item["applies_when"]), LESSON_OUTCOME_APPLIES_WHEN_CHARS),
                "do_instead": _cut_outcome_note(str(item["do_instead"]), LESSON_OUTCOME_REASON_CHARS),
                "writer": item["writer"],
                "published": item["published"],
                "why": ([match_reason[item["id"]]] if item["id"] in match_reason else [])
                + (["paths"] if item["id"] in paths_matched else []),
            }
            for item in result
        ]
    return result


def _rule_records(choices, full_by_id, view, *, for_brief):
    entries = []
    for row, rule, publication in choices:
        identifier = str(row["id"])
        full = full_by_id.get(identifier)
        if full is None:
            continue
        entry = {
            "id": identifier,
            **{name: value for name, value in rule.to_value_record().items() if name != "replaces"},
            "writer": memory_writer(view, full),
            "published": publication,
        }
        if for_brief:
            entry["is_global"] = is_global_scope(resource_project_scope(full))
        entries.append(entry)
    return entries


def select_brief_lessons_and_rules(store, *, domains, sensitivity, projects):
    scan_state: dict[str, bool] = {}
    rules = _RuleSelection()
    choices, grouped = _select_published_lessons(
        store, domains=domains, sensitivity=sensitivity, projects=projects, limit=21, order=None,
        scan_state=scan_state, rules=rules,
    )
    entries = []
    if rules.published:
        full_rows = store.get_memories_by_ids([str(row["id"]) for row, *_ in rules.published])
        full_rows = admit_loaded(
            store, kind="memory", rows=full_rows, domains=domains, sensitivity_allowed=sensitivity, projects=projects,
        )
        full_by_id = {str(row["id"]): row for row in full_rows}
        entries = _rule_records(rules.published, full_by_id, _RevisionView(store, grouped), for_brief=True)
    return len(choices), scan_state["limit_reached"], entries, rules.incomplete


def partition_rule_entries(entries):
    always, conditional = [], []
    for entry in entries:
        (conditional if entry.get("applies_when") or entry.get("paths") else always).append(entry)
    return always, conditional


def cap_rule_entries(entries, limit):
    characters = 0
    for index, entry in enumerate(entries):
        characters += len(entry["rule"]) + len(entry["reason"]) + len(entry.get("applies_when", ""))
        if index >= limit or characters > RULE_GROUP_CHAR_LIMIT:
            return entries[:index], len(entries) - index
    return entries, 0


@contextmanager
def _lesson_read_snapshot(context: MCPRuntimeContext):
    # One consistent view of the candidates and their label inputs. The
    # caller's original transaction has ended before this snapshot opens.
    from alicebot_api.sqlite_store import SQLiteVNextStore, _dict_row_factory
    from alicebot_api.vnext_store import PostgresVNextStore

    with ExitStack() as stack:
        store: SQLiteVNextStore | PostgresVNextStore
        if _is_sqlite_backend(context):
            path = Path(_sqlite_path_from_url(context.database_url)).resolve()
            conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
            stack.callback(conn.close)
            conn.row_factory = _dict_row_factory
            conn.execute("BEGIN")
            store = SQLiteVNextStore(conn, context.user_id)
        else:
            connection = stack.enter_context(user_read_snapshot_connection(context.database_url, context.user_id))
            store = PostgresVNextStore(connection)
        with label_read_scope(store):
            yield store


def _lesson_read_sensitivity(identity: AgentIdentity | None) -> tuple[str, ...]:
    return sensitivity_ceiling(identity) or ALL_SENSITIVITY


def _similar_for_lesson(context: MCPRuntimeContext, identity: AgentIdentity | None, lesson: LessonBlock, memory_id: str):
    try:
        # The same unscoped recall decision as the public lookup, evaluated
        # without recording an identity or policy event for this extra read.
        decision = evaluate_agent_policy(
            identity=identity, action="memory.recall",
            sensitivity_allowed=_lesson_read_sensitivity(identity),
        )
        if decision.decision == "blocked":
            return []
        with _lesson_read_snapshot(context) as store:
            return _matched_lesson_entries(
                store, identity=identity, decision=decision, task=lesson.applies_when,
                paths=lesson.paths, limit=SIMILAR_LESSON_LIMIT, exclude_id=memory_id,
            )
    except Exception:
        logger.warning("Could not find similar published lessons")
        return None


def _handle_alice_lessons(context: MCPRuntimeContext, arguments: Mapping[str, object]):
    task = _parse_required_text(arguments, "task")
    if len(task) > 1000:
        raise MCPArgumentError("task must be at most 1000 characters")
    try:
        paths = _lesson_paths(arguments.get("paths"))
    except VNextMemoryCommitValidationError as exc:
        raise MCPArgumentError(str(exc)) from None
    limit = _parse_int(arguments, key="limit", default=5, minimum=1, maximum=10)
    identity = _agent_identity_from_arguments(context, arguments)
    decision = _mcp_agent_policy_preflight(
        context,
        arguments,
        action="memory.recall",
        project_view=ProjectView.unscoped(),
        sensitivity_allowed=_lesson_read_sensitivity(identity),
    )
    with _vnext_store_context(context) as store:
        lock = getattr(store, "lock_label_writes", None)
        if callable(lock):
            lock()
        rules: list[dict[str, object]] = []
        result = _matched_lesson_entries(
            store, identity=identity, decision=decision, task=task, paths=paths, limit=limit, rule_entries=rules,
        )
        response: dict[str, object] = {"count": len(result), "lessons": result}
        if rules:
            always, conditional = partition_rule_entries(rules)
            always, always_out = cap_rule_entries(always, ALWAYS_RULE_LIMIT)
            conditional, conditional_out = cap_rule_entries(conditional, TASK_RULE_LIMIT)
            response.update(rules=always + conditional, rules_left_out={"always": always_out, "for_task": conditional_out})
        if identity is not None and identity.auth == "agent_api_key":
            yours = _lesson_outcomes(
                store, identity=identity, domains=decision.effective_domains,
                sensitivity=decision.effective_sensitivity_allowed, projects=decision.effective_project_scope,
            )
            if yours is not None:
                response["yours"] = yours
        append_event(
            store,
            event_type="agent.lessons_requested",
            actor_type="agent" if identity is not None else "user",
            actor_id=identity.agent_id if identity is not None else None,
            payload={"returned": len(result), "limit": limit, "paths_given": len(paths)},
        )
    return with_result_framing(response)
