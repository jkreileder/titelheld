#!/usr/bin/env python3
"""Report failing Go tests as inline annotations and a job summary.

Reads the event stream of `go test -json -fullpath` and prints `::error`
workflow commands, which need no token permissions and so work for a fork's
pull request too. Appends totals and failures to $GITHUB_STEP_SUMMARY.

`-fullpath` is required: Go otherwise prints a bare file name, which does not
say which directory the file is in.

Everything read here is written by the code under test, so it is escaped before
it reaches the runner's command parser or the summary.

Usage: test-report.py EVENTS_FILE REPOSITORY_ROOT
"""

from __future__ import annotations

import html
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

# The runner keeps ten errors per step and silently drops the rest.
MAX_ANNOTATIONS = 10
MAX_MESSAGE = 4000
# A step summary over 1 MiB is discarded whole.
MAX_SUMMARY_FAILURES = 100
MAX_SUMMARY_OUTPUT = 2000

MESSAGE = re.compile(r"\s*(?P<file>[^\n]+?\.go):(?P<line>\d+): (?P<text>.*)", re.DOTALL)
FRAME = re.compile(r"\s+(?P<file>/.+\.go):(?P<line>\d+) \+0x")


@dataclass
class Note:
    """One annotation. Without a file it shows on the run, not in the diff."""

    title: str
    text: str
    file: str = ""
    line: str = ""


@dataclass
class Result:
    """What was seen of one test, or of a package outside any test."""

    package: str
    test: str = ""
    action: str = ""
    build_failed: bool = False
    output: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def add(self, event: dict[str, str]) -> None:
        """Record one event."""
        action = event.get("Action", "")
        if action in {"pass", "fail", "skip"}:
            self.action = action
            self.build_failed = bool(event.get("FailedBuild"))
        if action != "output":
            return

        text, kind = event.get("Output", ""), event.get("OutputType", "")
        if kind != "frame":
            self.output.append(text)
        if kind == "error":
            self.errors.append(text)
        elif kind == "error-continue" and self.errors:
            self.errors[-1] += text

    def frame(self, root: str) -> tuple[str, str]:
        """Return the first stack frame inside the repository, if any."""
        for text in self.output:
            match = FRAME.match(text)
            if match and (path := relative(match["file"], root)):
                return path, match["line"]
        return "", ""

    def notes(self, root: str) -> list[Note]:
        """Return the annotations for this failure."""
        title = self.test or self.package
        notes = []
        for error in self.errors:
            match = MESSAGE.match(error)
            if match and (path := relative(match["file"], root)):
                notes.append(Note(title, match["text"], path, match["line"]))
            else:
                notes.append(Note(title, error, *self.frame(root)))
        # A panic, a data race or a timeout has a stack instead of a message.
        return notes or [Note(title, "".join(self.output), *self.frame(root))]


def relative(path: str, root: str) -> str:
    """Return path relative to root, or "" when it is outside."""
    prefix = root.rstrip("/") + "/"
    return path.removeprefix(prefix) if path.startswith(prefix) else ""


def read(lines: list[str]) -> list[Result]:
    """Collect the event stream into one result per test and package."""
    results: dict[tuple[str, str], Result] = {}
    for line in lines:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue  # the stream may be cut short
        if not isinstance(event, dict) or "Package" not in event:
            continue
        key = event["Package"], event.get("Test", "")
        results.setdefault(key, Result(*key)).add(event)
    return list(results.values())


def failures(results: list[Result], root: str) -> list[Result]:
    """Return what failed, without parents and packages that only relay it."""
    packages = {r.package for r in results if not r.test and r.action == "fail"}
    failed = [
        r
        for r in results
        if r.test
        and (
            r.action == "fail"
            # Cut short by a panic or a timeout. A test that was merely running
            # alongside has neither a message nor a stack.
            or (
                not r.action
                and r.package in packages
                and (r.errors or r.frame(root)[0])
            )
        )
    ]
    names = [(r.package, r.test) for r in failed]

    def relays(result: Result) -> bool:
        return (
            not result.errors
            and not result.frame(root)[0]
            and any(
                package == result.package and test.startswith(result.test + "/")
                for package, test in names
            )
        )

    # Failed without a failing test: TestMain, os.Exit. Build and vet errors are
    # left to the problem matcher that setup-go registers.
    silent = [
        r
        for r in results
        if not r.test
        and r.action == "fail"
        and not r.build_failed
        and not any(package == r.package for package, _ in names)
    ]
    return [r for r in failed if not relays(r)] + silent


def escape(text: str) -> str:
    """Escape a workflow command's message."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def escape_property(text: str) -> str:
    """Escape a workflow command's property value."""
    return escape(text).replace(":", "%3A").replace(",", "%2C")


def annotations(failed: list[Result], root: str) -> list[str]:
    """Return the workflow commands, those with a location first."""
    notes = [note for result in failed for note in result.notes(root)]
    notes.sort(key=lambda note: not note.file)
    if len(notes) > MAX_ANNOTATIONS:
        rest = len(notes) - MAX_ANNOTATIONS + 1
        notes[MAX_ANNOTATIONS - 1 :] = [
            Note("More failures", f"{rest} more; see the job summary")
        ]

    commands = []
    for note in notes:
        where = (
            f"file={escape_property(note.file)},line={note.line}," if note.file else ""
        )
        text = note.text.strip("\n")[:MAX_MESSAGE] or "failed without a message"
        commands.append(
            f"::error {where}title={escape_property(note.title)}::{escape(text)}"
        )
    return commands


def summary(results: list[Result], failed: list[Result]) -> str:
    """Return the job summary as Markdown."""
    count = {
        action: sum(1 for r in results if r.test and r.action == action)
        for action in ("pass", "skip")
    }
    totals = f"{count['pass']} passed, {len(failed)} failed, {count['skip']} skipped"
    parts = [f"### Test results\n\n{totals}"]
    if broken := [r.package for r in results if not r.test and r.build_failed]:
        parts.append(f"{len(broken)} packages failed to build; see the job log.")
    for result in failed[:MAX_SUMMARY_FAILURES]:
        name = html.escape(f"{result.package} {result.test}".strip())
        body = html.escape("".join(result.output)[:MAX_SUMMARY_OUTPUT])
        parts.append(
            f"<details><summary><code>{name}</code></summary>\n\n"
            f"<pre>{body}</pre>\n</details>"
        )
    if len(failed) > MAX_SUMMARY_FAILURES:
        parts.append(f"{len(failed) - MAX_SUMMARY_FAILURES} more; see the job log.")
    return "\n\n".join(parts) + "\n"


def main() -> None:
    """Report the event file named on the command line."""
    events, root = Path(sys.argv[1]), sys.argv[2]
    if not events.exists():
        print(f"{events} does not exist: the tests did not start.")
        return

    results = read(events.read_text(encoding="utf-8", errors="replace").splitlines())
    failed = failures(results, root)
    for command in annotations(failed, root):
        print(command)
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(path).open("a", encoding="utf-8") as file:
            file.write(summary(results, failed))


if __name__ == "__main__":
    main()
