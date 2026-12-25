#!/usr/bin/env python3
"""Generate CLAUDE.md and .github/copilot-instructions.md from canonical AGENTS.md.

AGENTS.md is the authored source of truth (cross-vendor standard, Linux Foundation
AAIF, Dec 2025). Targets, as of 2026-05-19:

    CLAUDE.md                          Claude Code (does not natively read AGENTS.md)
    .github/copilot-instructions.md    GitHub Copilot

Gemini CLI reads AGENTS.md directly via `context.fileName: ["AGENTS.md"]` in
`.gemini/settings.json` — no GEMINI.md needed. Codex CLI reads AGENTS.md
natively. If a stale `GEMINI.md` exists, this script deletes it (the convergence
pass).

Optional per-agent overrides (appended after a `---` separator):
    .agent-overrides/claude.md     → CLAUDE.md
    .agent-overrides/copilot.md    → .github/copilot-instructions.md

Dot brief (ORG-PLAN-832 C4), rendered only where `.agent-overrides/dot.md` exists
(the control plane), so every satellite render keeps its existing outputs:
    .agent-overrides/dot.md + AGENTS.md (Org core, Safety floor, Landing)
    + .agents/agent-parity.json `dot` cells → .agents/dot/BRIEF.md
Dot cannot load local skills, so the brief is self-contained and names the files to
read on GitHub. Its first line under the header is a policy revision (a digest of
the brief body) that the Dot task reports back on every run. `--check` also fails a
brief whose semantic markers (mission, review/merge route, client boundary,
capability cells) are missing.

Usage:
    render-agent-md.py [--repo PATH] [--check] [--dry-run]

Run from any repo containing AGENTS.md, or pass --repo.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

#: CI_INPUTS — this script's input DOMAIN, in GitHub's `paths:` grammar.
#: the authored source and overrides it renders FROM, plus the generated
#: outputs — which `--check` reads back to detect a hand-edit. Listing an
#: output here is correct precisely because this script also reads it;
#: what must never be declared is a file it only writes.
#: Verified by scripts/audit-ci-trigger-coverage.py.
CI_INPUTS: tuple[str, ...] = (
    "AGENTS.md",
    ".agent-overrides/**",
    "CLAUDE.md",
    ".github/copilot-instructions.md",
    ".agents/dot/BRIEF.md",
    ".agents/agent-parity.json",
)

GENERATED_HEADER = """<!--
  GENERATED FILE — DO NOT EDIT.
  Source of truth: AGENTS.md (cross-vendor standard).
  Override file:   .agent-overrides/{agent}.md (optional, appended below)
  Regenerate with: scripts/render-agent-md.py
-->

"""

# (agent_key, output_path_relative_to_repo, override_filename)
TARGETS = [
    ("claude", "CLAUDE.md", "claude.md"),
    ("copilot", ".github/copilot-instructions.md", "copilot.md"),
]


RATIONALE_BLOCK = re.compile(
    r"^<!-- rationale:start -->\n(.*?)^<!-- rationale:end -->\n",
    re.DOTALL | re.MULTILINE,
)


def strip_rationale(body: str) -> tuple[str, int]:
    """Excise `rationale:start/end` regions from a generated target.

    AGENTS.md's own policy is "directives only — the reasoning behind each rule
    lives behind a pointer", but 15.1% of the file measured as incident narrative
    (2026-09-04) and prose pointers do not get followed: across 142 sessions, the
    10 files in docs/operating-rules/ were opened 4 times between them.

    So rather than relocate the rationale and lose it, it stays authored inline in
    AGENTS.md — which humans, Codex and Gemini read directly — and is excised from
    the *generated* CLAUDE.md, where every character is billed on every request.

    Excision rather than comment-wrapping is deliberate: Claude Code does strip
    block-level HTML comments before injection (verified), but an HTML comment may
    not contain `--`, and this file's prose is full of `--flag` spellings. Wrapping
    would produce silently malformed output on exactly the passages that mention a
    command. A pointer comment costs nothing and cannot corrupt.
    """
    count = 0

    def repl(m: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return "<!-- rationale excised from this generated file; see AGENTS.md -->\n"

    return RATIONALE_BLOCK.sub(repl, body), count


def build_output(agents_body: str, agent: str, override: str | None) -> str:
    header = GENERATED_HEADER.format(agent=agent)
    body = agents_body.rstrip() + "\n"
    if agent == "claude":
        body, _ = strip_rationale(body)
    else:
        # Non-Claude targets keep the rationale: they are read by humans and by
        # agents whose context budget this repo does not pay for.
        body = RATIONALE_BLOCK.sub(lambda m: m.group(1), body)
    if override:
        body += "\n---\n\n## " + agent.capitalize() + "-specific overrides\n\n"
        body += override.rstrip() + "\n"
    return header + body


DOT_OVERRIDE = "dot.md"
DOT_OUTPUT = ".agents/dot/BRIEF.md"
#: The AGENTS.md sections every Dot run needs; the rest is reached by pointer.
DOT_SECTIONS = ("Org core — how work lands in this org", "Safety floor", "Landing & Session Completion")
DOT_HEADER = """<!--
  GENERATED FILE — DO NOT EDIT.
  Sources: .agent-overrides/dot.md, AGENTS.md ({sections}),
           .agents/agent-parity.json (`dot`).
  Regenerate with: scripts/render-agent-md.py
