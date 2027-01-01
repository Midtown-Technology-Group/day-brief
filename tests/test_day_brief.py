import json
import subprocess
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from typer.testing import CliRunner

from day_brief import planner
from day_brief.cli import app
from day_brief.models import CalendarItem, InboxItem, TaskItem
from day_brief.planner import _blocks_for_gap, build_brief, suggest_timeblocks
from day_brief.render import render_markdown
from day_brief.sources import SourceCollector

FROZEN_NOW = datetime(2026, 10, 13, 12, 0, tzinfo=ZoneInfo("America/Indiana/Indianapolis"))


class FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return FROZEN_NOW.astimezone(tz)


@pytest.fixture
def frozen_clock(monkeypatch):
    monkeypatch.setattr(planner, "datetime", FrozenDatetime)


class FakeCollector:
    def collect(self, *, days: int, mail_limit: int, task_limit: int):
        today = FROZEN_NOW.replace(hour=9, minute=0)
        return (
            [
                CalendarItem(
                    title="Standup",
                    start_at=today,
                    end_at=today + timedelta(minutes=30),
                )
            ],
            [InboxItem(subject="Needs review", sender="Alex", is_read=False)],
            [TaskItem(subject="Ship the daily brief")],
            [],
        )


def test_markdown_includes_schedule_watchlist_and_timeblocks(frozen_clock):
    tz = "America/Indiana/Indianapolis"
    brief = build_brief(
        timezone_name=tz,
        calendar=[],
        inbox=[InboxItem(subject="Needs review", sender="Alex", is_read=False)],
        tasks=[TaskItem(subject="Ship the daily brief")],
        errors=[],
        include_timeblocks=True,
    )

    output = render_markdown(brief)

    assert "Here's Your Day" in output
    assert "Inbox triage" in output
    assert "Needs review" in output
    assert "Ship the daily brief" in output


def test_cli_renders_json_from_collector(monkeypatch, frozen_clock):
    monkeypatch.setattr("day_brief.cli.SourceCollector", lambda: FakeCollector())
    monkeypatch.setattr("day_brief.cli.get_localzone_name", lambda: "America/Indiana/Indianapolis")
    runner = CliRunner()

    result = runner.invoke(app, ["brief", "--output", "json", "--timeblocks"])

    assert result.exit_code == 0
    assert '"timezone": "America/Indiana/Indianapolis"' in result.stdout
    assert '"title": "Standup"' in result.stdout
    assert '"subject": "Needs review"' in result.stdout


def test_cli_keeps_brief_subcommand(monkeypatch, frozen_clock):
    monkeypatch.setattr("day_brief.cli.SourceCollector", lambda: FakeCollector())
    monkeypatch.setattr("day_brief.cli.get_localzone_name", lambda: "America/Indiana/Indianapolis")
    runner = CliRunner()

    result = runner.invoke(app, ["brief", "--output", "markdown"])

    assert result.exit_code == 0
    assert "Here's Your Day" in result.stdout


MEETING = {
    "subject": "Paper airplane lab",
    "start_at": "2026-10-13T18:00:00Z",
    "end_at": "2026-10-13T19:00:00Z",
}


@pytest.fixture
def run_brief(monkeypatch, frozen_clock):
    # Exercise the real collector and both CLI formats without running any local tools.
    for source in ("CALENDAR", "MAIL", "TODO"):
        monkeypatch.setenv(f"DAY_BRIEF_{source}", __file__)

    def run(agenda, *, returncode=0, inbox="[]", tasks="[]", timeblocks=True):
        def child(command, **kwargs):
            tool = command[3]
            stdout = {"agenda": agenda, "inbox": inbox, "list": tasks}[tool]
            code = returncode if tool == "agenda" else 0
            stderr = "child diagnostic" if code else ""
            return subprocess.CompletedProcess(command, code, stdout, stderr)

        monkeypatch.setattr("day_brief.sources.subprocess.run", child)
        args = ["brief", "--timezone", FROZEN_NOW.tzinfo.key]
        if timeblocks:
            args.append("--timeblocks")
        runner = CliRunner()
        report = runner.invoke(app, [*args, "--output", "json"])
        markdown = runner.invoke(app, [*args, "--output", "markdown"])
        assert report.exit_code == markdown.exit_code == 0
        return json.loads(report.stdout), markdown.stdout

    return run


