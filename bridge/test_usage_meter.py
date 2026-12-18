"""Unit tests for the incremental Magpie usage-meter reader."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import usage_meter

TZ8 = timezone(timedelta(hours=8))


def record(**overrides: object) -> str:
    """Build one complete JSONL record (with trailing newline)."""
    data: dict[str, object] = {
        "t": "2026-12-13T10:00:00+08:00",
        "agent": "claude",
        "provider": "workbuddy",
        "model": "deepseek-v4.1-flash",
        "in": 10,
        "out": 5,
        "cache_read": 2,
        "cache_write": 1,
        "credits": 0.25,
        "status": 200,
    }
    data.update(overrides)
    return json.dumps(data, ensure_ascii=False) + "\n"


class UsageMeterTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "usage.jsonl"

    def append(self, text: str) -> None:
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(text)

    def start(self) -> usage_meter.UsageSnapshot:
        """Create the log if needed and capture its current end."""
        self.path.touch(exist_ok=True)
        return usage_meter.snapshot(self.path)

    def test_aggregates_two_lines(self) -> None:
        cursor = self.start()
        self.append(record())
        self.append(
            record(
                t="2026-12-13T11:00:00+08:00",
                agent="dsh",
                model="glm-5.3-flash",
                **{"in": 20},
                out=7,
                cache_read=0,
                cache_write=3,
                credits=0.5,
            )
        )

        usage = usage_meter.collect(cursor)

        self.assertEqual(usage["requests"], 2)
        self.assertEqual(usage["errors"], 0)
        self.assertEqual(usage["input_tokens"], 30)
        self.assertEqual(usage["output_tokens"], 12)
        self.assertEqual(usage["cache_read"], 2)
        self.assertEqual(usage["cache_write"], 4)
        self.assertAlmostEqual(usage["credits"], 0.75)
        self.assertEqual(
            usage["by_model"]["deepseek-v4.1-flash"],
            {"requests": 1, "credits": 0.25},
        )
        self.assertEqual(
            usage["by_model"]["glm-5.3-flash"],
            {"requests": 1, "credits": 0.5},
        )
        self.assertEqual(usage["first_at"], "2026-12-13T10:00:00+08:00")
        self.assertEqual(usage["last_at"], "2026-12-13T11:00:00+08:00")
        self.assertEqual(usage["next_offset"], self.path.stat().st_size)
        self.assertEqual(usage["invalid_lines"], 0)
        self.assertFalse(usage["rotated"])

    def test_agent_filter_is_client_level(self) -> None:
        cursor = self.start()
        self.append(record(agent="claude", credits=1.0))
        self.append(record(agent="dsh", credits=2.0))
        self.append(record(agent="codex", credits=4.0))

        usage = usage_meter.collect(cursor, agents={"dsh"})

        self.assertEqual(usage["requests"], 1)
        self.assertAlmostEqual(usage["credits"], 2.0)
        self.assertEqual(list(usage["by_model"]), ["deepseek-v4.1-flash"])
        self.assertEqual(usage["first_at"], "2026-12-13T10:00:00+08:00")

        none = usage_meter.collect(cursor, agents=set())
        self.assertEqual(none["requests"], 0)
        self.assertEqual(none["next_offset"], self.path.stat().st_size)

    def test_time_window_is_inclusive_and_offset_aware(self) -> None:
        cursor = self.start()
        self.append(record(t="2026-12-13T09:59:59+08:00", credits=1.0))
        self.append(record(t="2026-12-13T10:00:00+08:00", credits=2.0))
        self.append(record(t="2026-12-13T10:00:01+08:00", credits=4.0))

        usage = usage_meter.collect(
            cursor,
            since="2026-12-13T10:00:00+08:00",
            until=datetime(2026, 12, 13, 10, 0, 1, tzinfo=TZ8),
        )
        self.assertEqual(usage["requests"], 2)
        self.assertAlmostEqual(usage["credits"], 6.0)

        zulu = usage_meter.collect(cursor, since="2026-12-13T02:00:01Z")
        self.assertEqual(zulu["requests"], 1)
        self.assertAlmostEqual(zulu["credits"], 4.0)

        with self.assertRaises(ValueError):
            usage_meter.collect(cursor, since="not-a-timestamp")
        with self.assertRaises(ValueError):
            usage_meter.collect(
                cursor,
                since="2026-12-13T12:00:00+08:00",
                until="2026-12-13T11:00:00+08:00",
            )

    def test_error_status_count(self) -> None:
        cursor = self.start()
        for status in (200, 302, 499, 502, "503", None):
            self.append(record(status=status))

        usage = usage_meter.collect(cursor)

        self.assertEqual(usage["requests"], 6)
        self.assertEqual(usage["errors"], 3)

    def test_partial_line_is_not_consumed_until_complete(self) -> None:
        self.path.touch()
        initial = usage_meter.snapshot(self.path)  # offset 0
        cursor = initial

        first = record(credits=0.1)
        self.append(first)
        partial = record(
            t="2026-12-13T11:00:00+08:00", agent="dsh", credits=0.2
        )
        self.append(partial[:-1])  # drop the newline

        first_pass = usage_meter.collect(cursor)
        self.assertEqual(first_pass["requests"], 1)
        self.assertAlmostEqual(first_pass["credits"], 0.1)
        self.assertEqual(first_pass["next_offset"], len(first.encode("utf-8")))
        self.assertEqual(first_pass["invalid_lines"], 0)

        self.append("\n")
        cursor = cursor.advance(first_pass["next_offset"])
        second_pass = usage_meter.collect(cursor)

        self.assertEqual(second_pass["requests"], 1)
        self.assertAlmostEqual(second_pass["credits"], 0.2)
        self.assertEqual(second_pass["next_offset"], self.path.stat().st_size)

        # Reading from the beginning now sees both completed lines.
        whole = usage_meter.collect(initial)
        self.assertEqual(whole["requests"], 2)
        self.assertAlmostEqual(whole["credits"], 0.3)

    def test_truncation_restarts_at_zero(self) -> None:
        self.append(record(credits=1.0))
        self.append(record(t="2026-12-13T11:00:00+08:00", credits=2.0))
        cursor = usage_meter.snapshot(self.path)

        replacement = record(t="2026-12-13T12:00:00+08:00", credits=4.0)
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write(replacement)

        usage = usage_meter.collect(cursor)

        self.assertTrue(usage["rotated"])
        self.assertEqual(usage["requests"], 1)
        self.assertAlmostEqual(usage["credits"], 4.0)
        self.assertEqual(usage["next_offset"], self.path.stat().st_size)

    def test_replaced_file_with_same_size_is_detected_by_inode(self) -> None:
        self.append(record(credits=1.0))
        cursor = usage_meter.snapshot(self.path)
        original_size = self.path.stat().st_size

        replacement = Path(self._tmp.name) / "replacement.jsonl"
        replacement.write_text(
            record(t="2026-12-13T12:00:00+08:00", credits=8.0),
            encoding="utf-8",
        )
        self.assertEqual(replacement.stat().st_size, original_size)
        os.replace(replacement, self.path)

        usage = usage_meter.collect(cursor)

        self.assertTrue(usage["rotated"])
        self.assertEqual(usage["requests"], 1)
        self.assertAlmostEqual(usage["credits"], 8.0)

    def test_advanced_cursor_does_not_replay_rotation(self) -> None:
        self.append(record(credits=1.0))
        cursor = usage_meter.snapshot(self.path)

        replacement = Path(self._tmp.name) / "rotated.jsonl"
        replacement.write_text(
            record(t="2026-12-13T12:00:00+08:00", credits=8.0),
            encoding="utf-8",
        )
        os.replace(replacement, self.path)

        first = usage_meter.collect(cursor)
        self.assertTrue(first["rotated"])
        self.assertAlmostEqual(first["credits"], 8.0)

        cursor = cursor.advance(first["next_offset"])
        second = usage_meter.collect(cursor)
        self.assertFalse(second["rotated"])
        self.assertEqual(second["requests"], 0)
        self.assertAlmostEqual(second["credits"], 0.0)

        self.append(record(t="2026-12-13T13:00:00+08:00", credits=2.0))
        third = usage_meter.collect(cursor)
        self.assertEqual(third["requests"], 1)
        self.assertAlmostEqual(third["credits"], 2.0)

    def test_invalid_json_lines_are_skipped(self) -> None:
        cursor = self.start()
        self.append(record(credits=0.5))
        self.append("this is not json\n")
        self.append('{"t": "2026-12-13T10:00:00+08:00"\n')  # complete, broken
        self.append("\n")
        self.append(record(t="2026-12-13T11:00:00+08:00", credits=0.25))

        usage = usage_meter.collect(cursor)

        self.assertEqual(usage["requests"], 2)
        self.assertAlmostEqual(usage["credits"], 0.75)
        self.assertEqual(usage["scanned_lines"], 4)
        self.assertEqual(usage["invalid_lines"], 2)
        self.assertEqual(usage["next_offset"], self.path.stat().st_size)

    def test_missing_file_yields_empty_result(self) -> None:
        missing = Path(self._tmp.name) / "does-not-exist.jsonl"
        cursor = usage_meter.snapshot(missing)

        self.assertEqual(cursor.offset, 0)
        usage = usage_meter.collect(cursor)

        self.assertEqual(usage["requests"], 0)
        self.assertEqual(usage["credits"], 0.0)
        self.assertEqual(usage["next_offset"], 0)
        self.assertFalse(usage["rotated"])
        self.assertIsNone(usage["inode"])
        self.assertIsNone(usage["mtime_ns"])
        self.assertIsNone(usage["size"])

    def test_collect_reports_file_identity(self) -> None:
        cursor = self.start()
        self.append(record())
        usage = usage_meter.collect(cursor)

        stat = self.path.stat()
        self.assertEqual(usage["inode"], stat.st_ino)
        self.assertEqual(usage["mtime_ns"], stat.st_mtime_ns)
        self.assertEqual(usage["size"], stat.st_size)

    def test_advance_carries_identity_only_when_given(self) -> None:
        cursor = self.start()
        moved = cursor.advance(10, size=10, mtime_ns=123, inode=456)
        self.assertEqual(moved.offset, 10)
        self.assertEqual(moved.size, 10)
        self.assertEqual(moved.mtime_ns, 123)
        self.assertEqual(moved.inode, 456)

        # Legacy callers get the old "clear identity" semantics.
        cleared = cursor.advance(5)
        self.assertEqual(cleared.offset, 5)
        self.assertIsNone(cleared.mtime_ns)
        self.assertIsNone(cleared.inode)


class UsageTrackerTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "usage.jsonl"
        self.path.touch()
        self.tracker = usage_meter.UsageTracker(
            usage_meter.snapshot(self.path)
        )

    def append(self, text: str) -> None:
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(text)

    def test_incremental_batches_are_cumulative(self) -> None:
        self.append(record(credits=0.25))
        first = self.tracker.poll()
        self.assertEqual(first["requests"], 1)
        self.assertAlmostEqual(first["credits"], 0.25)
        self.assertEqual(first["input_tokens"], 10)
        self.assertEqual(first["output_tokens"], 5)

        self.append(
            record(
                t="2026-12-13T11:00:00+08:00",
                **{"in": 20},
                out=7,
                cache_read=0,
                cache_write=3,
                credits=0.5,
            )
        )
        self.append(
            record(
                t="2026-12-13T12:00:00+08:00",
                agent="dsh",
                credits=0.75,
            )
        )
        second = self.tracker.poll()

        self.assertEqual(second["requests"], 3)
        self.assertEqual(second["errors"], 0)
        self.assertEqual(second["input_tokens"], 40)
        self.assertEqual(second["output_tokens"], 17)
        self.assertEqual(second["cache_read"], 4)
        self.assertEqual(second["cache_write"], 5)
        self.assertAlmostEqual(second["credits"], 1.5)
        self.assertEqual(second["first_at"], "2026-12-13T10:00:00+08:00")
        self.assertEqual(second["last_at"], "2026-12-13T12:00:00+08:00")
        self.assertEqual(second["next_offset"], self.path.stat().st_size)

        # poll returns a snapshot copy, not the internal state.
        second["requests"] = 999
        self.assertEqual(self.tracker.poll()["requests"], 3)

    def test_partial_trailing_line_waits_for_newline(self) -> None:
        self.append(record(credits=0.1))
        self.append(record(credits=0.2)[:-1])  # drop the newline

        first = self.tracker.poll()
        self.assertEqual(first["requests"], 1)
        self.assertAlmostEqual(first["credits"], 0.1)

        self.append("\n")
        second = self.tracker.poll()
        self.assertEqual(second["requests"], 2)
        self.assertAlmostEqual(second["credits"], 0.3)

    def test_rotation_restarts_and_still_accumulates(self) -> None:
        self.append(record(credits=1.0))
        first = self.tracker.poll()
        self.assertFalse(first["rotated"])
        self.assertAlmostEqual(first["credits"], 1.0)

        # The replacement is shorter than the consumed offset, so truncation
        # alone detects it even if the inode had changed.
        replacement = (
            json.dumps(
                {
                    "t": "2026-12-13T13:00:00+08:00",
                    "agent": "claude",
                    "credits": 4.0,
                }
            )
            + "\n"
        )
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write(replacement)

        second = self.tracker.poll()
        self.assertTrue(second["rotated"])
        self.assertEqual(second["requests"], 2)
        self.assertAlmostEqual(second["credits"], 5.0)

        third = self.tracker.poll()
        self.assertEqual(third["requests"], 2)
        self.assertAlmostEqual(third["credits"], 5.0)

    def test_rotation_to_longer_file_is_detected(self) -> None:
        self.append(record(credits=1.0))
        self.append(record(t="2026-12-13T11:00:00+08:00", credits=2.0))
        first = self.tracker.poll()
        self.assertFalse(first["rotated"])
        self.assertAlmostEqual(first["credits"], 3.0)

        replacement_text = "".join(
            record(t=f"2026-12-13T1{index}:00:00+08:00", credits=1.0)
            for index in (0, 1, 2)
        )
        replacement = Path(self._tmp.name) / "longer.jsonl"
        replacement.write_text(replacement_text, encoding="utf-8")
        # The replacement is longer than the old cursor offset: only the
        # retained inode identifies it as a rotation, not size truncation.
        self.assertGreater(
            replacement.stat().st_size, first["next_offset"]
        )
        os.replace(replacement, self.path)

        second = self.tracker.poll()
        self.assertTrue(second["rotated"])
        # Two already-counted records plus the three new lines.
        self.assertEqual(second["requests"], 5)
        self.assertAlmostEqual(second["credits"], 6.0)

        # ``rotated`` is cumulative once seen; no new records are replayed.
        third = self.tracker.poll()
        self.assertEqual(third["requests"], 5)
        self.assertAlmostEqual(third["credits"], 6.0)

    def test_by_model_and_time_bounds_merge(self) -> None:
        self.append(
            record(
                t="2026-12-13T10:00:00+08:00",
                model="model-a",
                credits=0.25,
            )
        )
        self.append(
            record(
                t="2026-12-13T11:00:00+08:00",
                model="model-b",
                credits=0.5,
            )
        )
        self.tracker.poll()
        self.append(
            record(
                t="2026-12-13T09:00:00+08:00",
                model="model-a",
                credits=0.75,
            )
        )

        totals = self.tracker.poll()
        self.assertEqual(
            totals["by_model"]["model-a"],
            {"requests": 2, "credits": 1.0},
        )
        self.assertEqual(
            totals["by_model"]["model-b"],
            {"requests": 1, "credits": 0.5},
        )
        self.assertEqual(totals["first_at"], "2026-12-13T09:00:00+08:00")
        self.assertEqual(totals["last_at"], "2026-12-13T11:00:00+08:00")

    def test_agent_filter_limits_totals(self) -> None:
        tracker = usage_meter.UsageTracker(
            usage_meter.snapshot(self.path), agents={"dsh"}
        )
        self.append(record(agent="claude", credits=1.0))
        self.append(record(agent="dsh", credits=2.0))

        totals = tracker.poll()
        self.assertEqual(totals["requests"], 1)
        self.assertAlmostEqual(totals["credits"], 2.0)
        self.assertEqual(totals["by_model"]["deepseek-v4.1-flash"]["requests"], 1)


if __name__ == "__main__":
    unittest.main()
