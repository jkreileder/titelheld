#!/usr/bin/env python3
"""Run test-report.py, as go.yaml does, over `go test -json -fullpath` events."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "test-report.py"
ROOT = "/work/repo"
PKG = "example.com/repo/internal/deep"


def event(action: str, test: str = "", output: str = "", kind: str = "") -> dict:
    """Build one event, leaving out empty fields as Go does."""
    fields = {"Test": test, "Output": output, "OutputType": kind}
    return {"Action": action, "Package": PKG} | {k: v for k, v in fields.items() if v}


def failing(test: str, *messages: str) -> list[dict]:
    """Build the events of a test that failed with t.Error messages."""
    return [
        event("run", test),
        *(event("output", test, m, "error") for m in messages),
        event("output", test, f"--- FAIL: {test} (0.00s)\n", "frame"),
        event("fail", test),
    ]


def died() -> dict:
    """End a package whose binary died: without the closing FAIL line."""
    return event("fail")


def crashing(test: str, *lines: str) -> list[dict]:
    """Build the output of a crash, with the stack that follows it."""
    texts = ["panic: boom\n", "\n", "goroutine 7 [running]:\n", *lines]
    return [event("output", test, text) for text in texts]


def report(*events: dict, raw: str = "") -> tuple[list[str], str]:
    """Return the script's output lines and the summary it wrote.

    A failed test fails its package, so the events that end a package in an
    orderly way are added, unless the caller ends it with died().
    """
    if any(e["Action"] == "fail" for e in events) and "Test" in events[-1]:
        events += (event("output", output="FAIL\n", kind="frame"), event("fail"))
    with tempfile.TemporaryDirectory() as directory:
        source, target = Path(directory, "events"), Path(directory, "summary")
        lines = [json.dumps(e, ensure_ascii=False) + "\n" for e in events]
        source.write_text("".join(lines) + raw, encoding="utf-8")
        done = subprocess.run(
            [sys.executable, SCRIPT, source, ROOT],
            check=True,
            capture_output=True,
            text=True,
            env=os.environ | {"GITHUB_STEP_SUMMARY": str(target)},
        )
        # Line feeds only, like the runner.
        return done.stdout.split("\n")[:-1], target.read_text()


class ReportTest(unittest.TestCase):
    """What a failing run looks like to the runner."""

    def test_failure_points_at_its_line(self) -> None:
        lines, text = report(
            *failing("TestA", f"    {ROOT}/internal/deep/a_test.go:16: got 1\n"),
        )
        self.assertEqual(
            lines,
            ["::error file=internal/deep/a_test.go,line=16,title=TestA::got 1"],
        )
        self.assertIn("0 passed, 1 failed, 0 skipped", text)

    def test_bare_file_name_is_not_guessed(self) -> None:
        lines, _ = report(*failing("TestA", "    a_test.go:16: got 1\n"))
        self.assertEqual(lines, ["::error title=TestA::    a_test.go:16: got 1"])

    def test_log_lines_are_not_failures(self) -> None:
        log = event("output", "TestA", f"    {ROOT}/a_test.go:3: only a log\n")
        lines, _ = report(
            log, *failing("TestA", f"    {ROOT}/a_test.go:4: the failure\n")
        )
        self.assertEqual(
            lines, ["::error file=a_test.go,line=4,title=TestA::the failure"]
        )

    def test_passing_run_annotates_nothing(self) -> None:
        lines, text = report(event("pass", "TestA"), event("skip", "TestB"))
        self.assertEqual(lines, [])
        self.assertIn("1 passed, 0 failed, 1 skipped", text)

    def test_multi_line_message_stays_one_command(self) -> None:
        message = f"    {ROOT}/a_test.go:4: 100% wrong\n"
        lines, _ = report(
            event("output", "TestA", message, "error"),
            event("output", "TestA", "::warning::forged\n", "error-continue"),
            event("fail", "TestA"),
        )
        text = "100%25 wrong%0A::warning::forged"
        self.assertEqual(lines, [f"::error file=a_test.go,line=4,title=TestA::{text}"])

    def test_carriage_return_is_escaped(self) -> None:
        lines, _ = report(*failing("TestA", f"    {ROOT}/a_test.go:4: a\rb\n"))
        self.assertTrue(lines[0].endswith("::a%0Db"))

    def test_title_and_summary_are_escaped(self) -> None:
        name = "TestA/x,file=y::z</code>"
        lines, text = report(*failing(name, f"    {ROOT}/a_test.go:4: </pre><b>\n"))
        self.assertIn("title=TestA/x%2Cfile=y%3A%3Az</code>::", lines[0])
        self.assertIn("&lt;/pre&gt;&lt;b&gt;", text)
        self.assertNotIn("</pre><b>", text)
        self.assertNotIn("z</code></code>", text)

    def test_parent_of_failing_subtest_is_left_out(self) -> None:
        lines, _ = report(
            *failing("TestA/sub", f"    {ROOT}/a_test.go:4: bad\n"), *failing("TestA")
        )
        self.assertEqual(len(lines), 1)
        self.assertIn("title=TestA/sub::bad", lines[0])

    def test_panic_uses_first_frame_in_the_repository(self) -> None:
        lines, _ = report(
            event("run", "TestA"),
            event("run", "TestBystander"),
            *crashing(
                "TestA",
                "\t/usr/go/src/testing/testing.go:9 +0x1f\n",
                "example.com/repo.TestA(0x1)\n",
                f"\t{ROOT}/a.go:7 +0x2e\n",
                f"\t{ROOT}/b.go:8 +0x2e\n",
            ),
            died(),
        )
        self.assertEqual(len(lines), 1)
        self.assertTrue(
            lines[0].startswith("::error file=a.go,line=7,title=TestA::panic: boom")
        )

    def test_frame_of_an_inlined_function_counts(self) -> None:
        lines, _ = report(
            *crashing("TestA", f"\t{ROOT}/a.go:6\n", f"\t{ROOT}/a_test.go:4 +0x24\n"),
            died(),
        )
        self.assertIn("file=a.go,line=6,", lines[0])

    def test_package_failure_without_a_test(self) -> None:
        lines, _ = report(event("output", output="setup broke\n"), event("fail"))
        self.assertEqual(lines, [f"::error title={PKG}::setup broke"])

    def test_build_failure_is_only_counted(self) -> None:
        lines, text = report(event("fail") | {"FailedBuild": PKG})
        self.assertEqual(lines, [])
        self.assertIn("1 packages failed to build", text)

    def test_overflow_is_announced(self) -> None:
        events = [
            e
            for n in range(12)
            for e in failing(f"Test{n}", f"    {ROOT}/a_test.go:{n + 1}: bad\n")
        ]
        lines, text = report(*events)
        self.assertEqual(len(lines), 10)
        self.assertIn("3 more", lines[-1])
        self.assertIn("Test11", text)

    def test_parent_with_its_own_message_is_kept(self) -> None:
        lines, _ = report(
            *failing("TestA/sub", f"    {ROOT}/a_test.go:4: bad\n"),
            *failing("TestA", f"    {ROOT}/a_test.go:9: also\n"),
        )
        self.assertEqual(len(lines), 2)

    def test_crash_filed_under_a_passed_test_is_reported(self) -> None:
        lines, text = report(
            *failing("TestB", f"    {ROOT}/a_test.go:4: bad\n"),
            *crashing("TestGood", f"\t{ROOT}/a.go:7 +0x2e\n"),
            event("pass", "TestGood"),
            died(),
        )
        self.assertEqual(len(lines), 2)
        title = PKG.replace(":", "%3A")
        self.assertTrue(
            lines[0].startswith(f"::error file=a.go,line=7,title={title}::panic: boom")
        )
        self.assertIn("panic: boom", text)

    def test_line_that_looks_like_a_crash_hides_nothing(self) -> None:
        # Even with a stack: the binary ended by itself.
        lines, text = report(
            *crashing("TestA"),
            event("pass", "TestA"),
            *failing("TestB", f"    {ROOT}/a_test.go:4: bad\n"),
        )
        self.assertEqual(lines, ["::error file=a_test.go,line=4,title=TestB::bad"])
        self.assertIn("1 passed, 1 failed", text)

    def test_crash_after_a_look_alike_is_reported(self) -> None:
        # One before the crash, and one in the stacks that follow it.
        lines, _ = report(
            event("output", "TestA", "panic: recovered, as expected\n"),
            event("pass", "TestA"),
            *crashing("TestB"),
            event("output", "TestB", "panic: not the reason\n"),
            died(),
        )
        self.assertTrue(lines[0].startswith("::error title=TestB::panic: boom"))

    def test_nested_panic_starts_at_the_first_reason(self) -> None:
        nested, *stack = crashing("TestA")
        nested["Output"] = "\t" + nested["Output"]
        first = event("output", "TestA", "panic: first [recovered]\n")
        lines, _ = report(first, nested, *stack, died())
        self.assertTrue(lines[0].startswith("::error title=TestA::panic: first"))

    def test_crash_survives_what_other_threads_still_print(self) -> None:
        reason, *stack = crashing(
            "TestA", "example.com/repo.TestA(0x1)\n", f"\t{ROOT}/a.go:7 +0x2e\n"
        )
        for name, late in {
            "a test starts": [event("run", "TestB")],
            "a test fails": [event("output", "TestB", "late\n", "error")],
        }.items():
            with self.subTest(name):
                moved = [e | {"Test": "TestB"} for e in stack]
                lines, _ = report(event("run", "TestA"), reason, *late, *moved, died())
                self.assertIn("panic: boom", lines[0])
                self.assertIn("file=a.go,line=7,title=TestA::", lines[0])

    def test_crash_after_an_unfinished_line_is_found(self) -> None:
        reason, *stack = crashing("TestA")
        reason["Output"] = "progress..." + reason["Output"]
        lines, _ = report(reason, *stack, event("pass", "TestA"), died())
        title = PKG.replace(":", "%3A")
        self.assertTrue(lines[0].startswith(f"::error title={title}::panic: boom"))

    def test_crash_does_not_hide_a_silent_failure(self) -> None:
        lines, text = report(
            event("output", "TestQuiet", "why it failed\n"),
            event("fail", "TestQuiet"),
            *crashing("TestB"),
            died(),
        )
        self.assertIn("::error title=TestQuiet::why it failed", lines)
        self.assertIn("2 failed", text)

    def test_subtest_that_failed_before_the_crash_is_kept(self) -> None:
        lines, _ = report(
            event("output", "TestA/sub", "why it failed\n"),
            event("fail", "TestA/sub"),
            *crashing("TestA"),
            died(),
        )
        self.assertEqual(lines[1:], ["::error title=TestA/sub::why it failed"])

    def test_exit_shows_what_the_running_test_said(self) -> None:
        lines, _ = report(
            *failing("TestA", f"    {ROOT}/a_test.go:4: bad\n"),
            event("run", "TestB"),
            event("output", "TestB", "fatal reason\n"),
            died(),
        )
        self.assertEqual(
            lines,
            [
                "::error title=TestB::fatal reason",
                "::error file=a_test.go,line=4,title=TestA::bad",
            ],
        )

    def test_exit_among_parallel_tests_blames_none(self) -> None:
        lines, _ = report(
            event("run", "TestA"),
            event("run", "TestB"),
            event("output", "TestA", "fatal reason\n"),
            event("output", "TestB", "working\n"),
            died(),
        )
        title = PKG.replace(":", "%3A")
        self.assertEqual(lines, [f"::error title={title}::fatal reason%0Aworking"])

    def test_exit_in_a_subtest_does_not_count_its_parent(self) -> None:
        lines, _ = report(
            event("run", "TestA"),
            event("run", "TestA/sub"),
            event("output", "TestA/sub", "fatal reason\n"),
            died(),
        )
        self.assertEqual(lines, ["::error title=TestA/sub::fatal reason"])

    def test_logged_stack_is_not_the_reason_for_a_later_exit(self) -> None:
        signs_of_life = {
            "a test starts": event("run", "TestB"),
            "a test ends": event("output", "TestA", "--- PASS: TestA\n", "frame"),
            "all passed": event("output", output="PASS\n", kind="frame"),
        }
        for name, sign in signs_of_life.items():
            with self.subTest(name):
                lines, _ = report(
                    *crashing("TestA", f"\t{ROOT}/a.go:7 +0x2e\n"),
                    event("pass", "TestA"),
                    sign,
                    event("output", "TestB", "fatal reason\n"),
                    died(),
                )
                self.assertNotIn("file=", lines[0])
                self.assertTrue(lines[0].endswith("fatal reason"))

    def test_exit_of_test_main_is_not_blamed_on_a_passed_test(self) -> None:
        lines, _ = report(
            *crashing("TestA", f"\t{ROOT}/a.go:7 +0x2e\n"),
            event("pass", "TestA"),
            event("output", output="PASS\n", kind="frame"),
            event("output", output="leaked goroutine\n"),
            died(),
        )
        self.assertEqual(lines, [f"::error title={PKG}::leaked goroutine"])

    def test_crash_in_test_main_after_the_tests_is_reported(self) -> None:
        lines, _ = report(
            *failing("TestA", f"    {ROOT}/a_test.go:4: bad\n"),
            event("output", output="FAIL\n", kind="frame"),
            event("output", output="panic: teardown\n"),
            event("output", output="goroutine 1 [running]:\n"),
            died(),
        )
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith(f"::error title={PKG}::panic: teardown"))
        self.assertIn("title=TestA::bad", lines[1])

    def test_last_words_filed_under_a_passed_test_are_kept(self) -> None:
        lines, _ = report(
            event("run", "TestA"),
            event("run", "TestB"),
            event("output", "TestB", "chatter\n"),
            event("output", "TestB", "--- PASS: TestB\n", "frame"),
            event("output", "TestB", "fatal reason\n"),
            event("pass", "TestB"),
            died(),
        )
        self.assertEqual(lines, ["::error title=TestA::fatal reason"])

    def test_crash_in_a_stream_cut_short_is_reported(self) -> None:
        lines, _ = report(event("start"), event("run", "TestA"), *crashing("TestA"))
        self.assertTrue(lines[0].startswith("::error title=TestA::panic: boom"))
        lines, _ = report(event("start"), event("run", "TestA"))
        self.assertEqual(lines, [])

    def test_crash_names_the_test_that_failed_with_it(self) -> None:
        lines, _ = report(
            event("run", "TestA"),
            event("output", "TestA", "chatter\n"),
            event("output", "TestA", "--- FAIL: TestA\n", "frame"),
            *crashing("TestA"),
            event("fail", "TestA"),
            died(),
        )
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("::error title=TestA::panic: boom"))

    def test_logged_stacks_do_not_add_up_to_a_crash(self) -> None:
        lines, _ = report(
            *crashing("TestA"),
            event("pass", "TestA"),
            event("run", "TestB"),
            event("output", "TestB", "goroutine 9 [running]:\n"),
            event("output", "TestB", "fatal reason\n"),
            died(),
        )
        self.assertTrue(lines[0].startswith("::error title=TestB::goroutine 9"))

    def test_crash_names_a_test_only_if_certain(self) -> None:
        running = [event("run", "TestA"), event("run", "TestB")]
        subtests = [event("run", f"TestB/{n}") for n in (1, 2)]
        in_a = "created by example.com/repo.TestA in goroutine 9\n"
        in_b = "example.com/repo.TestB.func1()\n"
        cases = {
            "the stack names another test": (running, "TestB", [in_a], PKG),
            "the stack names the carrier": (running, "TestB", [in_b], "TestB"),
            "the stack names none": (running, "TestB", [], PKG),
            "only a later stack names it": (running, "TestB", ["\n", in_b], PKG),
            "one of several subtests": (subtests, "TestB/1", [in_b], "TestB"),
            "the only subtest": (
                running[:1] + subtests[:1],
                "TestB/1",
                [in_b],
                "TestB/1",
            ),
            "a subtest failed, its sibling still runs": (
                [running[1], *subtests, event("fail", "TestB/1")],
                "TestB",
                [in_b],
                "TestB",
            ),
            "a subtest failed, the stack names none": (
                [running[1], *subtests, event("fail", "TestB/1")],
                "TestB",
                [],
                PKG,
            ),
            "TestMain is no test": (
                running[:1],
                "TestA",
                ["example.com/repo.TestMain()\n"],
                "TestA",
            ),
        }
        for name, (before, carrier, stack, title) in cases.items():
            with self.subTest(name):
                lines, _ = report(*before, *crashing(carrier, *stack), died())
                self.assertEqual(len(lines), 1)
                self.assertTrue(lines[0].startswith(f"::error title={title}::panic"))

    def test_runtime_dump_is_located_and_keeps_its_reason(self) -> None:
        for reason in ("fatal error: stack overflow", "SIGQUIT: quit"):
            with self.subTest(reason):
                lines, _ = report(
                    event("output", "TestA", f"{reason}\n"),
                    event("output", "TestA", "goroutine 7 gp=0x1 m=0 [running]:\n"),
                    event("output", "TestA", f"\t{ROOT}/a.go:7 +0x2e fp=0x1 pc=0x2\n"),
                    event("output", "TestA", "x\n" * 9000),
                    died(),
                )
                self.assertTrue(
                    lines[0].startswith(
                        f"::error file=a.go,line=7,title=TestA::{reason}"
                    )
                )

    def test_run_without_any_test_says_so(self) -> None:
        _, text = report(raw="")
        self.assertIn("No test finished", text)
        _, text = report(event("pass", "TestA"))
        self.assertNotIn("No test finished", text)

    def test_crash_comes_before_other_failures(self) -> None:
        many = [
            e
            for n in range(20)
            for e in failing(f"Test{n}", f"    {ROOT}/a_test.go:{n}: bad\n")
        ]
        lines, _ = report(*many, *crashing("TestZ"), died())
        self.assertIn("panic: boom", lines[0])

    def test_panicking_subtest_is_reported_once(self) -> None:
        lines, _ = report(
            *crashing("TestA", f"\t{ROOT}/a.go:7 +0x2e\n"),
            event("fail", "TestA/sub"),
            event("fail", "TestA"),
            died(),
        )
        self.assertEqual(len(lines), 1)

    def test_crash_is_not_located_at_test_main(self) -> None:
        lines, _ = report(
            *crashing(
                "TestA",
                "example.com/repo.TestMain(0x1)\n",
                f"\t{ROOT}/main_test.go:3 +0x2e\n",
                "example.com/repo.TestA(0x1)\n",
                f"\t{ROOT}/a_test.go:8 +0x2e\n",
            ),
            died(),
        )
        self.assertIn("file=a_test.go,line=8", lines[0])

    def test_noise_does_not_hide_the_failure(self) -> None:
        noise = [event("output", "TestA", f"noise {n}\n") for n in range(900)]
        _, text = report(
            *noise,
            *failing("TestA", f"    {ROOT}/a_test.go:4: the failure\n"),
            event("output", "TestA", "after\n" * 900),
        )
        self.assertIn("the failure", text)
        lines, text = report(
            *noise, *crashing("TestA"), event("output", "TestA", "x\n" * 9000), died()
        )
        self.assertTrue(lines[0].startswith("::error title=TestA::panic: boom"))
        self.assertIn("panic: boom", text)

    def test_next_line_character_does_not_split_an_event(self) -> None:
        lines, _ = report(*failing("TestA", f"    {ROOT}/a_test.go:4: a\x85b\n"))
        self.assertEqual(lines, ["::error file=a_test.go,line=4,title=TestA::a\x85b"])

    def test_truncated_stream_is_still_reported(self) -> None:
        events = failing("TestA", f"    {ROOT}/a_test.go:4: bad\n")
        lines, _ = report(*events, raw='{"Action":"out')
        self.assertEqual(len(lines), 1)

    def test_missing_events_are_not_an_error(self) -> None:
        done = subprocess.run(
            [sys.executable, SCRIPT, "/nonexistent", ROOT],
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertIn("did not start", done.stdout)

    def test_located_failures_come_first(self) -> None:
        lines, _ = report(
            *failing("TestA", "no location\n"),
            *failing("TestB", f"    {ROOT}/a_test.go:4: bad\n"),
        )
        self.assertIn("title=TestB", lines[0])

    def test_sizes_are_limited(self) -> None:
        message = f"    {ROOT}/a_test.go:4: " + '"' * 9000 + "\n"
        events = [e for n in range(300) for e in failing(f"Test{n}", message)]
        lines, text = report(*events)
        self.assertLess(len(lines[0]), 5000)
        self.assertLess(len(text.encode()), 1024 * 1024)
        self.assertIn("more; see the job log", text)


if __name__ == "__main__":
    unittest.main()
