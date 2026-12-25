# hone

Make a coding agent better over time.

Agents do not learn between sessions: the model is the same on day 300 as on day 1. What can change is what the
agent is shown, and how much of what it once had to be told has been turned into something it no longer needs to
be told. hone does that work offline, the way sleep does for people:

```
capture ─► consolidate into lessons ─► retrieve per task ─► record outcome
   ▲                                                              │
   └──── retire / demote ◄──── promote to rule, skill, note ◄─────┘
```

- **Consolidate.** Many observations (a bug and the rule that prevents it, feedback from a reviewer, a decision)
  become one lesson. A lesson that is seen again is confirmed, one that is contradicted is rewritten with its old
  text kept as history, one that no longer applies is ended. Context per task should shrink over time, not grow.
- **Retrieve.** Only the few lessons that matter for this task, within a token budget.
- **Measure.** The number to watch is the repeat rate: of the mistakes recorded each month, how many were already
  known lessons. If the agent is learning, it falls.

Standard-library Python and one SQLite file. No server, no packages, no network calls of its own. The only
outside call is to an LLM during consolidation, through the `claude` CLI you already have (or any command you name).

## Status

| | |
|---|---|
| **Milestone 1** (done) | import, consolidation, retrieval, stats, optional local meaning-match, a scheduled runner that respects your plan's usage limits, a quality check on every chunk |
| **Milestone 2** (done) | outcome tracking: a prompt hook shows matching lessons and logs each one; once the session is over, a model call judges whether it was followed or the mistake happened again |
| **Milestone 3** (done) | promotion: a lesson that keeps being needed becomes a rule, a skill or a standing note, after replay over past sessions and your yes; then it stops costing context |
| **Milestone 4** (done) | forgetting: retire lessons that are never relevant, cap the active set, propose retiring rules that never fire |
| Milestone 5 | any agent: an MCP server and static exports (AGENTS.md, Cursor rules), and capture from other agents' transcripts |

## Install

```bash
git clone https://github.com/kushalsamani/hone.git ~/Projects/hone
ln -s ~/Projects/hone/bin/hone ~/.local/bin/hone      # any directory on your PATH
hone stats
```

Python 3.10 or newer with SQLite FTS5 (standard in python.org, Homebrew and most Linux builds). Data lives in
`~/.hone/hone.db`; set `HONE_HOME` to put it elsewhere, for example one store per account. hone refuses to keep the
store inside a git repository. Your data never leaves your machine through hone: no sync, no export, no telemetry.
(Consolidation sends observation text to the LLM you configure, through your own login.)

Optional, recommended: match lessons by meaning as well as by words. This creates `~/.hone/venv` with
[fastembed](https://github.com/qdrant/fastembed) and downloads `BAAI/bge-small-en-v1.5` once (about 64 MB
quantized, runs on CPU, offline afterwards):

```bash
~/Projects/hone/scripts/install-embeddings.sh
```

Schedule it (macOS). Every 15 minutes `hone run` decides for itself whether to work, and exits in seconds when not:

```bash
LABEL=local.hone.run ~/Projects/hone/scripts/install-launchd.sh
```

## Use

```bash
hone import recall                      # from a recall store (gotchas and feedback by default)
hone import jsonl lessons.jsonl         # {"ref", "text", "kind"?, "detail"?, "scope"?, "paths"?, "ts"?} per line
hone add "Never force push the release branch" --kind preference

hone consolidate --limit 16             # try it small first; prints every change it makes
hone consolidate --dry-run              # calls the LLM, writes nothing
hone consolidate --max-calls 50         # cap the spend of one run

hone lessons --task "fix flaky upload test" --paths api/upload.py --budget 800
hone show L12                           # a lesson, the observations behind it, and its history
hone stats                              # counts, compression, repeat rate by month, spend
hone outcomes                           # judge lessons shown in sessions quiet for 30+ minutes (calls an LLM)
hone review                             # draft promotion proposals now (calls an LLM; the runner does it daily)
hone promote list                       # proposals, installed forms, and what was rejected or retired
hone promote show P4                    # one proposal: its lesson, payload and replay counts
hone promote approve P4                 # install it; `reject P4` says no for good; `retire P4` uninstalls
hone validate outcomes --n 100          # may Haiku judge outcomes? compares it with Sonnet on the same 100 uses
hone run                                # one scheduled tick (what launchd runs)
hone status                             # pending work, schedule, halt state, recent runs with usage used
hone resume                             # clear a quality halt once its cause is fixed
hone rollback RUN                       # undo everything consolidation wrote since a run began (backs up first)
hone logs --level warn --since 1d       # what the background work did; -f to follow, --run N for one run
hone doctor                             # one health summary; exit code 1 when a check fails
```

### The scheduled runner