def test_complete_calendar_still_allows_real_gaps(run_brief):
    report, markdown = run_brief(json.dumps([MEETING]))
    assert report["source_errors"] == []
    assert "2:00 PM - 3:00 PM: Paper airplane lab" in markdown
    assert [(b["start_at"][11:16], b["end_at"][11:16]) for b in report["timeblocks"]] == [
        ("12:00", "14:00"),
        ("15:15", "17:00"),
    ]


def test_explicit_empty_calendar_allows_planning(run_brief):
    report, markdown = run_brief("[]")
    assert report["source_errors"] == []
    assert "No calendar items found." in markdown
    assert "12:00 PM - 5:00 PM: Focused work" in markdown


@pytest.mark.parametrize(
    "agenda,code",
    [("", 0), ("  ", 0), ("{", 0), ("{}", 0), ("[null]", 0), ("[]", 1)],
)
def test_unavailable_calendar_never_advertises_free_time(run_brief, agenda, code):
    report, markdown = run_brief(agenda, returncode=code)
    assert report["calendar"] == report["timeblocks"] == []
    assert [error["source"] for error in report["source_errors"]] == ["calendar"]
    assert "Needs Evidence" in markdown and "Calendar unavailable" in markdown
    assert "No calendar items found" not in markdown
    assert "Suggested Timeblocks" not in markdown
    assert "child diagnostic" not in str(report) + markdown


@pytest.mark.parametrize("timeblocks", [True, False])
def test_partial_calendar_keeps_good_rows_and_other_sources(run_brief, timeblocks):
    earlier = dict(
        MEETING, subject="Kite lab", start_at="2026-10-13T16:00Z", end_at="2026-10-13T17:00Z"
    )
    rows = [None, MEETING, dict(MEETING, start_at="invalid timestamp"), {}, earlier]
    report, markdown = run_brief(
        json.dumps(rows),
        inbox='[{"subject":"Design notes"}]',
        tasks='[{"subject":"Fold wings"}]',
        timeblocks=timeblocks,
    )
    assert [event["title"] for event in report["calendar"]] == ["Kite lab", "Paper airplane lab"]
    assert [error["source"] for error in report["source_errors"]] == ["calendar"]
    assert "3 of 5" in report["source_errors"][0]["message"]
    assert "invalid timestamp" not in str(report) + markdown
    assert "Calendar incomplete" in markdown
    assert "Kite lab" in markdown and "Paper airplane lab" in markdown
    assert "Design notes" in markdown and "Fold wings" in markdown
    assert report["timeblocks"] == [] and "Suggested Timeblocks" not in markdown


@pytest.mark.parametrize(
    "invalid",
    [
        {"start_at": "bogus"},
        {"start_at": "2026-10-13T14:00"},
        {"start_at": "2026-10-13T20:00Z"},
        {"start_at": "0001-01-01T01:00+10:00"},
        {"start_at": "0001-01-01T00:00Z"},
        {"end_at": "9999-12-31T23:59:59Z"},
    ],
)
def test_unusable_interval_cannot_silently_free_time(run_brief, invalid):
    report, _ = run_brief(json.dumps([MEETING, MEETING | invalid]))
    assert [event["title"] for event in report["calendar"]] == [MEETING["subject"]]
    assert report["source_errors"][0]["source"] == "calendar"
    assert report["timeblocks"] == []
    # A list-only caller has no way to see source_errors.
    with pytest.raises(ValueError, match="1 of 2"):
        SourceCollector().calendar(1)


def test_unrelated_errors_do_not_disable_calendar_planning(run_brief):
    report, markdown = run_brief("[]", inbox="{", tasks="{}")
    assert [error["source"] for error in report["source_errors"]] == ["inbox", "tasks"]
    assert "12:00 PM - 5:00 PM: Focused work" in markdown


def test_brief_filters_calendar_to_local_today():
    tz = ZoneInfo("America/Indiana/Indianapolis")
    brief = build_brief(
        timezone_name="America/Indiana/Indianapolis",
        calendar=[
            CalendarItem(
                title="Today",
                start_at=datetime.now(tz).replace(hour=12, minute=0, second=0, microsecond=0),
                end_at=datetime.now(tz).replace(hour=13, minute=0, second=0, microsecond=0),
            ),
            CalendarItem(
                title="Tomorrow",
                start_at=datetime.now(tz).replace(hour=10, minute=0, second=0, microsecond=0)
                + timedelta(days=1),
                end_at=datetime.now(tz).replace(hour=11, minute=0, second=0, microsecond=0)
                + timedelta(days=1),
            ),
        ],
        inbox=[],
        tasks=[],
        errors=[],
        include_timeblocks=False,
    )

    assert [item.title for item in brief.calendar] == ["Today"]


