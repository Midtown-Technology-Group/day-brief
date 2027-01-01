# Architecture

`day-brief` is an orchestration CLI. It does not call Microsoft Graph directly.

## Flow

1. `day_brief.sources.SourceCollector` shells out to local read-only toys with `--output json`.
2. Child tool JSON is normalized into Pydantic models.
3. `day_brief.planner` filters the local-day calendar, chooses watchlist priorities, and optionally suggests advisory timeblocks.
4. `day_brief.render` emits Markdown or JSON.

## Read-Only Boundary

The default command path only reads:

- `calendar-glance agenda`
- `mail-triage inbox`
- `todo list`

Timeblocks are suggestions only. They are not written to a calendar.

## Failure Model

Each source is isolated. If one child tool fails, the brief still renders and lists the failed source under `Needs Evidence`.

An explicit JSON `[]` confirms an empty agenda. A failed command, missing output,
invalid JSON or a non-list response leaves the calendar unavailable. The collector
checks entries independently so a bad row cannot hide a valid meeting. Times need
offsets and room for local time conversion, and the end must not precede the
start. Invalid rows produce one calendar error with a count, without including
the rejected data.

For JSON consumers, any `source_errors` entry with `source` set to `calendar`
means the displayed schedule may be incomplete. The brief keeps usable events and
withholds all suggested timeblocks. Inbox and task errors alone do not prevent
planning. The standalone `suggest_timeblocks` function expects a complete agenda.
