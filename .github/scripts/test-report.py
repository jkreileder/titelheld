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
# Go leaves out the offset for an inlined function, and adds registers to it
# for a fatal error of the runtime.
FRAME = re.compile(r"\s+(?P<file>/.+\.go):(?P<line>\d+)(?: \+0x[0-9a-f]+.*)?\s*$")
# Not anchored: a test may have printed something without a line feed before.
CRASH = re.compile(r"(?:panic|fatal error|SIGQUIT): ")
GOROUTINE = re.compile(r"\s*goroutine \d+ .*\[")
# Stands for a sign that the test binary still runs. Adds nothing when joined.
ALIVE = ""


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
    # The test binary ended by itself instead of dying half way.
    finished: bool = False
    # Made up for a binary that died, and starting with the reason if known.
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
        if kind == "frame":
            # The last thing a failing test binary prints, unless it dies.
            self.finished |= not self.test and text == "FAIL\n"
        else:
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
        return text[:limit] if CRASH.match(text) else text[-limit:]


def relative(path: str, root: str) -> str:
    """Return path relative to root, or "" when it is outside."""
    prefix = root.rstrip("/") + "/"
    return path.removeprefix(prefix) if path.startswith(prefix) else ""


def alive(event: dict[str, str]) -> bool:
    """Report whether a test started or ended, or all of them passed."""
    return event.get("Action") == "run" or (
        event.get("OutputType") == "frame"
        and event.get("Output", "").lstrip().startswith(("===", "---", "PASS"))
    )


def read(lines: list[str]) -> list[Result]:
    """Collect the event stream into one result per test and package.

    A package whose test binary died gets one more result for that.
    """
    results: dict[tuple[str, str], Result] = {}
    streams: dict[str, list[tuple[Result, str]]] = {}
    for line in lines:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue  # the stream may be cut short
        if not isinstance(event, dict) or "Package" not in event:
            continue

        key = event["Package"], event.get("Test", "")
        result = results.setdefault(key, Result(*key))
        before = len(result.output)
        result.add(event)
        stream = streams.setdefault(result.package, [])
        stream += [(result, text) for text in result.output[before:]]
        if alive(event):
            stream.append((result, ALIVE))

    died = [
        r
        for r in results.values()
        if not r.test and r.action == "fail" and not (r.finished or r.build_failed)
    ]
    return list(results.values()) + [
        crash(r.package, streams.get(r.package, []), list(results.values()))
        for r in died
    ]


def crash(
    package: str, stream: list[tuple[Result, str]], results: list[Result]
) -> Result:
    """Return a result for a test binary that died, and take its output over.

    Go files a crash under whichever test it saw last, which may be one that
    passed, and spreads it over several when tests run in parallel. So this
    looks at the package's output as a whole.
    """
    made = Result(package, action="fail", crashed=True)
    start = crash_start([text for _, text in stream])
    if start is None:
        # os.Exit, log.Fatal or killed. Which test did it is only known when a
        # single one was running, not counting the parents of its subtests.
        running = [r for r in results if r.package == package and r.test]
        running = [r for r in running if not r.action]
        parents = {r.test.rpartition("/")[0] for r in running}
        leaves = [r for r in running if r.test not in parents]
        if len(leaves) == 1:
            made.test, running = leaves[0].test, leaves
        # With none running, TestMain did it, not a test that passed.
        said = [(r, t) for r, t in stream if r in running or not running]
        made.output = [t for r, t in said if r.action != "pass"]
        return made

    carrier, text = stream[start]
    # A test that passed is not the one that crashed.
    made.test = "" if carrier.action == "pass" else carrier.test
    match = CRASH.search(text)
    made.output = [text[match.start() if match else 0 :]]
    made.output += [text for _, text in stream[start + 1 :]]
    for result in {id(r): r for r, _ in stream[start:]}.values():
        result.output = [text for r, text in stream[:start] if r is result]
    return made


def crash_start(texts: list[str]) -> int | None:
    """Return the index of the line that gives the reason for a crash.

    A stack follows it, and after that no test starts or ends, which tells it
    from what a test logged itself. Other threads may still start tests between
    the two. The last such line counts, because the binary died of that one.
    """
    living = max((i for i, text in enumerate(texts) if text == ALIVE), default=-1)
    stacks = [i for i, text in enumerate(texts) if GOROUTINE.match(text)]
    reasons = [i for i, text in enumerate(texts) if CRASH.search(text)]
    reasons = [i for i in reasons if next((s for s in stacks if s > i), -1) > living]
    if not reasons:
        return None
    start = reasons[-1]
    # Go indents a panic that happened during another one, and further lines
    # of a panic's value.
    while start and texts[start].startswith("\t"):
        start -= 1
    return start if start in reasons else reasons[-1]


def failures(results: list[Result], root: str) -> list[Result]:
    """Return what failed, without results that only relay another's failure."""
    crashes = {r.package: r for r in results if r.crashed}
    # A test that was cut short counts only if it had already failed.
    tests = [r for r in results if r.test and (r.action == "fail" or not r.action)]
    tests = [r for r in tests if not r.crashed and (r.action or r.errors)]

    def silent(result: Result) -> bool:
        return not result.errors and not result.frame(root)[0]

    def relays(result: Result) -> bool:
        if not silent(result):
            return False
        if any(
            r.package == result.package and r.test.startswith(result.test + "/")
            for r in tests
        ):
            return True
        # A panic fails its test and the parents, which have nothing to add.
        crashed = crashes.get(result.package)
        return bool(crashed and crashed.test) and (
            result.test == crashed.test
            or (
                not result.output
                and (
                    result.test.startswith(crashed.test + "/")
                    or crashed.test.startswith(result.test + "/")
                )
            )
        )

    # Failed without a failing test. Build and vet errors are left to the
    # problem matcher that setup-go registers.
    reported = {r.package for r in tests} | set(crashes)
    packages = [
        r
        for r in results
        if not r.test
        and not r.crashed
        and r.action == "fail"
        and not r.build_failed
        and r.package not in reported
    ]
    crashed = list(crashes.values())
    return crashed + [r for r in tests if not relays(r)] + packages


def escape(text: str) -> str:
    """Escape a workflow command's message."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def escape_property(text: str) -> str:
    """Escape a workflow command's property value."""
    return escape(text).replace(":", "%3A").replace(",", "%2C")


def annotations(failed: list[Result], root: str) -> list[str]:
    """Return the workflow commands, the most useful ones first."""
    # Crashes come first even without a location: they are few, and they can be
    # why other tests did not run.
    crashes = [n for r in failed if r.crashed for n in r.notes(root)]
    notes = [n for r in failed if not r.crashed for n in r.notes(root)]
    notes = crashes + sorted(notes, key=lambda note: not note.file)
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
    if not any(r.action for r in results):
        parts.append("No test finished; see the job log.")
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