Each tick: one runner at a time; import anything new from recall; embed new lessons; then, only if work is pending
and the time is inside `hours`, read your plan usage with `claude -p /usage` (a local command, no model call) and
pause when the 5-hour session is at `session_pause_pct` or the week at `weekly_pause_pct`. It consolidates in chunks
of `chunk_calls`, re-checking hours and usage every `check_every_calls`. After each chunk a second call grades a
sample of what changed (every rewrite, ending and merge, plus new lessons at random); if more than
`audit_max_wrong` of the sample is wrong it rolls that chunk back and halts, because that means something
systematic. It does not interrupt you: the halt and its report (`~/.hone/reports/`) are for the agent that fixes
the cause, which the prompt hook tells (see Outcomes).
Each run records its duration, calls and the usage before and after, so `hone status` shows what a day of
learning costs. Usage is shared with your own work, so the same window holds both.

`~/.hone/config.json` (all optional):

| key | default | |
|---|---|---|
| `hours` | `17:00-23:59` | local time window; `""` for any time; wraps past midnight if start > end |
| `ignore_hours_until` | | local ISO time; work outside `hours` until then, for a one-off backlog |
| `session_pause_pct` / `weekly_pause_pct` | 70 / 50 | pause thresholds |
| `chunk_calls` / `check_every_calls` / `batch_size` | 50 / 5 / 8 | |
| `audit_max_wrong` | 0.10 | |
| `consolidate_model` / `audit_model` / `outcome_model` | `sonnet` | judgment stays on the stronger model; `hone validate outcomes` may switch `outcome_model` to Haiku |
| `promote_model` / `review_cap` | `sonnet` / 3 | drafts promotions; at most this many wait for your answer at once |
| `review_paused` | `false` | `true`: no daily review and no asking (agents are not told), e.g. while a backlog is consolidated |
| `max_active_lessons` | 4000 | above it, forgetting retires the weakest |
| `import_recall`, `recall_db`, `recall_kinds` | on, `~/.claude-tools/recall/recall.db`, `gotcha,feedback` | |
| `launchd_label` | `local.hone.run` | the job `hone doctor` checks: the `LABEL` you installed with |

When nothing is left to consolidate or merge, the same gates apply to judging outcomes (below), at most `check_every_calls`
sessions per tick.

Consolidation goes oldest first, eight observations per LLM call, each batch in its own transaction. An
interrupted run keeps what it finished; when the account's usage limit is reached it stops cleanly and the next
run resumes.

### Backends

| `HONE_LLM` | |
|---|---|
| `claude` (default) | `claude -p --safe-mode --tools ""`: no CLAUDE.md, hooks, skills or tools load, so the call pays only for its own prompt. Model from `--model` or `HONE_MODEL` (default `sonnet`). |
| `cmd` | Any command that reads the prompt on stdin and prints the reply: `HONE_LLM_CMD="..."`. |

## Any agent: MCP server

`hone mcp` serves the same store to any MCP client over stdio, locally: `lessons_for` (the lessons that fit a task),
`show_lesson`, and `record_observation` (consolidated on the next scheduled run). It opens no network connection.

```jsonc
// Cursor: ~/.cursor/mcp.json        Claude Code: claude mcp add --scope user hone -- ~/Projects/hone/bin/hone mcp
{ "mcpServers": { "hone": { "command": "/absolute/path/to/hone/bin/hone", "args": ["mcp"] } } }
```

## How consolidation decides

For each observation, hone finds up to five active lessons by BM25 and asks the model what the observation does to
each: `repeats`, `changes` (with the new wording), `ends`, or nothing; or whether it teaches a new lesson, the same
lesson as an earlier observation in the batch, or nothing reusable. The code then applies it, with three rules the
model cannot override:

1. A lesson id the model was not shown for that observation is ignored.
2. An observation older than a lesson's last confirmation cannot rewrite or end it; it is only linked.
3. An observation the model did not answer stays pending and is retried next run.

`proof_count` is the number of observations that created, confirmed or changed a lesson.

## Retrieval

Two ranked lists, a BM25 match on the task and paths and the best-supported lessons in the current scope, fused by
reciprocal rank (k = 60), then nudged by recency (linear over a year, floor 0.1) and proof count, then filled to the
token budget. Ended lessons are never shown, but `hone show` keeps them.

## Per-project memory

A project is the git repository a session works in, named by its folder; a worktree counts as its main repository.
Every lesson is either **general** (it would help in any project) or belongs to **one project**. Once consolidation and
dedup are idle, the runner has Sonnet sort the unsorted lessons, 20 per call, from their text and hints: the folders
their observations were recorded in (read from the Claude Code transcripts), the recall workstream and the paths.
A lesson about tools, git, testing or how you like to work is general even when it was learned in one project and names
its files as examples; one whose point is a codebase's own classes, tables, endpoints or conventions belongs to it.
Rewriting a lesson's text clears its sorting, so it is sorted again.

