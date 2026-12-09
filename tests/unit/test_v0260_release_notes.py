"""Hold the v0.26.0 release claims and verify the published records."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess

import pytest

from tests.unit.test_v0240_release_notes import _tag_python
from tests.unit.test_v0250_release_notes import _export

ROOT = Path(__file__).resolve().parents[2]
REPOSITORY = Path(os.environ.get("BENCH_TEST_SOURCE", ROOT))
NOTES = "docs/release/v0.26.0-release-notes.md"
HEADING = "## v0.26.0 \u2014 2026-12-09"
BASE = "150326f99b265169e5c14f5961f6cf891ab8ad0d"
PRIOR = "v0.25.0"
RELEASE = "v0.26.0"
TAG_COMMIT = "e768cfdd0a4dd0565d146d4c99640e879ad05a7a"
PRIOR_COMMIT = "414f9f2b14126dbbcad6990d0b05669deec7172d"
CHECKSUMS = "docs/release/v0.26.0-checksums.txt"
MARKETPLACE = ".claude-plugin/marketplace.json"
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
    after = _git("show", f"{RELEASE}:CHANGELOG.md")
    assert after.startswith(f"# Changelog\n\n## Unreleased\n\n{HEADING}\n")
    moved, after_history = after.split(HEADING + "\n", 1)[1].split("\n## ", 1)
    assert moved == entries.replace(MARKER + " ", "")
    assert after_history == history
    working = _text("CHANGELOG.md").split(HEADING + "\n", 1)[1].split("\n## ", 1)[0]
    assert working == moved


def test_the_released_marker_is_absent_from_documents_code_and_manifest() -> None:
    """Guard edit: search the tag for released wording instead of the previous marker."""
    marker = MARKER
    found = subprocess.run(
        ["git", "grep", "-l", "-F", "-e", marker, RELEASE], cwd=REPOSITORY, text=True, capture_output=True,
    )
    assert found.returncode == 1, (found.stdout, found.stderr)


def test_the_tag_has_finalized_metadata_and_pending_notes(tmp_path: Path) -> None:
    """Guard edit: validate the previous export as if it were the v0.26.0 release."""
    tree = _export(RELEASE, tmp_path / "release")
    probe = """
