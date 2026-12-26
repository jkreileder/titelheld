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


def report(*events: dict, raw: str = "") -> tuple[list[str], str]:
    """Return the script's output lines and the summary it wrote.

    A failed test fails its package, so that event is added when missing.
    """
    if any(e["Action"] == "fail" for e in events) and "Test" in events[-1]:
        events += (event("fail"),)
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
            event("fail"),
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
            event("fail"),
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
            event("output", "TestA", "panic: boom\n"),
            event("output", "TestA", "\t/usr/go/src/testing/testing.go:9 +0x1f\n"),
            event("output", "TestA", f"\t{ROOT}/a.go:7 +0x2e\n"),
            event("run", "TestBystander"),
            event("fail"),
        )
        self.assertEqual(len(lines), 1)
        self.assertTrue(
            lines[0].startswith("::error file=a.go,line=7,title=TestA::panic: boom")
        )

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
            event("output", "TestGood", "panic: boom\n"),
            event("output", "TestGood", f"\t{ROOT}/a.go:7 +0x2e\n"),
            event("pass", "TestGood"),
            event("fail"),
        )
        self.assertEqual(len(lines), 2)
        title = PKG.replace(":", "%3A")
        self.assertTrue(
            lines[1].startswith(f"::error file=a.go,line=7,title={title}::panic: boom")
        )
        self.assertIn("panic: boom", text)

    def test_line_that_looks_like_a_crash_hides_nothing(self) -> None:
        lines, text = report(
            event("output", "TestA", "panic: recovered, as expected\n"),
            event("output", "TestA", "--- PASS: TestA (0.00s)\n", "frame"),
            event("pass", "TestA"),
            *failing("TestB", f"    {ROOT}/a_test.go:4: bad\n"),
        )
        self.assertEqual(lines, ["::error file=a_test.go,line=4,title=TestB::bad"])
        self.assertIn("1 passed, 1 failed", text)

    def test_crash_after_a_look_alike_is_reported(self) -> None:
        # Each sign of life must tell the two apart by itself.
        signs_of_life = {
            "a test starts": event("run", "TestB"),
            "a test ends": event("output", "TestA", "--- PASS: TestA\n", "frame"),
            "a test fails": event("output", "TestB", "bad\n", "error"),
        }
        for name, sign in signs_of_life.items():
            with self.subTest(name):
                lines, _ = report(
                    event("output", "TestA", "panic: recovered, as expected\n"),
                    sign,
                    event("output", "TestB", "panic: boom\n"),
                    event("fail", "TestB"),
                )
                self.assertEqual(lines[-1], "::error title=TestB::panic: boom")

    def test_panicking_subtest_is_reported_once(self) -> None:
        lines, _ = report(
            event("output", "TestA", "panic: boom\n"),
            event("output", "TestA", f"\t{ROOT}/a.go:7 +0x2e\n"),
            event("fail", "TestA/sub"),
            event("fail", "TestA"),
        )
        self.assertEqual(len(lines), 1)

    def test_crash_is_not_located_at_test_main(self) -> None:
        lines, _ = report(
            event("output", "TestA", "panic: test timed out after 1s\n"),
            event("output", "TestA", "example.com/repo.TestMain(0x1)\n"),
            event("output", "TestA", f"\t{ROOT}/main_test.go:3 +0x2e\n"),
            event("output", "TestA", "example.com/repo.TestA(0x1)\n"),
            event("output", "TestA", f"\t{ROOT}/a_test.go:8 +0x2e\n"),
            event("fail"),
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
            *noise, event("output", "TestA", "panic: boom\n"), event("fail", "TestA")
        )
        self.assertEqual(lines, ["::error title=TestA::panic: boom"])
        self.assertIn("panic: boom", text)

    def test_next_line_character_does_not_split_an_event(self) -> None:
        lines, _ = report(*failing("TestA", f"    {ROOT}/a_test.go:4: a\x85b\n"))
        self.assertEqual(lines, ["::error file=a_test.go,line=4,title=TestA::a\x85b"])

    def test_truncated_stream_is_still_reported(self) -> None:
        events = failing("TestA", f"    {ROOT}/a_test.go:4: bad\n")
        lines, _ = report(*events, event("fail"), raw='{"Action":"out')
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
