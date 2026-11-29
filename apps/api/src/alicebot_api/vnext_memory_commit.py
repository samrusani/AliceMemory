from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import wraps
from hashlib import sha256
import json
import logging
import re
import unicodedata
from typing import Any, Callable, Literal, Mapping, TypeVar, cast
from uuid import UUID, uuid4

from alicebot_api.json_bounds import JsonShapeError, refuse_unstorable_json
from alicebot_api.vnext_agent_control import (
    VNEXT_DOMAINS,
    AgentIdentity,
    AgentPolicyBlockedError,
    PolicyDecision,
    agent_metadata,
    append_policy_events,
    evaluate_agent_policy,
    resource_project_scope,
)

# Currency chains (stored currency): an approved supersession stamps the
# retired row's valid_to with the replacement's event time — see the marked
# block in _transition_memory.
from alicebot_api.vnext_currency import supersession_event_time
from alicebot_api.vnext_embeddings import DeferredMemoryEmbedding, attach_memory_embedding
from alicebot_api.vnext_entities import (
    ENTITY_MENTION_EDGE_TYPE,
    PERSON_ABOUT_EDGE_TYPE,
    EntityLinkingService,
    derive_person_name_from_title,
    store_supports_entity_linking,
)
from alicebot_api.vnext_event_log import append_event
from alicebot_api.vnext_fact_keys import attach_memory_fact_keys
from alicebot_api.vnext_json import json_safe
from alicebot_api.vnext_lifecycle import (
    CONFIRM_ACCEPT,
    CONFIRM_EXPIRE,
    CONFIRM_REJECT,
    CORRECT,
    EXPIRE,
    FORGET,
    LIVE_STATUSES as _LIFECYCLE_LIVE_STATUSES,
    RETIRED_STATUSES as _LIFECYCLE_RETIRED_STATUSES,
    SUPERSESSION_SUCCESSOR_STATUSES,
    SUPERSEDE_MEMBER,
    UNDO,
    UNEXPIRE,
    LifecycleTransitionError,
    default_memory_decision_reason,
    resolve_transition,
    supersession_would_cycle,
)
from alicebot_api.vnext_memory_version import memory_matches_snapshot
from alicebot_api.vnext_source_fence import (
    SOURCE_REF_SHAPE_MESSAGE,
    AttachableSources,
    SavedProvenanceReader,
    SourceReadFence,
    is_producer_source_ref,
    resolve_attachable_sources,
)
from alicebot_api.write_bounds import (
    MAX_COMMIT_CANONICAL_TEXT_CHARS as _MAX_COMMIT_CANONICAL_TEXT_CHARS,
    MAX_COMMIT_LESSON_APPLIES_WHEN_CHARS as _MAX_COMMIT_LESSON_APPLIES_WHEN_CHARS,
    MAX_COMMIT_LESSON_DO_INSTEAD_CHARS as _MAX_COMMIT_LESSON_DO_INSTEAD_CHARS,
    MAX_COMMIT_LESSON_PATHS as _MAX_COMMIT_LESSON_PATHS,
    MAX_COMMIT_LESSON_PATH_CHARS as _MAX_COMMIT_LESSON_PATH_CHARS,
    MAX_COMMIT_LESSON_WHAT_HAPPENED_CHARS as _MAX_COMMIT_LESSON_WHAT_HAPPENED_CHARS,
    MAX_COMMIT_RULE_CHARS,
    MAX_COMMIT_RULE_REASON_CHARS,
    MAX_COMMIT_SOURCE_REF_CHARS as _MAX_COMMIT_SOURCE_REF_CHARS,
    MAX_COMMIT_SOURCE_REFS as _MAX_COMMIT_SOURCE_REFS,
)
from alicebot_api.credential_floor import (
    SECRET_PREFIX_PATTERNS as SECRET_PREFIX_PATTERNS,
    TEXT_WITHHELD_PLACEHOLDER,
    VERDICT_CREDENTIAL,
    VERDICT_EXPANSION,
    credential_verdict,
    refuse_credential_activation,
    withhold_credential_text,
)
from alicebot_api.legacy_credential_check import (
    commit_door_secret_verdict,
    commit_gate_refuses as legacy_commit_gate_refuses,
)
from alicebot_api.vnext_promotion_policy import (
    PromotionCandidate,
    PromotionDecision,
    PromotionSettings,
    PromotionSettingsValidationError,
    evaluate_promotion,
    hard_floor_hits,
    resolve_promotion_settings,
    writer_trust_for,
)
from alicebot_api.vnext_project_update_guard import (
    PENDING_PROJECT_UPDATE_MEMORY_MUTATION_MESSAGE,
    is_pending_project_update_memory,
)
from alicebot_api.vnext_derived_labels import group_scope
from alicebot_api.vnext_label_guard import guard_for_caller, label_read_request, newest_admitted_rows
from alicebot_api.vnext_lesson_visibility import (
    commit_block_kind,
    is_unpublished_lesson,
    lesson_history_is_hidden,
    lesson_mutation_fence,
    outside_lesson_review_standing,
)
from alicebot_api.vnext_project_scope import normalize_project_scope, project_scope_identity
from alicebot_api.vnext_repositories import EventStore, JsonObject
from alicebot_api.store import ContinuityStoreInvariantError
from alicebot_api.vnext_store import PostgresVNextStore, VNextRow


MEMORY_COMMIT_WRITE_MODES = ("commit", "confirm_inline", "propose_review", "reject")
MEMORY_COMMIT_STATUSES = ("committed", "confirmation_required", "review_required", "rejected")
AUTO_PROMOTED_EVENT = "memory.auto_promoted"
ENTITY_LINKING_ERROR_CODE = "entity_linking_failed"
ENTITY_LINKING_ERROR_MESSAGE = "Memory entity linking failed"
logger = logging.getLogger(__name__)
# vNext memory row status vocabulary. Mirrors sqlite_schema.MEMORY_STATUSES
# (owned by the schema workstream) plus "stale": the write-side marker the
# staleness sweep applies to expired or long-unconfirmed working-state
# memories. Postgres carries no CHECK on memories.status (migration
# 20260510_0067 built the status list but never attached a constraint), so
# "stale" needs no Postgres constraint change; the SQLite CHECK is extended
# separately in sqlite_schema.py.
MEMORY_STATUSES = (
    "candidate",
    "active",
    "accepted",
    "rejected",
    "superseded",
    "archived",
    "needs_review",
    "private_only",
    "stale",
)
# The lifecycle transition table partitions this same vocabulary into
# retired/live; keep the two in lockstep so a new status can never slip past
# the centrally-enforced transitions.
assert set(MEMORY_STATUSES) == (_LIFECYCLE_LIVE_STATUSES | _LIFECYCLE_RETIRED_STATUSES), (
    "MEMORY_STATUSES and vnext_lifecycle status partitions have diverged"
)
VNEXT_SENSITIVITY_LEVELS = (
    "public",
    "internal",
    "private",
    "confidential",
    "highly_sensitive",
    "sacred",
    "regulated",
    "unknown",
)
VNEXT_MEMORY_TYPES = (
    "preference",
    "identity_fact",
    "relationship_fact",
    "project_fact",
    "decision",
    "commitment",
    "routine",
    "procedure",
    "constraint",
    "working_style",
    "episode",
    "semantic",
    "project_state",
    "belief",
    "thesis",
    "person",
    "relationship",
    "open_loop",
    "value",
    "pattern",
    "contradiction",
    "question",
    "answer",
    "artifact_summary",
    "agent_run",
    "system",
)
_MEMORY_TYPE_ALIASES = {
    "fact": "semantic",
    "note": "semantic",
    "quote": "semantic",
    "quote_collection": "semantic",
    "quote_memory": "semantic",
    "quote_note": "semantic",
    "quotes": "semantic",
    "quotation": "semantic",
    "quotation_note": "semantic",
    "quotations": "semantic",
    "saved_quote": "semantic",
}
_DOMAIN_ALIASES = {
    "work": "professional",
    "career": "professional",
    "finance": "financial",
    "money": "financial",
    "quote": "learning",
    "quote_collection": "learning",
    "quote_memory": "learning",
    "quote_note": "learning",
    "quotes": "learning",
    "quotation": "learning",
    "quotation_note": "learning",
    "quotations": "learning",
    "philosophy": "learning",
    "saved_quote": "learning",
    "wisdom": "learning",
    "general": "unknown",
}
_SENSITIVITY_ALIASES = {
    "sensitive": "confidential",
    "secret": "highly_sensitive",
}
TRUSTED_COMMIT_PROFILES = {"trusted_local_agent", "admin_agent"}
PROJECT_COMMIT_PROFILES = {"project_scoped_agent"}
REVIEW_ONLY_PROFILES = {"memory_proposal_agent"}
SENSITIVE_DOMAINS = {"family", "health", "spiritual", "legal", "financial"}
SENSITIVE_LEVELS = {"confidential", "highly_sensitive", "sacred", "regulated"}
DIRECT_TRUSTED_SOURCES = {"direct_user_instruction", "trusted_agent", "local_conversation"}
EXTERNAL_REVIEW_SOURCES = {
    "browser_clip",
    "browser_clipper",
    "csv",
    "docx",
    "email",
    "external",
    "generated_artifact",
    "gmail",
    "pdf",
    "research",
    "screenshot_ocr",
    "telegram",
    "telegram_forward",
    "voice_transcript",
    "web_page",
}
EXPLICIT_MEMORY_INTENTS = {
    "explicit_remember",
    "remember_this",
    "save_this",
    "add_to_memory",
    "commit_memory",
}
# How long an inline confirmation stays open before ``confirm`` resolves it to rejected. The skill packs and the
# memory operations protocol tell agents this number, so a change here is a change to what they promise.
CONFIRMATION_EXPIRY_HOURS = 24
# Statuses a consolidation candidate may hold when it is accepted.
CONSOLIDATION_ACCEPTABLE_STATUSES = ("candidate", "needs_review")
DERIVED_CONSOLIDATION_CANDIDATE_KINDS = frozenset({"memory_consolidation", "memory_rollup"})
# Rows in these statuses are already retired; expiring or unexpiring them
# would corrupt the supersession/review audit trail. Retained for backward
# compatibility only -- the authoritative expire/unexpire preconditions now
# live in the central transition table (vnext_lifecycle.EXPIRE / UNEXPIRE,
# which also block the ``archived`` terminal status).
EXPIRE_BLOCKED_STATUSES = ("superseded", "rejected")
# update_memory in both live stores COALESCEs every column, so a NULL
# valid_to can never be written back through the patch surface. unexpire()
# therefore falls back to this far-future timestamp, which the read-path
# exclusion (valid_to IS NULL OR valid_to >= now) treats identically to
# NULL. Stores that grow a real clear_memory_valid_to seam make this
# sentinel unnecessary; until then it is recorded in metadata_json.validity.
VALID_TO_UNBOUNDED_SENTINEL = "9999-12-31T23:59:59Z"
# SECRET_PREFIX_PATTERNS moved to alicebot_api.credential_floor, the one
# credential check that commit, confirm and correct call. Re-exported above
# so the name still resolves here.

# source_refs are persisted on the row, replayed into context packs, and
# scanned by the credential floor, so an unbounded list was both a storage
# and a scan-time problem (the 2026-09-03 dump measured 33.9 s for a single
# element against the old quadratic assignment regex). The HTTP model and the
# MCP schema carry the same bounds; this is the one every caller of the
# service meets.
# Defined once, in write_bounds, so the HTTP model and the MCP schemas read
# the same numbers; re-exported here, where the one enforcer lives.
MAX_COMMIT_SOURCE_REFS = _MAX_COMMIT_SOURCE_REFS
MAX_COMMIT_SOURCE_REF_CHARS = _MAX_COMMIT_SOURCE_REF_CHARS
MAX_COMMIT_CANONICAL_TEXT_CHARS = _MAX_COMMIT_CANONICAL_TEXT_CHARS


class VNextMemoryCommitValidationError(ValueError):
    """Raised when an agentic memory commit request is invalid."""


class MemoryCommitTextTooLarge(VNextMemoryCommitValidationError):
    """``canonical_text`` is longer than a memory commit takes.

    The limit is ``MAX_COMMIT_CANONICAL_TEXT_CHARS``, the number the Postgres HTTP
    models have always used. ``public_message`` holds the count and the limit and
    fixed words, never the text, so a caller can return it to an agent as it is.
    """

    def __init__(self, *, measured: int, limit: int) -> None:
        self.measured = measured
        self.limit = limit
        super().__init__(
            f"canonical_text is {measured} characters; the limit is {limit}. "
            "Shorten it, or commit it as separate memories."
        )

    @property
    def public_message(self) -> str:
        return str(self)


class IdempotencyKeyConflictError(VNextMemoryCommitValidationError):
    """The idempotency key is already bound to a different request.

    A blocked replay raises this when the content does not match, or when
    the stored labels are not the labels the caller sent. The policy rows
    from the check are kept. The public body is the writer's 400.
    """


class MemoryNotFoundError(VNextMemoryCommitValidationError):
    """A memory or a pending confirmation the call names does not exist.

    The text is what the plain error said before this class existed, and every
    caller that catches ``VNextMemoryCommitValidationError`` still catches it.
    The MCP server answers ``not_found`` for it by class, never by its text.
    """


class MemoryStateError(VNextMemoryCommitValidationError):
    """The row exists and the caller may act on it, but its state forbids the call.

    A confirmation already answered, or a coupled project update that has its
    own review path. The text is unchanged and every caller that catches
    ``VNextMemoryCommitValidationError`` still catches it. The MCP server
    answers ``precondition_failed`` for it by class, never by its text.
    """


def _stored_labels_are_the_requests(
    memory: Mapping[str, object],
    request: MemoryCommitRequest,
    identity: AgentIdentity | None,
) -> bool:
    """True when the stored row's labels are the ones this request sent.

    Domain and sensitivity are read the same way ``_policy_checked_write``
    reads them. An omitted project scope falls back to the identity, the
    same way ``_scope_columns`` does.
    """

    scope = request.project_scope or (identity.project_scope if identity is not None else ())
    return (
        str(memory.get("domain") or "unknown") == request.domain
        and str(memory.get("sensitivity") or "unknown") == request.sensitivity
        and resource_project_scope(memory) == normalize_project_scope(list(scope))
    )


class _IdempotentReplaySignal(RuntimeError):
    def __init__(self, memory: VNextRow):
        super().__init__("concurrent idempotent memory replay")
        self.memory = memory


@dataclass(frozen=True, slots=True)
class MemoryCommitPolicyDecision:
    write_mode: str
    status: str
    reason: str
    reasons: tuple[str, ...]
    requires_confirmation: bool
    requires_dashboard_review: bool
    policy_decision: PolicyDecision
    # Present only when a persona has been configured; absent otherwise so an
    # unconfigured deployment writes byte-identical metadata.
    promotion: PromotionDecision | None = None
    # The write mode this request would have received without promotion.
    # Set only when promotion actually changed the outcome.
    promoted_from: str | None = None

    def to_record(self) -> JsonObject:
        record: JsonObject = {
            "write_mode": self.write_mode,
            "status": self.status,
            "reason": self.reason,
            "reasons": list(self.reasons),
            "requires_confirmation": self.requires_confirmation,
            "requires_dashboard_review": self.requires_dashboard_review,
            "policy_decision": self.policy_decision.to_record(),
            "trace_id": self.policy_decision.trace_id,
        }
        if self.promotion is not None:
            record["promotion"] = self.promotion.to_record()
        if self.promoted_from is not None:
            record["promoted_from"] = self.promoted_from
        return record


@dataclass(frozen=True, slots=True)
class LessonBlock:
    """A shaped correction note riding a memory commit.

    Stored verbatim inside the memory's value, next to text and intent. The
    memory's text and title are derived from it, so the block and the text
    can never disagree.
    """

    applies_when: str
    what_happened: str
    do_instead: str
    paths: tuple[str, ...] = ()

    def to_value_record(self) -> JsonObject:
        record: JsonObject = {
            "applies_when": self.applies_when,
            "what_happened": self.what_happened,
            "do_instead": self.do_instead,
        }
        if self.paths:
            record["paths"] = list(self.paths)
        return record


@dataclass(frozen=True, slots=True)
class RuleBlock:
    """An owner-authored instruction and its reason."""

    rule: str
    reason: str
    applies_when: str | None = None
    paths: tuple[str, ...] = ()
    replaces: str | None = None

    def to_value_record(self) -> JsonObject:
        record: JsonObject = {"rule": self.rule, "reason": self.reason}
        if self.applies_when is not None:
            record["applies_when"] = self.applies_when
        if self.paths:
            record["paths"] = list(self.paths)
        if self.replaces is not None:
            record["replaces"] = self.replaces
        return record


@dataclass(frozen=True, slots=True)
class MemoryCommitRequest:
    user_id: str
    title: str
    canonical_text: str
    memory_type: str = "semantic"
    domain: str = "unknown"
    sensitivity: str = "unknown"
    confidence: float = 0.9
    intent: str = "explicit_remember"
    source_type: str = "direct_user_instruction"
    source_refs: tuple[object, ...] = ()
    conversation_excerpt: str | None = None
    rationale: str | None = None
    idempotency_key: str | None = None
    project_scope: tuple[str, ...] = ()
    contradiction_refs: tuple[str, ...] = ()
    trace_id: str | None = None
    lesson: LessonBlock | None = None
    rule: RuleBlock | None = None


def _request_fingerprint(request: MemoryCommitRequest) -> str:
    """Content-bound digest for detecting unsafe idempotency-key reuse."""
    payload: dict[str, object] = {
        "user_id": request.user_id,
        "title": request.title,
        "canonical_text": request.canonical_text,
        "memory_type": request.memory_type,
        "domain": request.domain,
        "sensitivity": request.sensitivity,
        "confidence": request.confidence,
        "intent": request.intent,
        "source_type": request.source_type,
        "source_refs": json_safe(list(request.source_refs)),
        "conversation_excerpt": request.conversation_excerpt,
        "rationale": request.rationale,
        "project_scope": list(request.project_scope),
        "contradiction_refs": list(request.contradiction_refs),
    }
    if request.lesson is not None:
        # Part of the fingerprint only when present, so every fingerprint a
        # request without a lesson produces is the digest main produces.
        payload["lesson"] = request.lesson.to_value_record()
    if request.rule is not None:
        payload["rule"] = request.rule.to_value_record()
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return sha256(encoded).hexdigest()


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _utc_iso(value: datetime | None = None) -> str:
    return (value or _utc_now()).isoformat().replace("+00:00", "Z")


def _valid_to_iso(value: object | None) -> str:
    """Normalize an expiry timestamp to ISO-8601 UTC text; default now."""
    if value is None:
        return _utc_iso()
    if isinstance(value, datetime):
        moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise VNextMemoryCommitValidationError("valid_to must be an ISO-8601 timestamp") from exc
        return _valid_to_iso(parsed)
    raise VNextMemoryCommitValidationError("valid_to must be an ISO-8601 timestamp")


def _is_unbounded_valid_to(value: object | None) -> bool:
    """True when valid_to is the far-future stand-in for 'no expiry'."""
    if isinstance(value, datetime):
        return value.year >= 9999
    return isinstance(value, str) and value.startswith("9999-")


def _earliest_valid_to(existing: object | None, replacement_event_time: object | None) -> str:
    """Close a retired row at the earliest already-reviewed boundary.

    Supersession cannot extend a validity window. This also replaces the
    far-future sentinel written by ``unexpire`` with the real replacement
    event time.
    """

    replacement_iso = _valid_to_iso(replacement_event_time)
    if existing is None:
        return replacement_iso
    try:
        existing_iso = _valid_to_iso(existing)
        existing_at = datetime.fromisoformat(existing_iso.replace("Z", "+00:00"))
        replacement_at = datetime.fromisoformat(replacement_iso.replace("Z", "+00:00"))
    except (TypeError, ValueError, VNextMemoryCommitValidationError):
        # A malformed legacy value must not make a superseded row immortal.
        return replacement_iso
    return existing_iso if existing_at <= replacement_at else replacement_iso


