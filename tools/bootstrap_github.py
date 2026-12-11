#!/usr/bin/env python3
"""Create labels, milestones and issues on GitHub from docs/roadmap.md.

Requires the GitHub CLI (`gh`) authenticated with access to the repository.
Safe to run more than once: labels are updated, existing milestones and
issues (matched by title) are skipped.

Usage:
    python3 tools/bootstrap_github.py --repo OWNER/NAME --dry-run
    python3 tools/bootstrap_github.py --repo OWNER/NAME
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROADMAP = Path(__file__).resolve().parent.parent / "docs" / "roadmap.md"

LABELS: dict[str, tuple[str, str]] = {
    "type: feature": ("1d76db", "New functionality"),
    "type: bug": ("d73a4a", "Something does not work as specified"),
    "type: docs": ("0075ca", "Documentation only"),
    "type: chore": ("cfd3d7", "Tooling, CI, releases, maintenance"),
    "type: security": ("b60205", "Security-relevant change or finding"),
    "area: runner": ("c5def5", "Local and remote execution"),
    "area: scheduler": ("c5def5", "Cron and one-time runs"),
    "area: web": ("c5def5", "Web UI and HTTP API"),
    "area: auth": ("c5def5", "Login, sessions, CSRF"),
    "area: events": ("c5def5", "Run and app events, event sinks"),
    "area: manifest": ("c5def5", "script.yaml, scripts folder, Git store"),
    "area: ssh": ("c5def5", "SSH connection to the host"),
    "area: infra": ("c5def5", "Repository, CI, Docker, releases"),
    "priority: p1": ("e99695", "Needed for the milestone"),
    "priority: p2": ("f9d0c4", "Should be in the milestone"),
    "priority: p3": ("fef2c0", "Nice to have"),
    "needs-triage": ("ededed", "Not reviewed by the maintainer yet"),
    "good first issue": ("7057ff", "Small, well-defined task"),
    "wontfix": ("ffffff", "Out of scope or declined"),
}


@dataclass
class Issue:
    roadmap_id: str
    title: str
    labels: list[str] = field(default_factory=list)
    estimate: str = ""
    lines: list[str] = field(default_factory=list)

    @property
    def body(self) -> str:
        return "\n".join(self.lines).strip()


@dataclass
class Milestone:
    title: str
    description: str
    issues: list[Issue] = field(default_factory=list)


MILESTONE_RE = re.compile(r"^## (M\d+ .+)$")
ISSUE_RE = re.compile(r"^### (M\d+-\d+) (.+)$")


def parse_roadmap(text: str) -> list[Milestone]:
    milestones: list[Milestone] = []
    current_ms: Milestone | None = None
    current_issue: Issue | None = None
    in_code = False

    for raw in text.splitlines():
        line = raw.rstrip()
        if line.startswith("```"):
            in_code = not in_code
        if not in_code and (m := MILESTONE_RE.match(line)):
            current_ms = Milestone(title=m.group(1), description="")
            current_issue = None
            milestones.append(current_ms)
            continue
        if not in_code and current_ms is not None and (m := ISSUE_RE.match(line)):
            current_issue = Issue(roadmap_id=m.group(1), title=m.group(2))
            current_ms.issues.append(current_issue)
            continue
        if current_issue is not None:
            if line.startswith("Labels:"):
                current_issue.labels = [
                    x.strip() for x in line[len("Labels:") :].split(",") if x.strip()
                ]
            elif line.startswith("Estimate:"):
                current_issue.estimate = line[len("Estimate:") :].strip()
            else:
                current_issue.lines.append(line)
        elif current_ms is not None and line and not current_ms.description:
            current_ms.description = line
    return milestones


def gh(args: list[str], dry_run: bool) -> str:
    print("$ gh " + " ".join(_short(a) for a in args))
    if dry_run:
        return ""
    # Trusted maintainer tool: fixed argv list without a shell; `gh` is resolved from PATH.
    result = subprocess.run(["gh", *args], check=True, capture_output=True, text=True)  # noqa: S603, S607
    return result.stdout


def _short(arg: str) -> str:
    one_line = arg.replace("\n", " ")
    return repr(one_line[:60] + "...") if len(one_line) > 60 else repr(one_line)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--repo", required=True, help="OWNER/NAME")
    parser.add_argument(
        "--dry-run", action="store_true", help="print commands without running them"
    )
    parser.add_argument("--roadmap", type=Path, default=ROADMAP)
    args = parser.parse_args()

    milestones = parse_roadmap(args.roadmap.read_text(encoding="utf-8"))
    total = sum(len(m.issues) for m in milestones)
    print(f"Parsed {len(milestones)} milestones and {total} issues from {args.roadmap}\n")

    used = {label for m in milestones for i in m.issues for label in i.labels}
    unknown = used - LABELS.keys()
    if unknown:
        print(f"Unknown labels in roadmap: {sorted(unknown)}", file=sys.stderr)
        return 1

    for name, (color, description) in LABELS.items():
        gh(
            [
                "label",
                "create",
                name,
                "--repo",
                args.repo,
                "--color",
                color,
                "--description",
                description,
                "--force",
            ],
            args.dry_run,
        )

    existing_ms: set[str] = set()
    existing_issues: set[str] = set()
    if not args.dry_run:
        out = gh(["api", f"repos/{args.repo}/milestones?state=all&per_page=100"], False)
        existing_ms = {m["title"] for m in json.loads(out)}
        out = gh(
            [
                "issue",
                "list",
                "--repo",
                args.repo,
                "--state",
                "all",
                "--limit",
                "1000",
                "--json",
                "title",
            ],
            False,
        )
        existing_issues = {i["title"] for i in json.loads(out)}

    for ms in milestones:
        if ms.title not in existing_ms:
            gh(
                [
                    "api",
                    f"repos/{args.repo}/milestones",
                    "-f",
                    f"title={ms.title}",
                    "-f",
                    f"description={ms.description}",
                ],
                args.dry_run,
            )
        for issue in ms.issues:
            if issue.title in existing_issues:
                print(f"skip existing issue: {issue.title}")
                continue
            body = (
                f"{issue.body}\n\n---\nRoadmap: `{issue.roadmap_id}` · Estimate: {issue.estimate}"
            )
            cmd = [
                "issue",
                "create",
                "--repo",
                args.repo,
                "--title",
                issue.title,
                "--body",
                body,
                "--milestone",
                ms.title,
            ]
            for label in issue.labels:
                cmd += ["--label", label]
            gh(cmd, args.dry_run)

    print("\nDone.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
