"""Enforce adopted suite floors in the canonical runner, without metadata commands.

Also the suite launcher (ORG-PLAN-816 C6): `--launch -- <command>` runs a suite
under its contract's `budget`, `runaway_limit` and `peak_mib`. Inside the budget
it is silent; over the budget it stays green and names the heaviest tests and the
two exits; a suite still running at the earlier of its runaway limit and the
job's own deadline (less a reserve) is stopped by the launcher, which exits 124
and names the suite.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from xml.etree import ElementTree as ET
from xml.etree.ElementTree import ParseError

from execution_contract import execution_verdict, junit_counts, load_contract

CI_DELEGATES_TO = ("scripts/ci/execution_contract.py", "scripts/ci/native_workflow.py")
PORTABLE_FILES = (
    "scripts/ci/suite_execution.py",
    "scripts/ci/suite_evidence.py",
    "scripts/ci/native_producer.py",
    "scripts/ci/workflow_identity.py",
    "scripts/ci/execution_contract.py",
    "scripts/ci/test-contract.schema.json",
    "scripts/ci_trigger_paths.py",
    "scripts/workflow_yaml.py",
)
NATIVE_READER = 'scripts/ci/native_suite.py'
INPUT_REUSE_FILES = ('scripts/ci/input_fingerprint.py', 'scripts/ci/dedup_evidence.py',
                     '.github/actions/ci-dedup/action.yml')
# Binds a `--emit-units` bundle to unit records; it imports input_fingerprint,
# so it only ships on top of the input-reuse profile (ORG-PLAN-505 C2).
UNIT_REUSE_FILES = ('scripts/ci/reuse.py',)
# The producer verdict contract (ORG-PLAN-614 C1). Opt-in, stdlib-only, independent of
# the reuse profiles: a seal or template names it only once a published ci-v* release
# carries the file, so nothing already shipped changes.
VERDICT_FILES = ('scripts/ci/verdict.py',)
LEGACY_NATIVE_MANIFEST = 'scripts/ci/native-suite-bundle.json'
LEGACY_NATIVE_FILES = ('native_suite.py', 'suite_evidence.py', 'workflow_identity.py',
                       'execution_contract.py', 'test-contract.schema.json')
LEGACY_FLOOR_FILES = ('scripts/ci/suite_execution.py', 'scripts/ci/execution_contract.py',
                      'scripts/ci/test-contract.schema.json', 'scripts/ci_trigger_paths.py')
# The static input owner accepts literals only; a starred constant makes the
# declaration unknown and conservatively binds unrelated control-plane records.
CI_INPUTS = (
    ".github/test-contract.yml",
    ".github/owning-suite-bundle.json",
    "scripts/ci/suite_execution.py",
    "scripts/ci/suite_evidence.py",
    "scripts/ci/native_producer.py",
    "scripts/ci/native_suite.py",
    "scripts/ci/input_fingerprint.py",
    "scripts/ci/dedup_evidence.py",
    ".github/actions/ci-dedup/action.yml",
    "scripts/ci/reuse.py",
    "scripts/ci/verdict.py",
    "scripts/ci/workflow_identity.py",
    "scripts/ci/execution_contract.py",
    "scripts/ci/test-contract.schema.json",
    "scripts/ci_trigger_paths.py",
    "scripts/workflow_yaml.py",
)
NATIVE_MANIFEST = '.github/owning-suite-bundle.json'
NATIVE_BUNDLE_VERSION = 1
NATIVE_READER_BUNDLE_VERSION = 1
INPUT_REUSE_BUNDLE_VERSION = 1
UNIT_REUSE_BUNDLE_VERSION = 1
VERDICT_BUNDLE_VERSION = 1


def canonical_git(root, sha):
    """One source identity and main-ancestry check for immutable owner reads."""
    def git(*args):
        result = subprocess.run(['git', '-C', str(root), *args], capture_output=True,
                                check=False, timeout=10)
        if result.returncode:
            raise ValueError('canonical owning-suite source unavailable')
        return result.stdout
    if (not isinstance(sha, str) or not re.fullmatch(r'[a-f0-9]{40}', sha)
            or not re.fullmatch(rb'(?:https://github\.com/|git@github\.com:)stromy-org/stromy-org(?:\.git)?\s*',
                                git('config', '--get', 'remote.origin.url'))):
        raise ValueError('canonical owning-suite source identity unavailable')
    git('merge-base', '--is-ancestor', sha, 'origin/main')
    return git


def native_names(*, include_reader=False, include_input_reuse=False, include_unit_reuse=False,
                 include_verdict=False):
    if include_unit_reuse and not include_input_reuse:
        raise ValueError('unit reuse requires the input-reuse profile it imports')
    return (*PORTABLE_FILES, *((NATIVE_READER,) if include_reader else ()),
            *(INPUT_REUSE_FILES if include_input_reuse else ()),
            *(UNIT_REUSE_FILES if include_unit_reuse else ()),
            *(VERDICT_FILES if include_verdict else ()))


def seal_profiles():
    """Every file set a valid owning-suite seal may name."""
    return [set(native_names(include_reader=reader, include_input_reuse=reuse, include_unit_reuse=units,
                             include_verdict=verdict))
            for reader in (False, True) for reuse in (False, True) for units in (False, True)
            for verdict in (False, True) if reuse or not units]


def canonical_files(root, sha, *, include_reader=False, include_input_reuse=False,
                    include_unit_reuse=False, include_verdict=False):
    """Export committed owner bytes only after they are published on main."""
    git = canonical_git(root, sha)
    names = native_names(include_reader=include_reader, include_input_reuse=include_input_reuse,
                         include_unit_reuse=include_unit_reuse, include_verdict=include_verdict)
    files = {name: git('show', sha + ':' + name) for name in names}
    if any(not body or len(body) > 512_000 for body in files.values()):
        raise ValueError('canonical owning-suite file unavailable or over bound')
    module = ast.parse(files['scripts/ci/suite_execution.py'])
    if not any(isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
               and node.value.value == NATIVE_BUNDLE_VERSION
               and any(isinstance(target, ast.Name) and target.id == 'NATIVE_BUNDLE_VERSION'
                       for target in node.targets) for node in module.body):
        raise ValueError('canonical source predates the owning-suite bundle protocol')
    if include_reader and not any(isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
               and node.value.value == NATIVE_READER_BUNDLE_VERSION
               and any(isinstance(target, ast.Name) and target.id == 'NATIVE_READER_BUNDLE_VERSION'
                       for target in node.targets) for node in module.body):
        raise ValueError('canonical source predates the native-reader bundle protocol')
    if include_input_reuse and not any(isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
               and node.value.value == INPUT_REUSE_BUNDLE_VERSION
               and any(isinstance(target, ast.Name) and target.id == 'INPUT_REUSE_BUNDLE_VERSION'
                       for target in node.targets) for node in module.body):
        raise ValueError('canonical source predates the input-reuse bundle protocol')
    if include_unit_reuse and not any(isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
               and node.value.value == UNIT_REUSE_BUNDLE_VERSION
               and any(isinstance(target, ast.Name) and target.id == 'UNIT_REUSE_BUNDLE_VERSION'
                       for target in node.targets) for node in module.body):
        raise ValueError('canonical source predates the unit-reuse bundle protocol')
    if include_verdict and not any(isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
               and node.value.value == VERDICT_BUNDLE_VERSION
               and any(isinstance(target, ast.Name) and target.id == 'VERDICT_BUNDLE_VERSION'
                       for target in node.targets) for node in module.body):
        raise ValueError('canonical source predates the verdict bundle protocol')
    return files


def legacy_native_bundle(repo, root, names, *, source_sha=None):
    """Adopt the old deploy reader only after proving all overwritten bytes.

    Its five-file seal did not cover the older template's floor helpers.
    Existing additional destinations must independently equal that exact
    published owner revision too; unsealed edits are never overwritten.
    """
    path = repo / LEGACY_NATIVE_MANIFEST
    if (path.is_symlink() or not path.resolve().is_relative_to(repo)
            or not path.is_file() or path.stat().st_size > 32_000):
        raise ValueError('legacy native reader seal unavailable')
    value = json.loads(path.read_text())
    if (not isinstance(value, dict)
            or set(value) != {'schema_version', 'source_repository', 'source_sha', 'files'}
            or type(value['schema_version']) is not int or value['schema_version'] != 1
            or value['source_repository'] != 'stromy-org/stromy-org'
            or not re.fullmatch(r'[a-f0-9]{40}', str(value['source_sha']))
            or not isinstance(value['files'], dict) or set(value['files']) != set(LEGACY_NATIVE_FILES)):
        raise ValueError('legacy native reader source identity differs')
    # A pre-protocol seal may name a squash-merged branch commit. A caller
    # may name the published main snapshot only as an independent byte proof;
    # every overwritten file and every old seal digest must still match it.
    proof = source_sha or value['source_sha']
    git = canonical_git(root, proof)
    required = {'scripts/ci/' + name for name in LEGACY_NATIVE_FILES}
    for name in names:
        destination = repo / name
        if not destination.exists() and not destination.is_symlink() and name not in required:
            continue
        if (destination.is_symlink() or not destination.resolve().is_relative_to(repo)
                or not destination.is_file() or destination.stat().st_size > 512_000):
            raise ValueError('legacy native helper missing or outside consumer tree')
        body = destination.read_bytes()
        if body != git('show', proof + ':' + name):
            raise ValueError('existing helper differs from its published legacy source')
        if name in required and hashlib.sha256(body).hexdigest() != value['files'][Path(name).name]:
            raise ValueError('legacy native helper differs from its source seal')
    return path


def legacy_floor_bundle(repo, root, names, source_sha):
    """Prove the complete old four-file floor profile before first adoption."""
    git = canonical_git(root, source_sha)
    module = ast.parse(git('show', source_sha + ':scripts/ci/suite_execution.py'))
    declarations = [ast.literal_eval(node.value) for node in module.body
                    if isinstance(node, ast.Assign) and any(
                        isinstance(target, ast.Name) and target.id == 'PORTABLE_FILES'
                        for target in node.targets)]
    if declarations != [LEGACY_FLOOR_FILES]:
        raise ValueError('published legacy floor profile differs')
    for name in set(names) | set(LEGACY_FLOOR_FILES):
        path = repo / name
        if not path.exists() and not path.is_symlink() and name not in LEGACY_FLOOR_FILES:
            continue
        if (name not in LEGACY_FLOOR_FILES or path.is_symlink()
                or not path.resolve().is_relative_to(repo) or not path.is_file()
                or path.stat().st_size > 512_000):
            raise ValueError('legacy floor helper missing, escaping or outside its profile')
        if path.read_bytes() != git('show', source_sha + ':' + name):
            raise ValueError('legacy floor helper differs from its published source')


def native_bundle(repo, *, emit=False, source_sha=None, root=None, include_reader=False,
                  legacy_source_sha=None, include_input_reuse=False, include_unit_reuse=False,
                  include_verdict=False):
    """One canonical export for consumer-owned CI, plus a portable drift seal."""
    root = root or Path(__file__).resolve().parents[2]
    repo = repo.resolve()
    path = repo / NATIVE_MANIFEST
    if path.is_symlink() or not path.resolve().is_relative_to(repo):
        raise ValueError('owning-suite source seal escapes consumer tree')
    legacy = None
    if legacy_source_sha is not None and (not emit or not include_reader or path.exists()):
        raise ValueError('legacy source binding requires a first native-reader adoption')
    if emit:
        if path.exists():
            previous = native_bundle(repo)  # Never overwrite locally modified vendor files.
            include_reader |= NATIVE_READER in previous['files']
            include_input_reuse |= all(name in previous['files'] for name in INPUT_REUSE_FILES)
            include_unit_reuse |= all(name in previous['files'] for name in UNIT_REUSE_FILES)
            include_verdict |= all(name in previous['files'] for name in VERDICT_FILES)
            additions = set(native_names(include_reader=include_reader, include_input_reuse=include_input_reuse,
                                         include_unit_reuse=include_unit_reuse,
                                         include_verdict=include_verdict)) - set(previous['files'])
            for name in additions:
                if (repo / name).exists() or (repo / name).is_symlink():
                    git = canonical_git(root, previous['source_sha'])
                    if (repo / name).is_symlink() or (repo / name).read_bytes() != git(
                            'show', previous['source_sha'] + ':' + name):
                        raise ValueError('unsealed native helper differs from the previous canonical source')
        files = canonical_files(root, source_sha, include_reader=include_reader,
                                include_input_reuse=include_input_reuse,
                                include_unit_reuse=include_unit_reuse, include_verdict=include_verdict)
        old_manifest = repo / LEGACY_NATIVE_MANIFEST
        if not path.exists() and include_reader and (old_manifest.exists() or old_manifest.is_symlink()):
            legacy = legacy_native_bundle(repo, root, files, source_sha=legacy_source_sha)
        elif legacy_source_sha is not None:
            legacy_floor_bundle(repo, root, files, legacy_source_sha)
        elif not path.exists() and any((repo / name).exists() for name in files):
            raise ValueError('existing owning-suite files have no verifiable source seal')
        value = {'schema_version': 1, 'source_repo': 'stromy-org/stromy-org', 'source_sha': source_sha,
                 'files': {name: hashlib.sha256(body).hexdigest() for name, body in files.items()}}
    else:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 32_000:
            raise ValueError('owning-suite source seal unavailable')
        value = json.loads(path.read_text())
        if (not isinstance(value, dict) or set(value) != {'schema_version', 'source_repo', 'source_sha', 'files'}
                or type(value['schema_version']) is not int or value['schema_version'] != 1
                or value['source_repo'] != 'stromy-org/stromy-org'
                or not re.fullmatch(r'[a-f0-9]{40}', str(value['source_sha']))
                or not isinstance(value['files'], dict) or set(value['files']) not in seal_profiles()):
            raise ValueError('owning-suite source seal identity differs')
        if include_reader and NATIVE_READER not in value['files']:
            raise ValueError('owning-suite seal has no native reader')
        if include_input_reuse and not all(name in value['files'] for name in INPUT_REUSE_FILES):
            raise ValueError('owning-suite seal has no input reuse helpers')
        if include_unit_reuse and not all(name in value['files'] for name in UNIT_REUSE_FILES):
            raise ValueError('owning-suite seal has no unit reuse helper')
        if include_verdict and not all(name in value['files'] for name in VERDICT_FILES):
            raise ValueError('owning-suite seal has no verdict helper')
        files = canonical_files(root, source_sha, include_reader=NATIVE_READER in value['files'],
                                include_input_reuse=all(name in value['files'] for name in INPUT_REUSE_FILES),
                                include_unit_reuse=all(name in value['files'] for name in UNIT_REUSE_FILES),
                                include_verdict=all(name in value['files'] for name in VERDICT_FILES)
                                ) if source_sha is not None else None
        if source_sha is not None and source_sha != value['source_sha']:
            raise ValueError('owning-suite source differs from requested canonical revision')
    for name in value['files']:
        destination = repo / name
        if destination.is_symlink() or not destination.resolve().is_relative_to(repo):
            raise ValueError('owning-suite file escapes consumer tree')
        if not emit and (not destination.is_file() or destination.stat().st_size > 512_000
                    or hashlib.sha256(destination.read_bytes()).hexdigest() != value['files'][name]
                    or files is not None and destination.read_bytes() != files[name]):
            raise ValueError('owning-suite file differs from its source seal')
    if emit:
        assert files is not None
        for name, body in files.items():
            destination = repo / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(body)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, indent=2) + '\n')
        if legacy is not None:
            legacy.unlink()
    return value


TEMPLATE_EXTRAS = {
    "python-library-template": (
        ("scripts/ci/native_workflow.py", ".github/check-rendered-ci.py"),
        ("scripts/ci/native_services.py", ".github/native_services.py"),
    ),
}
TEMPLATE_EXTRAS["workflow-service-template"] = TEMPLATE_EXTRAS["python-library-template"]
RELEASE_TAG = re.compile(r"ci-v(\d+(?:\.\d+)*)")


def verdict_adopted(template: Path) -> bool:
    """A template opts into the verdict profile by shipping the helper copy."""
    return all((template / "template" / name).is_file() for name in VERDICT_FILES)


def template_files(template: Path, *, include_verdict: bool = False) -> list[tuple[str, Path]]:
    """(owner path, template destination) for every portable copy a template ships.

    The verdict profile (VERDICT_FILES) is opt-in: emitted with `include_verdict`
    (`--include-verdict`, only for a release that carries it) and thereafter
    checked whenever the template already ships the copy.
    """
    if not (template / "copier.yml").is_file() or not (template / "template").is_dir():
        raise ValueError("expected an existing Copier template")
    files = [(name, template / "template" / name) for name in PORTABLE_FILES]
    if include_verdict or verdict_adopted(template):
        files.extend((name, template / "template" / name) for name in VERDICT_FILES)
    files.extend((name, template / dest) for name, dest in TEMPLATE_EXTRAS.get(template.name, ()))
    return files


def release_tags(root) -> dict[str, str]:
    """Published `ci-v*` tags -> the commit each names, newest release first.

    Only a commit already on origin/main counts as published (the same ancestry
    rule as an owning-suite seal), so a local, unpushed tag never qualifies.
    """
    root = Path(root)

    def run(*args):
        result = subprocess.run(['git', '-C', str(root), *args], capture_output=True,
                                check=False, timeout=30)
        return result.returncode, result.stdout.decode('utf-8', 'replace')
    code, out = run('tag', '--list', 'ci-v*')
    if code:
        raise ValueError('release tags unavailable')
    tags = {}
    for tag in out.split():
        if not RELEASE_TAG.fullmatch(tag):
            continue
        code, sha = run('rev-list', '-n1', tag)
        sha = sha.strip()
        if code or not re.fullmatch(r'[a-f0-9]{40}', sha):
            continue
        try:
            canonical_git(root, sha)
        except ValueError:
            continue  # a tag whose commit is not on origin/main is not a published release
        tags[tag] = sha
    if not tags:
        raise ValueError('no published ci-v* release tag found; fetch tags')

    def key(tag):
        return tuple(int(part) for part in RELEASE_TAG.fullmatch(tag).group(1).split('.'))
    return {tag: tags[tag] for tag in sorted(tags, key=key, reverse=True)}


def release_file(root, sha, name):
    """The bytes of `name` at a release commit, or None when that release lacks it."""
    result = subprocess.run(['git', '-C', str(root), 'show', f'{sha}:{name}'],
                            capture_output=True, check=False, timeout=10)
    return None if result.returncode else result.stdout


def release_verdict(copies: dict, root) -> dict:
    """Which ONE published release every shipped copy equals, if any.

    `copies` maps owner path -> the template's bytes (None when absent).
    """
    tags = release_tags(root)
    matches = {name: {tag for tag, sha in tags.items() if body is not None
                      and release_file(root, sha, name) == body}
               for name, body in copies.items()}
    whole = [tag for tag in tags if all(tag in found for found in matches.values())]
    best = whole[0] if whole else max(
        tags, key=lambda tag: sum(tag in found for found in matches.values()))
    return {
        "release": whole[0] if whole else None,
        "releases": whole,
        "source_sha": tags[whole[0]] if whole else None,
        "unreleased": sorted(name for name, found in matches.items() if not found),
        "drift": sorted(name for name, found in matches.items() if best not in found),
        "best_partial": None if whole else best,
    }


def template_copy(template: Path, *, check: bool, source_sha: str | None = None,
                  root: Path | None = None, include_verdict: bool = False) -> int:
    """Copier chrome comes from ONE published ci-v* release, byte for byte.

    Emit needs the release commit and reads git, never the working tree; check
    passes only when every shipped copy equals one single release.
    """
    root = Path(root) if root else Path(__file__).resolve().parents[2]
    files = template_files(template, include_verdict=include_verdict)
    if not check:
        if not source_sha:
            raise ValueError("--emit-template needs --source-sha: the commit of a published ci-v* release")
        owners = {sha: tag for tag, sha in release_tags(root).items()}
        if source_sha not in owners:
            raise ValueError(f"{source_sha} is not the commit of a published ci-v* release tag")
        read = canonical_git(root, source_sha)
        portable = canonical_files(root, source_sha,
                                   include_verdict=any(name in VERDICT_FILES for name, _ in files))
        drift = []
        for name, destination in files:
            expected = portable[name] if name in portable else read('show', source_sha + ':' + name)
            if not expected:
                raise ValueError(f"{name} is empty at {owners[source_sha]}")
            if not destination.is_file() or destination.read_bytes() != expected:
                drift.append(name)
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(expected)
        print(json.dumps({"template": str(template), "drift": drift, "check": False,
                          "release": owners[source_sha], "source_sha": source_sha}))
        return 0
    verdict = release_verdict(
        {name: destination.read_bytes() if destination.is_file() else None
         for name, destination in files}, root)
    if source_sha and source_sha != verdict["source_sha"]:
        pinned = {sha: tag for tag, sha in release_tags(root).items()}.get(source_sha)
        if pinned not in verdict["releases"]:
            verdict["release"] = None
    print(json.dumps({"template": str(template), "check": True, **verdict}))
    return int(bool(verdict["drift"] or verdict["unreleased"] or not verdict["release"]))


def selected_suites(contract: dict, step: str, *, surface: str | None = None,
                    suite_id: str | None = None) -> list[dict]:
    suites = [
        s
        for s in contract["suites"]
        if s["surface"] in ({surface} if surface else {"pr", "local"})
        and s.get("execution_step", "tests") == step
        and (suite_id is None or s["id"] == suite_id)
    ]
    if suite_id is not None and not suites:
        raise ValueError("selected suite is absent from the adopted execution surface")
    return suites


def evaluate(repo: Path, step: str, report: Path, returncode: int,
             *, surface: str | None = None, suite_id: str | None = None) -> dict:
    contract = load_contract(repo)
    if contract is None:
        raise ValueError("suite execution requires an adopted contract")
    suites = selected_suites(contract, step, surface=surface, suite_id=suite_id)
    empty = {"collected": 0, "executed": 0, "skipped": 0, "failed": 0}
    counts = (
        junit_counts(report, suites, repo=repo)
        if report.is_file()
        else {s["id"]: dict(empty) for s in suites}
    )
    verdicts = {s["id"]: execution_verdict(s, counts[s["id"]]) for s in suites}
    passed = returncode in {0, 5} and all(
        v in {"pass", "not-applicable"} for v in verdicts.values()
    )
    status = (
        "fail"
        if not passed
        else (
            "skip-not-applicable"
            if all(v == "not-applicable" for v in verdicts.values())
            else "pass"
        )
    )
    return {
        "step": step,
        "status": status,
        "suite_counts": counts,
        "suite_verdicts": verdicts,
    }


# --- Resumable unit facts (ORG-PLAN-505 C2) ---------------------------------
#
# A suite that declares `units: {kind: pytest-file}` gets one outcome per test
# file of its CURRENT tracked inventory, read from the same JUnit report the
# floor is enforced on. This is a normalized execution fact only: it binds no
# input snapshot and grants no reuse. `input_fingerprint.unit_record` and
# `receipts.resume_plan` / `verify_aggregate` add equivalence. An inventory that
# cannot be read, a case the inventory does not own, or a unit claimed by two
# suites makes the bundle incomplete, which carries no aggregate credit.

UNIT_BUNDLE_SCHEMA = "ci-unit-bundle/1"
#: Unit discovery per declared kind. A shell harness is one standalone script;
#: its JUnit cases name it by repository path in `file` (or `classname`).
UNIT_KINDS = {
    "pytest-file": re.compile(r"(?:^|/)(?:test_[^/]*|[^/]*_test)\.py$"),
    "shell-harness": re.compile(r"(?:^|/)test[-_][^/]*\.(?:sh|bats)$"),
}


def tracked_files(repo: Path) -> list[str]:
    """The checkout's tracked files; untracked scratch never joins an inventory."""
    result = subprocess.run(["git", "-C", str(repo), "ls-files", "-z"],
                            capture_output=True, timeout=60, check=False)
    if result.returncode:
        raise ValueError("tracked file inventory unavailable")
    return sorted(p for p in result.stdout.decode("utf-8", "surrogateescape").split("\0") if p)


