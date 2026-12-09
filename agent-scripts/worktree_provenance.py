#!/usr/bin/env python3
"""Per-worktree backlog provenance: one explicit marker, shared predicates.

The problem this solves: attributing a write to the backlog item a worktree
belongs to used to rest on two heuristics — an exact ``related_files`` path
match, or the worktree's branch name being the item slug. A branch renamed
away from the slug broke attribution, and attributing by *repository* instead
would misfire whenever two items share a repo (the claim check denies unless
a claim is held on every pointed-at item).

The fix is a provenance marker: ``worktree.py`` stamps
``$(git rev-parse --git-dir)/devstatus_item`` with the item slug when it
creates or reuses a worktree for a backlog item. In a linked worktree
``--git-dir`` resolves to ``<repo>/.git/worktrees/<id>/``, so the marker is
per-worktree, lives outside the checkout (never committed, no gitignore
churn), survives branch renames, and attributes a worktree to exactly one
item. Verified on git 2.43: the linked worktree sees its marker, the main
checkout cannot. No ``extensions.worktreeConfig`` needed.

Attribution rules, as one pure predicate both ``guard_rails.py`` and
``work_tracker_mutation.py`` call (duplicated detection is what drifted
before):

- A **live** marker (its slug is in the in-progress set) decides the
  worktree alone; branch matching does not also attribute, so concurrent
  same-repo items can never deny each other's claimed worktrees.
- An **unmarked or stale** (slug no longer in progress) worktree falls back
  to ``branch == slug``, matching the pre-marker behavior.
- Main checkouts never attribute via either rule — R2 owns those.

The completion-notice predicate was retired when review/approve/done grew
the pre-mutation committed-work guard (:func:`inspect_item_worktrees`):
the inspector inherits the marker-OR-branch attribution for attributed
targets and answers dirty/merged/problem facts, read-only, before any
lifecycle mutation runs. "Merged" means an ancestor of the local default
branch, or of ``refs/heads/<target_branch>`` when the item declares an
integration branch (work landed on e.g. ``release-1``, never main); a
declared branch that does not exist is a problem, never a pass.
:func:`branch_name_problem` validates such a declaration with git's own
``check-ref-format --branch`` rules.

Nothing here mutates the backlog store. Git calls are bounded — a guard that
hangs is a guard that silently permits.

Usage (library):
    from worktree_provenance import (
        classify, marker_path, read_marker, read_marker_for_worktree,
        worktree_points_at_item, write_marker,
    )

Environment
  None; this module reads no configuration. It honors nothing equivalent to
  GUARD_RAILS_OFF — callers own their own disable switches.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import cli_common

# What this module does with toolkit data (checked by scripts/check_toolkit_paths.py).
TOOLKIT_DATA = "none"

MARKER_FILENAME: Final = "devstatus_item"
GIT_TIMEOUT: Final = 2.0

# Two calls in this module decide an expected outcome from git's stderr text
# ("not a git repository" / "safe.bareRepository"), and git translates both
# through gettext. "not a repository" has no structured answer at all -- every
# query exits 128, the same status a corrupt config or a permission problem
# produces -- so the text is pinned rather than re-deriving git's discovery
# rules. LANGUAGE outranks LC_ALL for gettext, so both are pinned.
_C_LOCALE: Final = {"LC_ALL": "C", "LANGUAGE": "C"}


@dataclass(frozen=True)
class WorktreeProvenance:
    """Git facts that answer "which item owns this directory's worktree?".

    ``toplevel`` is the worktree checkout root (needed by callers that run
    further ``git -C`` commands, e.g. the completion notice's merge-base
    check); ``git_dir`` is the absolute per-worktree metadata directory the
    marker lives in; ``is_linked_worktree`` distinguishes it from a main
    checkout (``git_dir != common_dir``).
    """

    git_dir: Path | None
    toplevel: Path | None
    branch: str
    marker_slug: str | None
    is_linked_worktree: bool


def _absolutize(value: str, base: Path | str) -> Path:
    """git -C <dir> prints relative paths against <dir>, not this process's
    cwd — resolve explicitly or an unrelated caller CWD silently breaks it.
    Mirrors guard_rails._absolutize; the git >= 2.5 floor cannot rely on
    --path-format=absolute."""
    path = Path(value)
    if not path.is_absolute():
        path = Path(base) / path
    return Path(path.resolve())


def marker_path(git_dir: Path) -> Path:
    """Where a worktree's provenance marker lives, given its git dir."""
    return git_dir / MARKER_FILENAME


def read_marker(git_dir: Path | None) -> str | None:
    """The slug in a git dir's marker, or None when absent/unreadable.

    A marker must be exactly one non-empty line; anything else is treated
    as no marker rather than trusted."""
    if git_dir is None:
        return None
    try:
        text = marker_path(git_dir).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text or "\n" in text or "\r" in text:
        return None
    return text