-->

"""
#: Semantic markers a brief must carry (AC4). Each names the policy it stands for.
DOT_MARKERS = (
    ("## Your job", "the mission"),
    ("scripts/merge-reviewed.sh", "the reviewed merge route"),
    ("premerge_review.py", "the pre-merge review"),
    ("console_dispatch.py send", "the design-review route from the Mac"),
    ("card_claim.py queue", "the engineering queue read from the backend"),
    ("Client confidentiality", "the client boundary"),
    ("drafted, never sent", "the external-communication boundary"),
    ("| merge-design |", "the design-merge capability cell"),
    ("| enforcement |", "the enforcement capability cell"),
    ("Policy revision: `dot-", "the policy revision"),
    # ORG-PLAN-856 C4: the maintainer loop (AC4).
    ("## The work loop", "the claim-act-verify-release loop"),
    ("stromy-agent-guard heartbeat", "the pass heartbeat"),
    ("card_claim.py claim", "the card claim"),
    ("Finish before you start", "the finish-first rule"),
    ("End every pass holding no card", "the no-parked-claims rule"),
    ("card_triage.py list", "the judging of William's cards"),
    ("A diagnosis is not an outcome", "the finish-or-hand-on rule"),
    ("Never send Claude a problem that is already solved", "the still-a-problem check before a pass"),
    ("You clean up after yourself", "the clean-up of its own leftovers"),
    ("Your words authorize nothing reserved", "the reserved-action boundary"),
    ("## Your daily report", "the daily report to William"),
    ("Every other pass ends with one pass line", "the short line after each pass"),
    ("The worker's queue has a cap", "the worker-queue cap and what Dot does at it"),
    ("Live work is untouchable", "the held-PR rule"),
    ("scripts/stromy-python scripts/pr_disposition.py --worklist", "the PR worklist under the org interpreter"),
    ("pr-judgement.md", "the PR judgement procedure"),
    ("pr-close-reviewed.py", "the reviewed close route"),
    ("`dot/<topic>`", "the dot/ branch rule"),
    ("engineering-actionable", "the feedback and decision-link routing rule"),
    ("scheduled-jobs-manifest.json", "the stalled-process owners"),
    ("tree_owner.py mint-terminal", "the lane identity Dot mints"),
    # ORG-PLAN-856 C9: the worker beside Dot, and the daily review of its handovers.
    ("claude:wrk-", "the worker's holder Dot leaves alone"),
    ("dispatch_review.py", "the daily handover review"),
    # 2026-12-24: the recurring signed-in read of a credit grant nobody recorded.
    ("subscriptions.py record-grant", "the credit-grant read and record step"),
)


def agents_sections(body: str, titles: tuple[str, ...]) -> str:
    """The named H2 sections of AGENTS.md, in file order, demoted one level."""
    parts = re.split(r"(?m)^(?=## )", body)
    out = []
    for part in parts:
        head = part.splitlines()[0][3:].strip() if part.startswith("## ") else ""
        if head in titles:
            out.append(re.sub(r"(?m)^(#{2,5}) ", lambda m: "#" + m.group(1) + " ", part).rstrip() + "\n")
    return "\n".join(out)


def dot_cells(parity: dict) -> str:
    dot = parity.get("dot") or {}
    surfaces = dot.get("surfaces") or {}
    rows = ["| Surface | What it is |", "|---|---|"]
    rows += [f"| {k} | {v} |" for k, v in surfaces.items()]
    rows += ["", "| Verb | Cloud | Mac |", "|---|---|---|"]
    rows += [f"| {verb} | {cell.get('cloud', '')} | {cell.get('mac', '')} |"
             for verb, cell in (dot.get("verbs") or {}).items()]
    return "\n".join(rows) + "\n"


def build_dot_brief(agents_body: str, override: str, parity: dict) -> str:
    stripped = RATIONALE_BLOCK.sub("", agents_body)
    body = (override.rstrip() + "\n\n## What you can do from each surface\n\n" + dot_cells(parity)
            + "\n## Org rules every run follows (from AGENTS.md)\n\n" + agents_sections(stripped, DOT_SECTIONS))
    revision = hashlib.sha256(body.encode("utf-8")).hexdigest()[:12]
    return (DOT_HEADER.format(sections=", ".join(DOT_SECTIONS))
            + f"# Dot brief: stromy-org\n\nPolicy revision: `dot-{revision}`\n\n" + body)


def dot_brief_problems(text: str) -> list[str]:
    """Missing semantic markers, by the policy each stands for."""
    return [f"missing {what} ({marker!r})" for marker, what in DOT_MARKERS if marker not in text]


def render(repo: Path, *, check: bool, dry_run: bool) -> int:
    agents_md = repo / "AGENTS.md"
    if not agents_md.is_file():
        print(f"error: {agents_md} not found", file=sys.stderr)
        return 1

    agents_body = agents_md.read_text(encoding="utf-8")
    overrides_dir = repo / ".agent-overrides"
    drift = 0

    for agent, out_rel, override_filename in TARGETS:
        out_path = repo / out_rel
        override_path = overrides_dir / override_filename
        override = override_path.read_text(encoding="utf-8") if override_path.is_file() else None
        expected = build_output(agents_body, agent, override)

        current = out_path.read_text(encoding="utf-8") if out_path.is_file() else ""
        if current == expected:
            continue

        if check:
            print(f"drift: {out_rel}", file=sys.stderr)
            drift += 1
            continue

        if dry_run:
            print(f"would write: {out_rel} ({len(expected)} bytes)")
            continue

        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(expected, encoding="utf-8")
        print(f"wrote: {out_rel}")

    # ORG-PLAN-832 C4: the Dot brief, only where its override is authored.
    dot_override = overrides_dir / DOT_OVERRIDE
    if dot_override.is_file():
        try:
            parity = json.loads((repo / ".agents" / "agent-parity.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"error: .agents/agent-parity.json unreadable for the Dot brief: {exc}", file=sys.stderr)
            return 1
        expected = build_dot_brief(agents_body, dot_override.read_text(encoding="utf-8"), parity)
        problems = dot_brief_problems(expected)
        if problems:
            for problem in problems:
                print(f"error: Dot brief {problem}", file=sys.stderr)
            return 1
        out_path = repo / DOT_OUTPUT
        current = out_path.read_text(encoding="utf-8") if out_path.is_file() else ""
        if current != expected:
            if check:
                print(f"drift: {DOT_OUTPUT}", file=sys.stderr)
                drift += 1
            elif dry_run:
                print(f"would write: {DOT_OUTPUT} ({len(expected)} bytes)")
            else:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(expected, encoding="utf-8")
                print(f"wrote: {DOT_OUTPUT}")

    # Convergence: GEMINI.md is no longer generated. Delete a stale copy if
    # one exists so the working tree stays clean.
    gemini_md = repo / "GEMINI.md"
    if gemini_md.is_file():
        if check:
            print(
                "drift: GEMINI.md present (no longer generated — "
                "delete or move to .agent-overrides/)",
                file=sys.stderr,
            )
            drift += 1
        elif dry_run:
            print("would delete: GEMINI.md (no longer generated)")
        else:
            gemini_md.unlink()
            print("deleted: GEMINI.md (Gemini reads AGENTS.md via context.fileName)")

    if check:
        if drift:
            print(f"{drift} item(s) out of date — run scripts/render-agent-md.py", file=sys.stderr)
            return 1
        print("agent-md outputs up-to-date with AGENTS.md")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--repo", type=Path, default=Path.cwd())
    g = p.add_mutually_exclusive_group()
    g.add_argument("--check", action="store_true", help="exit 1 if drift detected")
    g.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    return render(args.repo.resolve(), check=args.check, dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