What an agent is shown, given the folder it runs in:

| lesson | prompt hook | label |
|---|---|---|
| general (or not sorted yet) | usual bar | `[L12]` |
| this project's | usual bar, ranked first | `[L12, this project]` |
| another project's | stronger match only (similarity 0.70, or three shared words) | `[L12, from ekg-sirion: check it fits here]` |

Approved notes and rules of another project are left out; skills stay global. `hone lessons` and the MCP tool
`lessons_for` take the folder (`--cwd` / `cwd`, default the current one), rank its project first and label the rest.
`hone status` counts general and per-project lessons, and `hone show` says which a lesson is.

## Outcomes

**What is injected.** `hone hook prompt` runs on Claude Code's `UserPromptSubmit` event. For a prompt of four words
or more it picks up to three lessons, skips any already shown in this session, keeps within `HONE_INJECT_BUDGET`
tokens (default 250), and adds them as context for the agent, not for you. A lesson shown unasked costs context on
every prompt, so the bar is high: meaning similarity of at least 0.62 when embeddings are installed, otherwise at
least two shared content words. One shared word ("lunch today") is never enough, and there is no fallback to the
strongest lessons overall.

```
hone lessons (from past work; apply if relevant):
- [L12] Run the migration check before deploying payments or billing
```

Each lesson shown is logged in `lesson_uses`. That row and one line in the structured log (counts and timing, no
text) are all the hook writes. It fails open: on any error it prints nothing and exits 0, it never creates a store,
and `HONE_OFF=1` turns it off. It takes about 0.1 s on keywords alone and 0.3 to 0.4 s with the meaning match.

While learning is halted, the first prompt of each session also gets one line for the agent: what halted, where the
report is, and to fix the cause, roll back or resume, and tell you in one line. You are never interrupted for it.

**Wiring it.** Add this to `~/.claude/settings.json` under `"hooks"`, using the full path to your `hone`. The
`|| true` keeps a broken install from ever blocking a prompt (exit code 2 would):

```json
"UserPromptSubmit": [
  {"hooks": [{"type": "command", "command": "$HOME/.local/bin/hone hook prompt 2>/dev/null || true", "timeout": 10}]}
]
```

**How outcomes are judged.** Once a session's transcript (`~/.claude/projects/*/<session>.jsonl`) has not changed for
30 minutes, `hone outcomes` (or the scheduled runner, once consolidation is idle) makes one call per session. The call
gets the lessons shown and a condensed transcript from the prompt they were shown for: user and assistant text and
tool names, at most 6,000 characters, newest kept. For each lesson it answers `followed`, `not_applicable`, `ignored`
or `violated` (the mistake it warns about happened), with a short reason. One signal needs no call. When a gotcha
or piece of feedback recorded later in the same session turns out to be about a lesson that was shown (consolidation
changes the lesson with it, or the dedup pass merges the lesson it taught into the one shown), that use is marked
`violated`. `hone validate outcomes` judges the same recent uses with Sonnet and
with Haiku, and switches `outcome_model` to Haiku only if they agree on at least 95% of at least 20 uses. `hone stats`
shows how often each lesson was shown and what came of it.

**Privacy.** Everything stays in `~/.hone`. Transcripts are read in place and never copied. The only thing that leaves
the machine is the judging call itself, which sends the excerpt above and the lesson text to the LLM you configured,
under your own login, as consolidation does.

## Promotion (Milestone 3)

A lesson that keeps being needed should stop costing context on every prompt. Counters pick the candidates, never a
model: an active lesson confirmed 3 or more times, or violated twice after being shown, or followed 5 times and never
violated. A lesson is proposed once; whatever you answer, it is not asked about again.

At 12:00 local the scheduled tick (the same 15-minute job, whatever `hours` says, so there is no second job, lock or
gate to keep in step) makes one Sonnet call per candidate, at most `review_cap` waiting for your answer at a time. If
plan usage is over the thresholds then, the review is recorded as due and runs on the first tick where usage allows.
The model picks one form and drafts it as data, never code:

| form | payload | installed as |
|---|---|---|
| `rule` | `{"tool", "field", "regex", "message"}` | a row read by `hone hook tool` (PreToolUse): when a call's field matches, the message is added for the agent next to the tool's result. It never blocks, asks or allows anything. |
| `skill` | `{"name", "description", "body"}` | `~/.claude/skills/hone-<slug>/SKILL.md`, with a marker file; hone never writes into or removes a directory it did not write |
| `note` | `{"text"}` | one sentence `hone hook session` (SessionStart) shows at the start of every session; all notes together stay under about 300 tokens |

