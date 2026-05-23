# AGENTS.md

This project syncs WeRead data into Notion and keeps local intermediate files under `weread-reading-data/`.

## Skills

Use the installed `weread-skills` skill for WeRead API semantics before changing data collection or field mapping.

Relevant skill file:

```text
/Users/chengzi/.codex/skills/weread-skills/SKILL.md
```

If the skill is not installed in a new environment, install it first:

```bash
mkdir -p ~/.codex/skills
curl -L https://cdn.weread.qq.com/skills/weread-skills.zip -o /tmp/weread-skills.zip
unzip -o /tmp/weread-skills.zip -d ~/.codex/skills
```

After installation, verify:

```bash
test -f ~/.codex/skills/weread-skills/SKILL.md
```

If network access is restricted, request approval before running the `curl` command. Do not modify WeRead API behavior without reading the installed skill file first.

Important points from the skill:

- All WeRead API calls go through `POST https://i.weread.qq.com/api/agent/gateway`.
- Requests must include `skill_version`.
- Business parameters are top-level JSON fields, not nested under `params`.
- `/book/info` provides book metadata including `isbn`.
- `/shelf/sync` is the source of truth for books currently on the shelf.
- `/readdata/detail` time values are seconds.
- WeRead does not provide complete per-day-per-book reading time; keep source records instead of inventing aggregates.

## Main Script

Primary script:

```bash
python3 scripts/sync_weread_notion.py
```

Required environment variables for live sync:

```bash
WEREAD_API_KEY=...
NOTION_TOKEN=...
```

Do not commit local data or secrets. `weread-reading-data/` is generated output and should stay out of source control.

## Data Model

The current Notion sync targets four core databases:

- `books`
- `notes`
- `reading_periods`
- `reading_time_details`

Legacy buckets are accepted for compatibility but are not part of the default sync:

- `reading_days`
- `daily_activity`
- `period_book_time`

The sync is restricted to books currently on the WeRead shelf. Books, notes, and book-based reading time details for books no longer on the shelf are archived in Notion during live sync. Archiving uses Notion `archived=true`; it is recoverable and not a physical delete.

## Commands

Build local records only:

```bash
python3 scripts/sync_weread_notion.py --dry-run
```

Reuse cached raw data:

```bash
python3 scripts/sync_weread_notion.py \
  --from-raw weread-reading-data/2026-05-22/notion-sync/raw \
  --reading-time-raw weread-reading-data/2026-05-22/notion-sync/raw/reading-time \
  --dry-run
```

Live sync with cached raw data:

```bash
NOTION_TOKEN=$(awk -F'"' '/^export NOTION_TOKEN=/{print $2}' ~/.zshrc) \
python3 scripts/sync_weread_notion.py \
  --from-raw weread-reading-data/2026-05-22/notion-sync/raw \
  --reading-time-raw weread-reading-data/2026-05-22/notion-sync/raw/reading-time
```

Sync only selected buckets:

```bash
python3 scripts/sync_weread_notion.py --only-buckets books,notes
```

Skip relation patching:

```bash
python3 scripts/sync_weread_notion.py --skip-relations
```

Force database property updates even when no field changed:

```bash
python3 scripts/sync_weread_notion.py --force-update-existing
```

Rewrite book page note/highlight body blocks even when content did not change:

```bash
python3 scripts/sync_weread_notion.py --rewrite-book-bodies
```

Use `--rewrite-book-bodies` when changing body rendering style. Without it, the script skips book body updates when the note/highlight content hash is unchanged.

## Book Page Body Rendering

Book page bodies are generated from synced note records.

Current layout:

- `划线` heading
- one blue callout per highlight
- `笔记` heading
- one blue callout per note/review

Callout title is the chapter name. Callout body contains only the highlight/note text content.

Book body block IDs and content hashes are tracked in:

```text
weread-reading-data/<date>/notion-sync/book-body-state.json
```

This avoids visible sync markers inside Notion page bodies.

## Verification

Compile check:

```bash
python3 -m py_compile scripts/sync_weread_notion.py
```

Dry-run record sanity checks should verify:

- `books.json` only contains shelf books.
- `notes.json` only references shelf books.
- `reading_time_details.json` has no non-shelf `book_id` rows.
- `reading_time_details.json` keeps daily total rows with empty `book_id`.
- `reading_time_details.json` has unique `明细ID` values.

## Safety Notes

- Do not run destructive git commands.
- Do not expose `NOTION_TOKEN` or `WEREAD_API_KEY` in logs or committed files.
- Treat live Notion sync as a write operation. If network access is sandboxed, request escalation for the sync command.
- When testing schema or render changes, prefer `--dry-run` first.
- When changing body rendering only, use `--only-buckets books,notes` to reduce sync scope.