def read_marker_for_worktree(worktree_dir: Path | str) -> str | None:
    """Resolve the worktree's own git dir, then read its marker."""
    proc = cli_common.run_git(
        ["rev-parse", "--git-dir"], cwd=worktree_dir, timeout=GIT_TIMEOUT
    )
    lines = (
        [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        if proc is not None and proc.returncode == 0
        else []
    )
    if not lines:
        return None
    return read_marker(_absolutize(lines[0], worktree_dir))


def _resolve_roots(
    directory: Path | str,
) -> tuple[Path, Path] | None:
    """(git_dir, common_dir) for a directory, or None when git cannot
    answer. Both outputs are absolutized against the -C directory, never the
    process cwd."""
    proc = cli_common.run_git(
        ["rev-parse", "--git-dir", "--git-common-dir"],
        cwd=directory,
        timeout=GIT_TIMEOUT,
    )
    lines = (
        [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        if proc is not None and proc.returncode == 0
        else []
    )
    if len(lines) < 2:
        return None
    git_dir = _absolutize(lines[0], directory)
    common_dir = _absolutize(lines[1], directory)
    return git_dir, common_dir


def write_marker(worktree_dir: Path | str, slug: str) -> bool:
    """Stamp the provenance marker in a *linked* worktree.

    Returns True on success, False when the directory is not a linked
    worktree — a main checkout's ``--git-dir`` is ``<repo>/.git`` and a
    marker there would attribute the whole repository to one item, which is
    precisely the over-attribution the design rejects. Raises OSError only
    if the per-worktree metadata directory itself is unwritable.
    """
    roots = _resolve_roots(worktree_dir)
    if roots is None:
        return False
    git_dir, common_dir = roots
    if git_dir == common_dir:
        return False
    marker_path(git_dir).write_text(f"{slug}\n", encoding="utf-8")
    return True


def classify(directory: str | Path) -> WorktreeProvenance | None:
    """Full provenance snapshot for one directory, or None outside any repo.

    ``branch`` is ``git branch --show-current`` (empty on detached HEAD);
    marker attribution applies to linked worktrees only, decided by
    :func:`worktree_points_at_item` from the stored ``is_linked_worktree``.
    """
    path = Path(directory)
    roots = _resolve_roots(path)
    if roots is None:
        return None
    git_dir, common_dir = roots
    is_linked = git_dir != common_dir
    top_proc = cli_common.run_git(
        ["rev-parse", "--show-toplevel"], cwd=path, timeout=GIT_TIMEOUT
    )
    top_lines = (
        [line.strip() for line in top_proc.stdout.splitlines() if line.strip()]
        if top_proc is not None and top_proc.returncode == 0
        else []
    )
    toplevel = _absolutize(top_lines[0], path) if top_lines else None
    branch_proc = cli_common.run_git(
        ["branch", "--show-current"], cwd=path, timeout=GIT_TIMEOUT
    )
    branch_lines = (
        [line.strip() for line in branch_proc.stdout.splitlines() if line.strip()]
        if branch_proc is not None and branch_proc.returncode == 0
        else []
    )
    branch = branch_lines[0] if branch_lines else ""
    return WorktreeProvenance(
        git_dir=git_dir,
        toplevel=toplevel,
        branch=branch,
        marker_slug=read_marker(git_dir) if is_linked else None,
        is_linked_worktree=is_linked,
    )


def worktree_points_at_item(
    *,
    marker_slug: str | None,
    is_linked_worktree: bool,
    branch: str,
    item_id: str,
    in_progress_ids: set[str],
) -> bool:
    """Whether a write in this worktree points at backlog ``item_id``.

    Pure over primitives so every consumer (guard_rails from its RepoInfo,
    work_tracker from classify's WorktreeProvenance) shares one precedence:
    a live marker decides the worktree alone; unmarked/stale falls back to
    branch==slug; main checkouts never attribute.
    """
    if not is_linked_worktree:
        return False
    if marker_slug is not None and marker_slug in in_progress_ids:
        return marker_slug == item_id
    return bool(branch) and branch == item_id


# ── the committed-work inspector behind review/approve/done ──────────────

_DIRTY_SAMPLE_TOKENS: Final = 5
_DIRTY_SAMPLE_MAX: Final = 300


@dataclass(frozen=True)
class WorktreeInspection:
    """Facts about one target attributable to a backlog item.

    ``target`` is a worktree checkout root, a branch ref name, or the
    related_files path that failed discovery; ``source`` says which
    (``worktree``, ``branch``, ``path``). ``dirty`` and ``dirty_sample``
    come from ``git status --porcelain=v1 -z --untracked-files=all
    --ignore-submodules=none`` — any non-empty output is dirty, and the
    sample is bounded raw NUL-terminated tokens for diagnostics.
    ``head_ancestor_of_default`` is the merge-base verdict against the
    merge target (``default_ref``): the resolved local default branch, or
    the item's declared integration branch when one was passed; ``None``
    when not determined. ``problem`` is non-None exactly when inspection failed —
    callers must refuse on it, never on absence."""

    target: str
    source: str  # "worktree" | "branch" | "path"
    dirty: bool = False
    dirty_sample: str = ""
    head_ancestor_of_default: bool | None = None
    default_ref: str = ""
    problem: str | None = None


def _one_line(text: str) -> str:
    for line in text.splitlines():
        line = line.strip()
        if line:
            return line[:160]
    return ""


def _dirty_sample(tokens: list[str]) -> str:
    shown = tokens[:_DIRTY_SAMPLE_TOKENS]
    sample = " | ".join(repr(t) if any(c.isspace() for c in t) else t for t in shown)
    if len(tokens) > _DIRTY_SAMPLE_TOKENS:
        sample += " …"
    return sample[:_DIRTY_SAMPLE_MAX]


def _related_file_paths(related_files: object) -> list[str]:
    """Deduplicated path strings from an item's related_files, accepting
    both stored-shape dicts and bare strings."""
    seen: dict[str, None] = {}
    if isinstance(related_files, (list, tuple)):
        for entry in related_files:
            path = entry.get("path") if isinstance(entry, dict) else entry
            if isinstance(path, str) and path.strip():
                seen.setdefault(path.strip(), None)
    return list(seen)


def _discover_repos(
    related_files: object,
) -> tuple[dict[Path, Path], list[WorktreeInspection]]:
    """Canonical common-dir → an existing representative directory, plus
    discovery problems. Relative entries and unclassifiable existing paths
    refuse (fail-closed); genuinely absent paths and paths git proves are
    outside any repository are simply not attributable."""
    repos: dict[Path, Path] = {}
    problems: list[WorktreeInspection] = []
    for raw in _related_file_paths(related_files):
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            problems.append(
                WorktreeInspection(
                    target=raw,
                    source="path",
                    problem=(
                        "relative related_files path cannot be anchored — "
                        "store an absolute path"
                    ),
                )
            )
            continue
        probe = candidate if candidate.is_dir() else candidate.parent
        anchor: Path | None = None
        for p in (probe, *probe.parents):
            if p.exists():
                anchor = p
                break
        if anchor is None:
            continue  # genuinely absent: no attributable work here
        proc = cli_common.run_git(
            ["rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=anchor,
            timeout=GIT_TIMEOUT,
            env=_C_LOCALE,
        )
        if proc is None:
            problems.append(
                WorktreeInspection(
                    target=str(candidate),
                    source="path",
                    problem=(
                        f"git rev-parse timed out or could not run for {candidate}"
                    ),
                )
            )
            continue
        if proc.returncode == 0 and proc.stdout.strip():
            repos.setdefault(Path(proc.stdout.strip()).resolve(), anchor)
            continue
        if "not a git repository" in proc.stderr:
            # Matched on git's message, so the call above pins the C locale:
            # git translates this text through gettext, and an unpinned locale
            # would report a proven non-repo as a problem instead.
            continue  # proven non-repo — not an error
        problems.append(
            WorktreeInspection(
                target=str(candidate),
                source="path",
                problem=(
                    f"git could not classify {candidate} "
                    f"(exit {proc.returncode}: {_one_line(proc.stderr)})"
                ),
            )
        )
    return repos, problems


def _worktree_records(
    anchor: Path,
) -> tuple[list[tuple[Path, str, str | None]], str | None]:
    """(checkout path, branch or "", prunable reason or None) for every
    listed worktree, from NUL-delimited ``git worktree list --porcelain -z``;
    or ([]) and a problem reason. A detached worktree's record has no branch
    line; a prunable one carries git's reason (empty for a label-only line).
    Only an empty field ends a record, and only a documented attribute is
    accepted — anything else fails closed as malformed."""
    proc = cli_common.run_git(
        ["worktree", "list", "--porcelain", "-z"], cwd=anchor, timeout=GIT_TIMEOUT
    )
    if proc is None:
        return [], "git worktree list timed out or could not run"
    if proc.returncode != 0:
        return [], f"git worktree list failed (exit {proc.returncode})"
    records: list[tuple[Path, str, str | None]] = []
    path: Path | None = None
    branch = ""
    prunable: str | None = None
    for tok in proc.stdout.split("\0"):
        if tok == "":
            # an empty attribute terminates the current record (and a
            # trailing one ends the output)
            if path is not None:
                records.append((path, branch, prunable))
            path, branch, prunable = None, "", None
            continue
        if path is None:
            # git-worktree(1): the first attribute is always "worktree".
            if not tok.startswith("worktree ") or not tok[len("worktree ") :]:
                return [], "malformed git worktree list output"
            path = Path(tok[len("worktree ") :])
            continue
        if tok.startswith("branch "):
            ref = tok[len("branch ") :].strip()
            if ref.startswith("refs/heads/"):
                branch = ref.removeprefix("refs/heads/")
        elif tok.startswith(("HEAD ", "locked ")) or tok in (
            "detached",
            "bare",
            "locked",
        ):
            continue
        elif tok == "prunable" or tok.startswith("prunable "):
            if prunable is None:
                prunable = _one_line(tok[len("prunable") :].removeprefix(" "))
        else:
            return [], "malformed git worktree list output"
    if path is not None:
        records.append((path, branch, prunable))
    return records, None


def _local_default_ref(anchor: Path) -> tuple[str | None, str | None]:
    """(local default branch ref, problem). origin/HEAD's branch name
    resolves to the LOCAL refs/heads branch first — a stale remote tracking
    commit is never the merge target — then local main, then master. Exit 1
    from --quiet symbolic-ref means unset; any other failure is an error."""
    sym = cli_common.run_git(
        ["symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"],
        cwd=anchor,
        timeout=GIT_TIMEOUT,
    )
    if sym is None:
        return None, "git symbolic-ref timed out or could not run"
    if sym.returncode == 0:
        name = sym.stdout.strip()
        if name.startswith("refs/remotes/origin/"):
            local = f"refs/heads/{name[len('refs/remotes/origin/') :]}"
            ex = cli_common.run_git(
                ["show-ref", "--verify", "--quiet", local],
                cwd=anchor,
                timeout=GIT_TIMEOUT,
            )
            if ex is None:
                return None, "git show-ref timed out or could not run"
            if ex.returncode == 0:
                return local, None
    elif sym.returncode != 1:
        return None, f"git symbolic-ref failed (exit {sym.returncode})"
    for candidate in ("main", "master"):
        ref = f"refs/heads/{candidate}"
        ex = cli_common.run_git(
            ["show-ref", "--verify", "--quiet", ref], cwd=anchor, timeout=GIT_TIMEOUT
        )
        if ex is None:
            return None, "git show-ref timed out or could not run"
        if ex.returncode == 0:
            return ref, None
        if ex.returncode != 1:
            return None, f"git show-ref failed (exit {ex.returncode})"
    return None, None


def branch_name_problem(name: object) -> str | None:
    """Why ``name`` is not a usable bare local branch name, or None when it
    is. Pre-filters what ``git check-ref-format --branch`` would read as an
    option (leading ``-``) or expand rather than validate (``@{`` history
    syntax), and rejects a full ``refs/`` path; the rest is git's own rules.
    Runs outside any repository. A git spawn failure or timeout is a
    problem (fail closed)."""
    if not isinstance(name, str):
        return f"must be a string, not {type(name).__name__}"
    if not name:
        return "must not be empty"
    if name.startswith("-"):
        return "must not start with '-'"
    if name.startswith("refs/"):
        return "must be a bare branch name, not a refs/ path"
    if "@{" in name:
        return "must not contain '@{'"
    proc = cli_common.run_git(
        ["check-ref-format", "--branch", name], timeout=GIT_TIMEOUT
    )
    if proc is None:
        return "git check-ref-format timed out or could not run"
    if proc.returncode != 0:
        return (
            _one_line(proc.stderr)
            or f"git check-ref-format rejected it (exit {proc.returncode})"
        )
    return None


def _merge_target(
    anchor: Path, target_branch: str | None
) -> tuple[str | None, str | None]:
    """(merge-target ref, problem): the declared integration branch when
    one is given — it must exist locally — otherwise the local default
    branch. A missing declared ref is a problem, never a fallback to the
    default branch."""
    if target_branch is None:
        default, problem = _local_default_ref(anchor)
        if problem is None and default is None:
            problem = "no local default branch (main/master) to merge into"
        return default, problem
    ref = f"refs/heads/{target_branch}"
    ex = cli_common.run_git(
        ["show-ref", "--verify", "--quiet", ref], cwd=anchor, timeout=GIT_TIMEOUT
    )
    if ex is None:
        return None, "git show-ref timed out or could not run"
    if ex.returncode == 1:
        return None, (
            f"declared integration branch {ref} (a local branch) does not exist "
            "in this repository — create it, or clear the declaration with "
            "update <slug> '{\"integration_branch\": null}'"
        )
    if ex.returncode != 0:
        return None, f"git show-ref failed (exit {ex.returncode})"
    return ref, None


def _status_and_ancestry(
    *,
    target: str,
    source: str,
    git_dir_arg: str,
    head_arg: str,
    anchor: Path,
    check_dirty: bool = True,
    target_branch: str | None = None,
) -> WorktreeInspection:
    """Dirtiness (optional — a surviving branch's own checkout is not the
    branch's state) and merge ancestry of one attributed target, with every
    inspection failure surfaced as ``problem`` — never as absence."""
    tokens: list[str] = []
    if check_dirty:
        st = cli_common.run_git(
            [
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=all",
                "--ignore-submodules=none",
            ],
            cwd=git_dir_arg,
            timeout=GIT_TIMEOUT,
        )
        if st is None:
            return WorktreeInspection(
                target=target,
                source=source,
                problem="git status timed out or could not run",
            )
        if st.returncode != 0:
            return WorktreeInspection(
                target=target,
                source=source,
                problem=(
                    f"git status failed (exit {st.returncode}: {_one_line(st.stderr)})"
                ),
            )
        tokens = [t for t in st.stdout.split("\0") if t]
    default, problem = _merge_target(anchor, target_branch)
    if problem is not None or default is None:
        return WorktreeInspection(
            target=target,
            source=source,
            problem=problem or "no merge target could be resolved",
        )
    mb = cli_common.run_git(
        ["merge-base", "--is-ancestor", head_arg, default],
        cwd=git_dir_arg,
        timeout=GIT_TIMEOUT,
    )
    if mb is None:
        return WorktreeInspection(
            target=target,
            source=source,
            problem="git merge-base timed out or could not run",
        )
    if mb.returncode == 0:
        ancestor: bool | None = True
    elif mb.returncode == 1:
        ancestor = False
    else:
        return WorktreeInspection(
            target=target,
            source=source,
            problem=(
                f"git merge-base failed (exit {mb.returncode}: {_one_line(mb.stderr)})"
            ),
        )
    return WorktreeInspection(
        target=target,
        source=source,
        dirty=bool(tokens),
        dirty_sample=_dirty_sample(tokens),
        head_ancestor_of_default=ancestor,
        default_ref=default,
    )


def _invalid_marker(wt: Path, prov: WorktreeProvenance) -> bool:
    """A marker file that exists but is not exactly one line — its slug is
    unknowable, so attribution cannot be decided."""
    return (
        prov.git_dir is not None
        and marker_path(prov.git_dir).exists()
        and read_marker(prov.git_dir) is None
    )


@dataclass(frozen=True)
class _OneWorktree:
    """_inspect_one_worktree's result: the inspection (None when the
    worktree is not attributable to the slug) plus whether a readable
    foreign marker excluded a worktree on the slug branch itself — the
    caller uses that to skip the branch fallback, which would otherwise
    re-attribute what the marker excluded. A foreign marker on any other
    branch leaves it False."""

    inspection: WorktreeInspection | None = None
    foreign_marker: bool = False


def _inspect_one_worktree(
    wt: Path,
    porcelain_branch: str,
    slug: str,
    *,
    allow_main: bool = False,
    target_branch: str | None = None,
) -> _OneWorktree:
    """One listed worktree's inspection, or (None) when not attributable to
    slug. Marker-wins precedence: a readable marker naming another item
    excludes the worktree even when the branch equals the slug (and the
    caller then skips that repo's branch fallback); a marker that exists
    but cannot be read refuses when the branch heuristic would otherwise
    attribute this worktree, and stays silent otherwise — a corrupt marker
    on someone else's worktree is not this item's evidence."""
    if not wt.exists():
        return _OneWorktree(
            WorktreeInspection(
                target=str(wt),
                source="worktree",
                problem=(
                    "attributed worktree is registered but missing on disk — "
                    "git worktree prune or restore it"
                ),
            )
        )
    prov = classify(wt)
    if prov is None:
        proc = cli_common.run_git(
            ["rev-parse", "--git-dir", "--git-common-dir"],
            cwd=wt,
            timeout=GIT_TIMEOUT,
            env=_C_LOCALE,
        )
        if proc is not None and "safe.bareRepository" in proc.stderr:
            # Matched on git's message, so the call above pins the C locale:
            # git translates this text, and an unpinned locale would turn this
            # deliberate skip into "could not classify".
            return _OneWorktree()
        return _OneWorktree(
            WorktreeInspection(
                target=str(wt),
                source="worktree",
                problem="git could not classify a registered worktree",
            )
        )
    marker = read_marker(prov.git_dir)
    corrupt = _invalid_marker(wt, prov)
    if marker is not None and marker != slug:
        # Another item's marker wins: the worktree is excluded. It decides
        # the slug branch only when it sits on it — any other item's live
        # worktree says nothing about this slug's surviving branch, so it
        # must not switch off that branch's fallback check.
        return _OneWorktree(None, foreign_marker=porcelain_branch == slug)
    branch_attributed = (
        (prov.is_linked_worktree or allow_main)
        and bool(porcelain_branch)
        and porcelain_branch == slug
    )
    if corrupt and not branch_attributed:
        return _OneWorktree()
    if corrupt:
        return _OneWorktree(
            WorktreeInspection(
                target=str(wt),
                source="worktree",
                problem=(
                    "invalid provenance marker (devstatus_item must be exactly "
                    "one line) — repair or delete it"
                ),
            )
        )
    if not (marker == slug or branch_attributed):
        return _OneWorktree()
    if not porcelain_branch:
        return _OneWorktree(
            WorktreeInspection(
                target=str(wt),
                source="worktree",
                problem=(
                    "worktree HEAD is detached — check the item branch back out "
                    "before completing"
                ),
            )
        )
    return _OneWorktree(
        _status_and_ancestry(
            target=str(wt),
            source="worktree",
            git_dir_arg=str(wt),
            head_arg="HEAD",
            anchor=wt,
            target_branch=target_branch,
        )
    )


def _inspect_branch_fallback(
    anchor: Path, slug: str, target_branch: str | None = None
) -> WorktreeInspection | None:
    """A surviving slug-named branch (worktree removed) inspected for merge
    ancestry. Absence (exit 1) is no attributable work; any other failure
    is an error, never "branch absent"."""
    ref = f"refs/heads/{slug}"
    ex = cli_common.run_git(
        ["show-ref", "--verify", "--quiet", ref], cwd=anchor, timeout=GIT_TIMEOUT
    )
    if ex is None:
        return WorktreeInspection(
            target=ref,
            source="branch",
            problem="git show-ref timed out or could not run",
        )
    if ex.returncode == 1:
        return None
    if ex.returncode != 0:
        return WorktreeInspection(
            target=ref,
            source="branch",
            problem=f"git show-ref failed (exit {ex.returncode})",
        )
    result = _status_and_ancestry(
        target=ref,
        source="branch",
        git_dir_arg=str(anchor),
        head_arg=ref,
        anchor=anchor,
        check_dirty=False,
        target_branch=target_branch,
    )
    # A merged survivor is the normal cleaned-up state — the fallback's
    # only job is to refuse an unmerged one, so a pass emits no entry.
    if result.problem is None and result.head_ancestor_of_default is True:
        return None
    return result


def _worktree_admin_dir(common_dir: Path, checkout: Path) -> Path | None:
    """The ``worktrees/<id>`` metadata dir git registered for ``checkout``.

    Matched through each admin dir's documented ``gitdir`` back-pointer
    (gitrepository-layout(5): the path back to the checkout's own ``.git``
    file) rather than ``<common>/worktrees/<basename>``: git collision-suffixes
    ids, so the basename is only a hint and two checkouts can share one. Only
    an absolute pointer naming that checkout's ``.git`` matches — a pointer to
    anything else in the checkout is not this layout. A missing, unreadable,
    relative or id-less back-pointer simply matches nothing."""
    try:
        candidates = sorted((common_dir / "worktrees").iterdir())
    except OSError:
        return None
    target = Path(os.path.normpath(str(checkout)))
    for admin in candidates:
        try:
            text = (admin / "gitdir").read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            continue
        if not text:
            continue
        back = Path(os.path.normpath(text))
        if not back.is_absolute() or back.name != ".git":
            continue
        if back.parent == target:
            return admin
    return None


def _prunable_attribution(
    common_dir: Path, checkout: Path, branch: str, slug: str
) -> bool:
    """Whether a prunable listed worktree belongs to ``slug``.

    The healthy path's precedence with the evidence a prunable record still
    carries: a readable marker decides alone, and with none the branch line
    does. ``read_marker`` returns None for a marker that exists but is invalid,
    which is exactly the healthy path's outcome for a corrupt marker on a
    worktree its branch does not attribute. With no admin dir resolved at all
    (a missing, unreadable or relative back-pointer) the branch line is the
    only evidence — a basename-named admin dir belongs to another checkout, and
    reading it would manufacture refusals out of someone else's marker."""
    marker = read_marker(_worktree_admin_dir(common_dir, checkout))
    if marker is not None:
        return marker == slug
    return bool(branch) and branch == slug


def inspect_item_worktrees(
    *,
    related_files: object,
    slug: str,
    cwd: str | Path | None = None,
    target_branch: str | None = None,
    warnings: list[str] | None = None,
) -> list[WorktreeInspection]:
    """Read-only committed-work facts for every target attributable to
    ``slug``: linked worktrees marked for the item (marker wins over the
    branch heuristic), the caller's current checkout when its branch
    equals the slug, and — only when no attributed worktree exists — each
    discovered repository's surviving slug branch. No mutating git calls,
    no network, no backlog-store access. Submodule paths discovered
    through related_files are skipped entirely: a submodule's pinned
    detached HEAD is its normal state, and its main checkout is never a
    linked worktree. Uncommitted work sitting directly in a main checkout
    is deliberately invisible here (guard-rails R2 owns that path).

    ``target_branch`` (a bare branch name) replaces the local default
    branch as the merge target for every inspected target; None keeps the
    default branch.

    ``warnings``, when a list is passed, collects one advisory line per
    prunable worktree that could not be attributed to ``slug``. Those are
    deliberately absent from the return value, whose entries stay the
    attributable facts a caller must refuse on: a damaged worktree belonging
    to another item is not this item's evidence, and must not block its close.
    """
    cwd_path = Path(cwd) if cwd is not None else Path.cwd()
    out: list[WorktreeInspection] = []
    repos, problems = _discover_repos(related_files)
    out.extend(problems)
    inspected: set[Path] = set()
    for _common, anchor in sorted(repos.items()):
        records, err = _worktree_records(anchor)
        if err is not None:
            out.append(
                WorktreeInspection(target=str(anchor), source="path", problem=err)
            )
            continue
        repo_attributed = False
        foreign_marker = False
        for wt, branch, prunable in records:
            if prunable is not None:
                reason = prunable or "reason not given"
                if _prunable_attribution(_common, wt, branch, slug):
                    # A registered worktree git cannot use is a problem of its
                    # own, not a parse failure of the whole listing. Healthy
                    # siblings still get inspected below.
                    out.append(
                        WorktreeInspection(
                            target=str(wt),
                            source="worktree",
                            problem="prunable: " + reason,
                        )
                    )
                elif warnings is not None:
                    warnings.append(
                        f"{wt}: prunable ({reason}), but its work could not be "
                        f"attributed to {slug} — run 'git worktree prune' to "
                        "clear it"
                    )
                continue
            res = _inspect_one_worktree(wt, branch, slug, target_branch=target_branch)
            foreign_marker = foreign_marker or res.foreign_marker
            if res.inspection is None:
                continue
            insp = res.inspection
            out.append(insp)
            if insp.source == "worktree":
                inspected.add(Path(insp.target).resolve())
                if insp.problem is None:
                    repo_attributed = True
        # A surviving slug branch is inspected only when this repo has no
        # attributed worktree — and never when another item's marker sits
        # on a worktree of the slug branch itself, or the marker-wins rule
        # would be meaningless. Other items' worktrees never veto it.
        if not repo_attributed and not foreign_marker:
            fallback = _inspect_branch_fallback(anchor, slug, target_branch)
            if fallback is not None:
                out.append(fallback)
    # The caller's own checkout: the one directory a session stands in, on
    # the same marker-or-branch heuristic. Its repository is otherwise not
    # seeded into discovery.
    if cwd_path.is_dir():
        prov = classify(cwd_path)
        if prov is not None and prov.toplevel is not None:
            toplevel = prov.toplevel.resolve()
            if toplevel not in inspected:
                res = _inspect_one_worktree(
                    prov.toplevel,
                    prov.branch,
                    slug,
                    allow_main=True,
                    target_branch=target_branch,
                )
                insp = res.inspection
                if insp is not None:
                    out.append(insp)
    return out


# ── where `work_tracker run` executes ──────────────────────────────────────


@dataclass(frozen=True)
class RunCheckout:
    """Where a run for an item executes: ``path``, or why it must not run.

    Both None means nothing is attributable (no related repository and no
    attributed session worktree); the caller keeps its own default.
    """

    path: Path | None = None
    problem: str | None = None


def _refusal(problems: list[str]) -> RunCheckout:
    return RunCheckout(problem="; ".join(dict.fromkeys(problems)))


def _attributed(
    directory: Path, slug: str, in_progress_ids: set[str], problems: list[str]
) -> Path | None:
    """``directory``'s worktree root when it is a linked worktree of ``slug``."""
    prov = classify(directory)
    if prov is None or not prov.is_linked_worktree or prov.toplevel is None:
        return None
    if _invalid_marker(directory, prov):
        problems.append(
            f"{prov.toplevel} has an unreadable provenance marker, so its item "
            "is unknown"
        )
        return None
    if worktree_points_at_item(
        marker_slug=prov.marker_slug,
        is_linked_worktree=True,
        branch=prov.branch,
        item_id=slug,
        in_progress_ids=in_progress_ids,
    ):
        return prov.toplevel.resolve()
    return None


def _fallback_problem(
    main: Path, branch: str, slug: str, target_branch: str | None
) -> str | None:
    """Why the main checkout cannot stand in for the item's tree, if it cannot."""
    target, problem = _merge_target(main, target_branch)
    if problem is not None or target is None:
        return f"{main}: {problem}"
    wanted = target.removeprefix("refs/heads/")
    if not branch:
        return f"{main} is on a detached HEAD, not {wanted}"
    if branch != wanted:
        return f"{main} is on {branch} but this item's work lands on {wanted}"
    ref = f"refs/heads/{slug}"
    exists = cli_common.run_git(
        ["show-ref", "--verify", "--quiet", ref], cwd=main, timeout=GIT_TIMEOUT
    )
    if exists is None or exists.returncode not in (0, 1):
        return f"{main}: could not check for branch {slug}"
    if exists.returncode == 1:
        return None
    merged = cli_common.run_git(
        ["merge-base", "--is-ancestor", ref, "HEAD"], cwd=main, timeout=GIT_TIMEOUT
    )
    if merged is None or merged.returncode not in (0, 1):
        return f"{main}: could not check whether {slug} is merged"
    if merged.returncode == 1:
        return f"branch {slug} is not merged into {main}'s HEAD"
    return None


def resolve_run_checkout(
    *,
    related_files: object,
    slug: str,
    in_progress_ids: set[str],
    target_branch: str | None,
    cwd: Path | None = None,
) -> RunCheckout:
    """The checkout a run for ``slug`` should execute in, or why none may.

    A linked worktree attributed to the item wins: any worktree of a related
    repository, or the session ``cwd`` when it is one. With none, a related
    repository's main checkout stands in only while it is on the item's
    merge target (``target_branch``, else the local default branch) and any
    surviving ``slug`` branch is merged into its HEAD. Every repository is
    examined before deciding, and any failure refuses. Read-only.
    """
    repos, discovery = _discover_repos(related_files)
    problems = [f"{p.target}: {p.problem}" for p in discovery]
    attributed: set[Path] = set()
    mains: list[tuple[Path, str]] = []
    prunable_mains: list[Path] = []
    for anchor in repos.values():
        records, problem = _worktree_records(anchor)
        if problem is not None:
            problems.append(f"{anchor}: {problem}")
            continue
        for index, (path, branch, prunable) in enumerate(records):
            if prunable is not None:
                # Like a missing worktree directory: a damaged checkout is
                # never attributed, nor used as the fallback main checkout.
                if index == 0:
                    prunable_mains.append(path)
                continue
            if index == 0:
                mains.append((path, branch))
                continue
            if not path.is_dir():
                continue
            found = _attributed(path, slug, in_progress_ids, problems)
            if found is not None:
                attributed.add(found)
    if cwd is not None:
        found = _attributed(cwd, slug, in_progress_ids, problems)
        if found is not None:
            attributed.add(found)
    if problems:
        return _refusal(problems)
    if len(attributed) > 1:
        paths = ", ".join(str(p) for p in sorted(attributed))
        return RunCheckout(
            problem=f"ambiguous: {paths} all belong to {slug} — pass --cwd"
        )
    if attributed:
        return RunCheckout(path=attributed.pop())
    accepted: set[Path] = set()
    for main, branch in mains:
        problem = _fallback_problem(main, branch, slug, target_branch)
        if problem is not None:
            problems.append(problem)
        else:
            accepted.add(main.resolve())
    if not accepted:
        # A prunable main cannot stand in for the item's tree; without this,
        # the caller would run from an unrelated directory that owns no work.
        for path in prunable_mains:
            problems.append(f"{path} is prunable — git worktree repair or prune it")
    if problems:
        return RunCheckout(
            problem="; ".join(problems)
            + " — no worktree holds this item's work; pass --cwd <a checkout of it>"
        )
    if len(accepted) > 1:
        paths = ", ".join(str(p) for p in sorted(accepted))
        return RunCheckout(
            problem=f"ambiguous: {paths} could each run {slug} — pass --cwd"
        )
    return RunCheckout(path=accepted.pop()) if accepted else RunCheckout()


def read_head(directory: Path) -> tuple[str | None, str | None]:
    """(HEAD sha, problem) for ``directory``; (None, None) outside any repo.

    "Outside" is decided from the filesystem — no ``.git`` entry at the
    directory or any ancestor — so it never depends on git's wording. Inside
    a repository, a HEAD that cannot be read is a problem.
    """
    if not any(os.path.lexists(p / ".git") for p in (directory, *directory.parents)):
        return None, None
    proc = cli_common.run_git(
        ["rev-parse", "--verify", "HEAD"], cwd=directory, timeout=GIT_TIMEOUT
    )
    if proc is None:
        return None, f"git rev-parse HEAD timed out or could not run in {directory}"
    if proc.returncode != 0 or not proc.stdout.strip():
        return None, f"cannot read HEAD in {directory} ({_one_line(proc.stderr)})"
    return proc.stdout.strip(), None
