# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

This project syncs WeRead data into Notion and Obsidian, with local intermediate files under `weread-reading-data/`.

## Architecture

```
scripts/
  weread_common.py              # Shared: WeReadClient, 14 utils, constants, load_reading_bundle
  weread_notion/                # Notion sync modules
    __init__.py                 # Re-exports NotionClient
    client.py                   # NotionClient (retry, throttle, CRUD, file upload)
  sync_weread_notion.py         # Main: CLI, schema mgmt, record building, sync orchestration
  sync_weread_obsidian.py       # WeRead → Obsidian markdown notes
  sync_weread_reading_time.py   # WeRead → Obsidian reading-time dashboards
  render_reading_heatmap.py     # GitHubPoster-style SVG/PNG heatmap
  insert_reading_heatmap_notion.py  # Upload heatmap to Notion page
tests/
  conftest.py                   # Adds scripts/ to sys.path
  test_weread_common.py         # 101 tests for shared utils
  test_notion_properties.py     # 38 tests for Notion property helpers
```

**Key dependency flow:** `weread_common` ← `weread_notion/client` ← `sync_weread_notion`

## Commands

All commands run from repo root.

```bash
# Compile check all modules
python3 -m py_compile scripts/sync_weread_notion.py scripts/sync_weread_obsidian.py \
  scripts/sync_weread_reading_time.py scripts/weread_common.py \
  scripts/weread_notion/client.py scripts/insert_reading_heatmap_notion.py \
  scripts/render_reading_heatmap.py

# Run tests (139 tests, <0.1s)
python3 -m pytest tests/ -v

# Dry-run (build local records, no Notion writes)
python3 scripts/sync_weread_notion.py --dry-run

# Dry-run with cached data (no API calls)
python3 scripts/sync_weread_notion.py \
  --from-raw weread-reading-data/<date>/notion-sync/raw \
  --reading-time-raw weread-reading-data/<date>/notion-sync/raw/reading-time \
  --dry-run

# Live sync (requires env vars)
python3 scripts/sync_weread_notion.py

# Sync only specific buckets
python3 scripts/sync_weread_notion.py --only-buckets books,notes

# Sync with cached data, skip API calls
python3 scripts/sync_weread_notion.py \
  --from-raw weread-reading-data/<date>/notion-sync/raw \
  --reading-time-raw weread-reading-data/<date>/notion-sync/raw/reading-time

# Schema management
python3 scripts/sync_weread_notion.py --ensure-schema
python3 scripts/sync_weread_notion.py --schema-report

# Force full rewrite
python3 scripts/sync_weread_notion.py --force-update-existing --rewrite-book-bodies
```

## Environment

| Variable | Required | Purpose |
|----------|----------|---------|
| `WEREAD_API_KEY` | For live fetch | WeRead API bearer token |
| `NOTION_TOKEN` | For live sync | Notion integration token |
| `WEREAD_OBSIDIAN_ROOT` | Optional | Override default Obsidian vault path |

Notion database IDs default to built-in values. Override via `~/.weread-notion-ids.json` or `--config`.

## Data Model

Three active Notion databases (Chinese names are the visible Notion titles):

- `books` → `书架` — one page per shelf book
- `notes` → `笔记` — highlights (`划线`) and thoughts (`想法`)
- `reading_time_days` → `阅读明细` — daily total reading time (not per-book)

Sync is restricted to books on the WeRead shelf. Off-shelf books/notes are archived (`archived=true`).

Legacy buckets: `reading_periods`, `reading_time_years`, `reading_time_months`, `reading_time_details`, `reading_days`, `daily_activity`, `period_book_time`.

## WeRead API

All calls go through `POST https://i.weread.qq.com/api/agent/gateway`. Use the `weread-skills` skill for API semantics. Requests must include `skill_version`. Business params are top-level JSON fields. `/readdata/detail` time values are seconds. WeRead does not provide per-day-per-book reading time — keep source records.

## Configuration

- `WEREAD_MAX_WORKERS` (default 5) — parallel API workers in `sync_weread_notion.py`
- `~/.weread-notion-ids.json` — auto-loaded Notion database ID overrides
- `pyproject.toml` — optional `[png]` extra for Pillow (PNG heatmap rendering)

## Safety

- `--dry-run` before any schema or render changes
- `--only-buckets books,notes` to reduce scope when changing body rendering only
- Never expose `NOTION_TOKEN` or `WEREAD_API_KEY` in logs or commits
- `weread-reading-data/` and `.claude/` stay out of source control