def _normalized_text(value: object, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise VNextMemoryCommitValidationError(f"{field_name} must be a string")
    normalized = " ".join(value.split()).strip()
    if normalized == "":
        raise VNextMemoryCommitValidationError(f"{field_name} must not be empty")
    return normalized


def _commit_canonical_text(value: object) -> str:
    """The text of a new memory, collapsed the way it is stored, refused when it is too long.

    The length is of the collapsed text, which is what the memory holds. Collapsing never
    makes a text longer, so a text the Postgres HTTP model takes (at most the same number of
    characters as sent) is always taken here.
    """

    text = _normalized_text(value, field_name="canonical_text")
    if len(text) > MAX_COMMIT_CANONICAL_TEXT_CHARS:
        raise MemoryCommitTextTooLarge(measured=len(text), limit=MAX_COMMIT_CANONICAL_TEXT_CHARS)
    return text


def _enum_token(value: str) -> str:
    return "_".join(value.casefold().replace("-", "_").split())


def _enum_value(
    value: object,
    *,
    field_name: str,
    allowed_values: tuple[str, ...],
    aliases: Mapping[str, str] | None = None,
) -> str:
    normalized = _normalized_text(value, field_name=field_name)
    token = _enum_token(normalized)
    canonical = aliases.get(token, token) if aliases is not None else token
    if canonical not in allowed_values:
        raise VNextMemoryCommitValidationError(f"{field_name} must be one of: {', '.join(allowed_values)}")
    return canonical


def _optional_text(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise VNextMemoryCommitValidationError("optional text fields must be strings")
    normalized = " ".join(value.split()).strip()
    return normalized or None


def _string_tuple(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        normalized = " ".join(value.split()).strip()
        return (normalized,) if normalized else ()
    if not isinstance(value, (list, tuple)):
        raise VNextMemoryCommitValidationError("list fields must be arrays of strings")
    output: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise VNextMemoryCommitValidationError("list fields must be arrays of strings")
        normalized = " ".join(item.split()).strip()
        if normalized:
            output.append(normalized)
    return tuple(output)


def _object_tuple(value: object) -> tuple[object, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise VNextMemoryCommitValidationError("source_refs must be an array")
    if len(value) > MAX_COMMIT_SOURCE_REFS:
        raise VNextMemoryCommitValidationError(
            f"source_refs must hold at most {MAX_COMMIT_SOURCE_REFS} entries"
        )
    for ref in value:
        # Depth and finite numbers first, by a walk that keeps its own stack: a ref nested a thousand levels deep
        # overflows a recursive encoder, and the answer then names the limit and not only the shape.
        try:
            refuse_unstorable_json(ref, name="each source_ref")
        except JsonShapeError as exc:
            raise VNextMemoryCommitValidationError(str(exc)) from exc
        # Producers write a string: ``source:<id>``, ``memory:<id>``, a bare id, or a label such as a URL. An object, a
        # number, a boolean, null, a nested array, a blank string and the text of a JSON object or array are not those
        # shapes, and every door that stores source_refs asks the same function.
        if not is_producer_source_ref(ref):
            raise VNextMemoryCommitValidationError(SOURCE_REF_SHAPE_MESSAGE)
        # A ref is measured as sent (owner ruling R4): measuring its JSON form counted every quote and newline twice, so a
        # 2,100 character ref of quotes was refused.
        if len(ref) > MAX_COMMIT_SOURCE_REF_CHARS:
            raise VNextMemoryCommitValidationError(
                f"each source_ref must be at most {MAX_COMMIT_SOURCE_REF_CHARS} characters"
            )
    return tuple(value)


def _request_contains_secret_marker(request: MemoryCommitRequest) -> str | None:
    """Scan every persisted caller field; the credential floor's verdict or None.

    A credential pasted into the title, excerpt, rationale, or source refs is
    stored and later returned inside context packs exactly like body text, so
    guarding one field only moves the leak rather than closing it.

    Until 2026-09-22 this scanned each field on its own, so a key split
    across the title and the body ("id AK" + "IAIOSFODNN7EXAMPLE ...")
    committed active while the promotion floor, which joins the fields,
    would have caught it. It now delegates to the credential floor, in the
    floor's reading order: title, body, free text, structured values, then
    the persisted identifiers (idempotency_key, trace_id and project_scope,
    read by value only). A key planted in an identifier is stored and
    replayed like any other field.

    Then v0.16.0's own check (S4.4 round 5, ruling H1). This is one of the
    two doors v0.16.0 checked, and the floor's name grammar reads only the
    last segment of a name, so PASSWORD_DB=, TOKEN_GITHUB=, API_KEY_RAW= and
    GITHUB_TOKEN_WRITE= with real values, which v0.16.0 refused here, were
    stored. The request is refused when the floor refuses OR when v0.16.0's
    check, re-implemented in linear time over the fields v0.16.0 read, finds
    something no carve-out excuses (see legacy_credential_check).
    """

    # The lesson's text fields are inside the derived canonical_text, so both
    # checks read them there. Every paths entry is scanned by BOTH checks like
    # body text: it is appended to the scanned source refs, never passed as a
    # persisted identifier, which only the floor's detector reads.
    scanned_refs: tuple[object, ...] = request.source_refs
    if request.lesson is not None:
        scanned_refs = (*request.source_refs, *request.lesson.paths)
    if request.rule is not None:
        scanned_refs = (*request.source_refs, *request.rule.paths)

    return commit_door_secret_verdict(
        request.title,
        request.canonical_text,
        request.conversation_excerpt,
        request.rationale,
        scanned_refs,
        request.idempotency_key,
        request.trace_id,
        list(request.project_scope),
    )


def _withheld_history(entries: list[object]) -> tuple[list[object], bool]:
    """Carried-forward history entries with any credential reason withheld.

    Owner ruling R2: when a writer rebuilds validity.history or
    lifecycle_history, the entries it carries forward pass through the same
    withhold helper as the new reason, so a reason stored before the floor
    existed does not ride along into the rewritten row.
    """

    carried: list[object] = []
    withheld_any = False
    for entry in entries:
        if isinstance(entry, Mapping) and isinstance(entry.get("reason"), str):
            reason, withheld = withhold_credential_text(str(entry["reason"]))
            if withheld:
                entry = {**entry, "reason": reason}
                withheld_any = True
        carried.append(entry)
    return carried, withheld_any


def _scope_columns(
    *,
    identity: AgentIdentity | None,
    request: MemoryCommitRequest,
) -> JsonObject:
    """First-class scope columns for a memory row written by the commit path.

    ``project_scope`` is the canonical overlap-aware representation;
    ``project_id`` remains a singular compatibility/index column.
    """
    scope = request.project_scope or (identity.project_scope if identity is not None else ())
    return {
        "project_scope": list(scope),
        "project_id": scope[0] if len(scope) == 1 else None,
        "created_by_agent_id": identity.agent_id if identity is not None else None,
        "run_id": identity.agent_run_id if identity is not None else None,
    }


def _memory_metadata(row: Mapping[str, object] | None) -> dict[str, object]:
    if row is None:
        return {}
    metadata = row.get("metadata_json")
    return dict(metadata) if isinstance(metadata, Mapping) else {}


def is_pending_consolidation_candidate(memory: Mapping[str, object]) -> bool:
    """Return whether a memory still awaits canonical consolidation acceptance."""

    metadata = _memory_metadata(memory)
    consolidation = metadata.get("consolidation")
    if not isinstance(consolidation, Mapping):
        candidate_kind = metadata.get("candidate_kind")
        return isinstance(candidate_kind, str) and candidate_kind in DERIVED_CONSOLIDATION_CANDIDATE_KINDS
    return not isinstance(consolidation.get("accepted"), Mapping)


def _require_project_update_decision_path(memory: Mapping[str, object]) -> None:
    """Keep pending coupled candidates on their atomic project-review path."""

    if is_pending_project_update_memory(memory):
        raise MemoryStateError(PENDING_PROJECT_UPDATE_MEMORY_MUTATION_MESSAGE)


def _agentic_metadata(row: Mapping[str, object] | None) -> dict[str, object]:
    metadata = _memory_metadata(row)
    agentic = metadata.get("agentic_memory")
    return dict(agentic) if isinstance(agentic, Mapping) else {}


# Supersession chains are short in practice (one correction, occasionally
# a handful); the bound only guards against pathological pointer data.
_SUPERSESSION_CHAIN_MAX_DEPTH = 10


def _supersession_pointer(row: Mapping[str, object] | None, key: str) -> str | None:
    """Read a supersession pointer: real column first, metadata fallback.

    The metadata_json fallback covers rows written before migration
    20260704_0077 promoted the pointers to columns (the migration
    backfills, but a not-yet-migrated row costs nothing to tolerate).
    """
    if row is None:
        return None
    value = row.get(key)
    if value:
        return str(value)
    metadata = row.get("metadata_json")
    if isinstance(metadata, Mapping):
        fallback = metadata.get(key)
        if isinstance(fallback, str) and fallback:
            return fallback
    return None


def _append_policy_decision(
    store: PostgresVNextStore,
    *,
    identity: AgentIdentity | None,
    decision: PolicyDecision,
    target_type: str | None = None,
    target_id: str | None = None,
) -> None:
    append_policy_events(store, identity=identity, decision=decision, target_type=target_type, target_id=target_id)


def _brain_charter_row(store: object) -> Mapping[str, object] | None:
    """Best-effort read of the owner's Brain Charter row.

    Guarded rather than assumed: several adapters and tests pass store
    doubles that carry no charter seam, and a missing charter must resolve to
    "no persona configured" rather than raise.
    """

    getter = getattr(store, "get_brain_charter", None)
    if not callable(getter):
        return None
    try:
        loaded = getter()
    except Exception:  # pragma: no cover - defensive, store shapes vary
        # Warning rather than debug: an operator who configured a persona and
        # is silently not getting it needs a signal above the default level.
        logger.warning("brain charter lookup failed; promotion stays review-gated", exc_info=True)
        return None
    return loaded if isinstance(loaded, Mapping) else None


def load_promotion_settings(
    *,
    brain_charter: Mapping[str, object] | None = None,
    environ: Mapping[str, str] | None = None,
) -> PromotionSettings | None:
    """Resolve the deployment's promotion persona, or None when unconfigured.

    Reads configuration only: an optional already-loaded Brain Charter row and
    the process environment. It issues no query of its own.

    Fails closed. An absent charter key, an unset environment variable, an
    empty escalation-filter value, or a malformed persona all resolve to the
    strictest posture available rather than a loosened one; a malformed
    persona resolves to None, meaning every write stays review-gated.
    """

    try:
        return resolve_promotion_settings(brain_charter=brain_charter, environ=environ)
    except PromotionSettingsValidationError:
        logger.warning("invalid memory promotion settings; falling back to review-gated writes")
        return None


def agent_api_keys_provisioned(store: object) -> bool:
    """Whether this user has at least one active agent API key.

    This is one half of the owner test, and on its own it proves nothing
    about a particular call. It is the codebase's own precondition for
    ``resolve_protected_agent_identity`` rejecting keyless callers, so an
    adapter that runs that check may combine it with this to conclude that an
    identity-less request is the authenticated human.

    An adapter that does NOT enforce keys must not use it. MCP resolves
    against a key only when ``ALICE_AGENT_API_KEY`` is set in its own
    environment, and the CLI has no enforcement path at all, so on those two
    surfaces an absent agent identity means nobody in particular. Treating
    "a key exists somewhere on this install" as evidence about this call is
    what let a caller reach owner standing by omitting one optional field.
    """

    counter = getattr(store, "count_active_agent_api_keys", None)
    if not callable(counter):
        return False
    try:
        return int(counter()) > 0
    except Exception:  # pragma: no cover - defensive, store shapes vary
        logger.warning("agent key count failed; promotion stays review-gated", exc_info=True)
        return False


def writer_trust_for_commit(*, identity: AgentIdentity | None, owner_verified: bool) -> str:
    """Classify the writer of a commit from transport facts only.

    ``owner_verified`` is asserted by the adapter that actually enforced a
    credential on this request. It is a parameter rather than something this
    function works out, because only the adapter knows whether its own
    surface rejects keyless callers.
    """

    return writer_trust_for(
        identity_auth=identity.auth if identity is not None else None,
        owner_verified=owner_verified,
    )


def promotion_candidate_for_request(
    *,
    identity: AgentIdentity | None,
    request: MemoryCommitRequest,
) -> PromotionCandidate:
    """Project a commit request onto the facts the promotion layer may read.

    ``written_by_agent`` is recorded for provenance only. Whether the write
    may skip review is decided by ``writer_trust_for_commit`` from how the
    identity was established, never from the payload or from the text.
    """

    return PromotionCandidate(
        canonical_text=request.canonical_text,
        title=request.title,
        memory_type=request.memory_type,
        domain=request.domain,
        sensitivity=request.sensitivity,
        intent=request.intent,
        source_type=request.source_type,
        source_refs=tuple(request.source_refs),
        contradiction_refs=tuple(request.contradiction_refs),
        conversation_excerpt=request.conversation_excerpt,
        rationale=request.rationale,
        project_scope=tuple(request.project_scope),
        written_by_agent=identity is not None,
    )


def evaluate_memory_commit_policy(
    *,
    identity: AgentIdentity | None,
    request: MemoryCommitRequest,
    policy_decision: PolicyDecision | None = None,
    promotion_settings: PromotionSettings | None = None,
    writer_trust: str = "unverified",
    no_active_agent_keys: bool = False,
) -> MemoryCommitPolicyDecision:
    base_decision = policy_decision or evaluate_agent_policy(
        identity=identity,
        action="memory.commit",
        domains=(request.domain,),
        sensitivity_allowed=(request.sensitivity,),
        project_scope=request.project_scope,
    )
    source_type = request.source_type.casefold()
    keyless = identity.no_active_agent_keys if identity is not None else no_active_agent_keys
    reasons: list[str] = list(base_decision.reasons)
    mode = "commit"
    status = "committed"
    if identity is not None and identity.permission_profile in PROJECT_COMMIT_PROFILES and request.domain != "project":
        reasons.append("project_scoped_agent_domain_out_of_scope")

    if base_decision.decision == "blocked":
        reasons.append("agent_policy_blocked")
        mode = "reject"
        status = "rejected"
    elif (secret_verdict := _request_contains_secret_marker(request)) is not None:
        reasons.append(
            "unsafe_text_expansion" if secret_verdict == VERDICT_EXPANSION else "unsafe_secret_storage"
        )
        mode = "reject"
        status = "rejected"
    elif request.intent.casefold() not in EXPLICIT_MEMORY_INTENTS:
        reasons.append("explicit_memory_intent_required")
        mode = "propose_review"
        status = "review_required"
    elif source_type in EXTERNAL_REVIEW_SOURCES:
        reasons.append("external_source_requires_review")
        mode = "propose_review"
        status = "review_required"
    elif len(request.source_refs) > 8:
        reasons.append("bulk_source_refs_require_review")
        mode = "propose_review"
        status = "review_required"
    elif identity is None:
        # Direct human/system operator path (evaluate_agent_policy already
        # returned a user_or_system decision): no agent permission-profile
        # gates apply, but the confidence/sensitivity checks below still run.
        pass
    elif identity.permission_profile in REVIEW_ONLY_PROFILES:
        reasons.append("memory_proposal_agent_review_only")
        mode = "propose_review"
        status = "review_required"
    elif identity.permission_profile in PROJECT_COMMIT_PROFILES:
        if request.domain != "project":
            reasons.append("project_scoped_agent_domain_out_of_scope")
            mode = "reject"
            status = "rejected"
        elif not (request.project_scope or identity.project_scope):
            reasons.append("project_scope_required")
            mode = "reject"
            status = "rejected"
        elif request.confidence < 0.5:
            reasons.append("low_confidence_requires_review")
            mode = "propose_review"
            status = "review_required"
    elif identity.permission_profile not in TRUSTED_COMMIT_PROFILES:
        reasons.append("trusted_or_project_scoped_agent_required")
        mode = "reject"
        status = "rejected"

    if mode == "commit":
        if request.confidence < 0.5:
            reasons.append("low_confidence_requires_review")
            mode = "propose_review"
            status = "review_required"
        elif request.confidence < 0.85:
            reasons.append("medium_confidence_requires_confirmation")
            mode = "confirm_inline"
            status = "confirmation_required"
        elif request.domain in SENSITIVE_DOMAINS or request.sensitivity in SENSITIVE_LEVELS:
            reasons.append("sensitive_memory_requires_confirmation")
            mode = "confirm_inline"
            status = "confirmation_required"
        elif request.contradiction_refs:
            reasons.append("contradiction_requires_confirmation")
            mode = "confirm_inline"
            status = "confirmation_required"
        elif source_type not in DIRECT_TRUSTED_SOURCES and not (keyless and source_type == "agent_observation"):
            reasons.append("non_direct_source_requires_review")
            mode = "propose_review"
            status = "review_required"

    # Above the caller's ceiling the write is a refusal, not a pending row.
    # Confirmation would ask the agent to store something it cannot confirm,
    # and the default SQLite install has no review console to finish it.
    # The owner (identity is None) and an admin_agent key are not filtered.
    mode, status = _reject_agent_commit_above_sensitivity_ceiling(
        identity=identity,
        base_decision=base_decision,
        mode=mode,
        status=status,
        reasons=reasons,
    )

    # Promotion runs strictly after the existing gate, on the gate's own
    # result. It can lift "this needs a human" to "write it"; it can never
    # lift a rejection, so every authorization, scope and secret-marker
    # rejection above still stands exactly as it did.
    promotion: PromotionDecision | None = None
    promoted_from: str | None = None
    if promotion_settings is not None and request.lesson is None and request.rule is None:
        # A lesson is never lifted: whatever the persona and the settings
        # say, a lesson that is not published at once stays waiting.
        promotion = evaluate_promotion(
            settings=promotion_settings,
            candidate=promotion_candidate_for_request(identity=identity, request=request),
            permission_profile=base_decision.permission_profile,
            writer_trust=writer_trust,
        )
        if promotion.auto_promote and mode in {"propose_review", "confirm_inline"}:
            reasons.append("promotion_auto_promoted")
            promoted_from = mode
            mode = "commit"
            status = "committed"

    if request.lesson is not None:
        # A lesson that took the plain write's arms above now runs the
        # promotion policy's own floor, never a copy of it, over the derived
        # text, the title and every paths entry. It runs for every writer,
        # the owner included, whether or not a persona is configured. Only
        # the hit that is about the text refuses here: an instruction-shaped
        # lesson is refused as lesson_instruction_shaped, a credential the
        # two commit-door checks did not already catch is refused as
        # unsafe_secret_storage, and an agent_output_reingestion hit is not
        # a refusal at this door: the write keeps the plain write's answer.
        lesson_floor_candidate = promotion_candidate_for_request(identity=identity, request=request)
        if request.lesson.paths:
            lesson_floor_candidate = replace(
                lesson_floor_candidate,
                conversation_excerpt=" ".join(
                    (*((lesson_floor_candidate.conversation_excerpt or "").split()), *request.lesson.paths)
                ).strip(),
            )
        lesson_floor_hits = hard_floor_hits(lesson_floor_candidate)
        if "instruction_shaped_content" in lesson_floor_hits:
            reasons.append("lesson_instruction_shaped")
            mode = "reject"
            status = "rejected"
        elif "credential_material" in lesson_floor_hits:
            reasons.append("unsafe_secret_storage")
            mode = "reject"
            status = "rejected"
    if request.rule is not None:
        rule_floor_candidate = promotion_candidate_for_request(identity=identity, request=request)
        rule_floor_candidate = replace(
            rule_floor_candidate,
            conversation_excerpt=" ".join(
                (rule_floor_candidate.conversation_excerpt or "", *request.rule.paths)
            ).strip(),
        )
        if "credential_material" in hard_floor_hits(rule_floor_candidate):
            reasons.append("unsafe_secret_storage")
            mode = "reject"
            status = "rejected"

    reason = reasons[-1] if reasons else "explicit_trusted_memory_commit"
    if (
        request.lesson is not None
        and mode != "reject"
        and not caller_may_publish_lesson(identity)
    ):
        # A writer without publishing standing needs review. Promotion
        # policy never lifts a lesson.
        reasons.append("lesson_requires_approval")
        mode = "propose_review"
        status = "review_required"
        reason = "lesson_requires_approval"
    return MemoryCommitPolicyDecision(
        write_mode=mode,
        status=status,
        reason=reason,
        reasons=tuple(dict.fromkeys(reasons)),
        requires_confirmation=mode == "confirm_inline",
        requires_dashboard_review=mode == "propose_review",
        policy_decision=base_decision,
        promotion=promotion,
        promoted_from=promoted_from,
    )


COMMITTED_FACT_RECEIPT = "saved as a fact."
# The same sentence is in the alice_memory_commit tool description and both
# skill packs. Relabelling the text as private would store it for more agents.
SENSITIVITY_ABOVE_CEILING_RECEIPT = (
    "This was not saved. Do not retry with a lower sensitivity label. "
    "Tell the user. The owner can raise this agent's clearance or store the memory themselves."
)
PENDING_WRITE_RESOLVER_REASON = "only_the_author_an_admin_key_or_the_owner_may_confirm_or_reject"
RULE_REQUIRES_PUBLISHER = "rule_requires_owner_or_admin"
RULE_CANNOT_WAIT = "rule_cannot_wait"
RULE_PUBLISHER_MESSAGE = "Only the owner or an admin key can write a rule."
# Reported as themselves when a commit is also above the ceiling.
_KEPT_REJECTION_REASONS = ("unsafe_secret_storage", "agent_policy_blocked")


def memory_commit_receipt(status: str, *, reason: str | None = None, sqlite: bool = False, lesson: bool = False) -> str:
    """One line a host can print. Only a committed row is a fact."""

    if status == "committed":
        return COMMITTED_FACT_RECEIPT
    if status == "confirmation_required":
        return "needs confirmation."
    if status == "review_required":
        if sqlite:
            place = "`alice-memory review`"
        elif lesson:
            place = "`alice_memory_correct`"
        else:
            place = "the review console"
        return f"Waiting for owner review. The owner can approve or reject it using {place}."
    if status == "rejected" and reason == "sensitivity_above_agent_ceiling":
        return SENSITIVITY_ABOVE_CEILING_RECEIPT
    if status == "rejected" and reason == RULE_REQUIRES_PUBLISHER:
        return RULE_PUBLISHER_MESSAGE
    if status == "rejected":
        return "rejected."
    return "not recorded as a fact."


def _reject_agent_commit_above_sensitivity_ceiling(
    *,
    identity: AgentIdentity | None,
    base_decision: PolicyDecision,
    mode: str,
    status: str,
    reasons: list[str],
) -> tuple[str, str]:
    """Refuse an agent write the caller is not cleared to store.

    Runs after the confidence and sensitivity gates and before promotion.
    Promotion does not lift a rejection. A keyless call with an agent
    identity is an agent here; the owner is ``identity is None``.
    """

    if identity is None or "restricted_sensitivity_filtered" not in base_decision.reasons:
        return mode, status
    # Leave a refusal the policy engine or the credential check already
    # recorded. Replacing it would tell the owner they can store a
    # credential, or hide the reason the caller was stopped.
    if mode == "reject" and any(reason in _KEPT_REJECTION_REASONS for reason in reasons):
        return mode, status
    reasons.append("sensitivity_above_agent_ceiling")
    return "reject", "rejected"


def _block_capture_above_sensitivity_ceiling(
    identity: AgentIdentity | None, decision: PolicyDecision,
) -> PolicyDecision:
    """Apply the commit ceiling to a capture before recording its decision."""
    if decision.decision == "blocked":
        return decision
    reasons: list[str] = []
    mode, _status = _reject_agent_commit_above_sensitivity_ceiling(
        identity=identity, base_decision=decision, mode="commit", status="committed", reasons=reasons,
    )
    if mode != "reject":
        return decision
    return replace(decision, decision="blocked", reasons=tuple(dict.fromkeys((*decision.reasons, *reasons))))


def _connector_capture_ceiling_decision(identity: AgentIdentity, sensitivity: str) -> PolicyDecision | None:
    """Return only a refusal of the sensitivity chosen for a connector capture."""
    decision = evaluate_agent_policy(identity=identity, action="source.capture", sensitivity_allowed=(sensitivity,))
    blocked = _block_capture_above_sensitivity_ceiling(identity, decision)
    return blocked if "sensitivity_above_agent_ceiling" in blocked.reasons else None


def pending_write_author_agent_id(memory: Mapping[str, object]) -> str | None:
    """The agent recorded as the author of a pending write, if there is one.

    Owner writes leave this empty. A keyless caller can claim an agent id;
    that claim is not checked, so matching it is not protection without keys.
    """

    created_by = memory.get("created_by_agent_id")
    if isinstance(created_by, str) and created_by.strip():
        return created_by.strip()
    agentic = _agentic_metadata(memory)
    identity_record = agentic.get("agent_identity")
    if isinstance(identity_record, Mapping):
        agent_id = identity_record.get("agent_id")
        if isinstance(agent_id, str) and agent_id.strip():
            return agent_id.strip()
    confirmation = agentic.get("confirmation")
    if isinstance(confirmation, Mapping):
        agent_id = confirmation.get("agent_id")
        if isinstance(agent_id, str) and agent_id.strip():
            return agent_id.strip()
    return None


def caller_may_resolve_pending_write(
    identity: AgentIdentity | None,
    memory: Mapping[str, object],
) -> bool:
    """Author, an admin_agent key, or the owner.

    The owner is a keyless call with no agent identity. An admin_agent key
    is ``auth == agent_api_key``; a keyless call that only declares
    ``permission_profile: admin_agent`` is not an admin key. On a keyless
    install the author check is not protection, because the caller can
    declare the author's agent id.
    """

    if identity is None:
        return True
    if identity.auth == "agent_api_key" and identity.permission_profile == "admin_agent":
        return True
    author = pending_write_author_agent_id(memory)
    return author is not None and identity.agent_id == author


def _confirmation_has_expired(confirmation: Mapping[str, object]) -> bool:
    expires_at = confirmation.get("expires_at")
    if not isinstance(expires_at, str):
        return True
    try:
        deadline = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    except ValueError:
        return True
    return deadline.tzinfo is None or deadline < _utc_now()


def resolved_confirmation_record(
    confirmation: Mapping[str, object],
    *,
    outcome: Literal["confirmed", "rejected"],
    terminal_at: str | None = None,
) -> dict[str, object]:
    resolved = {**confirmation, "status": outcome}
    if terminal_at is not None:
        resolved[f"{outcome}_at"] = terminal_at
    return resolved


def caller_may_publish_lesson(identity: AgentIdentity | None) -> bool:
    """Apply the standing used when a lesson is first published."""

    if identity is None or identity.permission_profile == "admin_agent":
        return True
    return identity.no_active_agent_keys and identity.permission_profile in {
        "trusted_local_agent", "project_scoped_agent",
    }


def _block_mutation_above_sensitivity_ceiling(decision: PolicyDecision) -> PolicyDecision:
    """Block a write aimed at one target above the caller's ceiling.

    Recall and list stay ``allowed_with_filtering``. This runs only from
    ``_policy_checked_write``, which is a mutation of one stored row.
    """

    if decision.decision == "blocked" or "restricted_sensitivity_filtered" not in decision.reasons:
        return decision
    return replace(
        decision,
        decision="blocked",
        reasons=tuple(dict.fromkeys((*decision.reasons, "sensitivity_above_agent_ceiling"))),
    )


_VerbT = TypeVar("_VerbT", bound=Callable[..., Any])


def _held_to_the_callers_read_fence(verb: _VerbT) -> _VerbT:
    """Hold the memory rows a verb returns to the read fence of the caller it was called for.

    A verb hands the row it changed back to its caller (``{"memory": row, ...}``), and the row carries the quotes the
    memory saved from its sources: ``metadata_json.provenance``, ``replacement_provenance`` and
    ``agentic_memory.conversation_excerpt``. A source may have been reclassified or archived since the link was made,
    so the verb asks the caller's current permission on each source the memory cites, through
    ``SavedProvenanceReader``, and withholds what it may not read. The caller is the verb's own ``identity`` argument,
    which every surface already passes for the policy check; a call with no identity is the owner's and is returned
    as it was.

    Every surface that calls a verb (the MCP tools, the legacy aliases, the HTTP routes) gets this by calling it.
    """

    @wraps(verb)
    def held(self: VNextMemoryCommitService, *args: Any, **kwargs: Any) -> Any:
        result = verb(self, *args, **kwargs)
        identity = kwargs.get("identity")
        if identity is None:
            return result
        shown = SavedProvenanceReader(self.store, fence=SourceReadFence.for_identity(identity)).tree(result)
        if isinstance(shown, dict) and "rule" in shown:
            memory = shown.get("memory")
            value = memory.get("value") if isinstance(memory, Mapping) else None
            if isinstance(value, Mapping) and "rule" in value:
                shown = {**shown, "rule": value["rule"]}
        return shown

    held.held_to_the_callers_read_fence = True  # type: ignore[attr-defined]
    return cast(_VerbT, held)


class VNextMemoryCommitService:
    def __init__(
        self,
        store: PostgresVNextStore,
        *,
        defer_embeddings: bool = False,
        promotion_settings: PromotionSettings | None = None,
        owner_verified: bool = False,
        no_active_agent_keys: bool = False,
    ):
        self.store = store
        self._defer_embeddings = defer_embeddings
        # Only an adapter that enforced a credential on this request may set
        # this. The default is False, so a surface that never authenticates
        # anybody cannot promote an identity-less caller to owner standing by
        # doing nothing, which is how MCP and the CLI reached the top trust
        # level with no credential at all.
        self._owner_verified = owner_verified
        self._no_active_agent_keys = no_active_agent_keys
        self._explicit_promotion_settings = promotion_settings
        # Resolution is deferred to first use. The service is constructed on
        # every memory API call, including undo, forget, expire, audit and
        # recent_commits, none of which consult a persona. Resolving eagerly
        # made a deployment that has configured nothing pay a charter read on
        # all of them; resolving here means only commit pays it, once.
        self._resolved_promotion_settings: PromotionSettings | None = None
        self._promotion_settings_resolved = False
        self._deferred_embedding_inputs: list[DeferredMemoryEmbedding] = []

    @property
    def promotion_settings(self) -> PromotionSettings | None:
        """Effective settings, resolved once and cached for this instance."""

        if self._explicit_promotion_settings is not None:
            return self._explicit_promotion_settings
        if not self._promotion_settings_resolved:
            self._resolved_promotion_settings = load_promotion_settings(
                brain_charter=_brain_charter_row(self.store)
            )
            self._promotion_settings_resolved = True
        return self._resolved_promotion_settings

    @property
    def deferred_embedding_inputs(self) -> tuple[DeferredMemoryEmbedding, ...]:
        """Immutable embedding snapshots collected for post-commit processing."""

        return tuple(self._deferred_embedding_inputs)

    def _attach_or_defer_memory_embedding(
        self,
        memory: Mapping[str, object],
        *,
        actor_type: str,
        actor_id: str | None,
        trace_id: str | None,
    ) -> None:
        """Embed a row that recall can return, now or after the commit.

        Called for a row that is active (a direct commit, a correction, a
        confirmation, an approval). Never for a candidate or a row waiting for
        confirmation: those are embedded when they become active.
        ``prepare_memory_embeddings`` refuses any row recall cannot return, so a
        row offered here by mistake is withheld and not sent.
        """
        if self._defer_embeddings:
            self._deferred_embedding_inputs.append(DeferredMemoryEmbedding.from_memory(memory))
            return
        attach_memory_embedding(
            self.store,
            memory,
            actor_type=actor_type,
            actor_id=actor_id,
            trace_id=trace_id,
        )

    def _require_transition(self, operation: str, current_status: str) -> str:
        """Route a lifecycle mutation through the central transition table.

        Returns the resulting row status and raises the service's own
        validation error (so every interface surfaces a consistent type) when
        the transition is illegal from ``current_status``.
        """
        try:
            return resolve_transition(operation, current_status)
        except LifecycleTransitionError as exc:
            raise MemoryStateError(str(exc)) from exc

    def lock_supersession_graph(self) -> None:
        """Acquire the transaction-scoped lifecycle lock before any row lock.

        PostgreSQL row locks and the per-user advisory lock must always be
        acquired in this order. The lock serializes supersession-graph writes
        plus consolidation candidate/member invalidation, preventing both
        row-to-graph and candidate-to-member/member-to-candidate inversions.
        PostgreSQL transaction advisory locks are re-entrant, so adapters may
        safely establish this boundary before delegating to a service method.
        """
        lock_graph_mutation = getattr(self.store, "lock_graph_mutation", None)
        if callable(lock_graph_mutation):
            lock_graph_mutation()

    def require_valid_supersession_successor(
        self,
        successor: Mapping[str, object],
        *,
        allow_pending_consolidation: bool = False,
    ) -> None:
        """Require a successor that can truthfully become the chain head.

        Normal replacements must already be accepted/live. A consolidation
        candidate is the sole exception: its candidate/needs_review status is
        permitted only inside the same atomic acceptance transaction that
        promotes it after retiring its reviewed members.
        """
        status = str(successor.get("status") or "")
        allowed = SUPERSESSION_SUCCESSOR_STATUSES
        if allow_pending_consolidation:
            allowed = allowed | frozenset(CONSOLIDATION_ACCEPTABLE_STATUSES)
        if status not in allowed:
            raise VNextMemoryCommitValidationError(
                f"superseding memory must be an accepted live successor; got status '{status or 'unknown'}'"
            )

    def _guard_supersession_acyclic(
        self,
        *,
        memory: VNextRow,
        successor: VNextRow,
        allow_pending_consolidation: bool = False,
    ) -> None:
        """Reject recording ``memory`` superseded-by ``successor`` when cyclic.

        Re-superseding a row back to one of its own predecessors would create
        an ``A -> B -> A`` supersession cycle and corrupt the audit chain.

        Concurrent supersessions on disjoint row pairs could each pass an
        unlocked cycle check and together close a cycle (e.g. ``A->B`` and
        ``C->D`` committing over pre-existing ``B->C`` and ``D->A``). A
        per-user, transaction-scoped advisory lock serializes graph mutation so
        the second supersession's check sees the first's committed edge. The
        public supersession entry points acquire that lock before any row lock
        and hold it through the edge write in the same transaction. The chain
        walk also fails closed when it cannot verify acyclicity within its hop
        bound (audit 2 P1 #1).
        """
        self.require_valid_supersession_successor(
            successor,
            allow_pending_consolidation=allow_pending_consolidation,
        )
        try:
            would_cycle = supersession_would_cycle(
                memory_id=str(memory["id"]),
                successor=successor,
                load_memory=self.store.get_memory,
                read_pointer=_supersession_pointer,
            )
        except LifecycleTransitionError as exc:
            raise VNextMemoryCommitValidationError(str(exc)) from exc
        if would_cycle:
            raise VNextMemoryCommitValidationError(
                "cannot supersede a memory with one of its own predecessors; that would create a supersession cycle"
            )

    def evaluate_policy(
        self,
        *,
        identity: AgentIdentity | None,
        request: MemoryCommitRequest,
        record: bool = True,
    ) -> MemoryCommitPolicyDecision:
        if record:
            self._upsert_identity(identity)
        base_decision = evaluate_agent_policy(
            identity=identity,
            action="memory.commit",
            domains=(request.domain,),
            sensitivity_allowed=(request.sensitivity,),
            project_scope=request.project_scope,
        )
        if record:
            _append_policy_decision(self.store, identity=identity, decision=base_decision)
        settings = self.promotion_settings
        return evaluate_memory_commit_policy(
            identity=identity,
            request=request,
            policy_decision=base_decision,
            promotion_settings=settings,
            no_active_agent_keys=self._no_active_agent_keys,
            # Only computed when a persona is configured, so an unconfigured
            # deployment issues no extra query on any path.
            writer_trust=(
                writer_trust_for_commit(identity=identity, owner_verified=self._owner_verified)
                if settings is not None
                else "unverified"
            ),
        )

    @_held_to_the_callers_read_fence
    def commit(
        self,
        *,
        identity: AgentIdentity | None,
        request: MemoryCommitRequest,
    ) -> JsonObject:
        _object_tuple(request.source_refs)
        if request.rule is not None:
            self.lock_supersession_graph()
        existing = self._idempotent_memory(request.idempotency_key)
        if existing is not None and request.rule is None:
            return self._with_commit_receipt(self._idempotent_replay(memory=existing, request=request, identity=identity))

        decision = self.evaluate_policy(identity=identity, request=request, record=request.rule is None)
        attachable: AttachableSources | None = None
        replaces: VNextRow | None = None
        if request.rule is not None:
            if decision.write_mode != "reject":
                if existing is None:
                    attachable = resolve_attachable_sources(
                        self.store, request.source_refs, fence=SourceReadFence.for_identity(identity),
                    )
                if not caller_may_publish_lesson(identity):
                    decision = self._rule_commit_refusal(decision, RULE_REQUIRES_PUBLISHER)
                elif decision.write_mode != "commit":
                    decision = self._rule_commit_refusal(decision, RULE_CANNOT_WAIT)
                elif existing is not None:
                    return self._with_commit_receipt(self._idempotent_replay(memory=existing, request=request, identity=identity))
                elif request.rule.replaces is not None:
                    replaces = self._rule_replacement_target(request.rule.replaces, identity)
            self._upsert_identity(identity)
            _append_policy_decision(self.store, identity=identity, decision=decision.policy_decision)
        if decision.write_mode == "reject":
            self._append_decision_event(identity=identity, request=request, decision=decision, target_id=None)
            return self._with_commit_receipt(
                {
                    "status": "rejected",
                    "write_mode": "reject",
                    "reason": decision.reason,
                    "reasons": list(decision.reasons),
                    "policy_decision": decision.to_record(),
                }
            )
        # Every source id the request names is checked against the caller's
        # read fence before anything is written, in every write mode: a
        # pending write stores the ref on the row just as a committed one does.
        # A missing, deleted or out-of-fence source raises one error. It comes
        # after the rejection above, so a refused caller is told nothing about
        # which ids exist.
        if attachable is None:
            attachable = resolve_attachable_sources(
                self.store,
                request.source_refs,
                fence=SourceReadFence.for_identity(identity),
            )
        try:
            if decision.write_mode == "confirm_inline":
                return self._with_commit_receipt(
                    self._create_confirmation(identity=identity, request=request, decision=decision)
                )
            if decision.write_mode == "propose_review":
                return self._with_commit_receipt(
                    self._create_review_candidate(identity=identity, request=request, decision=decision)
                )
            return self._with_commit_receipt(
                self._create_committed_memory(
                    identity=identity,
                    request=request,
                    decision=decision,
                    confirmed_inline=False,
                    attachable_sources=attachable,
                    replaces=replaces,
                )
            )
        except _IdempotentReplaySignal as replay:
            try:
                replayed = self._idempotent_replay(
                    memory=replay.memory,
                    request=request,
                    identity=identity,
                )
            except IdempotencyKeyConflictError as exc:
                # A plain validation error leaves this transaction, so the
                # writes that lost the insert race roll back.
                raise VNextMemoryCommitValidationError(str(exc)) from None
            return self._with_commit_receipt(replayed)

    def _with_commit_receipt(self, payload: JsonObject) -> JsonObject:
        from alicebot_api.sqlite_store import SQLiteVNextStore

        reason = payload.get("reason")
        return {
            **payload,
            "receipt": memory_commit_receipt(
                str(payload.get("status") or ""),
                reason=str(reason) if isinstance(reason, str) else None,
                sqlite=isinstance(self.store, SQLiteVNextStore),
                lesson="lesson" in payload,
            ),
        }

    @staticmethod
    def _rule_commit_refusal(decision: MemoryCommitPolicyDecision, reason: str) -> MemoryCommitPolicyDecision:
        policy = replace(
            decision.policy_decision,
            decision="blocked",
            reasons=(*decision.policy_decision.reasons, reason),
            review_required=False,
        )
        return replace(
            decision, write_mode="reject", status="rejected", reason=reason, reasons=(*decision.reasons, reason),
            requires_confirmation=False, requires_dashboard_review=False, policy_decision=policy,
        )

    def _rule_replacement_target(self, memory_id: str, identity: AgentIdentity | None) -> VNextRow:
        from alicebot_api.vnext_label_guard import outside_caller_limits

        self.store.lock_label_writes()
        row = self.store.get_memory_for_update(memory_id)
        if (
            row is None or row.get("status") != "active" or row.get("deleted_at") is not None
            or commit_block_kind(row) != "rule" or outside_caller_limits(self.store, identity, "memory", row)
        ):
            raise MemoryNotFoundError("active rule was not found")
        valid_to = row.get("valid_to")
        if valid_to is not None:
            try:
                expired = datetime.fromisoformat(_valid_to_iso(valid_to)) <= _utc_now()
            except VNextMemoryCommitValidationError:
                expired = True
            if expired:
                raise MemoryNotFoundError("active rule was not found")
        return row

    @_held_to_the_callers_read_fence
    def confirm(
        self,
        *,
        identity: AgentIdentity | None,
        confirmation_id: str,
        action: str = "confirm",
        canonical_text: str | None = None,
        rationale: str | None = None,
    ) -> JsonObject:
        self.lock_supersession_graph()
        normalized_action = action.strip().casefold()
        if normalized_action not in {"confirm", "reject", "edit"}:
            raise VNextMemoryCommitValidationError("confirmation action must be confirm, reject, or edit")
        memory = self._memory_by_confirmation_id(confirmation_id)
        if memory is None:
            raise MemoryNotFoundError("confirmation was not found")
        get_memory_for_update = getattr(self.store, "get_memory_for_update", None)
        if callable(get_memory_for_update):
            locked = get_memory_for_update(str(memory["id"]))
            if locked is None:
                raise MemoryNotFoundError("confirmation was not found")
            memory = locked
        # Authorization first, then the pending check, then S4.4's credential
        # check on the accept or reject write. Authorization is the whole
        # policy: who may resolve the write, the caller's project scope and
        # permission profile, and the sensitivity ceiling (a reject of a
        # pending write stays allowed above it, because it stores nothing).
        # A refused caller gets an audit event and is not told whether the
        # row is pending, answered or expired. An authorized confirm of a row
        # that is not pending still raises before any write.
        if not caller_may_resolve_pending_write(identity, memory):
            self._refuse_unauthorized_pending_resolver(identity=identity, memory=memory)
        # A confirmation is named by its token and not by the id of a row, so a refusal stays a refusal here.
        self.refuse_unauthorized_write(
            identity=identity,
            action="memory.confirm",
            memory=memory,
            allow_above_ceiling=normalized_action == "reject",
            answer_as_missing=False,
        )
        confirmation_now = _agentic_metadata(memory).get("confirmation")
        confirmation_status = confirmation_now.get("status") if isinstance(confirmation_now, Mapping) else None
        if normalized_action in {"confirm", "edit"} and confirmation_status != "pending":
            raise MemoryStateError("confirmation is not pending")
        # Reject of the caller's own pending write stays allowed above the
        # ceiling: it stores nothing. Every other mutation is blocked.
        confirmation_decision = self._policy_checked_write(
            identity=identity,
            action="memory.confirm",
            memory=memory,
            allow_above_ceiling=normalized_action == "reject",
            answer_as_missing=False,
        )
        metadata = _memory_metadata(memory)
        agentic = _agentic_metadata(memory)
        confirmation_value = agentic.get("confirmation")
        confirmation = dict(confirmation_value) if isinstance(confirmation_value, Mapping) else {}
        if confirmation.get("status") != "pending":
            replay = self._replay_confirmation(
                identity=identity,
                memory=memory,
                confirmation=confirmation,
                confirmation_id=confirmation_id,
                action=normalized_action,
            )
            if replay is not None:
                return replay
            raise MemoryStateError("confirmation is not pending")

        actor_type = "agent" if identity is not None else "user"
        actor_id = identity.agent_id if identity is not None else None
        if _confirmation_has_expired(confirmation):
            # Expiration is a lifecycle decision, not a silent metadata
            # cleanup. Validate the row independently and preserve a full
            # revision/event trail just like explicit confirmation actions.
            self._require_transition(
                CONFIRM_EXPIRE,
                str(memory.get("status") or ""),
            )
            now = _utc_iso()
            confirmation["status"] = "expired"
            confirmation["expired_at"] = now
            agentic["confirmation"] = confirmation
            agentic["status"] = "rejected"
            agentic["lifecycle_status"] = "confirmation_expired"
            updated = self.store.update_memory(
                memory_id=str(memory["id"]),
                patch={
                    "status": "rejected",
                    "last_reviewed_at": now,
                    "metadata_json": {**metadata, "agentic_memory": agentic},
                },
                actor_type=actor_type,
            )
            expiry_reason = default_memory_decision_reason("agentic_memory_confirmation_expired")
            self.store.append_revision(
                {
                    "memory_id": str(updated["id"]),
                    "memory_key": str(updated["memory_key"]),
                    "previous_value": memory.get("value"),
                    "new_value": updated.get("value"),
                    "source_event_ids": updated.get("source_event_ids"),
                    "revision_type": "rejected",
                    "action": "agentic_memory_confirmation_expired",
                    "text_before": str(memory.get("canonical_text") or ""),
                    "text_after": str(updated.get("canonical_text") or ""),
                    "reason": expiry_reason,
                    "actor_type": actor_type,
                    "actor_id": actor_id,
                    "metadata_json": {
                        "confirmation_id": confirmation_id,
                        "action": "expire",
                        "expired_at": now,
                    },
                },
                actor_type=actor_type,
            )
            append_event(
                self.store,
                event_type="agent.memory_confirmation_expired",
                actor_type=actor_type,
                actor_id=actor_id,
                target_type="memory",
                target_id=str(updated["id"]),
                trace_id=str(agentic.get("trace_id") or "") or None,
                payload={
                    "confirmation_id": confirmation_id,
                    "action": "expire",
                    "status": "rejected",
                    "expired_at": now,
                },
            )
            return {
                "status": "rejected",
                "write_mode": "confirm_inline",
                "confirmation_id": confirmation_id,
                "reason": "confirmation_expired",
                "memory": updated,
            }

        # The nested flag says "pending"; the row's lifecycle status must
        # independently agree that this row still awaits confirmation. A review
        # rejection/supersession that retired the row (while leaving the flag
        # pending) must not be confirmable back to active.
        self._require_transition(
            CONFIRM_REJECT if normalized_action == "reject" else CONFIRM_ACCEPT,
            str(memory.get("status") or ""),
        )

        previous_text = str(memory.get("canonical_text") or "")
        # A memory that carries a lesson is never confirmed with new text: the
        # block and the derived text would disagree. A confirm without new
        # text works and keeps the block.
        refuse_lesson_mutation(memory, with_text=canonical_text is not None)
        if normalized_action != "reject":
            activation = rule_activation_decision(memory, identity, confirmation_decision)
            if activation is not confirmation_decision:
                self._record_write_decision(identity=identity, decision=activation, memory=memory)
        next_text = (
            _normalized_text(canonical_text, field_name="canonical_text")
            if canonical_text is not None
            else previous_text
        )
        now = _utc_iso()
        if normalized_action == "reject":
            confirmation = resolved_confirmation_record(confirmation, outcome="rejected")
            next_status = "rejected"
            response_status = "rejected"
            event_type = "agent.memory_confirmation_rejected"
            revision_type = "rejected"
        else:
            confirmation = resolved_confirmation_record(confirmation, outcome="confirmed")
            next_status = "active"
            response_status = "committed"
            event_type = "agent.memory_confirmed"
            revision_type = "corrected" if normalized_action == "edit" else "promoted"

        # The credential floor, before anything is written. Until 2026-09-22
        # confirm(action=edit), and confirm with canonical_text, rewrote the
        # row's text with no credential check, so a secret the commit gate
        # rejects became active here. An accept is an activation: the shared
        # activation check reads the title, text and summary the row will
        # carry once active, plus the rationale persisted with it (ruling C2).
        # A reject always completes (ruling C6): a rationale, or a
        # caller-supplied canonical_text, that carries credential material is
        # stored as a fixed placeholder and the response says so.
        rationale_withheld = False
        text_withheld = False
        if next_status == "active":
            title_after = next_text[:120] if normalized_action == "edit" else str(memory.get("title") or "")
            refuse_credential_activation(
                title_after, next_text, next_text[:280], rationale, error=VNextMemoryCommitValidationError
            )
        else:
            rationale, rationale_withheld = withhold_credential_text(rationale)
            if canonical_text is not None:
                withheld_text, text_withheld = withhold_credential_text(next_text, TEXT_WITHHELD_PLACEHOLDER)
                next_text = withheld_text or ""

        agentic["confirmation"] = confirmation
        agentic["status"] = response_status
        agentic["lifecycle_status"] = "inline_confirmed" if next_status == "active" else "confirmation_rejected"
        agentic["confirmed_at"] = now if next_status == "active" else None
        if rationale is not None:
            agentic["confirmation_rationale"] = rationale
        patch: JsonObject = {
            "status": next_status,
            "metadata_json": {**metadata, "agentic_memory": agentic},
            "last_reviewed_at": now,
        }
        if next_status == "active":
            current_value = memory.get("value")
            value_payload = dict(current_value) if isinstance(current_value, dict) else {}
            patch.update(
                {
                    "canonical_text": next_text,
                    "summary": next_text[:280],
                    "value": {**value_payload, "text": next_text},
                    "confirmation_status": "confirmed",
                    "last_confirmed_at": now,
                }
            )
            if normalized_action == "edit":
                patch["title"] = next_text[:120]
        updated = self.store.update_memory(memory_id=str(memory["id"]), patch=patch, actor_type=actor_type)
        if next_status == "active":
            self._refresh_memory_derived_state(
                memory=updated,
                identity=identity,
                trace_id=str(agentic.get("trace_id") or "") or None,
                stage="inline_confirmation_accepted",
                replace_entity_links=normalized_action == "edit",
            )
        self.store.append_revision(
            {
                "memory_id": str(updated["id"]),
                "memory_key": str(updated["memory_key"]),
                "previous_value": memory.get("value"),
                "new_value": updated.get("value"),
                "source_event_ids": updated.get("source_event_ids"),
                "revision_type": revision_type,
                "action": f"agentic_memory_confirm_{normalized_action}",
                "text_before": previous_text,
                "text_after": next_text,
                "reason": rationale or default_memory_decision_reason(f"agentic_memory_confirm_{normalized_action}"),
                "actor_type": actor_type,
                "actor_id": actor_id,
                "metadata_json": {
                    "confirmation_id": confirmation_id,
                    "action": normalized_action,
                    "last_confirmed_at_refreshed": next_status == "active",
                },
            },
            actor_type=actor_type,
        )
        append_event(
            self.store,
            event_type=event_type,
            actor_type=actor_type,
            actor_id=actor_id,
            target_type="memory",
            target_id=str(updated["id"]),
            trace_id=str(agentic.get("trace_id") or ""),
            payload={"confirmation_id": confirmation_id, "action": normalized_action, "status": response_status},
        )
        response: JsonObject = {
            "status": response_status,
            "write_mode": "confirm_inline",
            "confirmation_id": confirmation_id,
            "memory": updated,
            **({"lesson": stored_lesson} if (stored_lesson := lesson_from_memory(updated)) is not None else {}),
        }
        if next_status != "active":
            response["rationale_withheld"] = rationale_withheld
            response["text_withheld"] = text_withheld
        return response

    def _replay_confirmation(
        self,
        *,
        identity: AgentIdentity | None,
        memory: VNextRow,
        confirmation: Mapping[str, object],
        confirmation_id: str,
        action: str,
    ) -> JsonObject | None:
        """Handle a repeated reject idempotently.

        Confirm of a row that is not pending is refused in ``confirm``
        before this runs, and it writes nothing. Re-rejecting an
        already-rejected or expired confirmation is a no-op replay.
        Mismatched actions still raise in the caller.
        """
        status = confirmation.get("status")
        if status in {"rejected", "expired"} and action == "reject":
            return {
                "status": "rejected",
                "write_mode": "confirm_inline",
                "confirmation_id": confirmation_id,
                "memory": memory,
                "idempotent_replay": True,
            }
        return None

    def _refresh_last_confirmed(
        self,
        *,
        identity: AgentIdentity | None,
        memory: VNextRow,
        action: str,
        reason: str,
        metadata: JsonObject | None = None,
    ) -> VNextRow:
        """Set ``last_confirmed_at`` to now on an accepted memory.

        Every confirm/accept path must bump ``last_confirmed_at`` because the
        staleness sweep reads it as the freshness signal for working-state
        memory types. The write is idempotent (repeating it only moves the
        timestamp forward) and is always noted with a revision.
        """
        actor_type = "agent" if identity is not None else "user"
        actor_id = identity.agent_id if identity is not None else None
        now = _utc_iso()
        updated = self.store.update_memory(
            memory_id=str(memory["id"]),
            patch={"last_confirmed_at": now, "last_reviewed_at": now},
            actor_type=actor_type,
        )
        self.store.append_revision(
            {
                "memory_id": str(updated["id"]),
                "memory_key": str(updated["memory_key"]),
                "previous_value": memory.get("value"),
                "new_value": updated.get("value"),
                "source_event_ids": updated.get("source_event_ids"),
                "revision_type": "edited",
                "action": action,
                "text_before": str(memory.get("canonical_text") or ""),
                "text_after": str(updated.get("canonical_text") or ""),
                "reason": reason,
                "actor_type": actor_type,
                "actor_id": actor_id,
                "metadata_json": {
                    **(metadata or {}),
                    "last_confirmed_at_refreshed": True,
                    "last_confirmed_at": now,
                },
            },
            actor_type=actor_type,
        )
        return updated

    @_held_to_the_callers_read_fence
    def undo(
        self,
        *,
        identity: AgentIdentity | None,
        memory_id: str | None = None,
        reason: str | None = None,
        superseded_by_memory_id: str | None = None,
    ) -> JsonObject:
        """Retire a commit; optionally link the memory that replaces it.

        When ``superseded_by_memory_id`` names the replacement (the usual
        replace-then-undo correction pattern), both rows get real
        supersession pointer columns -- ``superseded_by`` on the retired
        row and ``supersedes`` on the replacement -- plus metadata_json
        copies for backward compatibility, so the supersession chain in
        audit/explain can answer "what did I believe before".
        """
        # Every lifecycle mutation shares the same graph -> row boundary,
        # including undo without an explicit successor because it invalidates
        # derived consolidation candidates.
        self.lock_supersession_graph()
        get_memory_for_update = getattr(self.store, "get_memory_for_update", None)
        memory = self.store.get_memory(memory_id) if memory_id else self._latest_agentic_commit(identity)
        if memory is None:
            raise MemoryNotFoundError("memory was not found")
        if callable(get_memory_for_update):
            locked = get_memory_for_update(str(memory["id"]))
            if locked is None:
                raise MemoryNotFoundError("memory was not found")
            memory = locked
        self.refuse_unauthorized_write(identity=identity, action="memory.undo", memory=memory)
        _require_project_update_decision_path(memory)
        self._policy_checked_write(identity=identity, action="memory.undo", memory=memory)
        successor: VNextRow | None = None
        if superseded_by_memory_id is not None:
            successor = (
                get_memory_for_update(superseded_by_memory_id)
                if callable(get_memory_for_update)
                else self.store.get_memory(superseded_by_memory_id)
            )
            from alicebot_api.vnext_label_guard import outside_caller_limits

            # A successor the caller may not read is a successor that does not exist, and it is reported the same way:
            # with a plain error, so the call leaves the trace of a missing successor and no other. The pointer would
            # write to the successor, and a refusal would repeat its labels.
            if successor is None or outside_caller_limits(self.store, identity, "memory", successor):
                raise MemoryNotFoundError("superseding memory was not found")
            if str(successor["id"]) == str(memory["id"]):
                raise VNextMemoryCommitValidationError("a memory cannot supersede itself")
            self.refuse_unauthorized_write(identity=identity, action="memory.undo", memory=successor, retirement_target=False)
            _require_project_update_decision_path(successor)
            self._policy_checked_write(identity=identity, action="memory.undo", memory=successor, retirement_target=False)
        # A retirement always completes (owner ruling R2): a reason carrying
        # credential material is stored as the fixed placeholder.
        default_reason = default_memory_decision_reason("agentic_memory_undo")
        reason_text, rationale_withheld = withhold_credential_text(reason or default_reason)
        result = self._transition_memory(
            identity=identity,
            memory=memory,
            operation=UNDO,
            lifecycle_status="undone",
            next_status="superseded",
            event_type="agent.memory_undone",
            revision_type="superseded",
            action="agentic_memory_undo",
            reason=reason_text or default_reason,
            superseded_by=successor,
        )
        result["rationale_withheld"] = rationale_withheld or bool(result.get("rationale_withheld"))
        return result

    @_held_to_the_callers_read_fence
    def correct(
        self,
        *,
        identity: AgentIdentity | None,
        memory_id: str,
        canonical_text: str,
        reason: str | None = None,
    ) -> JsonObject:
        self.lock_supersession_graph()
        get_memory_for_update = getattr(self.store, "get_memory_for_update", None)
        memory = (
            get_memory_for_update(memory_id) if callable(get_memory_for_update) else self.store.get_memory(memory_id)
        )
        identity = lesson_mutation_fence(identity)
        if memory is None or outside_lesson_review_standing(memory, identity):
            raise MemoryNotFoundError("memory was not found")
        self.refuse_unauthorized_write(identity=identity, action="memory.correct", memory=memory)
        # A memory that carries a lesson is never corrected: the block and the
        # derived text would disagree. Every identity is refused; the lesson
        # changes by rejecting the memory and recording a new one.
        refuse_lesson_mutation(memory, with_text=True)
        _require_project_update_decision_path(memory)
        status = str(memory.get("status") or "")
        agentic = _agentic_metadata(memory)
        confirmation = agentic.get("confirmation")
        pending_confirmation = (
            confirmation
            if status == "needs_review" and isinstance(confirmation, Mapping) and confirmation.get("status") == "pending"
            else None
        )
        consolidation = is_pending_consolidation_candidate(memory)
        review_standing = False
        if status in {"candidate", "needs_review", "private_only"} and not consolidation:
            review_standing = self._authorize_waiting_correction(
                identity=identity, memory=memory, confirmation=pending_confirmation
            )
        self._policy_checked_write(identity=identity, action="memory.correct", memory=memory)
        # Retirement is terminal: correcting a superseded/rejected/archived row
        # is rejected here through the central transition table (which also
        # keeps the message stable for callers that match on it).
        self._require_transition(CORRECT, status)
        metadata = _memory_metadata(memory)
        if consolidation:
            raise VNextMemoryCommitValidationError(
                "consolidation candidates must be approved through accept_consolidation"
            )
        next_text = _normalized_text(canonical_text, field_name="canonical_text")
        # The credential floor, before anything is written, on the row as it
        # will be stored. Until 2026-09-22 correct() rewrote title and text
        # with no credential check, so a secret the commit gate rejects was
        # stored active and recalled. A correction leaves the row active, so
        # it is an activation: title and summary are derived from the new
        # text and dropped as copies; the reason is persisted in the
        # corrections history and the revision, so it is read with the row.
        refuse_credential_activation(
            next_text[:120], next_text, next_text[:280], reason, error=VNextMemoryCommitValidationError
        )
        self._invalidate_pending_derived_candidates(
            member_id=str(memory["id"]),
            identity=identity,
            reason="source memory was corrected after the derived candidate was proposed",
        )
        now = _utc_iso()
        if pending_confirmation is not None:
            agentic["confirmation"] = resolved_confirmation_record(
                pending_confirmation, outcome="confirmed", terminal_at=now if review_standing else None
            )
        correction = {"corrected_at": now, "reason": reason, "previous_text": memory.get("canonical_text")}
        corrections_value = agentic.get("corrections")
        history = list(corrections_value) if isinstance(corrections_value, list) else []
        history.append(correction)
        agentic["corrections"] = history
        agentic["lifecycle_status"] = "corrected"
        # A correction that promotes a candidate/needs_review row to active is
        # an explicit accept of the new text: the row must not stay unconfirmed
        # or review_required, or later gates see an inconsistent active state.
        agentic["requires_dashboard_review"] = False
        next_metadata: JsonObject = {**metadata, "review_required": False, "agentic_memory": agentic}
        actor_type = "agent" if identity is not None else "user"
        actor_id = identity.agent_id if identity is not None else None
        current_value = memory.get("value")
        value_payload = dict(current_value) if isinstance(current_value, dict) else {}
        updated = self.store.update_memory(
            memory_id=str(memory["id"]),
            patch={
                "status": "active",
                "confirmation_status": "confirmed",
                "title": next_text[:120],
                "canonical_text": next_text,
                "summary": next_text[:280],
                "value": {**value_payload, "text": next_text},
                "metadata_json": next_metadata,
                # A correction is an explicit accept of the new text, so it
                # refreshes the staleness sweep's freshness signal.
                "last_confirmed_at": now,
                "last_reviewed_at": now,
            },
            actor_type=actor_type,
        )
        self._refresh_memory_derived_state(
            memory=updated,
            identity=identity,
            trace_id=str(agentic.get("trace_id") or "") or None,
            stage="correction",
            replace_entity_links=True,
        )
        self.store.append_revision(
            {
                "memory_id": str(updated["id"]),
                "memory_key": str(updated["memory_key"]),
                "previous_value": memory.get("value"),
                "new_value": updated.get("value"),
                "source_event_ids": updated.get("source_event_ids"),
                "revision_type": "corrected",
                "action": "agentic_memory_correct",
                "text_before": str(memory.get("canonical_text") or ""),
                "text_after": next_text,
                "reason": reason or "Agentic memory correction.",
                "actor_type": actor_type,
                "actor_id": actor_id,
                "metadata_json": {"lifecycle_status": "corrected", "last_confirmed_at_refreshed": True},
            },
            actor_type=actor_type,
        )
        append_event(
            self.store,
            event_type="agent.memory_corrected",
            actor_type=actor_type,
            actor_id=actor_id,
            target_type="memory",
            target_id=str(updated["id"]),
            payload={"lifecycle_status": "corrected"},
        )
        return {"status": "committed", "write_mode": "commit", "memory": updated}

    def _authorize_waiting_correction(
        self,
        *,
        identity: AgentIdentity | None,
        memory: Mapping[str, object],
        confirmation: Mapping[str, object] | None,
    ) -> bool:
        """Return whether review standing, rather than inline confirmation, authorizes the correction."""
        review = self._write_policy_decision(identity=identity, action="memory.review", memory=memory)
        if review.decision != "blocked":
            return True

        reason = PENDING_WRITE_RESOLVER_REASON
        if confirmation is not None:
            confirm = self._write_policy_decision(identity=identity, action="memory.confirm", memory=memory)
            if confirm.decision != "blocked":
                if not _confirmation_has_expired(confirmation):
                    return False
                reason = "confirmation_expired"

        correction = self._write_policy_decision(identity=identity, action="memory.correct", memory=memory)
        refusal = replace(correction, decision="blocked", reasons=(*correction.reasons, reason))
        self._record_write_decision(identity=identity, decision=refusal, memory=memory)
        return False

    @_held_to_the_callers_read_fence
    def forget(
        self,
        *,
        identity: AgentIdentity | None,
        memory_id: str,
        reason: str | None = None,
    ) -> JsonObject:
        self.lock_supersession_graph()
        get_memory_for_update = getattr(self.store, "get_memory_for_update", None)
        memory = (
            get_memory_for_update(memory_id) if callable(get_memory_for_update) else self.store.get_memory(memory_id)
        )
        if memory is None:
            raise MemoryNotFoundError("memory was not found")
        self.refuse_unauthorized_write(identity=identity, action="memory.forget", memory=memory)
        _require_project_update_decision_path(memory)
        self._policy_checked_write(identity=identity, action="memory.forget", memory=memory)
        # A retirement always completes (owner ruling R2).
        default_reason = default_memory_decision_reason("agentic_memory_forget")
        reason_text, rationale_withheld = withhold_credential_text(reason or default_reason)
        result = self._transition_memory(
            identity=identity,
            memory=memory,
            operation=FORGET,
            lifecycle_status="forgotten",
            next_status="superseded",
            event_type="agent.memory_forgotten",
            revision_type="archived",
            action="agentic_memory_forget",
            reason=reason_text or default_reason,
        )
        result["rationale_withheld"] = rationale_withheld or bool(result.get("rationale_withheld"))
        return result

    @_held_to_the_callers_read_fence
    def accept_consolidation_candidate(
        self,
        memory_id: str,
        *,
        reason: str,
        identity: AgentIdentity | None = None,
        decision_channel: str | None = None,
    ) -> JsonObject:
        """Accept a consolidation candidate and execute the proposed merge.

        Acceptance is the promotion decision the consolidation pipeline left
        to reviewers: the candidate is promoted to active (freshness signals
        refreshed, revision 'promoted') and every ``proposed_supersede``
        member is superseded by the accepted row through the existing
        supersession transition (real ``superseded_by`` pointer column,
        status flip, revision, event per member).

        Pointer semantics (``supersedes`` is a single-valued column):

        - ``dedup`` proposals copy the survivor's text verbatim. The accepted
          candidate becomes the one active representative, supersedes every
          original member, and points its single-valued ``supersedes`` column
          at ``survivor_memory_id`` as the canonical content lineage.
        - ``merge`` proposals synthesize new text from every member, so no
          single-member pointer is honest: ``supersedes`` stays NULL and the
          full member list is recorded in ``metadata_json.merged_from``.

        Acceptance is a review decision, so an agent identity is policy
        checked under ``memory.accept_consolidation`` (human reviewers pass ``identity=None``;
        only admin agents may accept). Rejection stays the existing dashboard
        review path -- nothing here handles it. Replaying an acceptance is a
        no-op with a note.
        """
        # Acceptance may retire several graph members. Serialize the graph
        # before locking the candidate or any member rows so every path uses
        # one deadlock-safe advisory-lock -> row-lock order.
        self.lock_supersession_graph()
        get_memory_for_update = getattr(self.store, "get_memory_for_update", None)
        memory = (
            get_memory_for_update(memory_id) if callable(get_memory_for_update) else self.store.get_memory(memory_id)
        )
        if memory is None:
            raise MemoryNotFoundError("memory was not found")
        decision = self._policy_checked_write(
            identity=identity,
            action="memory.accept_consolidation",
            memory=memory,
        )
        metadata = _memory_metadata(memory)
        consolidation_raw = metadata.get("consolidation")
        if not isinstance(consolidation_raw, Mapping):
            raise VNextMemoryCommitValidationError("memory is not a consolidation candidate")
        consolidation = dict(consolidation_raw)
        accepted_record = consolidation.get("accepted")
        if isinstance(accepted_record, Mapping):
            return {
                "status": "accepted",
                "memory": memory,
                "proposal_kind": consolidation.get("proposal_kind"),
                "superseded_member_ids": list(accepted_record.get("superseded_member_ids") or []),
                "skipped_members": list(accepted_record.get("skipped_members") or []),
                "supersedes": memory.get("supersedes") or metadata.get("supersedes"),
                "policy_decision": decision.to_record(),
                "idempotent_replay": True,
                "note": "consolidation candidate was already accepted; replay changed nothing",
            }
        status = str(memory.get("status") or "")
        invalidated_record = consolidation.get("invalidated")
        if status == "stale" and isinstance(invalidated_record, Mapping):
            raise VNextMemoryCommitValidationError("consolidation candidate is stale; regenerate it before acceptance")
        if status not in CONSOLIDATION_ACCEPTABLE_STATUSES:
            raise VNextMemoryCommitValidationError(
                "consolidation candidate must be in candidate or needs_review status"
            )
        reason_text = _normalized_text(reason, field_name="reason")
        # The activation check (ruling C2), before any member is superseded:
        # acceptance makes the candidate's text searchable, and the reason is
        # persisted with it in the metadata, the revision and the event.
        refuse_credential_activation(
            memory.get("title"),
            memory.get("canonical_text"),
            memory.get("summary"),
            reason_text,
            error=VNextMemoryCommitValidationError,
        )
        accepted_id = str(memory["id"])
        actor_type = "agent" if identity is not None else "user"
        actor_id = identity.agent_id if identity is not None else None
        proposal_kind = str(consolidation.get("proposal_kind") or "dedup")
        survivor_raw = consolidation.get("survivor_memory_id")
        survivor_id = str(survivor_raw) if survivor_raw else None
        member_ids = [str(value) for value in (consolidation.get("cluster_member_ids") or []) if value]
        proposed = [
            member_id
            for member_id in dict.fromkeys(
                str(value) for value in (consolidation.get("proposed_supersede") or []) if value
            )
            if member_id != accepted_id
        ]
        if proposal_kind == "dedup":
            # Legacy v0.10.2 proposals omitted the survivor from this list,
            # which promoted a duplicate active copy. Derive the coherent
            # reviewed transition from the authoritative member list.
            proposed = [member_id for member_id in dict.fromkeys(member_ids) if member_id != accepted_id]

        # Lock and validate the entire reviewed input set before the first
        # supersession. A correction, retirement, or content edit after the
        # proposal was generated invalidates the review decision; the operator
        # must regenerate rather than apply stale intent.
        snapshot_rows = consolidation.get("member_snapshots")
        candidate_kind = metadata.get("candidate_kind")
        strict_snapshots = isinstance(candidate_kind, str) and candidate_kind in DERIVED_CONSOLIDATION_CANDIDATE_KINDS
        snapshots = (
            {
                str(snapshot.get("id")): snapshot
                for snapshot in snapshot_rows
                if isinstance(snapshot, Mapping) and snapshot.get("id") is not None
            }
            if isinstance(snapshot_rows, list)
            else {}
        )
        if strict_snapshots and not snapshots:
            raise VNextMemoryCommitValidationError(
                "consolidation candidate lacks member version snapshots; regenerate it before acceptance"
            )
        dependency_ids = list(dict.fromkeys([*member_ids, *proposed]))
        if strict_snapshots and (
            not member_ids
            or not isinstance(snapshot_rows, list)
            or len(snapshot_rows) != len(dependency_ids)
            or set(snapshots) != set(dependency_ids)
        ):
            raise VNextMemoryCommitValidationError(
                "consolidation candidate has incomplete member version snapshots; regenerate it before acceptance"
            )
        locked_members: dict[str, VNextRow] = {}
        for member_id in dependency_ids:
            member = (
                get_memory_for_update(member_id)
                if callable(get_memory_for_update)
                else self.store.get_memory(member_id)
            )
            if member is None:
                if strict_snapshots:
                    raise VNextMemoryCommitValidationError(
                        f"consolidation candidate is stale: member {member_id} is missing"
                    )
                continue
            locked_members[member_id] = member
            if member_id in proposed:
                self._policy_checked_write(
                    identity=identity,
                    action="memory.accept_consolidation",
                    memory=member,
                )
            if strict_snapshots:
                snapshot = snapshots.get(member_id)
                if snapshot is None or not memory_matches_snapshot(member, snapshot):
                    raise VNextMemoryCommitValidationError(
                        f"consolidation candidate is stale: member {member_id} changed; regenerate it"
                    )

        if strict_snapshots and dependency_ids:
            member_scope_keys = {group_scope(member, kind="memory") for member in locked_members.values()}
            candidate_scope_key = group_scope(memory, kind="memory")
            if len(member_scope_keys) != 1 or candidate_scope_key not in member_scope_keys:
                raise VNextMemoryCommitValidationError(
                    "consolidation candidate crosses project scopes; regenerate it before acceptance"
                )

        # Supersede the members before stamping the acceptance marker so a
        # crash mid-way replays safely: already-superseded members are
        # skipped, then promotion completes.
        superseded_member_ids: list[str] = []
        skipped_members: list[JsonObject] = []
        for member_id in proposed:
            member = locked_members.get(member_id)
            if member is None:
                skipped_members.append({"member_id": member_id, "state": "missing"})
                continue
            if str(member.get("status") or "") == "superseded" or _supersession_pointer(member, "superseded_by"):
                skipped_members.append({"member_id": member_id, "state": "already_superseded"})
                continue
            self._transition_memory(
                identity=identity,
                memory=member,
                operation=SUPERSEDE_MEMBER,
                lifecycle_status="superseded_by_consolidation",
                next_status="superseded",
                event_type="agent.memory_superseded",
                revision_type="superseded",
                action="agentic_memory_consolidation_supersede",
                reason=f"Superseded by accepted consolidation candidate {accepted_id}.",
                superseded_by=memory,
                # The accepted row's single-valued supersedes pointer is set
                # once below by the documented dedup/merge rule, not
                # clobbered per member here.
                set_successor_pointer=False,
                exclude_derived_candidate_id=accepted_id,
                allow_pending_consolidation_successor=True,
            )
            superseded_member_ids.append(member_id)

        now = _utc_iso()
        consolidation["accepted"] = {
            "accepted_at": now,
            "actor_type": actor_type,
            "accepted_by": actor_id,
            "reason": reason_text,
            "superseded_member_ids": superseded_member_ids,
            "skipped_members": skipped_members,
        }
        next_metadata: JsonObject = {**metadata, "consolidation": consolidation, "review_required": False}
        patch: JsonObject = {
            "status": "active",
            "confirmation_status": "confirmed",
            "last_confirmed_at": now,
            "last_reviewed_at": now,
            "metadata_json": next_metadata,
        }
        supersedes_pointer: str | None = None
        if proposal_kind == "dedup" and survivor_id and survivor_id != accepted_id:
            supersedes_pointer = survivor_id
            patch["supersedes"] = survivor_id
            # metadata_json copy mirrors the _transition_memory convention.
            next_metadata["supersedes"] = survivor_id
        else:
            next_metadata["merged_from"] = member_ids
        updated = self.store.update_memory(memory_id=accepted_id, patch=patch, actor_type=actor_type)
        self._refresh_memory_derived_state(
            memory=updated,
            identity=identity,
            trace_id=decision.trace_id,
            stage="consolidation_accepted",
            replace_entity_links=True,
        )
        channel = {"decision_channel": decision_channel} if decision_channel else {}
        self.store.append_revision(
            {
                "memory_id": accepted_id,
                "memory_key": str(updated["memory_key"]),
                "previous_value": memory.get("value"),
                "new_value": updated.get("value"),
                "source_event_ids": updated.get("source_event_ids"),
                "revision_type": "promoted",
                "action": "agentic_memory_consolidation_accept",
                "text_before": str(memory.get("canonical_text") or ""),
                "text_after": str(updated.get("canonical_text") or ""),
                "reason": reason_text,
                "actor_type": actor_type,
                "actor_id": actor_id,
                "metadata_json": {
                    **channel,
                    "proposal_kind": proposal_kind,
                    "consolidation_digest": metadata.get("consolidation_digest"),
                    "superseded_member_ids": superseded_member_ids,
                    "skipped_members": skipped_members,
                    "supersedes": supersedes_pointer,
                    "last_confirmed_at_refreshed": True,
                },
            },
            actor_type=actor_type,
        )
        append_event(
            self.store,
            event_type="agent.memory_consolidation_accepted",
            actor_type=actor_type,
            actor_id=actor_id,
            target_type="memory",
            target_id=accepted_id,
            trace_id=decision.trace_id,
            payload={
                **channel,
                "proposal_kind": proposal_kind,
                "superseded_member_ids": superseded_member_ids,
                "skipped_members": skipped_members,
                "supersedes": supersedes_pointer,
                "reason": reason_text,
            },
        )
        return {
            "status": "accepted",
            "memory": updated,
            "proposal_kind": proposal_kind,
            "superseded_member_ids": superseded_member_ids,
            "skipped_members": skipped_members,
            "supersedes": supersedes_pointer,
            "policy_decision": decision.to_record(),
            "idempotent_replay": False,
        }

    @_held_to_the_callers_read_fence
    def expire(
        self,
        memory_id: str,
        *,
        valid_to: object | None = None,
        reason: str,
        identity: AgentIdentity | None = None,
    ) -> JsonObject:
        """Close a memory's validity window without retiring the row.

        Sets ``valid_to`` (default now) so the read-path exclusion
        (``valid_to IS NULL OR valid_to >= now``) applies immediately. The
        row's status stays ``active``: expiry is temporal, not a lifecycle
        judgment -- the staleness sweep later marks long-expired rows stale.
        Audited with an 'edited' revision noting 'expired' plus an
        ``agent.memory_expired`` event, and policy checked like undo/forget
        when an agent identity is present.

        The row is locked (``SELECT ... FOR UPDATE`` on Postgres, the writer
        lock on SQLite) BEFORE policy evaluation and metadata derivation, so a
        concurrent correction/supersession cannot be overwritten by a stale
        snapshot.
        """
        self.lock_supersession_graph()
        get_memory_for_update = getattr(self.store, "get_memory_for_update", None)
        memory = (
            get_memory_for_update(memory_id) if callable(get_memory_for_update) else self.store.get_memory(memory_id)
        )
        if memory is None:
            raise MemoryNotFoundError("memory was not found")
        decision = self._policy_checked_write(identity=identity, action="memory.expire", memory=memory)
        self._require_transition(EXPIRE, str(memory.get("status") or ""))
        # A retirement always completes (owner ruling R2): the reason is
        # withheld once, here, before the metadata, the revision and the event.
        reason_text, rationale_withheld = withhold_credential_text(_normalized_text(reason, field_name="reason"))
        reason_text = reason_text or ""
        valid_to_iso = _valid_to_iso(valid_to)
        actor_type = "agent" if identity is not None else "user"
        actor_id = identity.agent_id if identity is not None else None
        now = _utc_iso()
        metadata = _memory_metadata(memory)
        validity_value = metadata.get("validity")
        validity = dict(validity_value) if isinstance(validity_value, Mapping) else {}
        validity_history_value = validity.get("history")
        history, history_withheld = _withheld_history(
            list(validity_history_value) if isinstance(validity_history_value, list) else []
        )
        history.append(
            {"op": "expired", "at": now, "valid_to": valid_to_iso, "reason": reason_text, "actor_id": actor_id}
        )
        validity.update({"state": "expired", "expired_at": now, "valid_to": valid_to_iso, "history": history})
        validity.pop("unbounded_sentinel", None)
        updated = self.store.update_memory(
            memory_id=str(memory["id"]),
            patch={
                "valid_to": valid_to_iso,
                "last_reviewed_at": now,
                "metadata_json": {**metadata, "validity": validity},
            },
            actor_type=actor_type,
        )
        self.store.append_revision(
            {
                "memory_id": str(updated["id"]),
                "memory_key": str(updated["memory_key"]),
                "previous_value": memory.get("value"),
                "new_value": updated.get("value"),
                "source_event_ids": updated.get("source_event_ids"),
                "revision_type": "edited",
                "action": "agentic_memory_expire",
                "text_before": str(memory.get("canonical_text") or ""),
                "text_after": str(updated.get("canonical_text") or ""),
                "reason": reason_text,
                "actor_type": actor_type,
                "actor_id": actor_id,
                "metadata_json": {"note": "expired", "valid_to": valid_to_iso},
            },
            actor_type=actor_type,
        )
        append_event(
            self.store,
            event_type="agent.memory_expired",
            actor_type=actor_type,
            actor_id=actor_id,
            target_type="memory",
            target_id=str(updated["id"]),
            trace_id=decision.trace_id,
            payload={"valid_to": valid_to_iso, "reason": reason_text},
        )
        return {
            "status": "expired",
            "memory": updated,
            "valid_to": valid_to_iso,
            "policy_decision": decision.to_record(),
            "rationale_withheld": rationale_withheld or history_withheld,
        }

    @_held_to_the_callers_read_fence
    def unexpire(
        self,
        memory_id: str,
        *,
        reason: str,
        identity: AgentIdentity | None = None,
    ) -> JsonObject:
        """Reopen an expired memory's validity window, with audit.

        Clears ``valid_to`` so the read-path exclusion stops hiding the row.
        Stores whose ``update_memory`` COALESCEs every column cannot write
        NULL back; for those the far-future ``VALID_TO_UNBOUNDED_SENTINEL``
        is written instead (read-path equivalent to NULL) and noted in
        ``metadata_json.validity.unbounded_sentinel``. A row that is not
        expired replays as a no-op with a note.

        The row is locked BEFORE policy evaluation and metadata derivation so a
        concurrent correction/supersession cannot be overwritten by a stale
        snapshot. A row the staleness sweep marked ``stale`` for an expired
        window is restored to a retrievable ``active`` state, so the reported
        status matches reality rather than leaving it stale and unretrievable.
        """
        self.lock_supersession_graph()
        get_memory_for_update = getattr(self.store, "get_memory_for_update", None)
        memory = (
            get_memory_for_update(memory_id) if callable(get_memory_for_update) else self.store.get_memory(memory_id)
        )
        if memory is None:
            raise MemoryNotFoundError("memory was not found")
        decision = self._policy_checked_write(
            identity=identity,
            action="memory.unexpire",
            memory=memory,
        )
        status = str(memory.get("status") or "")
        restored_status = self._require_transition(UNEXPIRE, status)
        reason_text = _normalized_text(reason, field_name="reason")
        current_valid_to = memory.get("valid_to")
        if not current_valid_to or _is_unbounded_valid_to(current_valid_to):
            return {
                "status": status,
                "memory": memory,
                "idempotent_replay": True,
                "policy_decision": decision.to_record(),
                "note": "memory has no validity end to clear; replay changed nothing",
            }
        # Clearing valid_to makes the row retrievable again whether or not
        # its status changes, so unexpire is an activation (owner ruling R2):
        # one call over the row text and the reason, before anything is
        # written.
        refuse_credential_activation(
            memory.get("title"),
            memory.get("canonical_text"),
            memory.get("summary"),
            reason_text,
            error=VNextMemoryCommitValidationError,
        )
        actor_type = "agent" if identity is not None else "user"
        actor_id = identity.agent_id if identity is not None else None
        now = _utc_iso()
        metadata = _memory_metadata(memory)
        validity_value = metadata.get("validity")
        validity = dict(validity_value) if isinstance(validity_value, Mapping) else {}
        validity_history_value = validity.get("history")
        history, history_withheld = _withheld_history(
            list(validity_history_value) if isinstance(validity_history_value, list) else []
        )
        history.append({"op": "unexpired", "at": now, "reason": reason_text, "actor_id": actor_id})
        validity.update({"state": "cleared", "unexpired_at": now, "valid_to": None, "history": history})
        validity.pop("unbounded_sentinel", None)
        unexpire_patch: JsonObject = {
            "valid_to": None,
            "last_reviewed_at": now,
            "metadata_json": {**metadata, "validity": validity},
        }
        # A row swept ``stale`` by an expired window is retrievable again once
        # the window is cleared, so restore it to ``active`` to match the
        # reported status instead of leaving it stale and unretrievable.
        if restored_status != status:
            unexpire_patch["status"] = restored_status
        updated = self.store.update_memory(
            memory_id=str(memory["id"]),
            patch=unexpire_patch,
            actor_type=actor_type,
        )
        if updated.get("valid_to") and not _is_unbounded_valid_to(updated.get("valid_to")):
            # COALESCE-style store: NULL cannot be written through the patch
            # surface, so fall back to the documented far-future sentinel.
            validity = {**validity, "unbounded_sentinel": VALID_TO_UNBOUNDED_SENTINEL}
            updated = self.store.update_memory(
                memory_id=str(memory["id"]),
                patch={
                    "valid_to": VALID_TO_UNBOUNDED_SENTINEL,
                    "metadata_json": {**metadata, "validity": validity},
                },
                actor_type=actor_type,
            )
        self.store.append_revision(
            {
                "memory_id": str(updated["id"]),
                "memory_key": str(updated["memory_key"]),
                "previous_value": memory.get("value"),
                "new_value": updated.get("value"),
                "source_event_ids": updated.get("source_event_ids"),
                "revision_type": "edited",
                "action": "agentic_memory_unexpire",
                "text_before": str(memory.get("canonical_text") or ""),
                "text_after": str(updated.get("canonical_text") or ""),
                "reason": reason_text,
                "actor_type": actor_type,
                "actor_id": actor_id,
                "metadata_json": {"note": "unexpired", "previous_valid_to": json_safe(current_valid_to)},
            },
            actor_type=actor_type,
        )
        append_event(
            self.store,
            event_type="agent.memory_unexpired",
            actor_type=actor_type,
            actor_id=actor_id,
            target_type="memory",
            target_id=str(updated["id"]),
            trace_id=decision.trace_id,
            payload={"previous_valid_to": json_safe(current_valid_to), "reason": reason_text},
        )
        return {
            "status": str(updated.get("status") or restored_status),
            "memory": updated,
            "policy_decision": decision.to_record(),
            "idempotent_replay": False,
            "rationale_withheld": history_withheld,
        }

    def _refuse_unauthorized_pending_resolver(
        self,
        *,
        identity: AgentIdentity | None,
        memory: Mapping[str, object],
    ) -> None:
        """Refuse confirm or reject before the caller can learn the row state.

        Runs the policy check and records it, then blocks with the resolver
        reason. The ceiling is not applied here: authorization is the first
        refusal, and a stranger is not told that the row is above a ceiling.
        """

        self._upsert_identity(identity)
        decision = evaluate_agent_policy(
            identity=identity,
            action="memory.confirm",
            domains=(str(memory.get("domain") or "unknown"),),
            sensitivity_allowed=(str(memory.get("sensitivity") or "unknown"),),
            project_scope=resource_project_scope(memory),
            require_explicit_project_scope=True,
        )
        decision = replace(
            decision,
            decision="blocked",
            reasons=tuple(dict.fromkeys((*decision.reasons, PENDING_WRITE_RESOLVER_REASON))),
        )
        target_id = str(memory.get("id")) if memory.get("id") is not None else None
        append_policy_events(
            self.store,
            identity=identity,
            decision=decision,
            target_type="memory",
            target_id=target_id,
        )
        raise AgentPolicyBlockedError(decision)

    def _write_policy_decision(
        self,
        *,
        identity: AgentIdentity | None,
        action: str,
        memory: Mapping[str, object],
        allow_above_ceiling: bool = False,
        kind: str = "memory",
        retirement_target: bool = True,
    ) -> PolicyDecision:
        """Decide one mutation of a stored target without writing anything.

        Evaluates the policy scoped to the target's domain, sensitivity and
        project scope, blocks a target above the caller's sensitivity
        ceiling, and limits ``memory.confirm`` to the author, an admin_agent
        key or the owner. ``identity=None`` (human/system callers) always
        evaluates as allowed. Pass ``allow_above_ceiling`` only for a reject
        of a pending write: that stores nothing.
        """

        # memory.expire / memory.unexpire / memory.accept_consolidation are
        # in the agent-control WRITE_ACTIONS vocabulary, so
        # evaluate_agent_policy carries the read-only write block itself.
        from alicebot_api.vnext_label_guard import (
            apply_unverified_rule,
            effective_row_for_fence,
            policy_labels,
        )

        settled = effective_row_for_fence(self.store, identity, kind, memory)
        domains, sensitivity_allowed, project_scope, project_floor = policy_labels(settled)
        decision = evaluate_agent_policy(
            identity=identity,
            action=action,
            domains=domains,
            sensitivity_allowed=sensitivity_allowed,
            project_scope=project_scope,
            project_floor=project_floor,
            require_explicit_project_scope=True,
        )
        decision = apply_unverified_rule(decision, settled, identity)
        if not allow_above_ceiling:
            decision = _block_mutation_above_sensitivity_ceiling(decision)
        if (
            action == "memory.confirm"
            and decision.decision != "blocked"
            and not caller_may_resolve_pending_write(identity, memory)
        ):
            decision = replace(
                decision,
                decision="blocked",
                reasons=tuple(dict.fromkeys((*decision.reasons, PENDING_WRITE_RESOLVER_REASON))),
            )
        if retirement_target and kind == "memory" and action in {"memory.forget", "memory.expire", "memory.undo", "memory.unexpire"}:
            confirmation = _agentic_metadata(memory).get("confirmation")
            pending = (
                memory.get("status") == "needs_review"
                and isinstance(confirmation, Mapping)
                and confirmation.get("status") == "pending"
            )
            review = memory.get("status") == "candidate"
            review_decision = (
                evaluate_agent_policy(
                    identity=identity,
                    action="memory.review",
                    domains=domains,
                    sensitivity_allowed=sensitivity_allowed,
                    project_scope=project_scope,
                    project_floor=project_floor,
                    require_explicit_project_scope=True,
                )
                if review
                else None
            )
            if action != "memory.unexpire" and (
                (pending and not caller_may_resolve_pending_write(identity, memory))
                or (review_decision is not None and review_decision.decision == "blocked")
            ):
                decision = replace(
                    decision,
                    decision="blocked",
                    reasons=tuple(dict.fromkeys((*decision.reasons, PENDING_WRITE_RESOLVER_REASON))),
                )
            if commit_block_kind(memory, legacy_lesson=True) is not None and not caller_may_publish_lesson(identity):
                decision = replace(
                    decision,
                    decision="blocked",
                    reasons=tuple(dict.fromkeys((*decision.reasons, "lesson_requires_approval"))),
                )
        return decision

    def _record_write_decision(
        self,
        *,
        identity: AgentIdentity | None,
        decision: PolicyDecision,
        memory: Mapping[str, object],
        target_type: str = "memory",
    ) -> PolicyDecision:
        """Upsert the identity, append the policy audit events, raise when blocked."""

        self._upsert_identity(identity)
        target_id = str(memory.get("id")) if memory.get("id") is not None else None
        append_policy_events(
            self.store,
            identity=identity,
            decision=decision,
            target_type=target_type,
            target_id=target_id,
        )
        if decision.decision == "blocked":
            raise AgentPolicyBlockedError(decision)
        return decision

    def _answer_as_missing_if_unreadable(
        self,
        *,
        identity: AgentIdentity | None,
        decision: PolicyDecision,
        memory: Mapping[str, object],
        target_type: str,
        answer_as_missing: bool,
    ) -> None:
        """Raise the error a missing target raises when a refused call names a target the caller may not read.

        The decision is built from the labels of the target and a refusal would repeat them, so the caller is answered as
        for an id that does not exist, and nothing is recorded: the policy events and the agent record are events a key
        can read back, and a key must not be able to tell the id from one that names no row. A decision that allows the
        call is not touched. A deleted row (archived or redacted) is outside the limits of every caller that has any,
        because the read fence admits no row with ``deleted_at`` set, so a caller refused on one is answered as for a
        missing id and nothing is recorded. ``redact`` is the one verb that reads such a row on purpose, to scrub and to
        replay it, and it relies on this: a recorded refusal on a deleted row would tell a key which ids were deleted,
        and a redacted memory can stay listed in a report the key reads. A door that names its target by something
        other than the id of a row (a confirmation token, an idempotency key) passes ``answer_as_missing=False``.
        """

        if not answer_as_missing or decision.decision != "blocked":
            return
        from alicebot_api.vnext_label_guard import outside_caller_limits

        kind = "open_loop" if target_type == "open_loop" else "memory"
        identity = lesson_mutation_fence(identity)
        if outside_caller_limits(self.store, identity, kind, memory):
            raise MemoryNotFoundError("memory was not found")

    def _policy_checked_write(
        self,
        *,
        identity: AgentIdentity | None,
        action: str,
        memory: Mapping[str, object],
        target_type: str = "memory",
        allow_above_ceiling: bool = False,
        answer_as_missing: bool = True,
        retirement_target: bool = True,
    ) -> PolicyDecision:
        """Authorize one mutation of a stored target and record the decision.

        Upserts the identity, evaluates the policy scoped to the target's
        domain, sensitivity and project scope, appends the policy audit
        events with that target type and id, and raises
        ``AgentPolicyBlockedError`` when blocked. ``identity=None``
        (human/system callers) always evaluates as allowed.

        A mutation whose target sensitivity is above the caller's ceiling
        is blocked with ``sensitivity_above_agent_ceiling``. Pass
        ``allow_above_ceiling`` only for a reject of a pending write: that
        stores nothing. Confirm and reject of a pending write are also
        limited to the author, an admin_agent key, or the owner.
        """

        decision = self._write_policy_decision(
            identity=identity,
            action=action,
            memory=memory,
            allow_above_ceiling=allow_above_ceiling,
            kind="open_loop" if target_type == "open_loop" else "memory",
            retirement_target=retirement_target,
        )
        self._answer_as_missing_if_unreadable(
            identity=identity, decision=decision, memory=memory, target_type=target_type, answer_as_missing=answer_as_missing
        )
        return self._record_write_decision(
            identity=identity,
            decision=decision,
            memory=memory,
            target_type=target_type,
        )

    def refuse_unauthorized_write(
        self,
        *,
        identity: AgentIdentity | None,
        action: str,
        memory: Mapping[str, object],
        allow_above_ceiling: bool = False,
        answer_as_missing: bool = True,
        retirement_target: bool = True,
    ) -> None:
        """Refuse a caller the policy blocks, before any check of the row's state.

        Authorization is decided before the state of the target, so a caller
        the policy refuses (project scope, permission profile, sensitivity
        ceiling, who may resolve a pending write) hears the refusal whatever
        state the row is in: a state-specific error would tell it that the
        row is pending, answered or otherwise special. A blocked decision is
        recorded and raised exactly as ``_policy_checked_write`` does. An
        allowed one writes nothing, so a call the state then refuses still
        leaves no policy row; the real check, with its audit events, follows
        the state check.
        """

        decision = self._write_policy_decision(
            identity=identity,
            action=action,
            memory=memory,
            allow_above_ceiling=allow_above_ceiling,
            retirement_target=retirement_target,
        )
        if decision.decision == "blocked":
            # Records the refusal, then raises AgentPolicyBlockedError for a blocked decision.
            self._answer_as_missing_if_unreadable(
                identity=identity, decision=decision, memory=memory, target_type="memory", answer_as_missing=answer_as_missing
            )
            self._record_write_decision(identity=identity, decision=decision, memory=memory)

    def authorize_memory_action(
        self,
        *,
        identity: AgentIdentity | None,
        action: str,
        memory: Mapping[str, object],
        target_type: str = "memory",
        allow_above_ceiling: bool = False,
    ) -> PolicyDecision:
        """Authorize a persisted target for a cross-surface lifecycle adapter."""

        from alicebot_api.vnext_label_guard import effective_row_for_fence

        kind = "open_loop" if target_type == "open_loop" else "memory"
        memory = effective_row_for_fence(self.store, identity, kind, memory)
        return self._policy_checked_write(
            identity=identity,
            action=action,
            memory=memory,
            target_type=target_type,
            allow_above_ceiling=allow_above_ceiling,
        )

    def auto_promoted_by_agent(
        self,
        *,
        agent_id: str,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[JsonObject]:
        """Every memory a named agent auto-promoted in a window.

        Read off the ``memory.auto_promoted`` events the write path already
        emits, which is the only record that distinguishes a write promotion
        actually changed from one that would have committed anyway. Ordinary
        reviewed writes and human writes carry no such event and are
        therefore unreachable from here.
        """

        normalized_agent = " ".join(str(agent_id).split()).strip()
        if not normalized_agent:
            raise VNextMemoryCommitValidationError("agent_id is required")

        events = self.store.list_events(
            target_type="memory",
            occurred_at_start=since,
            occurred_at_end=until,
        )
        seen: set[str] = set()
        rows: list[JsonObject] = []
        for event in events:
            if str(event.get("event_type") or "") != AUTO_PROMOTED_EVENT:
                continue
            if str(event.get("actor_id") or "") != normalized_agent:
                continue
            target_id = event.get("target_id")
            if not target_id or str(target_id) in seen:
                continue
            seen.add(str(target_id))
            rows.append({"memory_id": str(target_id), "event": event})
        return rows

    def quarantine_by_agent_key(
        self,
        *,
        identity: AgentIdentity | None,
        agent_id: str,
        reason: str,
        since: datetime | None = None,
        until: datetime | None = None,
        dry_run: bool = False,
    ) -> JsonObject:
        """Expire everything one agent key auto-promoted in a window.

        The control a compromised key needs and did not have. Revoking a key
        stops the next write; it does nothing about the rows already written,
        whose blast radius was otherwise unbounded in both count and time,
        with no sweep and no way to find them except by hand.

        Four properties keep the sweep from becoming an attack of its own.

        It is operator-only. ``memory.quarantine`` is in
        ``HUMAN_OR_ADMIN_ACTIONS``, so the policy engine blocks every agent
        below ``admin_agent``, and it is in ``WRITE_ACTIONS``, so a read-only
        agent is blocked before that.

        It cannot reach anything it did not cause. The candidate set comes
        from ``memory.auto_promoted`` events attributed to that agent id, so
        a reviewed write, a human write, or another agent's write is not
        addressable by this call at all.

        It erases nothing. Rows are expired, not deleted or redacted: the
        row, its revisions, its provenance and its events all survive, and
        ``memory.unexpire`` reverses it row by row. The sweep records the
        exact set it acted on, so the reversal set is knowable afterwards.

        It can be inspected first. ``dry_run`` returns the same envelope
        without writing.
        """

        decision = evaluate_agent_policy(
            identity=identity,
            action="memory.quarantine",
            promotion_settings=None,
        )
        append_policy_events(self.store, identity=identity, decision=decision)
        if decision.decision == "blocked":
            raise AgentPolicyBlockedError(decision)

        reason_text = " ".join(str(reason).split()).strip()
        if not reason_text:
            raise VNextMemoryCommitValidationError("reason is required")
        # A retirement always completes (owner ruling R2). Withheld once here,
        # so the per-row expiries and the memory.quarantine_sweep event both
        # carry the placeholder.
        withheld_reason, rationale_withheld = withhold_credential_text(reason_text)
        reason_text = withheld_reason or reason_text

        normalized_agent = " ".join(str(agent_id).split()).strip()
        if identity is not None and normalized_agent != identity.agent_id:
            # An admin key may clean up after itself and nothing else. Letting
            # one agent sweep another's writes would make the control a way to
            # bury somebody else's memories, which is the attack an
            # operator-only action has to rule out. Sweeping an arbitrary key
            # is the human operator's to do.
            raise AgentPolicyBlockedError(
                replace(
                    decision,
                    decision="blocked",
                    reasons=tuple(
                        dict.fromkeys((*decision.reasons, "quarantine_limited_to_own_agent_id"))
                    ),
                )
            )

        candidates = self.auto_promoted_by_agent(agent_id=normalized_agent, since=since, until=until)
        sweep_id = f"quarantine-{uuid4()}"
        actor_type = "agent" if identity is not None else "user"
        actor_id = identity.agent_id if identity is not None else None

        expired: list[JsonObject] = []
        skipped: list[JsonObject] = []
        for candidate in candidates:
            memory_id = str(candidate["memory_id"])
            memory = self.store.get_memory(memory_id)
            if memory is None:
                skipped.append({"memory_id": memory_id, "reason": "memory_not_found"})
                continue
            if _is_unbounded_valid_to(memory.get("valid_to")) is False and memory.get("valid_to") is not None:
                skipped.append({"memory_id": memory_id, "reason": "already_expired"})
                continue
            if dry_run:
                expired.append({"memory_id": memory_id, "status": "would_expire"})
                continue
            try:
                self.expire(memory_id, reason=f"{reason_text} (sweep {sweep_id})", identity=identity)
            except (VNextMemoryCommitValidationError, LifecycleTransitionError) as exc:
                skipped.append({"memory_id": memory_id, "reason": str(exc)})
                continue
            expired.append({"memory_id": memory_id, "status": "expired"})

        envelope: JsonObject = {
            "sweep_id": sweep_id,
            "agent_id": normalized_agent,
            "since": _utc_iso(since) if since is not None else None,
            "until": _utc_iso(until) if until is not None else None,
            "dry_run": dry_run,
            "candidate_count": len(candidates),
            "expired": expired,
            "skipped": skipped,
            "reversible_via": "memory.unexpire",
            "policy_decision": decision.to_record(),
            "rationale_withheld": rationale_withheld,
        }
        if not dry_run:
            append_event(
                self.store,
                event_type="memory.quarantine_sweep",
                actor_type=actor_type,
                actor_id=actor_id,
                target_type="agent",
                    target_id=normalized_agent,
                trace_id=decision.trace_id,
                payload={
                    "sweep_id": sweep_id,
                    "reason": reason_text,
                    "since": envelope["since"],
                    "until": envelope["until"],
                    "expired_memory_ids": [row["memory_id"] for row in expired],
                    "skipped": skipped,
                    "reversible_via": "memory.unexpire",
                },
            )
        return envelope

    @label_read_request
    def recent_commits(self, *, limit: int = 20, identity: AgentIdentity | None) -> JsonObject:
        """The newest commits this caller may read, and how many that is.

        ``identity`` has no default. The owner passes ``None`` and an unbound admin key passes its own; both are shown
        every commit as it was stored. Any other caller is shown the commits its policy and its effective labels admit:
        a commit above its ceiling, in a domain it may not read, in another project, or made from an input it may not
        read is left out of the list and of the count, and the list is refilled from older commits so it is as long as
        the caller may read, up to ``limit``. A commit that is listed loses the saved quote of a source the caller may
        not read, as the row of every verb does. A ``limit`` below 1 is read as 1, as it always was.
        """

        guard = guard_for_caller(self.store, identity, action="memory.recent_commits")
        lesson_options = guard.lesson_selection_options()
        rows = newest_admitted_rows(
            guard, "memory", lambda size: self._newest_commits(size, **lesson_options), want=max(limit, 1),
        )
        if guard.active:
            rows = SavedProvenanceReader(self.store, fence=SourceReadFence.for_identity(identity)).memories(rows)
        return {"recent_commits": rows, "count": len(rows)}

    def _newest_commits(self, size: int, **lesson_options: str) -> list[VNextRow]:
        """The newest ``size`` commits, newest first, whatever their labels."""

        newest = getattr(self.store, "list_recent_agentic_commits", None)
        if callable(newest):
            return list(newest(limit=size, **lesson_options))
        rows: list[VNextRow] = []
        for memory in self.store.list_memories(status=None):
            if _agentic_metadata(memory).get("kind") == "agentic_memory_commit":
                rows.append(memory)
            if len(rows) >= size:
                break
        return rows

    def refresh_memory_derived_state(
        self,
        memory: Mapping[str, object],
        *,
        identity: AgentIdentity | None = None,
        trace_id: str | None = None,
        stage: str = "review_accepted",
    ) -> None:
        """Reconcile indexes after an accepted mutation from another surface.

        HTTP/MCP review adapters that still own their row transition call this
        seam after the accepted row is persisted. Keeping the derived-state
        lifecycle here prevents those adapters from forking embedding,
        fact-key, and entity-edge semantics.
        """
        self._refresh_memory_derived_state(
            memory=memory,
            identity=identity,
            trace_id=trace_id,
            stage=stage,
            # Bundled stores expire old derived edges transactionally in the
            # memory content-update trigger. Cross-surface callers reach this
            # hook after that update; they only need to link the new state.
            replace_entity_links=False,
        )

    def audit(
        self,
        *,
        memory_id: str,
        authorize_memory: Callable[[Mapping[str, object]], None] | None = None,
        identity: AgentIdentity | None = None,
    ) -> JsonObject:
        """Return one memory's audit envelope after authorizing its full chain.

        ``alice_explain`` can be called by a project-bound agent.  The root
        memory is not the whole disclosure boundary: predecessor/successor
        nodes are expanded into the response as well.  Letting the adapter
        provide an authorizer keeps policy ownership at that boundary while
        ensuring every fetched chain node is checked before traversal follows
        any of its pointers or the wider audit envelope is assembled.
        """
        memory = self.store.get_memory(memory_id)
        if memory is None:
            raise MemoryNotFoundError("memory was not found")
        if authorize_memory is not None:
            authorize_memory(memory)
        chain = self._supersession_chain(memory, authorize_memory=authorize_memory)
        revisions = self.store.list_revisions(memory_id)
        events = self.store.list_events(target_type="memory", target_id=memory_id)
        links = self.store.list_provenance_links(target_type="memory", target_id=memory_id)
        # A review can commit between authorizing the row and loading its
        # history. Recheck the rows after the last history read.
        if lesson_history_is_hidden(self.store, identity, [str(node["id"]) for node in chain]):
            raise MemoryNotFoundError("memory was not found")
        return {
            "memory": memory,
            "supersession_chain": chain,
            "revisions": revisions,
            "events": events,
            "provenance_links": links,
        }

    def _supersession_chain(
        self,
        memory: VNextRow,
        *,
        authorize_memory: Callable[[Mapping[str, object]], None] | None = None,
    ) -> list[JsonObject]:
        """Full replacement history around ``memory``, oldest to newest.

        Walks the ``supersedes`` pointers backwards and the
        ``superseded_by`` pointers forwards, bounded to
        ``_SUPERSESSION_CHAIN_MAX_DEPTH`` hops per direction and cycle-safe
        (a pointer to an already-visited row ends the walk). A memory with
        no supersession history yields a single 'self' entry.
        """

        def _entry(row: VNextRow, relation: str) -> JsonObject:
            return {
                "id": str(row.get("id")),
                "title": row.get("title"),
                "status": row.get("status"),
                "created_at": json_safe(row.get("created_at")),
                "relation": relation,
            }

        seen: set[str] = {str(memory.get("id"))}

        def _walk(key: str) -> list[VNextRow]:
            rows: list[VNextRow] = []
            current: VNextRow = memory
            for _hop in range(_SUPERSESSION_CHAIN_MAX_DEPTH):
                pointer = _supersession_pointer(current, key)
                if pointer is None or pointer in seen:
                    break
                row = self.store.get_memory(pointer)
                if row is None:
                    raise VNextMemoryCommitValidationError("memory supersession chain contains an unresolved pointer")
                if authorize_memory is not None:
                    authorize_memory(row)
                seen.add(pointer)
                rows.append(row)
                current = row
            return rows

        predecessors = _walk("supersedes")
        successors = _walk("superseded_by")
        return [
            *(_entry(row, "predecessor") for row in reversed(predecessors)),
            _entry(memory, "self"),
            *(_entry(row, "successor") for row in successors),
        ]

    def inline_confirmations(self, *, limit: int = 20) -> list[VNextRow]:
        rows: list[VNextRow] = []
        list_pending = getattr(self.store, "list_pending_inline_confirmations", None)
        candidates = list_pending(limit=limit) if callable(list_pending) else self.store.list_memories(status=None)
        for memory in candidates:
            agentic = _agentic_metadata(memory)
            confirmation = agentic.get("confirmation")
            if (
                agentic.get("kind") == "agentic_memory_commit"
                and isinstance(confirmation, Mapping)
                and confirmation.get("status") == "pending"
                and memory.get("status") == "needs_review"
            ):
                rows.append(memory)
            if len(rows) >= limit:
                break
        return rows

    def _upsert_identity(self, identity: AgentIdentity | None) -> None:
        if identity is None:
            return
        self.store.upsert_agent_identity(
            {
                "agent_id": identity.agent_id,
                "agent_type": identity.agent_type,
                "permission_profile": identity.permission_profile,
                "project_scope_json": list(identity.project_scope),
                "metadata_json": {"last_agent_run_id": identity.agent_run_id, "last_task_id": identity.task_id},
            },
            actor_type="agent",
        )

    def _idempotent_memory(self, idempotency_key: str | None) -> VNextRow | None:
        if idempotency_key is None:
            return None
        get_memory_by_commit_digest = getattr(self.store, "get_memory_by_commit_digest", None)
        if callable(get_memory_by_commit_digest):
            return get_memory_by_commit_digest(idempotency_key)
        for memory in self.store.list_memories(status=None):
            if _agentic_metadata(memory).get("idempotency_key") == idempotency_key:
                return memory
        return None

    def _idempotent_replay(
        self,
        *,
        memory: VNextRow,
        request: MemoryCommitRequest,
        identity: AgentIdentity | None,
    ) -> JsonObject:
        from alicebot_api.vnext_label_guard import outside_caller_limits

        if request.rule is not None:
            if commit_block_kind(memory) != "rule" or outside_caller_limits(self.store, identity, "memory", memory):
                raise IdempotencyKeyConflictError("idempotency_key was already used for a different memory request")
            value = memory.get("value")
            stored_rule = value.get("rule") if isinstance(value, Mapping) else None
            predecessor = stored_rule.get("replaces") if isinstance(stored_rule, Mapping) else None
            if isinstance(predecessor, str) and SourceReadFence.for_identity(identity).entity_read_fenced:
                previous = self.store.get_memory_for_redaction(predecessor)
                if previous is None or outside_caller_limits(self.store, identity, "memory", previous):
                    raise IdempotencyKeyConflictError("idempotency_key was already used for a different memory request")
            self._assert_idempotent_request_matches(memory=memory, request=request)
            agentic = _agentic_metadata(memory)
            return {
                "status": "committed",
                "write_mode": "commit",
                "memory": memory,
                "idempotent_replay": True,
                "policy_decision": agentic.get("policy_decision") or {},
                "rule": request.rule.to_value_record(),
            }
        if is_unpublished_lesson(memory) and outside_caller_limits(self.store, identity, "memory", memory):
            raise IdempotencyKeyConflictError("idempotency_key was already used for a different memory request")
        try:
            # An idempotency key names the commit and not the id of a row, so a refusal stays a refusal here.
            self._policy_checked_write(identity=identity, action="memory.commit", memory=memory, answer_as_missing=False)
        except AgentPolicyBlockedError:
            content_differs = False
            try:
                self._assert_idempotent_request_matches(memory=memory, request=request)
            except VNextMemoryCommitValidationError:
                content_differs = True
            if content_differs or not _stored_labels_are_the_requests(memory, request, identity):
                raise IdempotencyKeyConflictError(
                    "idempotency_key was already used for a different memory request"
                ) from None
            raise
        self._assert_idempotent_request_matches(memory=memory, request=request)
        agentic = _agentic_metadata(memory)
        decision_record = agentic.get("policy_decision")
        stored_lesson = lesson_from_memory(memory)
        return {
            "status": agentic.get("status") or "committed",
            "write_mode": agentic.get("write_mode") or "commit",
            "memory": memory,
            "idempotent_replay": True,
            "policy_decision": decision_record if isinstance(decision_record, dict) else {},
            **({"lesson": stored_lesson} if stored_lesson is not None else {}),
        }

    def _assert_idempotent_request_matches(
        self,
        *,
        memory: Mapping[str, object],
        request: MemoryCommitRequest,
    ) -> None:
        agentic = _agentic_metadata(memory)
        stored_fingerprint = agentic.get("request_fingerprint")
        if isinstance(stored_fingerprint, str) and stored_fingerprint:
            if stored_fingerprint != _request_fingerprint(request):
                raise VNextMemoryCommitValidationError(
                    "idempotency_key was already used for a different memory request"
                )
            return

        # Compatibility check for rows written before request fingerprints.
        # Prefer a conservative rejection over replaying unrelated content.
        legacy_checks = (
            (memory.get("title"), request.title),
            (memory.get("canonical_text"), request.canonical_text),
            (memory.get("memory_type"), request.memory_type),
            (memory.get("domain"), request.domain),
            (memory.get("sensitivity"), request.sensitivity),
            (agentic.get("intent"), request.intent),
            (agentic.get("source_type"), request.source_type),
            (agentic.get("project_scope"), list(request.project_scope)),
        )
        if any(json_safe(stored) != json_safe(expected) for stored, expected in legacy_checks):
            raise VNextMemoryCommitValidationError("idempotency_key was already used for a different memory request")

    def _create_memory_record(
        self,
        memory: JsonObject,
        *,
        actor_type: str,
        request: MemoryCommitRequest,
    ) -> VNextRow:
        try:
            return self.store.create_memory(memory, actor_type=actor_type)
        except ContinuityStoreInvariantError:
            # Both stores use INSERT .. ON CONFLICT DO NOTHING against the
            # unique commit-digest index. A concurrent winner therefore
            # leaves this transaction usable and becomes a verified replay.
            existing = self._idempotent_memory(request.idempotency_key)
            if existing is None:
                raise
            self._assert_idempotent_request_matches(memory=existing, request=request)
            raise _IdempotentReplaySignal(existing) from None

    def _base_metadata(
        self,
        *,
        identity: AgentIdentity | None,
        request: MemoryCommitRequest,
        decision: MemoryCommitPolicyDecision,
        status: str,
        write_mode: str,
        lifecycle_status: str,
        confirmation: JsonObject | None = None,
    ) -> JsonObject:
        agentic: JsonObject = {
            "kind": "agentic_memory_commit",
            "status": status,
            "write_mode": write_mode,
            "lifecycle_status": lifecycle_status,
            "intent": request.intent,
            "source_type": request.source_type,
            "source_refs": json_safe(list(request.source_refs)),
            "conversation_excerpt": request.conversation_excerpt,
            "rationale": request.rationale,
            "idempotency_key": request.idempotency_key,
            "request_fingerprint": _request_fingerprint(request),
            "project_scope": list(request.project_scope),
            "contradiction_refs": list(request.contradiction_refs),
            "policy_decision": decision.to_record(),
            "trace_id": request.trace_id or decision.policy_decision.trace_id,
            "agent_identity": identity.to_record() if identity is not None else None,
        }
        if confirmation is not None:
            agentic["confirmation"] = confirmation
        if (
            (request.lesson is not None or request.rule is not None)
            and identity is not None
            and identity.no_active_agent_keys
            and identity.permission_profile != "admin_agent"
            and caller_may_publish_lesson(identity)
            and decision.write_mode in {"commit", "confirm_inline"}
        ):
            agentic["keyless_lesson_publishing_standing"] = True
        return {
            "project_scope": list(request.project_scope),
            "agentic_memory": agentic,
            **agent_metadata(identity, decision.policy_decision),
        }

    def _memory_key(self, request: MemoryCommitRequest) -> str:
        suffix = request.idempotency_key or str(uuid4())
        return f"agentic_memory.{request.memory_type}.{suffix}"

    def _create_committed_memory(
        self,
        *,
        identity: AgentIdentity | None,
        request: MemoryCommitRequest,
        decision: MemoryCommitPolicyDecision,
        confirmed_inline: bool,
        attachable_sources: AttachableSources,
        replaces: VNextRow | None = None,
    ) -> JsonObject:
        actor_type = "agent" if identity is not None else "user"
        actor_id = identity.agent_id if identity is not None else None
        metadata = self._base_metadata(
            identity=identity,
            request=request,
            decision=decision,
            status="committed",
            write_mode="confirm_inline" if confirmed_inline else "commit",
            lifecycle_status="inline_confirmed" if confirmed_inline else "auto_committed",
        )
        now = _utc_iso()
        memory = self._create_memory_record(
            {
                "memory_type": request.memory_type,
                "memory_key": self._memory_key(request),
                "value": {
                    "text": request.canonical_text,
                    "intent": request.intent,
                    "source_refs": json_safe(list(request.source_refs)),
                    **({"lesson": request.lesson.to_value_record()} if request.lesson is not None else {}),
                    **({"rule": request.rule.to_value_record()} if request.rule is not None else {}),
                },
                "status": "active",
                "confirmation_status": "confirmed",
                "confidence": request.confidence,
                "title": request.title,
                "canonical_text": request.canonical_text,
                "summary": request.canonical_text[:280],
                "domain": request.domain,
                "sensitivity": request.sensitivity,
                "last_confirmed_at": now,
                "metadata_json": metadata,
                "commit_digest": request.idempotency_key,
                **_scope_columns(identity=identity, request=request),
            },
            actor_type=actor_type,
            request=request,
        )
        if replaces is not None:
            self._transition_memory(
                identity=identity, memory=replaces, operation=UNDO, lifecycle_status="superseded",
                next_status="superseded", event_type="agent.memory_undone", revision_type="superseded",
                action="agentic_memory_undo", reason="Replaced by a new rule.", superseded_by=memory,
            )
            refreshed = self.store.get_memory(str(memory["id"]))
            if refreshed is not None:
                memory = refreshed
        self._attach_or_defer_memory_embedding(
            memory,
            actor_type=actor_type,
            actor_id=actor_id,
            trace_id=request.trace_id or decision.policy_decision.trace_id,
        )
        # Fact-key integration point (vnext_fact_keys): derived retrieval
        # keys ride the same best-effort post-create hook as embeddings.
        # use_env_provider=False keeps the commit path deterministic-tier
        # only -- commits never make a synchronous model call.
        attach_memory_fact_keys(self.store, memory, use_env_provider=False, actor_type=actor_type, actor_id=actor_id)
        self._append_revision(
            memory=memory,
            action="agentic_memory_confirmed" if confirmed_inline else "agentic_memory_commit",
            revision_type="promoted" if confirmed_inline else "created",
            reason=request.rationale or "Agentic memory committed from explicit user intent.",
            actor_type=actor_type,
            actor_id=actor_id,
        )
        self._create_provenance_links(
            memory=memory,
            request=request,
            actor_type=actor_type,
            attachable_sources=attachable_sources,
        )
        self._link_memory_entities(
            memory=memory,
            identity=identity,
            trace_id=request.trace_id or decision.policy_decision.trace_id,
            stage="commit",
        )
        append_event(
            self.store,
            event_type="agent.memory_committed",
            actor_type=actor_type,
            actor_id=actor_id,
            target_type="memory",
            target_id=str(memory["id"]),
            trace_id=request.trace_id or decision.policy_decision.trace_id,
            run_id=identity.agent_run_id if identity is not None else None,
            payload={
                "write_mode": "confirm_inline" if confirmed_inline else "commit",
                "policy_decision": decision.to_record(),
                "agent_identity": identity.to_record() if identity is not None else None,
            },
        )
        # One event per write that a human would otherwise have gated. This
        # is what makes the false-promotion rate countable after the fact
        # instead of being lost inside the general commit stream.
        if decision.promotion is not None and decision.promoted_from is not None:
            append_event(
                self.store,
                event_type="memory.auto_promoted",
                actor_type=actor_type,
                actor_id=actor_id,
                target_type="memory",
                target_id=str(memory["id"]),
                trace_id=request.trace_id or decision.policy_decision.trace_id,
                run_id=identity.agent_run_id if identity is not None else None,
                payload={
                    "promotion": decision.promotion.to_record(),
                    "promoted_from": decision.promoted_from,
                    "gated_status_without_promotion": "confirmation_required"
                    if decision.promoted_from == "confirm_inline"
                    else "review_required",
                    "reasons": list(decision.reasons),
                    "reversible_via": "memory.undo",
                },
            )
            # This is what separates ``team`` from ``personal``: the write
            # lands either way, but a team deployment also gets a review
            # entry it can work through after the fact. It carries
            # review_required False, so nothing is gated on it.
            if decision.promotion.review_is_advisory:
                append_event(
                    self.store,
                    event_type="review.item_created",
                    actor_type=actor_type,
                    actor_id=actor_id,
                    target_type="memory",
                    target_id=str(memory["id"]),
                    trace_id=request.trace_id or decision.policy_decision.trace_id,
                    run_id=identity.agent_run_id if identity is not None else None,
                    payload={
                        "review_required": False,
                        "review_mode": "digest",
                        "proposal_type": "auto_promoted_memory",
                        "persona": decision.promotion.persona,
                        "promoted_from": decision.promoted_from,
                    },
                )
        return {
            "status": "committed",
            "write_mode": "confirm_inline" if confirmed_inline else "commit",
            "memory": memory,
            "policy_decision": decision.to_record(),
            **({"lesson": request.lesson.to_value_record()} if request.lesson is not None else {}),
            **({"rule": request.rule.to_value_record()} if request.rule is not None else {}),
        }

    def _create_confirmation(
        self,
        *,
        identity: AgentIdentity | None,
        request: MemoryCommitRequest,
        decision: MemoryCommitPolicyDecision,
    ) -> JsonObject:
        actor_type = "agent" if identity is not None else "user"
        actor_id = identity.agent_id if identity is not None else None
        now = _utc_now()
        confirmation_id = f"confirm-{uuid4()}"
        confirmation: JsonObject = {
            "confirmation_id": confirmation_id,
            "proposed_text": request.canonical_text,
            "domain": request.domain,
            "sensitivity": request.sensitivity,
            "policy_reason": decision.reason,
            "agent_id": identity.agent_id if identity is not None else None,
            "created_at": _utc_iso(now),
            "expires_at": _utc_iso(now + timedelta(hours=CONFIRMATION_EXPIRY_HOURS)),
            "status": "pending",
        }
        metadata = self._base_metadata(
            identity=identity,
            request=request,
            decision=decision,
            status="confirmation_required",
            write_mode="confirm_inline",
            lifecycle_status="pending_inline_confirmation",
            confirmation=confirmation,
        )
        memory = self._create_memory_record(
            {
                "memory_type": request.memory_type,
                "memory_key": self._memory_key(request),
                "value": {
                    "text": request.canonical_text,
                    "intent": request.intent,
                    "source_refs": json_safe(list(request.source_refs)),
                    **({"lesson": request.lesson.to_value_record()} if request.lesson is not None else {}),
                },
                "status": "needs_review",
                "confirmation_status": "unconfirmed",
                "confidence": request.confidence,
                "title": request.title,
                "canonical_text": request.canonical_text,
                "summary": request.canonical_text[:280],
                "domain": request.domain,
                "sensitivity": request.sensitivity,
                "metadata_json": metadata,
                "commit_digest": request.idempotency_key,
                "confirmation_id": confirmation_id,
                **_scope_columns(identity=identity, request=request),
            },
            actor_type=actor_type,
            request=request,
        )
        # No embedding here. The row is ``needs_review``, which recall cannot
        # return, so its text is not sent to the embeddings endpoint. ``confirm``
        # embeds it when it becomes active, through
        # ``_refresh_memory_derived_state``; a rejected row is never embedded.
        self._append_revision(
            memory=memory,
            action="agentic_memory_confirmation_required",
            revision_type="created",
            reason=decision.reason,
            actor_type=actor_type,
            actor_id=actor_id,
        )
        append_event(
            self.store,
            event_type="agent.memory_confirmation_required",
            actor_type=actor_type,
            actor_id=actor_id,
            target_type="memory",
            target_id=str(memory["id"]),
            trace_id=request.trace_id or decision.policy_decision.trace_id,
            run_id=identity.agent_run_id if identity is not None else None,
            payload={"confirmation": confirmation, "policy_decision": decision.to_record()},
        )
        return {
            "status": "confirmation_required",
            "write_mode": "confirm_inline",
            "confirmation_id": confirmation_id,
            "confirmation": confirmation,
            "memory": memory,
            "policy_decision": decision.to_record(),
            **({"lesson": request.lesson.to_value_record()} if request.lesson is not None else {}),
        }

    def _create_review_candidate(
        self,
        *,
        identity: AgentIdentity | None,
        request: MemoryCommitRequest,
        decision: MemoryCommitPolicyDecision,
    ) -> JsonObject:
        # Deliberately NO entity linking here: review candidates await
        # dashboard review and must not seed the entity substrate until a
        # human accepts them. Inline confirmations link in confirm();
        # dashboard acceptance happens in the review flows outside this
        # module, which do not yet re-enter this service -- linking those
        # at acceptance time is a known gap until the review flow calls
        # back into an accept seam here.
        actor_type = "agent" if identity is not None else "user"
        actor_id = identity.agent_id if identity is not None else None
        metadata = self._base_metadata(
            identity=identity,
            request=request,
            decision=decision,
            status="review_required",
            write_mode="propose_review",
            lifecycle_status="pending_dashboard_review",
        )
        proposal_id = f"agentic-{uuid4()}"
        metadata["proposal_id"] = proposal_id
        metadata["proposal_type"] = "agentic_memory_commit"
        metadata["review_required"] = True
        memory = self._create_memory_record(
            {
                "memory_type": request.memory_type,
                "memory_key": self._memory_key(request),
                "value": {
                    "proposal_type": "agentic_memory_commit",
                    "text": request.canonical_text,
                    "source_refs": json_safe(list(request.source_refs)),
                    "rationale": request.rationale,
                    **({"lesson": request.lesson.to_value_record()} if request.lesson is not None else {}),
                },
                "status": "candidate",
                "confirmation_status": "unconfirmed",
                "confidence": request.confidence,
                "title": request.title,
                "canonical_text": request.canonical_text,
                "summary": request.canonical_text[:280],
                "domain": request.domain,
                "sensitivity": request.sensitivity,
                "metadata_json": metadata,
                "commit_digest": request.idempotency_key,
                **_scope_columns(identity=identity, request=request),
            },
            actor_type=actor_type,
            request=request,
        )
        # No embedding here. The row is a ``candidate``, which recall cannot
        # return, so its text is not sent to the embeddings endpoint. Review
        # approval embeds it when it becomes active (the HTTP and MCP review
        # paths call ``refresh_memory_derived_state``); a rejected candidate is
        # never embedded.
        self._append_revision(
            memory=memory,
            action="agentic_memory_review_required",
            revision_type="created",
            reason=decision.reason,
            actor_type=actor_type,
            actor_id=actor_id,
        )
        append_event(
            self.store,
            event_type="agent.memory_review_required",
            actor_type=actor_type,
            actor_id=actor_id,
            target_type="memory",
            target_id=str(memory["id"]),
            trace_id=request.trace_id or decision.policy_decision.trace_id,
            run_id=identity.agent_run_id if identity is not None else None,
            payload={"proposal_id": proposal_id, "policy_decision": decision.to_record()},
        )
        append_event(
            self.store,
            event_type="review.item_created",
            actor_type=actor_type,
            actor_id=actor_id,
            target_type="memory",
            target_id=str(memory["id"]),
            trace_id=request.trace_id or decision.policy_decision.trace_id,
            run_id=identity.agent_run_id if identity is not None else None,
            payload={"review_required": True, "proposal_type": "agentic_memory_commit"},
        )
        return {
            "status": "review_required",
            "write_mode": "propose_review",
            "proposal_id": proposal_id,
            "memory": memory,
            "policy_decision": decision.to_record(),
            **({"lesson": request.lesson.to_value_record()} if request.lesson is not None else {}),
        }

    def _append_decision_event(
        self,
        *,
        identity: AgentIdentity | None,
        request: MemoryCommitRequest,
        decision: MemoryCommitPolicyDecision,
        target_id: str | None,
    ) -> None:
        append_event(
            self.store,
            event_type="agent.memory_commit_rejected",
            actor_type="agent" if identity is not None else "user",
            actor_id=identity.agent_id if identity is not None else None,
            target_type="memory",
            target_id=target_id,
            trace_id=request.trace_id or decision.policy_decision.trace_id,
            run_id=identity.agent_run_id if identity is not None else None,
            payload={"policy_decision": decision.to_record(), "reason": decision.reason},
        )

    def _append_revision(
        self,
        *,
        memory: Mapping[str, object],
        action: str,
        revision_type: str,
        reason: str,
        actor_type: str,
        actor_id: str | None,
    ) -> None:
        self.store.append_revision(
            {
                "memory_id": str(memory["id"]),
                "memory_key": str(memory["memory_key"]),
                "new_value": memory.get("value"),
                "source_event_ids": memory.get("source_event_ids"),
                "revision_type": revision_type,
                "action": action,
                "text_after": str(memory.get("canonical_text") or ""),
                "reason": reason,
                "actor_type": actor_type,
                "actor_id": actor_id,
                "metadata_json": {"agentic_memory": True},
            },
            actor_type=actor_type,
        )

    def _link_memory_entities(
        self,
        *,
        memory: Mapping[str, object],
        identity: AgentIdentity | None,
        trace_id: str | None,
        stage: str,
    ) -> None:
        """Best-effort deterministic entity linking for ACCEPTED memories.

        Runs only on the accept paths (auto-commit, inline confirmation,
        correction), never on review candidates awaiting dashboard review
        -- those link when they are accepted. Unlike capture, no
        sensitivity gate applies here: an explicit commit is a direct
        user/agent instruction to store exactly this content, so linking
        it into the people/entity substrate honors that intent.

        ``person``-type memories additionally get a person entity for the
        memory's title-derived name plus a memory->person
        ``related_to_person`` edge carrying ``relation: "about"``, closing
        the audit's "person memory type not linked to the people/entity
        substrate" gap.

        Failure isolation mirrors ``attach_memory_embedding``: linking
        errors never fail the commit; they log ``entity.extraction_failed``
        and the commit proceeds. Stores without the entity substrate skip
        silently.
        """
        if not store_supports_entity_linking(self.store):
            return
        actor_type = "agent" if identity is not None else "user"
        actor_id = identity.agent_id if identity is not None else None
        memory_id = str(memory["id"])
        # Event time: when the commitment was accepted (the user just
        # asserted the fact), not some earlier source timestamp.
        observed_at = memory.get("last_confirmed_at") or memory.get("created_at") or _utc_iso()
        try:
            linker = EntityLinkingService(
                self.store,
                actor_type=actor_type,
                actor_id=actor_id,
                trace_id=trace_id,
            )
            text = str(memory.get("canonical_text") or "")
            if text.strip():
                linker.link_entities_for_memory(memory_id=memory_id, text=text, observed_at=observed_at)
            if str(memory.get("memory_type") or "") == "person":
                person_name = derive_person_name_from_title(str(memory.get("title") or ""))
                if person_name is not None:
                    linker.link_memory_to_person(
                        memory_id=memory_id,
                        person_name=person_name,
                        observed_at=observed_at,
                    )
        except Exception as exc:
            logger.error(
                "memory entity linking failed memory_id=%s stage=%s error_code=%s",
                memory_id,
                stage,
                ENTITY_LINKING_ERROR_CODE,
                exc_info=(type(exc), exc, exc.__traceback__),
            )
            append_event(
                cast(EventStore, self.store),
                event_type="entity.extraction_failed",
                actor_type=actor_type,
                actor_id=actor_id,
                target_type="memory",
                target_id=memory_id,
                trace_id=trace_id,
                payload={
                    "stage": stage,
                    "error_code": ENTITY_LINKING_ERROR_CODE,
                    "error_message": ENTITY_LINKING_ERROR_MESSAGE,
                },
            )

    def _refresh_memory_derived_state(
        self,
        *,
        memory: Mapping[str, object],
        identity: AgentIdentity | None,
        trace_id: str | None,
        stage: str,
        replace_entity_links: bool,
    ) -> None:
        """Refresh every index derived from mutable memory content.

        Clear embeddings first so an unavailable provider degrades to no
        vector instead of silently retaining one for the previous text.
        Fact keys are deterministic on this write path and are always
        overwritten. Entity edges are temporal: content edits expire the
        old linker-owned edges before deriving the current set.
        """
        actor_type = "agent" if identity is not None else "user"
        actor_id = identity.agent_id if identity is not None else None
        memory_id = str(memory["id"])
        clear_embedding = getattr(self.store, "clear_memory_embedding", None)
        if callable(clear_embedding):
            clear_embedding(memory_id=memory_id)
        self._attach_or_defer_memory_embedding(
            memory,
            actor_type=actor_type,
            actor_id=actor_id,
            trace_id=trace_id,
        )
        attach_memory_fact_keys(
            self.store,
            memory,
            use_env_provider=False,
            actor_type=actor_type,
            actor_id=actor_id,
            trace_id=trace_id,
        )
        if replace_entity_links:
            self._expire_memory_entity_links(
                memory_id=memory_id,
                actor_type=actor_type,
                actor_id=actor_id,
                trace_id=trace_id,
                stage=stage,
            )
        self._link_memory_entities(
            memory=memory,
            identity=identity,
            trace_id=trace_id,
            stage=stage,
        )

    def _expire_memory_entity_links(
        self,
        *,
        memory_id: str,
        actor_type: str,
        actor_id: str | None,
        trace_id: str | None,
        stage: str,
    ) -> None:
        list_edges = getattr(self.store, "list_edges", None)
        expire_edge = getattr(self.store, "expire_edge", None)
        if not callable(list_edges) or not callable(expire_edge):
            return
        try:
            for edge in list_edges(from_id=memory_id):
                if str(edge.get("from_type") or "") != "memory":
                    continue
                if str(edge.get("edge_type") or "") not in {
                    ENTITY_MENTION_EDGE_TYPE,
                    PERSON_ABOUT_EDGE_TYPE,
                }:
                    continue
                expire_edge(edge_id=str(edge["id"]), actor_type=actor_type)
        except Exception as exc:
            logger.error(
                "memory entity-link expiry failed memory_id=%s stage=%s error_code=%s",
                memory_id,
                stage,
                ENTITY_LINKING_ERROR_CODE,
                exc_info=(type(exc), exc, exc.__traceback__),
            )
            append_event(
                self.store,
                event_type="entity.extraction_failed",
                actor_type=actor_type,
                actor_id=actor_id,
                target_type="memory",
                target_id=memory_id,
                trace_id=trace_id,
                payload={
                    "stage": f"{stage}.replace_links",
                    "error_code": ENTITY_LINKING_ERROR_CODE,
                    "error_message": ENTITY_LINKING_ERROR_MESSAGE,
                },
            )
            raise ContinuityStoreInvariantError("content mutation could not expire obsolete entity links") from exc

    def _create_provenance_links(
        self,
        *,
        memory: Mapping[str, object],
        request: MemoryCommitRequest,
        actor_type: str,
        attachable_sources: AttachableSources,
    ) -> None:
        for source_id in attachable_sources.ids:
            self.store.create_provenance_link(
                {
                    "target_type": "memory",
                    "target_id": str(memory["id"]),
                    "source_id": source_id,
                    "quote": request.conversation_excerpt,
                    "evidence_role": "supports",
                    "confidence": request.confidence,
                },
                actor_type=actor_type,
            )

    def _memory_by_confirmation_id(self, confirmation_id: str) -> VNextRow | None:
        get_memory_by_confirmation_id = getattr(self.store, "get_memory_by_confirmation_id", None)
        if callable(get_memory_by_confirmation_id):
            return get_memory_by_confirmation_id(confirmation_id)
        for memory in self.store.list_memories(status=None):
            confirmation = _agentic_metadata(memory).get("confirmation")
            if isinstance(confirmation, Mapping) and confirmation.get("confirmation_id") == confirmation_id:
                return memory
        return None

    def _latest_agentic_commit(self, identity: AgentIdentity | None) -> VNextRow | None:
        latest_agentic_commit_memory = getattr(self.store, "latest_agentic_commit_memory", None)
        if callable(latest_agentic_commit_memory):
            return latest_agentic_commit_memory(agent_id=identity.agent_id if identity is not None else None)
        for memory in self.store.list_memories(status="active"):
            agentic = _agentic_metadata(memory)
            if agentic.get("kind") != "agentic_memory_commit":
                continue
            if identity is None or agentic.get("agent_id") == identity.agent_id:
                return memory
            nested_identity = agentic.get("agent_identity")
            if isinstance(nested_identity, Mapping) and nested_identity.get("agent_id") == identity.agent_id:
                return memory
        return None

    def _invalidate_pending_derived_candidates(
        self,
        *,
        member_id: str,
        identity: AgentIdentity | None,
        reason: str,
        exclude_memory_id: str | None = None,
    ) -> list[str]:
        """Make review work stale when one of its snapshotted inputs changes.

        Bundled stores provide a targeted, locking lookup over pending
        candidate snapshots. Keeping invalidation in the same transaction as
        the member mutation ensures operators never see a candidate that can
        later republish forgotten, corrected, redacted, or superseded text.
        Third-party stores without the optional lookup still fail closed at
        acceptance through the mandatory snapshot comparison.
        """
        list_pending = getattr(self.store, "list_pending_derived_candidates_for_member", None)
        if not callable(list_pending):
            return []
        actor_type = "agent" if identity is not None else "user"
        actor_id = identity.agent_id if identity is not None else None
        invalidated_at = _utc_iso()
        invalidated_ids: list[str] = []
        for candidate in list_pending(
            member_id=member_id,
            exclude_memory_id=exclude_memory_id,
        ):
            candidate_id = str(candidate["id"])
            metadata = _memory_metadata(candidate)
            consolidation_raw = metadata.get("consolidation")
            if not isinstance(consolidation_raw, Mapping):
                continue
            consolidation = dict(consolidation_raw)
            if isinstance(consolidation.get("accepted"), Mapping):
                continue
            invalidated: JsonObject = {
                "invalidated_at": invalidated_at,
                "member_id": member_id,
                "reason": reason,
            }
            consolidation["invalidated"] = invalidated
            updated = self.store.update_memory(
                memory_id=candidate_id,
                patch={
                    "status": "stale",
                    "promotion_eligibility": "not_promotable",
                    "last_reviewed_at": invalidated_at,
                    "metadata_json": {
                        **metadata,
                        "review_required": False,
                        "consolidation": consolidation,
                    },
                },
                actor_type=actor_type,
            )
            self.store.append_revision(
                {
                    "memory_id": candidate_id,
                    "memory_key": str(updated["memory_key"]),
                    "previous_value": candidate.get("value"),
                    "new_value": updated.get("value"),
                    "source_event_ids": updated.get("source_event_ids"),
                    "revision_type": "rejected",
                    "action": "memory_consolidation_candidate_invalidated",
                    "text_before": str(candidate.get("canonical_text") or ""),
                    "text_after": str(updated.get("canonical_text") or ""),
                    "reason": reason,
                    "actor_type": actor_type,
                    "actor_id": actor_id,
                    "metadata_json": invalidated,
                },
                actor_type=actor_type,
            )
            append_event(
                self.store,
                event_type="agent.memory_consolidation_candidate_invalidated",
                actor_type=actor_type,
                actor_id=actor_id,
                target_type="memory",
                target_id=candidate_id,
                payload=invalidated,
            )
            invalidated_ids.append(candidate_id)
        return invalidated_ids

    def _transition_memory(
        self,
        *,
        identity: AgentIdentity | None,
        memory: VNextRow,
        operation: str,
        lifecycle_status: str,
        next_status: str,
        event_type: str,
        revision_type: str,
        action: str,
        reason: str,
        superseded_by: VNextRow | None = None,
        set_successor_pointer: bool = True,
        exclude_derived_candidate_id: str | None = None,
        allow_pending_consolidation_successor: bool = False,
    ) -> JsonObject:
        # Central enforcement: reject undoing/forgetting/superseding a row that
        # is already retired, and reject re-superseding back to an ancestor.
        self._require_transition(operation, str(memory.get("status") or ""))
        if superseded_by is not None:
            self._guard_supersession_acyclic(
                memory=memory,
                successor=superseded_by,
                allow_pending_consolidation=allow_pending_consolidation_successor,
            )
        metadata = _memory_metadata(memory)
        agentic = _agentic_metadata(memory)
        lifecycle_history_value = agentic.get("lifecycle_history")
        history, history_withheld = _withheld_history(
            list(lifecycle_history_value) if isinstance(lifecycle_history_value, list) else []
        )
        history.append({"status": lifecycle_status, "at": _utc_iso(), "reason": reason})
        agentic["lifecycle_status"] = lifecycle_status
        agentic["lifecycle_history"] = history
        actor_type = "agent" if identity is not None else "user"
        actor_id = identity.agent_id if identity is not None else None
        self._invalidate_pending_derived_candidates(
            member_id=str(memory["id"]),
            identity=identity,
            reason=f"source memory transitioned to {next_status} after the derived candidate was proposed",
            exclude_memory_id=exclude_derived_candidate_id,
        )
        patch: JsonObject = {"status": next_status, "metadata_json": {**metadata, "agentic_memory": agentic}}
        successor_id: str | None = None
        if superseded_by is not None:
            # Supersession pointers are first-class columns; the
            # metadata_json copies stay for backward compatibility.
            successor_id = str(superseded_by["id"])
            patch["superseded_by"] = successor_id
            patch["metadata_json"] = {**metadata, "superseded_by": successor_id, "agentic_memory": agentic}
            # ---- currency chains (stored currency) begin -------------------
            # An approved supersession closes the retired row's validity
            # window at min(existing valid_to, replacement event time). It
            # must never extend a previously reviewed expiry, and an unexpire
            # sentinel must not keep a superseded row current.
            replacement_event_time = (
                supersession_event_time(
                    superseded_by,
                    source_lookup=getattr(self.store, "get_source", None),
                )
                or _utc_iso()
            )
            patch["valid_to"] = _earliest_valid_to(
                memory.get("valid_to"),
                replacement_event_time,
            )
            # ---- currency chains (stored currency) end ---------------------
        updated = self.store.update_memory(
            memory_id=str(memory["id"]),
            patch=patch,
            actor_type=actor_type,
        )
        # set_successor_pointer=False leaves the successor's single-valued
        # supersedes column to the caller (consolidation acceptance sets it
        # once by the dedup/merge rule instead of clobbering it per member).
        if superseded_by is not None and successor_id is not None and set_successor_pointer:
            successor_metadata = _memory_metadata(superseded_by)
            self.store.update_memory(
                memory_id=successor_id,
                patch={
                    "supersedes": str(memory["id"]),
                    "metadata_json": {**successor_metadata, "supersedes": str(memory["id"])},
                },
                actor_type=actor_type,
            )
        revision_metadata: JsonObject = {"lifecycle_status": lifecycle_status}
        event_payload: JsonObject = {"lifecycle_status": lifecycle_status, "reason": reason}
        if successor_id is not None:
            revision_metadata["superseded_by"] = successor_id
            event_payload["superseded_by"] = successor_id
        self.store.append_revision(
            {
                "memory_id": str(updated["id"]),
                "memory_key": str(updated["memory_key"]),
                "previous_value": memory.get("value"),
                "new_value": updated.get("value"),
                "source_event_ids": updated.get("source_event_ids"),
                "revision_type": revision_type,
                "action": action,
                "text_before": str(memory.get("canonical_text") or ""),
                "text_after": str(updated.get("canonical_text") or ""),
                "reason": reason,
                "actor_type": actor_type,
                "actor_id": actor_id,
                "metadata_json": revision_metadata,
            },
            actor_type=actor_type,
        )
        append_event(
            self.store,
            event_type=event_type,
            actor_type=actor_type,
            actor_id=actor_id,
            target_type="memory",
            target_id=str(updated["id"]),
            payload=event_payload,
        )
        return {
            "status": lifecycle_status,
            "write_mode": "commit",
            "memory": updated,
            "rationale_withheld": history_withheld,
        }


def _bounded_lesson_text(value: object, *, field: str, limit: int) -> str:
    """One lesson text field: the same collapse, size and character rules as the commit text."""
    text = _normalized_text(value, field_name=field)
    if len(text) > limit:
        raise VNextMemoryCommitValidationError(f"{field} must be at most {limit:,} characters, got {len(text):,}")
    if any(unicodedata.category(character).startswith("C") for character in text):
        raise VNextMemoryCommitValidationError(f"{field} must not contain control characters")
    return text


_LESSON_FIELDS = ("applies_when", "what_happened", "do_instead")


def _lesson_paths(value: object, *, field: str = "lesson.paths") -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise VNextMemoryCommitValidationError(f"{field} must be an array of strings")
    if len(value) > _MAX_COMMIT_LESSON_PATHS:
        raise VNextMemoryCommitValidationError(f"{field} must hold at most {_MAX_COMMIT_LESSON_PATHS} entries")
    paths: list[str] = []
    for entry in value:
        if not isinstance(entry, str):
            raise VNextMemoryCommitValidationError(f"{field} must be an array of strings")
        path = " ".join(entry.split()).strip()
        if not path:
            raise VNextMemoryCommitValidationError(f"{field} entries must not be empty")
        if len(path) > _MAX_COMMIT_LESSON_PATH_CHARS:
            raise VNextMemoryCommitValidationError(
                f"{field} entries must be at most {_MAX_COMMIT_LESSON_PATH_CHARS} characters"
            )
        if path.startswith(("/", "~")) or ".." in path.split("/") or re.search(r"^[A-Za-z]:", path) or ":" in path:
            raise VNextMemoryCommitValidationError(
                f"{field} entries must be repo-relative paths or globs: no leading / or ~, "
                "no .. segment, and no drive letter"
            )
        if "\\" in path:
            raise VNextMemoryCommitValidationError(
                f"{field} entries must be repo-relative paths or globs: a backslash is not a path separator"
            )
        if any(unicodedata.category(character).startswith("C") for character in path):
            raise VNextMemoryCommitValidationError(f"{field} entries must not contain control characters")
        paths.append(path)
    return tuple(paths)


def _lesson_block_from_payload(value: object) -> LessonBlock:
    if not isinstance(value, Mapping):
        raise VNextMemoryCommitValidationError("lesson must be an object")
    unknown = sorted(str(key) for key in value if key not in (*_LESSON_FIELDS, "paths"))
    if unknown:
        raise VNextMemoryCommitValidationError(f"lesson has unknown fields: {', '.join(unknown)}")
    missing = [name for name in _LESSON_FIELDS if value.get(name) is None]
    if missing:
        raise VNextMemoryCommitValidationError(f"lesson is missing {', '.join(missing)}")
    return LessonBlock(
        applies_when=_bounded_lesson_text(
            value["applies_when"], field="lesson.applies_when", limit=_MAX_COMMIT_LESSON_APPLIES_WHEN_CHARS
        ),
        what_happened=_bounded_lesson_text(
            value["what_happened"], field="lesson.what_happened", limit=_MAX_COMMIT_LESSON_WHAT_HAPPENED_CHARS
        ),
        do_instead=_bounded_lesson_text(
            value["do_instead"], field="lesson.do_instead", limit=_MAX_COMMIT_LESSON_DO_INSTEAD_CHARS
        ),
        paths=_lesson_paths(value.get("paths")),
    )


def lesson_derived_text(lesson: LessonBlock) -> str:
    """The stored text of a lesson commit, derived so the block and the text cannot disagree."""

    return (
        f"Applies when: {lesson.applies_when} Do instead: {lesson.do_instead} "
        f"What happened: {lesson.what_happened}"
    )


def _rule_block_from_payload(value: object) -> RuleBlock:
    if not isinstance(value, Mapping):
        raise VNextMemoryCommitValidationError("rule must be an object")
    unknown = sorted(str(key) for key in value if key not in {"rule", "reason", "applies_when", "paths", "replaces"})
    if unknown:
        raise VNextMemoryCommitValidationError(f"rule has unknown fields: {', '.join(unknown)}")
    applies_when = value.get("applies_when")
    replaces = value.get("replaces")
    if replaces is not None:
        try:
            replaces = str(UUID(_normalized_text(replaces, field_name="rule.replaces")))
        except ValueError as exc:
            raise VNextMemoryCommitValidationError("rule.replaces must be a memory id") from exc
    return RuleBlock(
        rule=_bounded_lesson_text(value.get("rule"), field="rule.rule", limit=MAX_COMMIT_RULE_CHARS),
        reason=_bounded_lesson_text(value.get("reason"), field="rule.reason", limit=MAX_COMMIT_RULE_REASON_CHARS),
        applies_when=(
            _bounded_lesson_text(applies_when, field="rule.applies_when", limit=_MAX_COMMIT_LESSON_APPLIES_WHEN_CHARS)
            if applies_when is not None else None
        ),
        paths=_lesson_paths(value.get("paths"), field="rule.paths"),
        replaces=replaces,
    )


def lesson_derived_title(lesson: LessonBlock) -> str:
    """The stored title of a lesson commit: the first 80 characters of applies_when."""

    return lesson.applies_when[:80]


LESSON_MUTATION_REFUSED_MESSAGE = (
    "this memory carries a lesson, which cannot be edited, superseded, corrected or "
    "confirmed with new text; reject it and record a new one"
)


RULE_MUTATION_REFUSED_MESSAGE = "this memory carries a rule, which cannot be edited; write its replacement with rule.replaces"


def lesson_from_memory(memory: Mapping[str, object]) -> JsonObject | None:
    """The lesson block a stored memory's value holds, or None."""

    value = memory.get("value")
    if isinstance(value, Mapping):
        lesson = value.get("lesson")
        if isinstance(lesson, Mapping):
            return dict(lesson)
    return None


def commit_block_edit_message(memory: Mapping[str, object], *, with_text: bool) -> str | None:
    """Return the fixed public edit refusal for a stored commit block."""
    if with_text:
        block = commit_block_kind(memory, legacy_lesson=True)
        if block == "lesson":
            return LESSON_MUTATION_REFUSED_MESSAGE
        if block == "rule":
            return RULE_MUTATION_REFUSED_MESSAGE
    return None


def refuse_lesson_mutation(memory: Mapping[str, object], *, with_text: bool) -> None:
    """One check every door that rewrites a stored memory's text, title or value calls.

    A memory that carries a lesson can never have its text, title or value
    rewritten, and a waiting lesson becomes active only through approve by
    the owner or an admin key: the block and the derived text would otherwise
    disagree. A confirm that carries no new text works and keeps the block.
    The block changes only by rejecting the memory and recording a new one.
    """

    message = commit_block_edit_message(memory, with_text=with_text)
    if message is not None:
        raise VNextMemoryCommitValidationError(message)


def rule_activation_decision(
    memory: Mapping[str, object], identity: AgentIdentity | None, decision: PolicyDecision,
) -> PolicyDecision:
    if decision.decision == "blocked" or commit_block_kind(memory) != "rule" or caller_may_publish_lesson(identity):
        return decision
    return replace(decision, decision="blocked", reasons=(*decision.reasons, RULE_REQUIRES_PUBLISHER))


def refuse_rule_in_correction(value: Mapping[str, object] | None) -> None:
    if commit_block_kind({"value": value}) == "rule":
        raise VNextMemoryCommitValidationError("a rule can only be written by the commit door")


def memory_commit_request_from_payload(payload: Mapping[str, object], *, user_id: object) -> MemoryCommitRequest:
    raw_rule = payload.get("rule")
    raw_lesson = payload.get("lesson")
    rule: RuleBlock | None = None
    if raw_rule is not None:
        if raw_lesson is not None:
            raise VNextMemoryCommitValidationError("a commit takes one of lesson or rule")
        if "confidence" in payload or "source_type" in payload:
            raise VNextMemoryCommitValidationError("confidence and source_type must be left out when the commit carries a rule")
        rule = _rule_block_from_payload(raw_rule)
    confidence = payload.get("confidence", 0.9)
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise VNextMemoryCommitValidationError("confidence must be a number")
    if confidence < 0.0 or confidence > 1.0:
        raise VNextMemoryCommitValidationError("confidence must be between 0.0 and 1.0")
    lesson: LessonBlock | None = None
    if raw_lesson is not None:
        lesson = _lesson_block_from_payload(raw_lesson)
        if payload.get("canonical_text") is not None:
            raise VNextMemoryCommitValidationError("canonical_text must be left out when the commit carries a lesson")
        raw_memory_type = payload.get("memory_type")
        if raw_memory_type is not None and _enum_value(
            raw_memory_type, field_name="memory_type", allowed_values=VNEXT_MEMORY_TYPES, aliases=_MEMORY_TYPE_ALIASES
        ) != "procedure":
            raise VNextMemoryCommitValidationError("a commit with a lesson has memory_type procedure")
        memory_type = "procedure"
        domain_raw = payload.get("domain")
        domain = (
            "project"
            if domain_raw is None
            else _enum_value(domain_raw, field_name="domain", allowed_values=VNEXT_DOMAINS, aliases=_DOMAIN_ALIASES)
        )
        title = _optional_text(payload.get("title")) or lesson_derived_title(lesson)
        canonical_text = lesson_derived_text(lesson)
    elif rule is not None:
        if payload.get("canonical_text") is not None:
            raise VNextMemoryCommitValidationError("canonical_text must be left out when the commit carries a rule")
        raw_memory_type = payload.get("memory_type")
        if raw_memory_type is not None and _enum_value(
            raw_memory_type, field_name="memory_type", allowed_values=VNEXT_MEMORY_TYPES, aliases=_MEMORY_TYPE_ALIASES
        ) != "procedure":
            raise VNextMemoryCommitValidationError("a commit with a rule has memory_type procedure")
        memory_type = "procedure"
        domain_raw = payload.get("domain")
        domain = (
            "project"
            if domain_raw is None
            else _enum_value(domain_raw, field_name="domain", allowed_values=VNEXT_DOMAINS, aliases=_DOMAIN_ALIASES)
        )
        title = rule.rule[:80]
        canonical_text = f"Rule: {rule.rule} Reason: {rule.reason}"
        if rule.applies_when is not None:
            canonical_text += f" Applies when: {rule.applies_when}"
    else:
        memory_type = _enum_value(
            payload.get("memory_type", "semantic"),
            field_name="memory_type",
            allowed_values=VNEXT_MEMORY_TYPES,
            aliases=_MEMORY_TYPE_ALIASES,
        )
        domain = _enum_value(
            payload.get("domain", "unknown"),
            field_name="domain",
            allowed_values=VNEXT_DOMAINS,
            aliases=_DOMAIN_ALIASES,
        )
        title = _normalized_text(payload.get("title"), field_name="title")
        canonical_text = _commit_canonical_text(payload.get("canonical_text"))
    return MemoryCommitRequest(
        user_id=str(user_id),
        title=title,
        canonical_text=canonical_text,
        memory_type=memory_type,
        domain=domain,
        sensitivity=_enum_value(
            payload.get("sensitivity", "unknown"),
            field_name="sensitivity",
            allowed_values=VNEXT_SENSITIVITY_LEVELS,
            aliases=_SENSITIVITY_ALIASES,
        ),
        confidence=float(confidence),
        intent=_normalized_text(payload.get("intent", "explicit_remember"), field_name="intent"),
        source_type=_normalized_text(payload.get("source_type", "direct_user_instruction"), field_name="source_type"),
        source_refs=_object_tuple(payload.get("source_refs")),
        conversation_excerpt=_optional_text(payload.get("conversation_excerpt")),
        rationale=_optional_text(payload.get("rationale")),
        idempotency_key=_optional_text(payload.get("idempotency_key")),
        project_scope=_string_tuple(payload.get("project_scope")),
        contradiction_refs=_string_tuple(payload.get("contradiction_refs")),
        trace_id=_optional_text(payload.get("trace_id")),
        lesson=lesson,
        rule=rule,
    )


__all__ = [
    "CONFIRMATION_EXPIRY_HOURS",
    "CONSOLIDATION_ACCEPTABLE_STATUSES",
    "EXPIRE_BLOCKED_STATUSES",
    "MEMORY_COMMIT_STATUSES",
    "MEMORY_COMMIT_WRITE_MODES",
    "MEMORY_STATUSES",
    "VALID_TO_UNBOUNDED_SENTINEL",
    "MemoryCommitPolicyDecision",
    "MemoryCommitRequest",
    "MemoryCommitTextTooLarge",
    "VNextMemoryCommitService",
    "VNextMemoryCommitValidationError",
    "VNEXT_DOMAINS",
    "VNEXT_MEMORY_TYPES",
    "VNEXT_SENSITIVITY_LEVELS",
    "evaluate_memory_commit_policy",
    "is_pending_consolidation_candidate",
    "AUTO_PROMOTED_EVENT",
    "load_promotion_settings",
    "memory_commit_request_from_payload",
    "promotion_candidate_for_request",
]