def unit_bundle(repo: Path, suites: list[dict], report: Path, *, step: str, status: str,
                files: list[str] | None = None) -> dict:
    """Per-unit outcomes for the unit-declaring `suites` in one execution report."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import ci_trigger_paths
    from suite_evidence import unit_outcomes

    declaring = [s for s in suites if s.get("units")]
    inventory = {"complete": bool(declaring), "suites": {}, "units": {}}
    bundle = {"schema": UNIT_BUNDLE_SCHEMA, "step": step, "status": status,
              "report_sha256": hashlib.sha256(report.read_bytes()).hexdigest() if report.is_file() else None,
              "reason": "" if declaring else "no selected suite declares units",
              "suites": {}, "inventory": inventory}
    try:
        if not declaring:
            raise ValueError(bundle["reason"])
        listing = tracked_files(repo) if files is None else sorted(files)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        listing, bundle["reason"] = None, str(exc)
        inventory["complete"] = False
    for suite in declaring:
        row = {"kind": suite["units"]["kind"],
               "hermeticity": suite["units"].get("hermeticity", "unknown"),
               # None = closure undeclared: reuse.py binds every input and the unit never carries.
               "reads": suite["units"].get("reads"),
               "complete": False, "reason": "", "units": {}}
        bundle["suites"][suite["id"]] = row
        inventory["suites"][suite["id"]] = {"minimum_executed": suite["minimum_executed"]}
        try:
            if listing is None:
                raise ValueError("tracked file inventory unavailable")
            kind = suite["units"]["kind"]
            if kind not in UNIT_KINDS:
                raise ValueError(f"unknown unit kind {kind!r}")
            units = [p for p in listing if UNIT_KINDS[kind].search(p)
                     and any(ci_trigger_paths.matches(p, g) for g in suite["paths"])]
            if not units:
                raise ValueError(f"no {kind} unit matches the suite paths")
            shared = sorted(set(units) & set(inventory["units"]))
            if shared:
                raise ValueError(f"unit claimed by two suites: {shared[0]}")
            if not report.is_file():
                raise ValueError("execution report unavailable")
            row["units"] = unit_outcomes(report, units, scope=suite["paths"], kind=kind)
        except (OSError, ValueError, ParseError) as exc:
            row["reason"] = str(exc)
            inventory["complete"] = False
            continue
        row["complete"] = True
        for unit in row["units"]:
            inventory["units"][unit] = {"suite": suite["id"], "applicable": True,
                                        "prerequisites": [], "cases": None}
    return bundle


def emit_units(args, status):
    """Write the unit bundle when a selected suite declares units; never the verdict.

    No declaring suite writes nothing, so a consumer that has not opted in
    uploads no artifact. An emission failure is reported and leaves the floor
    verdict alone: the missing bundle is incomplete evidence, never a pass.
    """
    try:
        suites = selected_suites(load_contract(args.repo), args.step,
                                 surface=args.surface, suite_id=args.suite)
        if not any(s.get("units") for s in suites):
            return
        bundle = unit_bundle(args.repo, suites, args.report, step=args.step, status=status)
        args.emit_units.parent.mkdir(parents=True, exist_ok=True)
        args.emit_units.write_text(json.dumps(bundle, indent=2, sort_keys=True) + "\n")
    except (OSError, ValueError, ImportError, ParseError) as exc:
        print(f"unit bundle not emitted: {exc}", file=sys.stderr)


# --- Suite budget, runaway limit and memory budget (ORG-PLAN-816 C6) ----------
#
# A suite in `.github/test-contract.yml` may carry `budget` and `runaway_limit`
# (seconds) and `peak_mib` beside its floor. The figures come from the census
# (`scripts/audit-test-time-budget.py --propose`), never by hand. The budget is
# a signal: over it the run stays green, names its heaviest tests and the two
# exits, and prints one `SUITE-BUDGET` line the monthly review counts. Only the
# runaway limit stops a suite, and the launcher stops it itself, at the earlier
# of that limit and the job's own deadline less a reserve, so a hang or a setup
# that overran ends in a named stop, never in the CI job's timeout.

#: The machine line the monthly review counts (one JSON object after it).
BUDGET_LINE = "SUITE-BUDGET"
#: The launcher's exit when it stopped a suite (the convention of timeout(1)).
STOPPED_EXIT = 124
#: Seconds kept back from the job deadline: terminating the suite, its report,
#: the evidence steps after it. CI_JOB_DEADLINE is recorded a few seconds after
#: the job really started, so the reserve also covers that gap.
DEFAULT_DEADLINE_RESERVE = 90.0
#: Seconds a stopped suite gets between SIGTERM and SIGKILL.
TERMINATE_GRACE = 10.0
#: A peak at or above this share of the runner's kill line is reported at risk.
AT_RISK_SHARE = 0.9
HEAVIEST = 10
MEMORY_SAMPLE_SECONDS = 5.0
TWO_EXITS = (
    "move the heaviest tests to a scheduled tier (declare CI_TIER = \"T2\" or \"T3\", "
    "or give them a scheduled suite), or",
    "raise `budget` in .github/test-contract.yml from a fresh measurement "
    "(python3 scripts/audit-test-time-budget.py --propose <census>).",
)


def suite_limits(suites: list[dict]) -> dict:
    """The budget lines of one launched step: the largest figure its selected
    suites declare (overlapping suites share one process, whose time is at least
    each suite's own), or None where none declares one."""
    def largest(field):
        values = [s[field] for s in suites if isinstance(s.get(field), int)]
        return max(values) if values else None
    return {"suites": [s["id"] for s in suites], "budget": largest("budget"),
            "runaway_limit": largest("runaway_limit"), "peak_mib": largest("peak_mib")}


def stop_limit(runaway_limit: float | None, deadline: float | None, reserve: float,
               now: float) -> tuple[float | None, str]:
    """(seconds the suite may run, which line sets it): the earlier of the runaway
    limit and the job's remaining time less the reserve. None: nothing bounds it."""
    options = []
    if runaway_limit is not None:
        options.append((float(runaway_limit), "runaway limit"))
    if deadline is not None:
        options.append((max(0.0, deadline - now - reserve), "job deadline less its reserve"))
    return min(options) if options else (None, "")


def memory_used_mib(proc_root: Path = Path("/proc")) -> int | None:
    """Memory in use on this runner (total less available), as mem-peak.sh reads it."""
    try:
        fields = dict(line.split(":", 1) for line in (proc_root / "meminfo").read_text().splitlines()
                      if ":" in line)
        total = int(fields["MemTotal"].split()[0])
        available = int(fields["MemAvailable"].split()[0])
    except (OSError, KeyError, ValueError, IndexError):
        return None
    return (total - available) // 1024


def largest_processes() -> list[str]:
    """Resident kB, pid and command of the largest processes, as mem-peak.sh prints them."""
    try:
        out = subprocess.run(["ps", "-eo", "rss=,pid=,args=", "--sort=-rss"], capture_output=True,
                             text=True, timeout=10, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [line.strip()[:220] for line in out.splitlines()[:8] if line.strip()]


def kill_line_mib(proc_root: Path = Path("/proc"), cgroup_root: Path = Path("/sys/fs/cgroup"),
                  environ: dict | None = None) -> tuple[int | None, str]:
    """The runner's memory kill line, read, never assumed (design.md § Runner limits):
    an explicit CI_MEMORY_KILL_LINE_MIB, else the tightest cgroup `memory.max` on
    this process's path (an MS-A2 slot's MemoryMax), else the machine's total."""
    environ = os.environ if environ is None else environ
    if str(environ.get("CI_MEMORY_KILL_LINE_MIB", "")).isdigit():
        return int(environ["CI_MEMORY_KILL_LINE_MIB"]), "CI_MEMORY_KILL_LINE_MIB"
    try:
        lines = (proc_root / "self/cgroup").read_text().splitlines()
        rel = next(line.split("::", 1)[1] for line in lines if line.startswith("0::"))
        limits = []
        node = cgroup_root / rel.lstrip("/")
        while True:
            value = (node / "memory.max").read_text().strip() if (node / "memory.max").is_file() else "max"
            if value.isdigit():
                limits.append(int(value) // (1024 * 1024))
            if node == cgroup_root or cgroup_root not in node.parents:
                break
            node = node.parent
        if limits:
            return min(limits), "cgroup memory.max"
    except (OSError, StopIteration, IndexError):
        pass
    try:
        for line in (proc_root / "meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) // 1024, "MemTotal"
    except (OSError, ValueError, IndexError):
        pass
    return None, "not readable"


def _stop(proc: subprocess.Popen, grace: float) -> None:
    """Terminate the suite's whole process group, then kill what outlives the grace."""
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 5.0)):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.wait(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue


def launch(cmd: list[str], *, cwd: Path | None = None, env: dict | None = None,
           limit: float | None = None, log: Path | None = None, sampler=memory_used_mib,
           top=largest_processes, sample_every: float = MEMORY_SAMPLE_SECONDS,
           grace: float = TERMINATE_GRACE, monotonic=time.monotonic) -> dict:
    """Run `cmd` in its own process group and stop it at `limit` seconds.

    The limit is enforced WHILE the suite runs, never judged after it exits. The
    memory sampler runs in the same loop; the largest processes are read at each
    new peak. `log` tees the output, as the shard runner's log needs.
    """
    start = monotonic()
    result = {"rc": None, "seconds": 0.0, "stopped": False, "limit": limit,
              "peak_mib": None, "peak_processes": []}
    if limit is not None and limit <= 0:
        result["stopped"] = True
        return result
    piped = log is not None
    proc = subprocess.Popen(cmd, cwd=cwd, env=env, start_new_session=True,  # noqa: S603 -- caller's argv
                            stdout=subprocess.PIPE if piped else None,
                            stderr=subprocess.STDOUT if piped else None, text=piped)
    pump = None
    if piped:
        assert proc.stdout is not None

        def tee(stream=proc.stdout, path=log):
            with path.open("w", encoding="utf-8") as fh:
                for line in stream:
                    sys.stdout.write(line)
                    fh.write(line)
        pump = threading.Thread(target=tee, daemon=True)
        pump.start()
    next_sample = start
    while True:
        now = monotonic()
        if sampler is not None and now >= next_sample:
            used = sampler()
            if used is not None and (result["peak_mib"] is None or used > result["peak_mib"]):
                result["peak_mib"], result["peak_processes"] = used, top()
            next_sample = now + sample_every
        if limit is not None and now - start >= limit:
            result["stopped"] = True
            _stop(proc, grace)
            break
        waits = [1.0, max(0.0, next_sample - now) if sampler is not None else 1.0]
        if limit is not None:
            waits.append(max(0.0, limit - (now - start)))
        try:
            proc.wait(timeout=max(0.01, min(waits)))
            break
        except subprocess.TimeoutExpired:
            continue
    if pump is not None:
        pump.join(timeout=5)
    result["rc"] = proc.returncode
    result["seconds"] = round(monotonic() - start, 1)
    return result


def heaviest_tests(report: Path | None, n: int = HEAVIEST) -> list[tuple[float, str]]:
    """(seconds, test id) of the slowest cases in a JUnit report, slowest first."""
    if report is None or not report.is_file():
        return []
    try:
        cases = ET.parse(report).getroot().iter("testcase")
        rows = [(float(c.get("time") or 0), f"{c.get('classname', '')}::{c.get('name', '')}") for c in cases]
    except (OSError, ParseError, ValueError):
        return []
    return sorted(rows, key=lambda row: (-row[0], row[1]))[:n]


def budget_report(result: dict, limits: dict, *, step: str, report: Path | None = None,
                  kill_line: tuple[int | None, str] = (None, "not readable"),
                  stop_reason: str = "runaway limit") -> list[str]:
    """The lines a launched suite prints. Inside every line: nothing at all."""
    lines: list[str] = []
    names = ", ".join(limits["suites"]) or step
    record = {"step": step, "suites": limits["suites"], "seconds": result["seconds"],
              "budget": limits["budget"], "runaway_limit": limits["runaway_limit"]}
    heavy = heaviest_tests(report)
    heavy_lines = ([f"  {seconds:8.1f} s  {test}" for seconds, test in heavy]
                   or ["  (no JUnit timings for this suite)"])
    if result["stopped"]:
        lines.append(f"::error title=Suite stopped::suite {names} (step {step}) was still running at "
                     f"{result['limit']:.0f} s, the {stop_reason}; the suite launcher stopped it")
        lines += ["heaviest tests that finished:", *heavy_lines]
        lines.append(BUDGET_LINE + " " + json.dumps({**record, "kind": "time", "status": "stopped",
                                                     "limit": result["limit"], "limit_from": stop_reason}))
    elif limits["budget"] is None:
        lines.append(f"suite budget: no budget declared for suite {names} (step {step}); "
                     f"ran {result['seconds']:.0f} s")
    elif result["seconds"] > limits["budget"]:
        lines.append(f"::warning title=Suite over budget::suite {names} (step {step}) ran "
                     f"{result['seconds']:.0f} s, over its budget of {limits['budget']} s; it stays green")
        lines += ["heaviest tests:", *heavy_lines, "the two exits:",
                  *(f"  {n}. {text}" for n, text in enumerate(TWO_EXITS, 1))]
        lines.append(BUDGET_LINE + " " + json.dumps({**record, "kind": "time", "status": "over"}))
    peak, (kill, kill_from) = result["peak_mib"], kill_line
    if peak is not None:
        memory = {"step": step, "suites": limits["suites"], "peak_mib": peak,
                  "budget_mib": limits["peak_mib"], "kill_line_mib": kill, "kill_line_from": kill_from}
        top_lines = [f"  {line}" for line in result["peak_processes"]] or ["  (process list not readable)"]
        if limits["peak_mib"] is not None and peak > limits["peak_mib"]:
            lines.append(f"::warning title=Suite over memory budget::suite {names} peaked at {peak} MiB, "
                         f"over its peak_mib of {limits['peak_mib']} MiB; it stays green")
            lines += ["largest processes at the peak (resident kB, pid, command):", *top_lines]
            lines.append(BUDGET_LINE + " " + json.dumps({**memory, "kind": "memory", "status": "over"}))
        if kill is not None and peak >= AT_RISK_SHARE * kill:
            lines.append(f"::warning title=Suite at risk of the kill line::suite {names} peaked at {peak} MiB, "
                         f"within a tenth of the runner's kill line of {kill} MiB ({kill_from})")
            lines += ["largest processes at the peak (resident kB, pid, command):", *top_lines]
            lines.append(BUDGET_LINE + " " + json.dumps({**memory, "kind": "memory", "status": "at-risk"}))
    elif limits["peak_mib"] is not None:
        lines.append(f"suite memory: not measured on this runner for suite {names}")
    return lines


def budget_reading(contract: dict | None) -> list[dict]:
    """The fleet reading of one contract's budgets: a suite that declares none is
    `no budget`, never inside one; a repository with no contract has no budget."""
    if contract is None:
        return [{"suite": None, "status": "no budget", "reason": "no test contract"}]
    return [{"suite": s["id"], "status": "budgeted" if isinstance(s.get("budget"), int) else "no budget",
             **{k: s[k] for k in ("budget", "runaway_limit", "peak_mib") if k in s}}
            for s in contract["suites"] if s["surface"] in {"pr", "local"}]


def child_environment(isolate: bool) -> dict | None:
    """With `isolate`, drop this launcher's own environment from the child's: the
    suite runs `uv run` in the consumer's project, not in the launcher's venv."""
    if not isolate:
        return None
    env = dict(os.environ)
    env.pop("VIRTUAL_ENV", None)
    prefix = os.path.realpath(sys.prefix)
    env["PATH"] = os.pathsep.join(p for p in env.get("PATH", "").split(os.pathsep)
                                  if p and not os.path.realpath(p).startswith(prefix + os.sep))
    return env


def launch_suite(repo: Path, cmd: list[str], *, step: str = "tests", suite_id: str | None = None,
                 surface: str | None = None, report: Path | None = None, log: Path | None = None,
                 env: dict | None = None, deadline: float | None = None,
                 reserve: float = DEFAULT_DEADLINE_RESERVE, clock=time.time, sampler=memory_used_mib,
                 top=largest_processes, kill_line: tuple[int | None, str] | None = None,
                 grace: float = TERMINATE_GRACE, monotonic=time.monotonic, out=None) -> int:
    """Launch one contract suite under its lines; the child's exit code, or
    STOPPED_EXIT when the launcher stopped it. Inside every line it prints nothing."""
    out = out or sys.stdout
    contract = load_contract(repo)
    if contract is None:
        raise ValueError("the suite launcher requires an adopted contract")
    limits = suite_limits(selected_suites(contract, step, surface=surface, suite_id=suite_id))
    limit, reason = stop_limit(limits["runaway_limit"], deadline, reserve, clock())
    result = launch(cmd, cwd=repo, env=env, limit=limit, log=log, sampler=sampler, top=top,
                    grace=grace, monotonic=monotonic)
    lines = budget_report(result, limits, step=step, report=report,
                          kill_line=kill_line or kill_line_mib(), stop_reason=reason)
    for line in lines:
        print(line, file=out, flush=True)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary and lines:
        try:
            with open(summary, "a", encoding="utf-8") as fh:
                # An annotation's message, without its workflow-command prefix.
                fh.write("\n".join(re.sub(r"^::\w+ title=[^:]*::", "", line) for line in lines) + "\n")
        except OSError:
            pass
    if result["stopped"]:
        print(f"suite launcher: STOPPED suite {', '.join(limits['suites'])} (step {step})",
              file=sys.stderr, flush=True)
        return STOPPED_EXIT
    return int(result["rc"])


def _launch_main(args, command: list[str], clock) -> int:
    if not command:
        raise ValueError("--launch needs the suite command after `--`")
    deadline = args.job_deadline
    if deadline is None and os.environ.get("CI_JOB_DEADLINE", "").strip():
        deadline = float(os.environ["CI_JOB_DEADLINE"])
    kill = (args.kill_line_mib, "--kill-line-mib") if args.kill_line_mib else None
    return launch_suite(args.repo, command, step=args.step or "tests", suite_id=args.suite,
                        surface=args.surface, report=args.report, log=args.launch_log,
                        env=child_environment(args.child_env == "project"), deadline=deadline,
                        reserve=args.deadline_reserve, clock=clock, kill_line=kill)


def main(argv: list[str] | None = None, *, clock=time.time):
    argv = sys.argv[1:] if argv is None else list(argv)
    command: list[str] = []
    if "--" in argv:
        command, argv = argv[argv.index("--") + 1:], argv[:argv.index("--")]
    parser = argparse.ArgumentParser(description=__doc__)
    copies = parser.add_mutually_exclusive_group()
    copies.add_argument("--emit-template", type=Path)
    copies.add_argument("--check-template", type=Path)
    copies.add_argument('--emit-native', type=Path)
    copies.add_argument('--check-native', type=Path)
    parser.add_argument('--source-sha', help='published canonical source commit for an owning bundle')
    parser.add_argument('--include-native-reader', action='store_true',
                        help='include the canonical native evidence reader for deploy guards')
    parser.add_argument('--include-input-reuse', action='store_true',
                        help='include canonical portable input fingerprints and the reuse action')
    parser.add_argument('--include-unit-reuse', action='store_true',
                        help='also include the unit bundle binder (scripts/ci/reuse.py); needs input reuse')
    parser.add_argument('--include-verdict', action='store_true',
                        help='opt in to the producer verdict helper (scripts/ci/verdict.py); only for a '
                             'ci-v* release or source commit that carries it')
    parser.add_argument('--legacy-source-sha',
                        help='published main snapshot proving the legacy reader or four-file floor profile')
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--step", choices=["tests", "contract", "browser", "node"])
    parser.add_argument("--report", type=Path)
    parser.add_argument("--returncode", type=int)
    parser.add_argument("--surface", choices=["pr", "local", "scheduled"])
    parser.add_argument("--suite")
    parser.add_argument("--emit-units", type=Path,
                        help="write per-unit outcomes of unit-declaring suites (never changes the verdict)")
    launcher = parser.add_argument_group("suite launcher (ORG-PLAN-816 C6)")
    launcher.add_argument("--launch", action="store_true",
                          help="run the command after `--` under the suite's budget and runaway limit; "
                               "exits with its code, or 124 when the launcher stopped it")
    launcher.add_argument("--job-deadline", type=float,
                          help="epoch second the CI job times out (default: CI_JOB_DEADLINE)")
    launcher.add_argument("--deadline-reserve", type=float, default=DEFAULT_DEADLINE_RESERVE,
                          help="seconds kept back from the job deadline for the stop and the report")
    launcher.add_argument("--launch-log", type=Path, help="also write the suite's output here")
    launcher.add_argument("--kill-line-mib", type=int, help="the runner's memory kill line (default: read)")
    launcher.add_argument("--child-env", choices=["inherit", "project"], default="inherit",
                          help="project: the suite does not inherit this launcher's virtual environment")
    launcher.add_argument("--budget-reading", action="store_true",
                          help="print the contract's budget reading (`no budget` per unbudgeted suite)")
    args = parser.parse_args(argv)
    try:
        if args.budget_reading:
            print(json.dumps(budget_reading(load_contract(args.repo)), indent=1))
            return 0
        if args.launch:
            return _launch_main(args, command, clock)
        if command:
            parser.error("a command after `--` needs --launch")
        if args.emit_native or args.check_native:
            value = native_bundle(args.emit_native or args.check_native, emit=bool(args.emit_native),
                                  source_sha=args.source_sha, include_reader=args.include_native_reader,
                                  legacy_source_sha=args.legacy_source_sha,
                                  include_input_reuse=args.include_input_reuse,
                                  include_unit_reuse=args.include_unit_reuse,
                                  include_verdict=args.include_verdict)
            print(json.dumps({'source_sha': value['source_sha'], 'files': len(value['files']), 'status': 'pass'}))
            return 0
        if (args.include_native_reader or args.legacy_source_sha or args.include_input_reuse
                or args.include_unit_reuse):
            parser.error('reader options require a native bundle operation')
        if args.include_verdict and not args.emit_template:
            parser.error('--include-verdict needs --emit-native or --emit-template')
        if args.emit_template or args.check_template:
            return template_copy(
                args.emit_template or args.check_template,
                check=bool(args.check_template), source_sha=args.source_sha,
                include_verdict=args.include_verdict,
            )
        if args.step is None or args.report is None or args.returncode is None:
            parser.error("execution requires --step, --report and --returncode")
        result = evaluate(args.repo, args.step, args.report, args.returncode,
                          surface=args.surface, suite_id=args.suite)
        if args.emit_units:
            emit_units(args, result["status"])
        print(json.dumps(result, sort_keys=True), file=sys.stderr)
        print(result["status"])
        return int(result["status"] == "fail")
    except (OSError, ValueError, ImportError, ParseError) as exc:
        print(f"required suite evidence unavailable: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