@pytest.mark.parametrize(
    "start,end,visible,free",
    [
        ("2026-10-13T00:00-04:00", "2026-10-13T17:00-04:00", True, []),
        ("2026-10-12T23:59-04:00", "2026-10-13T17:00-04:00", True, []),
        ("2026-10-13T00:00-04:00", "2026-10-14T00:00-04:00", True, []),
        ("2026-10-12T00:00-04:00", "2026-10-15T00:00-04:00", True, []),
        ("2026-10-13T03:59+00:00", "2026-10-13T14:00+00:00", True, [("10:15", "17:00")]),
        ("2026-10-13T15:00-04:00", "2026-10-14T10:00-04:00", True, [("08:30", "15:00")]),
        ("2026-10-12T23:59-04:00", "2026-10-13T08:30-04:00", True, [("08:30", "17:00")]),
        ("2026-10-13T17:00-04:00", "2026-10-14T00:00-04:00", True, [("08:30", "17:00")]),
        ("2026-10-13T02:00+00:00", "2026-10-13T04:00+00:00", False, [("08:30", "17:00")]),
        ("2026-10-14T04:00+00:00", "2026-10-14T05:00+00:00", False, [("08:30", "17:00")]),
        ("2026-10-13T12:00-04:00", "2026-10-13T12:00-04:00", False, [("08:30", "17:00")]),
    ],
)
def test_calendar_overlap_uses_supplied_interval(
    monkeypatch, frozen_clock, start, end, visible, free
):
    now = FROZEN_NOW.replace(hour=8)
    monkeypatch.setattr(__name__ + ".FROZEN_NOW", now)
    original_start = datetime.fromisoformat(start)
    original_end = datetime.fromisoformat(end)
    event = CalendarItem(title="Busy", start_at=original_start, end_at=original_end)

    brief = build_brief(
        timezone_name=now.tzinfo.key, calendar=[event], inbox=[], tasks=[],
        errors=[], include_timeblocks=True,
    )
    direct = suggest_timeblocks(now, [event], [], [])

    assert [item.title for item in brief.calendar] == (["Busy"] if visible else [])
    if visible:
        retained = brief.calendar[0]
        assert retained.start_at.isoformat() == original_start.astimezone(now.tzinfo).isoformat()
        assert retained.end_at.isoformat() == original_end.astimezone(now.tzinfo).isoformat()

    def local_time(value):
        return datetime.combine(now.date(), time.fromisoformat(value), tzinfo=now.tzinfo)

    expected = [(local_time(begin), local_time(finish)) for begin, finish in free]
    for blocks in (brief.timeblocks, direct):
        # A dropped event must not disappear from the conflict check.
        for block in blocks:
            assert max(block.start_at, original_start) >= min(block.end_at, original_end)
        assert [(block.start_at, block.end_at) for block in blocks] == expected


@pytest.mark.parametrize(
    "day,start,visible",
    [
        ("2026-03-08", "2026-03-09T00:00-04:00", False),
        ("2026-11-01", "2026-11-01T23:30-05:00", True),
    ],
)
def test_day_ends_at_next_local_midnight_across_dst(monkeypatch, frozen_clock, day, start, visible):
    now = datetime.fromisoformat(day).replace(hour=12, tzinfo=FROZEN_NOW.tzinfo)
    monkeypatch.setattr(__name__ + ".FROZEN_NOW", now)
    begin = datetime.fromisoformat(start)
    event = CalendarItem(title="Late", start_at=begin, end_at=begin + timedelta(hours=1))
    brief = build_brief(
        timezone_name=now.tzinfo.key, calendar=[event], inbox=[], tasks=[],
        errors=[], include_timeblocks=False,
    )
    assert bool(brief.calendar) is visible


@pytest.mark.parametrize(
    "source_start",
    ["2026-10-13T18:00:00+00:00", "2026-10-14T08:00:00+14:00"],
)
def test_brief_normalizes_calendar_to_requested_timezone(frozen_clock, source_start):
    start = datetime.fromisoformat(source_start)
    event = CalendarItem(
        title="Afternoon meeting", start_at=start, end_at=start + timedelta(minutes=30)
    )
    brief = build_brief(
        timezone_name="America/Indiana/Indianapolis",
        calendar=[event],
        inbox=[],
        tasks=[],
        errors=[],
        include_timeblocks=True,
    )

    assert "- 2:00 PM - 2:30 PM: Afternoon meeting" in render_markdown(brief)
    assert brief.calendar[0].start_at.isoformat() == "2026-10-13T14:00:00-04:00"
    assert [(block.start_at.hour, block.end_at.hour) for block in brief.timeblocks] == [
        (12, 14), (14, 17)
    ]
    assert brief.timeblocks[1].start_at.minute == 45
    assert event.start_at == start
    assert event.start_at.utcoffset() == start.utcoffset()