from pathlib import Path
import json
import sys
from scripts import release_check
root = Path(sys.argv[1])
metadata, issues = release_check.validate_metadata(root)
issues.extend(release_check.validate_release_document_state(root, version=metadata.version, require_finalized=True))
print(json.dumps([metadata.version, issues]))
"""
    assert json.loads(_tag_python(tree, tmp_path, probe, str(tree))) == ["0.26.0", []]


@pytest.mark.parametrize(("site", "value"), (
    ("pyproject.toml", 'version = "0.26.0"'),
    ("apps/web/package.json", '"version": "0.26.0"'),
    ("plugins/alice-memory/.claude-plugin/plugin.json", '"version": "0.26.0"'),
    ("plugins/alice-memory/.mcp.json", '"alice-memory==0.26.0"'),
    ("plugins/alice-memory/hooks/hooks.json", '"alice-memory==0.26.0"'),
    ("packaging/mcpb/manifest.json", '"version": "0.26.0"'),
), ids=("package", "web", "plugin", "server", "hook", "bundle"))
def test_the_tag_records_each_version_site(site: str, value: str) -> None:
    """Guard edit: expect the previous version at this site."""
    assert value in _git("show", f"{RELEASE}:{site}")


def test_the_tag_keeps_the_install_baseline() -> None:
    """Guard edit: expect the tag to have its own published checksum receipt."""
    checksums = f"docs/release/{PRIOR}-checksums.txt"
    for path in (MARKETPLACE, checksums):
        assert _git("show", f"{RELEASE}:{path}") == _git("show", f"{BASE}:{path}")
    assert _git("ls-tree", "--name-only", RELEASE, CHECKSUMS) == ""


def test_no_migration_is_needed_between_the_two_releases() -> None:
    """Guard edit: compare the migration tree to a tag with an earlier schema."""
    migrations = "apps/api/alembic/versions"
    assert _git("rev-parse", f"{PRIOR}:{migrations}") == _git("rev-parse", f"{RELEASE}:{migrations}")


def test_the_marketplace_pins_the_published_release() -> None:
    """Guard edits: restore the earlier main ref or SHA, or expect a different tag commit or pin."""
    source = json.loads(_text(MARKETPLACE))["plugins"][0]["source"]
    assert (source["ref"], source["sha"]) == (RELEASE, TAG_COMMIT)
    assert _git("rev-parse", f"{RELEASE}^{{commit}}").strip() == TAG_COMMIT
    tagged = json.loads(_git("show", f"{RELEASE}:{MARKETPLACE}"))["plugins"][0]["source"]
    assert (tagged["ref"], tagged["sha"]) == (PRIOR, PRIOR_COMMIT)
    assert _git("rev-parse", f"{PRIOR}^{{commit}}").strip() == PRIOR_COMMIT


def test_the_notes_record_publication_and_checksums() -> None:
    """Mutation: set publication_status back to pending in the published notes."""
    lines = _text(NOTES).splitlines()
    assert lines[0] == "# Alice v0.26.0 Release Notes"
    assert lines[1] == (
        '<!-- alice-release-state: {"schema_version":"alice_release_document_state_v1","version":"0.26.0",'
        '"publication_status":"published","checksums_status":"recorded"} -->'
    )
    assert sum("alice-release-state" in line for line in lines) == 1
    assert (ROOT / CHECKSUMS).is_file()


def test_the_checksums_file_records_both_published_artifacts() -> None:
    """Guard edits: change a digest, distribution name or line of the prior receipt format."""
    prior = _git("show", f"{RELEASE}:docs/release/{PRIOR}-checksums.txt").splitlines(keepends=True)
    current = _text(CHECKSUMS).splitlines(keepends=True)
    assert len(current) == len(prior) == 19
    assert [line.replace("0.25.0", "0.26.0") for line in prior[:-2]] == current[:-2]
    assert current[-2:] == [
        "9650c6cd14b577c9368b0e043445151f15a9d391ec888b2f5214defed68bdb59  alice_memory-0.26.0-py3-none-any.whl\n",
        "eac1789b403986c661edceebbd2b6cfadebaeb71cc03a08b06d8e52186402c79  alice_memory-0.26.0.tar.gz\n",
    ]


def test_the_upgrade_step_records_the_new_marketplace_pin() -> None:
    """Mutation: remove the marketplace follow-up beside step 6."""
    step = "6. The Claude Code marketplace pin moves to v0.26.0 in the post-publication change."
    update = (
        "   > **Update (2026-12-09):** v0.26.0 is published, and the marketplace file on `main` now pins the v0.26.0 tag "
        "commit, so the marketplace install runs v0.26.0. The copy inside the v0.26.0 tag still pins v0.25.0. "
        "Add the marketplace from the repository."
    )
    notes = _text(NOTES)
    assert f"{step}\n\n{update}\n\n## The owner's rules" in notes
    assert notes.count("**Update (2026-12-09):** v0.26.0 is published") == 1


def _flat(path: str) -> str:
    return " ".join(_text(path).split())


def test_the_control_documents_name_v0260_as_latest_and_v0250_as_prior() -> None:
    """Mutation: restore the v0.26.0 candidate line in the README."""
    for name in ("ARCHITECTURE.md", "CURRENT_STATE.md", "PRODUCT_BRIEF.md", "README.md",
                 "RELEASING.md", "ROADMAP.md", "docs/vnext/README.md"):
        text = _flat(name)
        assert "`v0.26.0` is the current release candidate. It is not published." not in text, name
        assert "`v0.26.0` is the latest published release" in text, name
        assert "`v0.25.0` is the latest published release" not in text, name
    for name in ("ARCHITECTURE.md", "CURRENT_STATE.md", "PRODUCT_BRIEF.md", "README.md", "ROADMAP.md"):
        assert "`v0.25.0` is the immediately prior published release" in _flat(name), name
    for name in ("ARCHITECTURE.md", "CURRENT_STATE.md", "PRODUCT_BRIEF.md", "ROADMAP.md"):
        assert CHECKSUMS in _text(name), name
    assert "artifact digests are in `docs/release/v0.25.0-checksums.txt`." in _flat("ARCHITECTURE.md")
    assert f"- [v0.26.0 release notes]({NOTES})" in _text("README.md")
    assert "[latest published release notes](../release/v0.26.0-release-notes.md)" in _flat("docs/vnext/README.md")
    assert "[v0.26.0 release notes](release/v0.26.0-release-notes.md)" in _text("docs/overview.md")
    assert f"`{NOTES}`, with artifact digests in `{CHECKSUMS}`." in _flat("ROADMAP.md")
    state = _text("CURRENT_STATE.md")
    assert f"- `{NOTES}`\n- `{CHECKSUMS}`\n" in state
    assert "`v0.25.0` is the immediately prior published release; its records are" in state
    latest = "## What `v0.26.0` Shipped"
    previous = "## What `v0.25.0` Shipped"
    assert state.index(latest) < state.index(previous)
    assert f"[release notes]({NOTES})" in state.split(latest, 1)[1].split(previous, 1)[0]
    assert f"{previous}\n\n`v0.25.0` is the immediately prior published release." in state
    for earlier in ("v0.24.1", "v0.24.0", "v0.23.1", "v0.23.0", "v0.22.0", "v0.21.1", "v0.21.0"):
        assert f"## What `{earlier}` Shipped\n\n`{earlier}` is an earlier published release." in state
    history = " ".join(state.split())
    assert "pins the plugin to the `v0.26.0` tag commit, so the plugin installs from that marketplace." in history
    assert "`v0.26.0` tag has it still pinned to the `v0.25.0` tag commit." in history
    assert "`v0.25.0` tag has it still pinned to the `v0.24.1` tag commit," in history


def test_the_install_and_checkout_lines_name_v0260_as_the_latest_release() -> None:
    """Mutation: set the headless install guide's --tag back to v0.25.0."""
    guide = _flat("docs/alpha/headless-ubuntu-install.md")
    assert "use the latest published release tag (`v0.26.0`) for an immutable deployment." in guide
    assert "with the latest published release tag (`v0.26.0`): `--tag v0.26.0`." in guide
    assert "v0.25.0" not in guide
    for name in ("README.md", "docs/alpha/quickstart.md", "docs/overview.md"):
        page = _flat(name)
        assert "To run v0.26.0, run `git checkout v0.26.0` before `make setup`." in page, name
        assert "git checkout v0.25.0" not in page, name
    assert "on top of the latest published `v0.26.0` baseline." in _flat("docs/integrations/reference-paths.md")