The code validates every draft (known tool and field, the regex compiles, no nested quantifiers, sane lengths). A
rule is replayed over your past transcripts (`~/.claude/projects/*/*.jsonl`, each call counted once): it is dropped if
it matches more than 1% of that tool's calls, or none of the lesson's source sessions that are still on disk. Only the
counts are kept. Proposals go to `~/.hone/reviews/<date>.md`, and the prompt hook gives the agent one line per session,
so it can ask you in one short message at a natural pause and record your answers with `hone promote approve|reject`.
Nothing is installed without that yes. Approving sets the lesson to `promoted`, so it is no longer injected as text;
`hone promote retire` uninstalls it and makes the lesson active again.

Wiring the two hooks (both fail open, take about 40 ms, and print nothing when there is nothing to say), beside
`UserPromptSubmit` in `~/.claude/settings.json`:

```json
"PreToolUse": [
  {"matcher": "Bash|Edit|MultiEdit|Write|Read|NotebookEdit|Glob|Grep|WebFetch",
   "hooks": [{"type": "command", "command": "$HOME/.local/bin/hone hook tool 2>/dev/null || true", "timeout": 5}]}
],
"SessionStart": [
  {"matcher": "startup|clear|compact",
   "hooks": [{"type": "command", "command": "$HOME/.local/bin/hone hook session 2>/dev/null || true", "timeout": 10}]}
]
```

## Forgetting (Milestone 4)

Once a day, after all other work and inside the same hours and usage gates (no model call), the runner retires active
lessons that have been in hone for 90 days (hone's own creation time, not the source's date, so a backfill is not
retired at once), were taught by a single observation, and were neither followed nor violated in those 90 days. Above
`max_active_lessons` it retires the weakest, by proof count, then last shown, then last seen. Retired lessons stay in
the store and in `hone show`; they are never shown to the agent. An installed rule that has not matched a tool call in
90 days is only proposed for retirement, in the same one line: `approve` retires it, `reject` keeps it for another 90
days. Each pass is logged in `runs` and in the structured log; `hone stats` counts lessons and promotions by status.

## Logs and health

Everything that runs in the background, wherever it runs (the scheduled tick, each hook invocation, the MCP server,
each LLM call, the CLI commands that change the store), writes to one structured log, `~/.hone/logs/hone.jsonl`: one
JSON object per line with `ts` (UTC, milliseconds), `level` (debug, info, warn, error), `component` (runner,
consolidate, dedup, audit, outcomes, promote, forget, hook, mcp, llm, cli), `event`, `pid`, and `run` while a
consolidation run is in progress, plus the event's fields.

**What is in it:** ids (lessons, observations, promotions, runs, sessions), counts, sizes in characters, durations,
models, tokens and reported cost per LLM call, statuses, and for an error its class, a message of at most 300
characters and, for a failed tick, the traceback's frames. **What is never in it:** prompt, transcript, lesson or
observation text, or the model's replies.

Writers append whole lines, so concurrent processes never interleave. At 5 MB the file rotates to `hone.jsonl.1`
.. `.5` (`HONE_LOG_MAX_BYTES`, `HONE_LOG_KEEP`); `HONE_LOG_LEVEL` sets the lowest level kept (default `info`). A record
that cannot be written is dropped: logging never fails or slows a hook (it adds well under a millisecond).
`launchd.out` and `launchd.err` stay as they were, launchd's capture of each tick's output and of any crash hone could
not log itself; `run.log` is no longer written.

```bash
hone logs                               # the last 50 records, readable; -n 0 for all
hone logs -f --component hook           # follow, across rotations
hone logs --run 12                      # one consolidation run: every step, LLM call, audit and halt
hone logs --level warn --since 2h       # warnings and errors; --json for the raw lines
hone doctor
```

`hone doctor` prints one line per check, each OK, WARN or FAIL, and exits 1 on any FAIL: the last tick (FAIL when it
failed, WARN when none ran for 45 minutes inside `hours` while work waits), the quality halt, the launchd job and its
last exit code (macOS), the last error, hook invocations in the last 24 hours (errors, p50 and p95 per hook), LLM
calls in the last 24 hours (failures, tokens, reported cost), pending observations and dedup pairs, embeddings, and
store and log sizes. It only reads; the store is opened read-only.

## Security

Observations come from transcripts, and transcripts contain text nobody vetted: web pages, pasted content, tool
output. hone treats it as data. The consolidation prompt says so, the model can only answer with effects on lesson
ids it was shown, and nothing hone produces is executed. Promotion keeps to that: a draft is data checked by code (a
rule is a regex and a message, never a command), and each one needs your explicit yes, because a lesson planted in a
transcript must never become something that runs on every session.

## Credits

The consolidation effects, the fusion constant and the boosts are adapted from
[Hindsight](https://github.com/hindsightai/hindsight) (MIT), read at commit `e06ec76`.

## Licence

MIT