@pytest.mark.parametrize("hour", [16, 17, 18])
@pytest.mark.parametrize("has_inbox", [False, True])
def test_evening_meetings_do_not_extend_suggested_workday(hour, has_inbox):
    now = FROZEN_NOW.replace(hour=hour)
    evening = CalendarItem(
        title="Evening meeting",
        start_at=now.replace(hour=20),
        end_at=now.replace(hour=21),
    )

    blocks = suggest_timeblocks(
        now,
        [evening],
        [InboxItem(subject="Review", sender="Alex")] if has_inbox else [],
        [],
    )

    if hour >= 17:
        assert blocks == []
    else:
        assert len(blocks) == 1
        assert blocks[0].start_at == now
        expected_end = now.replace(hour=16, minute=30) if has_inbox else now.replace(hour=17)
        assert blocks[0].end_at == expected_end


def test_brief_sorts_repeated_hour_by_instant(monkeypatch, frozen_clock):
    tz = ZoneInfo("America/Indiana/Indianapolis")
    monkeypatch.setattr(__name__ + ".FROZEN_NOW", datetime(2026, 11, 1, 12, tzinfo=tz))
    first = CalendarItem(
        title="First hour",
        start_at="2026-11-01T01:45:00-04:00",
        end_at="2026-11-01T01:50:00-04:00",
    )
    second = CalendarItem(
        title="Second hour",
        start_at="2026-11-01T01:15:00-05:00",
        end_at="2026-11-01T01:20:00-05:00",
    )
    brief = build_brief(
        timezone_name=tz.key, calendar=[second, first], inbox=[], tasks=[],
        errors=[], include_timeblocks=True,
    )
    assert [item.title for item in brief.calendar] == ["First hour", "Second hour"]
    assert [item.start_at.fold for item in brief.calendar] == [0, 1]


@pytest.mark.parametrize("has_inbox", [False, True])
def test_gap_uses_elapsed_time_across_repeated_hour(has_inbox):
    tz = ZoneInfo("America/Indiana/Indianapolis")
    start = datetime(2026, 11, 1, 1, 45, tzinfo=tz, fold=0)
    end = datetime(2026, 11, 1, 1, 30, tzinfo=tz, fold=1)
    blocks = _blocks_for_gap(
        start, end, [InboxItem(subject="Review", sender="Alex")] if has_inbox else [], []
    )
    assert len(blocks) == 1
    assert blocks[0].start_at.timestamp() == start.timestamp()
    assert blocks[0].end_at.timestamp() == start.timestamp() + (1800 if has_inbox else 2700)
    assert blocks[0].end_at.fold == 1


@pytest.mark.parametrize("minute,fold", [(50, 0), (5, 1)])
def test_timeblocks_preserve_elapsed_buffers_during_repeated_hour(monkeypatch, minute, fold):
    tz = ZoneInfo("America/Indiana/Indianapolis")
    # Move the work window over the real DST transition to exercise planner arithmetic.
    monkeypatch.setattr(planner, "time", lambda hour, minute: time(0, 30) if hour == 8 else time(3))
    now = datetime(2026, 11, 1, 1, minute, tzinfo=tz, fold=fold)
    events = [
        CalendarItem(
            title="Second hour", start_at=datetime(2026, 11, 1, 1, 15, tzinfo=tz, fold=1),
            end_at=datetime(2026, 11, 1, 1, 20, tzinfo=tz, fold=1),
        ),
        CalendarItem(
            title="First hour", start_at=datetime(2026, 11, 1, 1, 45, tzinfo=tz),
            end_at=datetime(2026, 11, 1, 1, 55, tzinfo=tz),
        ),
    ]
    blocks = suggest_timeblocks(now, events, [], [])
    assert len(blocks) == 1
    expected = datetime(2026, 11, 1, 1, 35, tzinfo=tz, fold=1)
    assert blocks[0].start_at.timestamp() == expected.timestamp()
    assert blocks[0].end_at.timestamp() == datetime(2026, 11, 1, 3, tzinfo=tz).timestamp()
