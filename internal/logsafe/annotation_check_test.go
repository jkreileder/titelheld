package logsafe_test

import "testing"

// TestAnnotationCheck fails on purpose; this branch is never merged.
func TestAnnotationCheck(t *testing.T) {
	t.Log("a log line, which must not be annotated")
	t.Errorf("deliberate failure\nwith a second line: 100%%, ::warning::not a command")
}
