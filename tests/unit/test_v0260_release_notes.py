"""Hold the v0.26.0 release claims and verify the candidate records."""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess

import pytest

from scripts import release_check

ROOT = Path(__file__).resolve().parents[2]
REPOSITORY = Path(os.environ.get("BENCH_TEST_SOURCE", ROOT))
NOTES = "docs/release/v0.26.0-release-notes.md"
HEADING = "## v0.26.0 \u2014 2026-12-09"
BASE = "150326f99b265169e5c14f5961f6cf891ab8ad0d"
PRIOR = "v0.25.0"
RELEASE_VERSION = "0.26.0"
MARKER = "Unreleased (on " + "main, not in v0.25.0):"


def _text(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def _git(*args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=REPOSITORY, text=True)


def _sections() -> dict[str, str]:
    lead, *parts = re.split(r"^## (.+)\n", _text(NOTES), flags=re.MULTILINE)
    return {"Lead": lead, **dict(zip(parts[::2], parts[1::2], strict=True))}


CLAIMS = (
    pytest.param(
        'Lead',
        'The owner writes rules with a reason.',
        id='lead-owner-rule',
    ),
    pytest.param(
        'Lead',
        'Agents see the rules that always apply in their session brief and look up rules for their task '
        'with `alice_lessons`.',
        id='lead-agent-lookup',
    ),
    pytest.param(
        'Lead',
        "An install without keys can store an agent's own observation without waiting.",
        id='lead-observation',
    ),
    pytest.param(
        'Lead',
        'The SQLite owner decides waiting memories with `alice-memory review`.',
        id='lead-owner-review',
    ),
    pytest.param(
        'What to do after upgrading',
        'Upgrade the copy your hosts run with `uv tool upgrade alice-memory` or `pip install -U '
        'alice-memory`, check `alice-memory --version`, and restart the hosts.',
        id='restart-hosts',
    ),
    pytest.param(
        'What to do after upgrading',
        'No database migration is needed.',
        id='no-migration',
    ),
    pytest.param(
        'What to do after upgrading',
        'If your named agent could only read because it omitted its permission profile on an install '
        "without keys, it now defaults to `trusted_local_agent` and can write within that profile's "
        'limits.',
        id='explain-profile-change',
    ),
    pytest.param(
        'What to do after upgrading',
        'To keep it read only, set its permission profile to `read_only_agent`.',
        id='keep-read-only',
    ),
    pytest.param(
        'What to do after upgrading',
        'If your integration reads `alice_lessons`, handle `rules` and `rules_left_out` when a rule is '
        'returned or left out.',
        id='handle-lookup-fields',
    ),
    pytest.param(
        'What to do after upgrading',
        'A parser that reads the session brief by its labels sees **rule** and **lesson** lines.',
        id='parse-brief-labels',
    ),
    pytest.param(
        'What to do after upgrading',
        'If you run the web console from a checkout, run `pnpm install --frozen-lockfile` in `apps/web`.',
        id='reinstall-web',
    ),
    pytest.param(
        'What to do after upgrading',
        'The Claude Code marketplace pin moves to v0.26.0 in the post-publication change.',
        id='marketplace',
    ),
    pytest.param(
        "The owner's rules",
        "An explicit commit accepts a rule with the owner's instruction and its reason, plus optional "
        'applicability and paths.',
        id='rule-block',
    ),
    pytest.param(
        "The owner's rules",
        'A rule can replace an active rule atomically.',
        id='replace-atomically',
    ),
    pytest.param(
        "The owner's rules",
        'The direct SQLite MCP commands initialize a fresh vault before its first named write.',
        id='fresh-vault',
    ),
    pytest.param(
        "The owner's rules",
        'v0.25.0 had no rule block and refused a fresh named write without a profile.',
        id='prior-commit-and-fresh-vault',
    ),
    pytest.param(
        "The owner's rules",
        '`alice_lessons` returns readable published rules that always apply or match the task or paths.',
        id='rules-lookup',
    ),
    pytest.param(
        "The owner's rules",
        'The brief shows as many whole always rules as fit and counts the ones it leaves out.',
        id='brief-omissions',
    ),
    pytest.param(
        "The owner's rules",
        'v0.25.0 had no rule results and printed lessons on **fact** lines.',
        id='prior-rule-and-brief',
    ),
    pytest.param(
        'Installs without keys',
        'A named MCP or HTTP agent on an install without active keys defaults to `trusted_local_agent` '
        'when it omits a profile.',
        id='named-default',
    ),
    pytest.param(
        'Installs without keys',
        'The `openclaw` id keeps its `project_scoped_agent` default.',
        id='openclaw-default',
    ),
    pytest.param(
        'Installs without keys',
        'A lesson from a trusted local or project-scoped caller publishes when the write commits.',
        id='immediate-lesson',
    ),
    pytest.param(
        'Installs without keys',
        'v0.25.0 treated ordinary named callers without a profile as read only and held otherwise '
        'committable lessons from those two profiles for review.',
        id='prior-defaults',
    ),
    pytest.param(
        'Installs without keys',
        'An install without active keys can commit a fact or lesson marked `agent_observation` when its '
        'other checks allow the write.',
        id='observation-commit',
    ),
    pytest.param(
        'Installs without keys',
        'v0.25.0 held the observation for review when it reached the non-direct source check.',
        id='prior-observation',
    ),
    pytest.param(
        "The owner's review command",
        'On SQLite, the owner can list, inspect, approve and reject waiting memories with `alice-memory '
        'review`.',
        id='review-actions',
    ),
    pytest.param(
        "The owner's review command",
        'A waiting receipt and the local session brief name the command.',
        id='review-guidance',
    ),
    pytest.param(
        "The owner's review command",
        'v0.25.0 had no owner review command and its waiting receipt gave no review location.',
        id='prior-review',
    ),
    pytest.param(
        "The pages and the web console's development tree",
        'The README, security pages and guides correct the wording about review, supported platforms, '
        'context-pack reranker inputs and repeated commits without a key.',
        id='documentation',
    ),
    pytest.param(
        "The pages and the web console's development tree",
        'The wording describes behaviour already present in v0.25.0.',
        id='existing-behaviour',
    ),
    pytest.param(
        "The pages and the web console's development tree",
        "The web console's development tree pins `cross-spawn` to 7.1.2 through a pnpm override.",
        id='dev-override',
    ),
    pytest.param(
        "The pages and the web console's development tree",
        'The v0.25.0 development tree resolved 7.0.6.',
        id='prior-dev-tree',
    ),
    pytest.param(
        'Behaviour changes an integrator will notice',
        '`alice_lessons` returns `rules` and `rules_left_out` when it returns or leaves out a rule.',
        id='conditional-rule-fields',
    ),
    pytest.param(
        'Behaviour changes an integrator will notice',
        'The lesson count still counts lessons.',
        id='lesson-count',
    ),
    pytest.param(
        'Behaviour changes an integrator will notice',
        'The session brief labels rules with **rule** and lessons with **lesson**.',
        id='brief-labels',
    ),
    pytest.param(
        'Behaviour changes an integrator will notice',
        'When only rules for a task are available, the brief names the lookup.',
        id='task-rule-guidance',
    ),
    pytest.param(
        'Behaviour changes an integrator will notice',
        'With no active keys, a named MCP or HTTP caller can declare `read_only_agent` to keep context '
        'lookup only.',
        id='retain-read-only-profile',
    ),
    pytest.param(
        'Security',
        'On an install without active keys, a named agent that omits its profile gets trusted local '
        'standing, subject to the `openclaw` default.',
        id='security-keyless-default',
    ),
    pytest.param(
        'Security',
        'v0.25.0 gave an ordinary named agent read-only standing in that case.',
        id='security-prior-default',
    ),
    pytest.param(
        'Security',
        "Installs with active keys still take the caller's standing from the key.",
        id='security-keyed-standing',
    ),
    pytest.param(
        'Security',
        'See the [three stated limits](../alpha/known-limitations.md).',
        id='security-limit-link',
    ),
    pytest.param(
        'What this release does not claim',
        'See [retirement standing, the staleness sweep and web console '
        'review](../alpha/known-limitations.md).',
        id='known-limits',
    ),
    pytest.param(
        'Install',
        'pip install alice-memory==0.26.0 && alice-memory install',
        id='pip-install',
    ),
    pytest.param(
        'Install',
        'With uv, run `uvx alice-memory==0.26.0 install`.',
        id='uv-install',
    ),
)


@pytest.mark.parametrize(("section", "sentence"), CLAIMS)
def test_each_release_sentence_is_held(section: str, sentence: str) -> None:
    """Guard edit: delete the sentence named by this case from its section."""

    assert sentence in " ".join(_sections()[section].split())


def test_the_notes_follow_the_release_section_order() -> None:
    """Guard edit: rename the Security heading."""

    assert list(_sections()) == [
        "Lead", "What to do after upgrading", "The owner's rules", "Installs without keys",
        "The owner's review command", "The pages and the web console's development tree",
        "Behaviour changes an integrator will notice", "Security", "What this release does not claim", "Install",
    ]


def test_the_security_section_opens_with_the_review_disclosure() -> None:
    """Guard edit: replace the disclosure's statement about fixes."""

    opening = _sections()["Security"].strip().split("\n\n", 1)[0]
    assert opening == (
        "This release was checked with automated security scanning and internal adversarial review. "
        "A second internal review is still being worked through: some of its findings are not fixed yet, "
        "and this release fixes none of them. No one outside the project has audited the code."
    )


def test_the_changelog_moves_seven_entries_and_preserves_history() -> None:
    """Guard edit: remove the date from the release heading."""

    before = _git("show", f"{BASE}:CHANGELOG.md")
    entries, history = before.split("\n## Unreleased\n", 1)[1].split("\n## ", 1)
    assert entries.count(MARKER) == 7
    after = _text("CHANGELOG.md")
    assert after.startswith(f"# Changelog\n\n## Unreleased\n\n{HEADING}\n")
    moved, after_history = after.split(HEADING + "\n", 1)[1].split("\n## ", 1)
    assert moved == entries.replace(MARKER + " ", "")
    assert after_history == history


def test_the_released_marker_is_absent_from_documents_code_and_manifest() -> None:
    """Guard edit: look for the released wording in place of the old marker."""

    marker = MARKER.encode()
    paths = _git("ls-files", "-z").split("\0")
    found = [name for name in paths if name and (ROOT / name).is_file() and marker in (ROOT / name).read_bytes()]
    assert found == []


def test_the_candidate_version_sites_agree_and_the_notes_are_pending() -> None:
    """Guard edit: put the previous version back at any candidate version site."""

    metadata, issues = release_check.validate_metadata(ROOT)
    assert metadata.version == RELEASE_VERSION
    assert issues == []
    assert release_check.validate_release_document_state(ROOT, version=RELEASE_VERSION, require_finalized=True) == []


def test_the_install_baseline_still_points_to_the_published_release() -> None:
    """Guard edit: pin the marketplace to the candidate."""

    marketplace = ".claude-plugin/marketplace.json"
    assert _text(marketplace) == _git("show", f"{BASE}:{marketplace}")
    checksums = f"docs/release/{PRIOR}-checksums.txt"
    assert _text(checksums) == _git("show", f"{BASE}:{checksums}")
    assert not (ROOT / "docs/release/v0.26.0-checksums.txt").exists()
