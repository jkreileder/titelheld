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
# A step summary over 1 MiB is discarded whole, so stay clear of that.
MAX_SUMMARY_BYTES = 900_000
MAX_SUMMARY_OUTPUT = 2000

MESSAGE = re.compile(r"\s*(?P<file>[^\n]+?\.go):(?P<line>\d+): (?P<text>.*)", re.DOTALL)
FRAME = re.compile(r"\s+(?P<file>/.+\.go):(?P<line>\d+) \+0x")
CRASH = ("panic: ", "fatal error: ")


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
    crashed: bool = False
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
        caller = ""
        for text in self.output:
            match = FRAME.match(text)
            # TestMain is on the stack of every test it runs.
            if (
                match
                and ".TestMain(" not in caller
                and (path := relative(match["file"], root))
            ):
                return path, match["line"]
            caller = text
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
        # A crash has a stack instead of a message.
        return notes or [Note(title, self.detail(MAX_MESSAGE), *self.frame(root))]

    def detail(self, limit: int) -> str:
        """Return the output, cut so that what went wrong survives."""
        text = "".join(self.output)
        # A crash starts with its reason. Otherwise the end says most.
        return text[:limit] if text.startswith(CRASH) else text[-limit:]


def relative(path: str, root: str) -> str:
    """Return path relative to root, or "" when it is outside."""
    prefix = root.rstrip("/") + "/"
    return path.removeprefix(prefix) if path.startswith(prefix) else ""


def alive(event: dict[str, str]) -> bool:
    """Report whether the event shows that the test process still runs."""
    if event.get("Action") == "run":
        return True
    kind = event.get("OutputType", "")
    # The package's closing FAIL line is a frame too, and follows a crash.
    return kind.startswith("error") or (
        kind == "frame" and event.get("Output", "").lstrip().startswith(("===", "---"))
    )


def read(lines: list[str]) -> list[Result]:
    """Collect the event stream into one result per test and package.

    A crash becomes a result of its own, last. Go files its output under
    whichever test it saw last, which may be one that passed, and spreads it
    over several when tests run in parallel.

    A test may also print a line that looks like a crash. Nothing runs after a
    real one, so any later sign of life hands the output back to its tests.
    """
    results: dict[tuple[str, str], Result] = {}
    crashes: dict[str, list[tuple[Result, dict[str, str]]]] = {}

    def hand_back(package: str) -> None:
        for owner, held in crashes.pop(package, []):
            owner.add(held)

    for line in lines:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue  # the stream may be cut short
        if not isinstance(event, dict) or "Package" not in event:
            continue

        package = event["Package"]
        key = package, event.get("Test", "")
        result = results.setdefault(key, Result(*key))
        if alive(event):
            hand_back(package)
        elif event.get("Action") == "output" and event.get("OutputType") != "frame":
            if event.get("Output", "").startswith(CRASH):
                crashes.setdefault(package, [])
            if package in crashes:
                crashes[package].append((result, event))
                continue
        result.add(event)

    for package in list(crashes):
        if results.get((package, ""), Result(package)).action != "fail":
            hand_back(package)
            continue
        held = crashes[package]
        carrier = held[0][0]
        results[package, "\0crash"] = Result(
            package,
            # A test that passed is not the one that crashed.
            test="" if carrier.action == "pass" else carrier.test,
            action="fail",
            crashed=True,
            output=[event["Output"] for _, event in held],
        )
    return list(results.values())


def failures(results: list[Result], root: str) -> list[Result]:
    """Return what failed, without results that only relay another's failure."""
    packages = {r.package for r in results if not r.test and r.action == "fail"}
    crashed = {r.package for r in results if r.crashed}

    def failed(result: Result) -> bool:
        if result.crashed:
            return True
        if not result.test or result.package not in packages:
            return False
        speaks = bool(result.errors or result.frame(root)[0])
        if result.package in crashed or not result.action:
            # The crash is reported by itself. It leaves other tests unfinished
            # or failed without a word, and those are not at fault.
            return speaks and result.action not in {"pass", "skip"}
        return result.action == "fail"

    tests = [r for r in results if failed(r)]

    def relays(result: Result) -> bool:
        return (
            not result.crashed
            and not result.errors
            and not result.frame(root)[0]
            and any(
                r.package == result.package and r.test.startswith(result.test + "/")
                for r in tests
            )
        )

    # Failed without a failing test: TestMain, os.Exit. Build and vet errors are
    # left to the problem matcher that setup-go registers.
    reported = {r.package for r in tests}
    silent = [
        r
        for r in results
        if not r.test
        and not r.crashed
        and r.action == "fail"
        and not r.build_failed
        and r.package not in reported
    ]
    return [r for r in tests if not relays(r)] + silent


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
    size = 0
    for index, result in enumerate(failed):
        name = html.escape(f"{result.package} {result.test}".strip())
        # The messages first, so that a chatty test cannot push them out.
        body = "".join(result.errors)[:MAX_SUMMARY_OUTPUT]
        if body:
            body += "\nEnd of the output:\n"
        body = html.escape(body + result.detail(MAX_SUMMARY_OUTPUT))
        part = (
            f"<details><summary><code>{name}</code></summary>\n\n"
            f"<pre>{body}</pre>\n</details>"
        )
        size += len(part.encode())
        if size > MAX_SUMMARY_BYTES:
            parts.append(f"{len(failed) - index} more; see the job log.")
            break
        parts.append(part)
    return "\n\n".join(parts) + "\n"


def main() -> None:
    """Report the event file named on the command line."""
    events, root = Path(sys.argv[1]), sys.argv[2]
    if not events.exists():
        print(f"{events} does not exist: the tests did not start.")
        return

    # Not splitlines, which also splits at characters JSON leaves unescaped.
    results = read(events.read_text(encoding="utf-8", errors="replace").split("\n"))
    failed = failures(results, root)
    for command in annotations(failed, root):
        print(command)
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(path).open("a", encoding="utf-8") as file:
            file.write(summary(results, failed))


if __name__ == "__main__":
    main()
