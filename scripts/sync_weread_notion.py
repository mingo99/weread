#!/usr/bin/env python3
from __future__ import annotations

import argparse
import http.client
import json
import mimetypes
import os
import re
import socket
import sys
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import TextIO
from concurrent.futures import ThreadPoolExecutor

from weread_common import (
    TZ,
    WEREAD_ENDPOINT,
    WEREAD_SKILL_VERSION,
    WeReadClient,
    build_shelf_groups_by_book_id,
    clean_text,
    date_from_maybe_timestamp,
    date_from_timestamp,
    date_parts,
    filter_notebooks_by_book_ids,
    find_cached_file,
    format_date,
    format_duration,
    hash_text,
    heat_level,
    list_chunks,
    load_json,
    load_reading_bundle,
    load_reviews_from_raw,
    note_title,
    number_or_none,
    number_or_zero,
    shelf_book_id_set,
    text_chunks,
    timestamp_for_date,
    total_note_count,
    truncate,
    write_json,
)

NOTION_API = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"
NOTION_FILE_UPLOAD_VERSION = "2026-03-11"
NOTION_REQUEST_TIMEOUT_SECONDS = 25
NOTION_REQUEST_ATTEMPTS = 6
OLD_BOOK_NOTES_HEADING = "笔记与划线"
BOOK_NOTES_MARKER_PREFIX = "WeRead 自动同步内容"
BOOK_NOTES_END_MARKER = "WeRead 自动同步结束"
BOOK_NOTES_CALLOUT_COLOR = "blue_background"
LEGACY_BOOK_NOTES_CALLOUT_COLORS = {"yellow_background"}
BOOK_NOTES_RENDER_VERSION = "book-body-v4-split-highlights-thoughts"
DEFAULT_NOTION_IDS = {
    "books": "5a1ff4b2f629403b8b8cceae547c83f9",
    "notes": "a0431ace3e934b858ef27539f6b86535",
    "reading_periods": "4415abf7f09d4676bc75c5cdb73ee819",
    "reading_time_details": "19863eb4a7304f8d91f9d09582bfcdaa",
    "reading_time_years": "",
    "reading_time_months": "",
    "reading_time_days": "",
}

NOTION_DATABASE_TITLES = {
    "books": "书架",
    "notes": "笔记",
    "reading_time_days": "阅读明细",
}

ACTIVE_BUCKETS = {"books", "notes", "reading_time_days"}
READING_TIME_BUCKETS = ("reading_time_days",)
LEGACY_BUCKETS = {"reading_periods", "reading_time_years", "reading_time_months", "reading_days", "period_book_time", "daily_activity", "reading_time_details"}
GENERATED_NOTION_IDS_FILE = "notion-database-ids.json"
WEREAD_MAX_WORKERS = 5


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync WeRead data into Notion databases.")
    parser.add_argument("--config", default="", help="Optional JSON file overriding Notion database ids.")
    parser.add_argument("--log-file", default="", help="Write stdout/stderr logs to this file as well.")
    parser.add_argument("--test-delete-block", action="store_true", help="Append and delete a temporary Notion block to test DELETE /blocks.")
    parser.add_argument("--schema-report", action="store_true", help="Report missing/mismatched Notion database schema fields and exit.")
    parser.add_argument("--ensure-schema", action="store_true", help="Create or update required Notion database schema fields before sync.")
    parser.add_argument("--reset-weread-content", action="store_true", help="Archive all 来源=WeRead pages in the active databases before a full resync.")
    parser.add_argument("--reset-buckets", default="", help="Comma-separated buckets to archive when --reset-weread-content is set. Defaults to all core buckets.")
    parser.add_argument("--from-raw", default="", help="Reuse Obsidian raw data directory instead of fetching notes again.")
    parser.add_argument("--reading-time-raw", default="", help="Reuse reading-time raw directory instead of fetching reading stats.")
    parser.add_argument("--limit-books", type=int, default=0, help="Only sync the first N books, useful for testing.")
    parser.add_argument("--dry-run", action="store_true", help="Build records and write local artifacts without writing Notion.")
    parser.add_argument("--force-fetch", action="store_true", help="Ignore local notion-sync raw cache and call WeRead again.")
    parser.add_argument("--force-update-existing", action="store_true", help="Update existing Notion pages even when no field changed.")
    parser.add_argument("--rewrite-book-bodies", action="store_true", help="Rewrite book page note/highlight blocks even when note content did not change.")
    parser.add_argument("--only-buckets", default="", help="Comma-separated record buckets to sync, e.g. books,notes,reading_time_days.")
    parser.add_argument("--skip-relations", action="store_true", help="Skip relation patching after entity sync.")
    parser.add_argument("--skip-heatmap", action="store_true", help="Skip reading heatmap generation and Notion dashboard upload.")
    parser.add_argument("--heatmap-year", type=int, default=datetime.now(TZ).year, help="Year to render for the reading heatmap.")
    parser.add_argument("--heatmap-dashboard-page-id", default="", help="Override the Notion dashboard page id used for the heatmap upload.")
    args = parser.parse_args()

    workspace_root = Path.cwd()
    run_date = format_date(datetime.now(TZ))
    data_root = workspace_root / "weread-reading-data" / run_date / "notion-sync"
    raw_root = data_root / "raw"
    records_root = data_root / "records"
    raw_root.mkdir(parents=True, exist_ok=True)
    records_root.mkdir(parents=True, exist_ok=True)
    log_path = Path(args.log_file) if args.log_file else data_root / "sync.log"
    sync_logger = SyncLogger(log_path)
    sync_logger.start()
    print(f"Log file: {log_path}", flush=True)

    notion_ids = load_notion_ids(args.config)
    source_raw_root = Path(args.from_raw) if args.from_raw else raw_root
    reading_time_raw = Path(args.reading_time_raw) if args.reading_time_raw else raw_root / "reading-time"
    reading_time_raw.mkdir(parents=True, exist_ok=True)

    weread_key = os.environ.get("WEREAD_API_KEY", "")
    notion_token = os.environ.get("NOTION_TOKEN", "")
    notion: NotionClient | None = None
    if args.test_delete_block:
        if not notion_token:
            print("NOTION_TOKEN is not set.", file=sys.stderr)
            return 1
        notion = NotionClient(notion_token, logger=sync_logger)
        test_delete_block(notion, notion_ids["books"])
        return 0

    if args.schema_report or args.ensure_schema:
        if not notion_token:
            print("NOTION_TOKEN is not set. Schema commands need Notion access.", file=sys.stderr)
            return 1
        notion = NotionClient(notion_token, logger=sync_logger)
        if args.ensure_schema:
            ensure_reading_time_database_ids(notion, notion_ids, data_root)
            ensure_database_titles(notion, notion_ids)
        elif missing_reading_time_database_ids(notion_ids):
            print(f"Missing split reading time database ids: {', '.join(missing_reading_time_database_ids(notion_ids))}. Run --ensure-schema to create them.", file=sys.stderr)
            return 1
        schema_summary = ensure_schema(notion, notion_ids, apply_changes=args.ensure_schema)
        if args.schema_report or schema_only_run(args):
            write_json(data_root / "schema-report.json", schema_summary)
            print_schema_report(schema_summary)
            if args.ensure_schema:
                print(f"Schema report: {data_root / 'schema-report.json'}")
            return 0

    if not args.from_raw and not weread_key:
        print("WEREAD_API_KEY is not set. Use --from-raw to reuse cached WeRead data.", file=sys.stderr)
        return 1
    if not args.dry_run and not notion_token:
        print("NOTION_TOKEN is not set. Use --dry-run to only build local records.", file=sys.stderr)
        return 1

    weread = WeReadClient(weread_key)
    notebooks = load_notebooks(weread, raw_root, source_raw_root, args.force_fetch, bool(args.from_raw))
    if args.limit_books:
        notebooks = notebooks[: args.limit_books]

    shelf = load_shelf(weread, raw_root, source_raw_root, workspace_root, args.force_fetch, bool(args.from_raw))
    if not shelf:
        print("Shelf data is required because sync is restricted to books currently on the WeRead shelf.", file=sys.stderr)
        return 1
    shelf_book_ids = shelf_book_id_set(shelf)
    if not shelf_book_ids:
        print("Shelf data did not contain any books; refusing to archive existing Notion pages.", file=sys.stderr)
        return 1
    notebooks = filter_notebooks_by_book_ids(notebooks, shelf_book_ids)
    shelf_groups_by_book_id = build_shelf_groups_by_book_id(shelf)
    note_bundle = load_note_bundle(weread, raw_root, source_raw_root, notebooks, args.force_fetch, bool(args.from_raw))
    progress_bundle = load_progress_bundle(weread, raw_root, source_raw_root, shelf_book_ids, args.force_fetch, bool(args.from_raw))
    reading_bundle = load_reading_bundle(weread, reading_time_raw, args.force_fetch)

    records = build_records(notebooks, note_bundle, progress_bundle, shelf, shelf_groups_by_book_id, reading_bundle)
    write_records(records_root, records)

    selected_buckets = parse_only_buckets(args.only_buckets)
    sync_records = select_sync_records(records, selected_buckets)
    active_buckets = selected_buckets or set(ACTIVE_BUCKETS)
    heatmap_summary = {}
    if should_sync_heatmap(args.skip_heatmap, selected_buckets):
        heatmap_summary = render_reading_heatmap_artifacts(records_root, data_root, args.heatmap_year)

    summary = {
        "syncedAt": datetime.now(TZ).isoformat(),
        "dryRun": args.dry_run,
        "databaseIds": notion_ids,
        "selectedBuckets": sorted(selected_buckets) if selected_buckets else [],
        "resetBuckets": sorted(parse_reset_buckets(args.reset_buckets)) if args.reset_weread_content else [],
        "counts": {name: len(values) for name, values in records.items()},
        "syncCounts": {name: len(values) for name, values in sync_records.items()},
    }
    if heatmap_summary:
        summary["heatmap"] = heatmap_summary

    if args.dry_run:
        write_json(data_root / "summary.json", summary)
        print(f"Built Notion records in {records_root}")
        return 0

    notion = notion or NotionClient(notion_token, logger=sync_logger)
    ensure_reading_time_database_ids(notion, notion_ids, data_root)
    ensure_database_titles(notion, notion_ids)
    reset_summary = {}
    if args.reset_weread_content:
        reset_summary = archive_weread_content(notion, notion_ids, parse_reset_buckets(args.reset_buckets))
    sync_summary = sync_notion(
        notion,
        notion_ids,
        sync_records,
        book_body_state_path=data_root / "book-body-state.json",
        active_buckets=active_buckets,
        rewrite_book_bodies=args.rewrite_book_bodies,
        reuse_book_body_state=not args.reset_weread_content,
        force_update_existing=args.force_update_existing,
        skip_relations=args.skip_relations,
    )
    if reset_summary:
        sync_summary["resetArchived"] = reset_summary
    summary["notion"] = sync_summary
    if heatmap_summary:
        upload_summary = sync_reading_heatmap_to_dashboard(
            notion,
            notion_ids,
            heatmap_summary,
            args.heatmap_year,
            args.heatmap_dashboard_page_id,
        )
        summary["heatmap"]["notion"] = upload_summary
    write_json(data_root / "summary.json", summary)
    print(f"Synced WeRead data into Notion. Summary: {data_root / 'summary.json'}")
    sync_logger.close()
    return 0


from weread_notion.client import NotionClient  # noqa: E402


@dataclass
class PageIndex:
    books: dict[str, str]
    notes: dict[str, str]
    reading_time_days: dict[str, str]


@dataclass
class UpsertResult:
    page_ids: dict[str, str]
    created_keys: set[str]
    updated_keys: set[str]

    @property
    def changed_keys(self) -> set[str]:
        return self.created_keys | self.updated_keys


@dataclass
class EntitySyncResult:
    index: PageIndex
    changed_keys: dict[str, set[str]]


def schema_only_run(args: argparse.Namespace) -> bool:
    sync_flags = [
        args.from_raw,
        args.reading_time_raw,
        args.limit_books,
        args.dry_run,
        args.force_fetch,
        args.force_update_existing,
        args.rewrite_book_bodies,
        args.only_buckets,
        args.skip_relations,
        args.reset_weread_content,
        args.reset_buckets,
    ]
    return args.ensure_schema and not any(sync_flags)


def ensure_reading_time_database_ids(notion: NotionClient, database_ids: dict[str, str], data_root: Path) -> None:
    missing = missing_reading_time_database_ids(database_ids)
    if not missing:
        return
    source_database_id = database_ids.get("reading_time_details")
    if not source_database_id:
        raise RuntimeError("Missing reading time database ids and no legacy reading_time_details id is available as parent source.")
    source_database = notion.retrieve_database(source_database_id)
    parent = source_database.get("parent") or {}
    if not parent:
        raise RuntimeError("Could not infer parent for split reading time databases.")
    for bucket in missing:
        created = notion.create_database(parent, NOTION_DATABASE_TITLES[bucket], full_reading_time_database_schema(database_ids, bucket))
        database_ids[bucket] = created["id"].replace("-", "")
        print(f"Created Notion database {bucket}: {created['id']}", flush=True)
    write_json(data_root / GENERATED_NOTION_IDS_FILE, database_ids)


def ensure_database_titles(notion: NotionClient, database_ids: dict[str, str]) -> None:
    for bucket, title in NOTION_DATABASE_TITLES.items():
        database_id = database_ids.get(bucket)
        if not database_id:
            continue
        database = notion.retrieve_database(database_id)
        current_title = plain_text_from_rich_text(database.get("title") or [])
        if current_title == title:
            continue
        notion.update_database_title(database_id, title)
        print(f"Renamed Notion database {bucket}: {current_title or '(untitled)'} -> {title}", flush=True)


def missing_reading_time_database_ids(database_ids: dict[str, str]) -> list[str]:
    return [bucket for bucket in READING_TIME_BUCKETS if not database_ids.get(bucket)]


def full_reading_time_database_schema(database_ids: dict[str, str], bucket: str) -> dict[str, dict]:
    schema = {}
    for name, desired in reading_time_schema_fields(database_ids).items():
        schema[name] = schema_update_payload(None, desired)
    schema["标题"] = {"title": {}}
    return schema


def target_database_schema(database_ids: dict[str, str]) -> dict[str, dict[str, dict]]:
    return {
        "books": {
            "阅读时长": {"type": "number", "schema": {"number": {}}},
            "阅读天数": {"type": "number", "schema": {"number": {}}},
            "开始阅读时间": {"type": "date", "schema": {"date": {}}},
            "最后阅读时间": {"type": "date", "schema": {"date": {}}},
            "完成时间": {"type": "date", "schema": {"date": {}}},
            "评分": {"type": "number", "schema": {"number": {}}},
            "我的评分": {
                "type": "select",
                "schema": {"select": {"options": select_schema_options(["⭐️", "⭐️⭐️⭐️", "⭐️⭐️⭐️⭐️⭐️", "未评分"])}},
            },
            "简介": {"type": "rich_text", "schema": {"rich_text": {}}},
            "豆瓣链接": {"type": "url", "schema": {"url": {}}},
            "豆瓣短评": {"type": "rich_text", "schema": {"rich_text": {}}},
        },
        "notes": {
            "类型": {"type": "select", "schema": {"select": {"options": select_schema_options(["划线", "想法"])}}},
            "chapterUid": {"type": "number", "schema": {"number": {}}},
            "range": {"type": "rich_text", "schema": {"rich_text": {}}},
            "bookmarkId": {"type": "rich_text", "schema": {"rich_text": {}}},
            "reviewId": {"type": "rich_text", "schema": {"rich_text": {}}},
            "bookVersion": {"type": "number", "schema": {"number": {}}},
            "colorStyle": {"type": "number", "schema": {"number": {}}},
            "style": {"type": "number", "schema": {"number": {}}},
            "blockId": {"type": "rich_text", "schema": {"rich_text": {}}},
            "微信读书位置链接": {"type": "url", "schema": {"url": {}}},
        },
        "reading_time_days": reading_time_schema_fields(database_ids),
    }


def reading_time_schema_fields(database_ids: dict[str, str]) -> dict[str, dict]:
    return {
        "明细ID": {"type": "rich_text", "schema": {"rich_text": {}}},
        "明细类型": {"type": "select", "schema": {"select": {"options": select_schema_options(["每日总时长"])}}},
        "粒度": {"type": "select", "schema": {"select": {"options": select_schema_options(["Day"])}}},
        "日期": {"type": "date", "schema": {"date": {}}},
        "年份键": {"type": "rich_text", "schema": {"rich_text": {}}},
        "月份键": {"type": "rich_text", "schema": {"rich_text": {}}},
        "周键": {"type": "rich_text", "schema": {"rich_text": {}}},
        "日期键": {"type": "rich_text", "schema": {"rich_text": {}}},
        "周期键": {"type": "rich_text", "schema": {"rich_text": {}}},
        "阅读秒数": {"type": "number", "schema": {"number": {}}},
        "阅读分钟": {"type": "number", "schema": {"number": {}}},
        "阅读小时": {"type": "number", "schema": {"number": {}}},
        "时长": {"type": "rich_text", "schema": {"rich_text": {}}},
        "年份": {"type": "number", "schema": {"number": {}}},
        "月份": {"type": "number", "schema": {"number": {}}},
        "排序键": {"type": "rich_text", "schema": {"rich_text": {}}},
        "是否当前年": {"type": "checkbox", "schema": {"checkbox": {}}},
        "是否当前月": {"type": "checkbox", "schema": {"checkbox": {}}},
        "标签": {"type": "rich_text", "schema": {"rich_text": {}}},
        "热力等级": {"type": "number", "schema": {"number": {}}},
        "热力图": {"type": "rich_text", "schema": {"rich_text": {}}},
        "热力标签": {"type": "select", "schema": {"select": {"options": select_schema_options(["0 无阅读", "1 轻度", "2 中等", "3 较高", "4 很高"])}}},
        "来源": {"type": "select", "schema": {"select": {"options": select_schema_options(["WeRead"])}}},
        "最后同步": {"type": "date", "schema": {"date": {}}},
    }


def select_schema_options(names: list[str]) -> list[dict]:
    colors = ["default", "gray", "brown", "orange", "yellow", "green", "blue", "purple", "pink", "red"]
    return [{"name": name, "color": colors[index % len(colors)]} for index, name in enumerate(names)]


def ensure_schema(notion: NotionClient, database_ids: dict[str, str], apply_changes: bool) -> dict:
    targets = target_database_schema(database_ids)
    summary = {"applied": apply_changes, "databases": {}}
    for bucket, required in targets.items():
        database = notion.retrieve_database(database_ids[bucket])
        existing = database.get("properties") or {}
        updates: dict[str, dict] = {}
        changes: list[dict] = []
        for name, desired in required.items():
            current = existing.get(name)
            change = database_property_change(name, current, desired)
            if not change:
                continue
            changes.append(change)
            updates[name] = schema_update_payload(current, desired)
        if apply_changes and updates:
            notion.update_database(database_ids[bucket], updates)
        summary["databases"][bucket] = {
            "databaseId": database_ids[bucket],
            "changes": changes,
            "applied": bool(apply_changes and updates),
        }
    return summary


def database_property_change(name: str, current: dict | None, desired: dict) -> dict | None:
    if not current:
        return {"property": name, "change": "missing", "desiredType": desired["type"]}
    current_type = current.get("type")
    if current_type != desired["type"]:
        return {"property": name, "change": "type_mismatch", "currentType": current_type, "desiredType": desired["type"]}
    if desired["type"] == "select":
        existing_names = {option.get("name") for option in ((current.get("select") or {}).get("options") or [])}
        desired_names = {option["name"] for option in ((desired.get("schema") or {}).get("select") or {}).get("options") or []}
        missing = sorted(desired_names - existing_names)
        if missing:
            return {"property": name, "change": "missing_select_options", "options": missing}
    if desired["type"] == "relation":
        current_relation = current.get("relation") or {}
        desired_relation = (desired.get("schema") or {}).get("relation") or {}
        if normalize_notion_id(current_relation.get("database_id") or "") != normalize_notion_id(desired_relation.get("database_id") or ""):
            return {
                "property": name,
                "change": "relation_target_mismatch",
                "currentDatabaseId": current_relation.get("database_id") or "",
                "desiredDatabaseId": desired_relation.get("database_id") or "",
            }
    return None


def normalize_notion_id(value: str) -> str:
    return str(value or "").replace("-", "")


def schema_update_payload(current: dict | None, desired: dict) -> dict:
    payload = json.loads(json.dumps(desired["schema"], ensure_ascii=False))
    if desired["type"] == "select" and current and current.get("type") == "select":
        existing = ((current.get("select") or {}).get("options") or [])
        desired_options = ((payload.get("select") or {}).get("options") or [])
        merged: dict[str, dict] = {
            option.get("name"): {"name": option.get("name"), "color": option.get("color") or "default"}
            for option in existing
            if option.get("name")
        }
        for option in desired_options:
            merged.setdefault(option["name"], option)
        payload["select"]["options"] = list(merged.values())
    return payload


def print_schema_report(summary: dict) -> None:
    total = 0
    for bucket, details in (summary.get("databases") or {}).items():
        changes = details.get("changes") or []
        total += len(changes)
        print(f"Schema {bucket}: {len(changes)} change(s)")
        for change in changes:
            print(f"  - {change}")
    if total == 0:
        print("Schema is already up to date.")


def archive_weread_content(notion: NotionClient, database_ids: dict[str, str], buckets: set[str]) -> dict:
    summary: dict[str, int] = {}
    print("Reset WeRead content: archive 来源=WeRead pages")
    for bucket in ("books", "notes", *READING_TIME_BUCKETS):
        if bucket not in buckets:
            continue
        pages = [
            page
            for page in notion.list_pages(database_ids[bucket])
            if page_select(page, "来源") == "WeRead"
        ]
        summary[bucket] = len(pages)
        for pos, page in enumerate(pages, start=1):
            log_progress(f"reset archive {bucket}", pos, len(pages))
            safe_archive_page(notion, page["id"])
    return summary


def safe_archive_page(notion: NotionClient, page_id: str) -> bool:
    try:
        notion.archive_page(page_id)
        return True
    except RuntimeError as exc:
        message = str(exc)
        if "Can't edit block that is archived" in message or "already archived" in message:
            return False
        raise


def sync_notion(
    notion: NotionClient,
    database_ids: dict[str, str],
    records: dict[str, list[dict]],
    book_body_state_path: Path,
    active_buckets: set[str],
    rewrite_book_bodies: bool = False,
    reuse_book_body_state: bool = True,
    force_update_existing: bool = False,
    skip_relations: bool = False,
) -> dict:
    summary = {
        "entities": {"created": {}, "updated": {}, "skipped": {}},
        "archived": {},
        "relations": {"updated": {}, "skipped": {}},
        "bookBodies": {"updated": 0, "skipped": 0},
    }
    entity_result = sync_entities(notion, database_ids, records, summary["entities"], summary["archived"], active_buckets, force_update_existing)
    index = entity_result.index
    sync_book_bodies(notion, database_ids, records, index, summary["bookBodies"], book_body_state_path, rewrite_book_bodies, reuse_book_body_state)
    if not skip_relations:
        sync_relations(notion, database_ids, records, index, entity_result.changed_keys, summary["relations"])
    return summary


def sync_entities(
    notion: NotionClient,
    database_ids: dict[str, str],
    records: dict[str, list[dict]],
    summary: dict,
    archive_summary: dict,
    active_buckets: set[str],
    force_update_existing: bool,
) -> EntitySyncResult:
    print("Sync entities: books")
    book_pages = upsert_records(
        notion,
        database_ids["books"],
        records["books"],
        lambda record: record["book_id"],
        lambda page: page_rich_text(page, "书籍ID"),
        lambda record, index: book_properties(record),
        cover_url=lambda record: record.get("cover") or "",
        icon_url=lambda record: record.get("cover") or "",
        summary=summary,
        bucket="books",
        archive_summary=archive_summary,
        archive_stale="books" in active_buckets,
        force_update_existing=force_update_existing,
    )
    print("Sync entities: notes")
    note_pages = upsert_records(
        notion,
        database_ids["notes"],
        records["notes"],
        lambda record: record["note_id"],
        lambda page: page_rich_text(page, "笔记ID"),
        lambda record, idx: note_properties(record, None),
        summary=summary,
        bucket="notes",
        archive_summary=archive_summary,
        archive_stale="notes" in active_buckets,
        force_update_existing=force_update_existing,
    )
    reading_time_pages: dict[str, UpsertResult] = {}
    for bucket in READING_TIME_BUCKETS:
        print(f"Sync entities: {bucket}")
        reading_time_pages[bucket] = upsert_records(
            notion,
            database_ids[bucket],
            records[bucket],
            lambda record: record["detail_id"],
            lambda page: page_rich_text(page, "明细ID"),
            lambda record, idx: reading_time_detail_properties(record, None),
            icon_url=reading_time_detail_icon_url,
            summary=summary,
            bucket=bucket,
            archive_summary=archive_summary,
            archive_stale=bucket in active_buckets,
            force_update_existing=force_update_existing,
        )
    return EntitySyncResult(
        index=PageIndex(
            book_pages.page_ids,
            note_pages.page_ids,
            reading_time_pages["reading_time_days"].page_ids,
        ),
        changed_keys={
            "books": book_pages.changed_keys,
            "notes": note_pages.changed_keys,
            "reading_time_days": reading_time_pages["reading_time_days"].changed_keys,
        },
    )


def sync_book_bodies(
    notion: NotionClient,
    database_ids: dict[str, str],
    records: dict[str, list[dict]],
    index: PageIndex,
    summary: dict,
    state_path: Path,
    rewrite_book_bodies: bool,
    reuse_book_body_state: bool,
) -> None:
    notes_by_book = group_notes_by_book(records.get("notes") or [])
    if not notes_by_book:
        return
    state = load_book_body_state(state_path) if reuse_book_body_state else {}
    body_state = state.setdefault("bookBodies", {})

    book_page_ids = dict(index.books)
    if len(book_page_ids) < len(notes_by_book):
        book_page_ids.update(
            {
                page_rich_text(page, "书籍ID"): page["id"]
                for page in notion.list_pages(database_ids["books"])
                if page_rich_text(page, "书籍ID")
            }
        )

    print("Sync book bodies: notes and highlights")
    for pos, (book_id, notes) in enumerate(sorted(notes_by_book.items()), start=1):
        log_progress("book bodies", pos, len(notes_by_book))
        page_id = book_page_ids.get(book_id)
        if not page_id:
            summary["skipped"] += 1
            continue

        body_hash = book_notes_body_hash(notes)
        saved = body_state.get(book_id) or {}
        saved_is_current = (
            saved.get("pageId") == page_id
            and saved.get("hash") == body_hash
            and saved.get("renderVersion") == BOOK_NOTES_RENDER_VERSION
            and saved.get("blockIds")
        )
        if saved_is_current and not rewrite_book_bodies:
            summary["skipped"] += 1
            continue

        try:
            print(f"  book body start {pos}/{len(notes_by_book)} book_id={book_id} notes={len(notes)} saved_blocks={len(saved.get('blockIds') or [])}", flush=True)
            children = notion.list_block_children(page_id)
            legacy_blocks = legacy_book_notes_callout_blocks(children, notes)
            legacy_delete_count = 0
            for block in legacy_blocks:
                safe_delete_block(notion, block["id"])
                legacy_delete_count += 1
            delete_count = legacy_delete_count

            if saved_is_current and not rewrite_book_bodies:
                body_state[book_id] = {**saved, "syncedAt": datetime.now(TZ).isoformat()}
                summary["updated"] += 1 if legacy_delete_count else 0
                summary["skipped"] += 0 if legacy_delete_count else 1
                write_json(state_path, state)
                print(f"  book body done {pos}/{len(notes_by_book)} book_id={book_id} deleted_legacy={legacy_delete_count} kept_blue={len(saved.get('blockIds') or [])}", flush=True)
                continue

            saved_blocks_belong_to_page = saved.get("pageId") == page_id
            if saved.get("blockIds") and saved_blocks_belong_to_page:
                if not rewrite_book_bodies:
                    summary["skipped"] += 1
                    summary.setdefault("failed", {})[book_id] = "tracked blue body differs from current hash; kept existing blue blocks"
                    write_json(state_path, state)
                    print(f"  skip book body {book_id}: tracked blue body differs from current hash; kept_blue={len(saved.get('blockIds') or [])} deleted_legacy={legacy_delete_count}", file=sys.stderr, flush=True)
                    continue
                for block_id in saved.get("blockIds") or []:
                    safe_delete_block(notion, block_id)
                    delete_count += 1

            section = None
            if not saved.get("blockIds") or rewrite_book_bodies:
                children = notion.list_block_children(page_id)
                section = managed_book_notes_section(children)
                if section and section["hash"] == body_hash and not rewrite_book_bodies:
                    summary["skipped"] += 1
                    continue
                if section and section["hash"] != body_hash and not rewrite_book_bodies:
                    summary["skipped"] += 1
                    summary.setdefault("failed", {})[book_id] = "managed blue body differs from current hash; run --rewrite-book-bodies to replace it"
                    write_json(state_path, state)
                    print(f"  skip book body {book_id}: managed blue body differs from current hash; existing blocks={len(section['blocks'])}", file=sys.stderr, flush=True)
                    continue
                if section and rewrite_book_bodies:
                    for block in section["blocks"]:
                        safe_delete_block(notion, block["id"])
                    delete_count += len(section["blocks"])
                if section is None and has_orphan_book_notes_marker(children):
                    print(f"  book body {book_id}: found incomplete managed section; keeping markers and appending blue body", file=sys.stderr)

            appended = notion.append_block_children(page_id, book_notes_blocks(notes, body_hash))
            body_state[book_id] = {
                "pageId": page_id,
                "hash": body_hash,
                "renderVersion": BOOK_NOTES_RENDER_VERSION,
                "blockIds": [block.get("id") for block in appended if block.get("id")],
                "syncedAt": datetime.now(TZ).isoformat(),
            }
            summary["updated"] += 1
            write_json(state_path, state)
            print(f"  book body done {pos}/{len(notes_by_book)} book_id={book_id} deleted={delete_count} appended={len(appended)}", flush=True)
        except RuntimeError as exc:
            summary["skipped"] += 1
            summary.setdefault("failed", {})[book_id] = str(exc)
            write_json(state_path, state)
            print(f"  skip book body {book_id}: {exc}", file=sys.stderr, flush=True)
    if body_state and not state_path.exists():
        write_json(state_path, state)


def sync_relations(
    notion: NotionClient,
    database_ids: dict[str, str],
    records: dict[str, list[dict]],
    index: PageIndex,
    changed_keys: dict[str, set[str]],
    summary: dict,
) -> None:
    for bucket in ("notes", *READING_TIME_BUCKETS):
        summary["updated"].setdefault(bucket, 0)
        summary["skipped"].setdefault(bucket, 0)
        summary.setdefault("failed", {}).setdefault(bucket, {})

    changed_note_keys = changed_keys.get("notes") or set()
    changed_book_keys = changed_keys.get("books") or set()
    note_records = relation_candidate_notes(records["notes"], changed_note_keys, changed_book_keys)
    reading_time_records_by_bucket = {
        bucket: relation_candidate_reading_time(records[bucket], changed_keys.get(bucket) or set(), changed_book_keys)
        for bucket in READING_TIME_BUCKETS
    }
    summary["skipped"]["notes"] += len(records["notes"]) - len(note_records)
    for bucket in READING_TIME_BUCKETS:
        summary["skipped"][bucket] += len(records[bucket]) - len(reading_time_records_by_bucket[bucket])
    if not note_records and not any(reading_time_records_by_bucket.values()):
        print("Sync relations: no changed note/book candidates")
        return

    book_pages = dict(index.books)
    if not book_pages:
        book_pages = {
            page_rich_text(page, "书籍ID"): page["id"]
            for page in notion.list_pages(database_ids["books"])
            if page_rich_text(page, "书籍ID")
        }

    print(f"Sync relations: notes ({len(note_records)} candidates)")
    for pos, record in enumerate(note_records, start=1):
        log_progress("relations notes", pos, len(note_records))
        page_id = index.notes.get(record["key"])
        relation_props = {}
        if record["book_id"] in book_pages:
            relation_props["书籍"] = relation_prop([book_pages[record["book_id"]]])
        if not page_id or not relation_props:
            summary["skipped"]["notes"] += 1
            continue
        page = notion.retrieve_page(page_id)
        if page and not page_needs_update(page, relation_props):
            summary["skipped"]["notes"] += 1
            continue
        relation_props["最后同步"] = date_prop(datetime.now(TZ).isoformat(), is_datetime=True)
        try:
            notion.update_page(page_id, relation_props)
        except RuntimeError as exc:
            summary["failed"]["notes"][record["key"]] = str(exc)
            summary["skipped"]["notes"] += 1
            print(f"  skip relations notes {record['key']}: {exc}", file=sys.stderr, flush=True)
            continue
        summary["updated"]["notes"] += 1

    for bucket in READING_TIME_BUCKETS:
        bucket_records = reading_time_records_by_bucket[bucket]
        print(f"Sync relations: {bucket} ({len(bucket_records)} candidates)")
        bucket_index = getattr(index, bucket)
        for pos, record in enumerate(bucket_records, start=1):
            log_progress(f"relations {bucket}", pos, len(bucket_records))
            page_id = bucket_index.get(record["key"])
            relation_props = reading_time_relation_props(record, book_pages)
            if not page_id:
                summary["skipped"][bucket] += 1
                continue
            if not relation_props:
                summary["skipped"][bucket] += 1
                continue
            page = notion.retrieve_page(page_id)
            if page and relation_props and not page_needs_update(page, relation_props):
                summary["skipped"][bucket] += 1
                continue
            relation_props["最后同步"] = date_prop(datetime.now(TZ).isoformat(), is_datetime=True)
            try:
                notion.update_page(page_id, relation_props)
            except RuntimeError as exc:
                summary["failed"][bucket][record["key"]] = str(exc)
                summary["skipped"][bucket] += 1
                print(f"  skip relations {bucket} {record['key']}: {exc}", file=sys.stderr, flush=True)
                continue
            summary["updated"][bucket] += 1


def relation_candidate_notes(records: list[dict], changed_note_keys: set[str], changed_book_keys: set[str]) -> list[dict]:
    if not changed_note_keys and not changed_book_keys:
        return []
    return [
        record
        for record in records
        if record.get("key") in changed_note_keys or record.get("book_id") in changed_book_keys
    ]


def relation_candidate_reading_time(records: list[dict], changed_record_keys: set[str], changed_book_keys: set[str]) -> list[dict]:
    if not changed_record_keys and not changed_book_keys:
        return []
    return [
        record
        for record in records
        if record.get("book_id") and (record.get("key") in changed_record_keys or record.get("book_id") in changed_book_keys)
    ]


def reading_time_relation_props(record: dict, book_pages: dict[str, str]) -> dict:
    relation_props = {}
    if record.get("book_id") and record["book_id"] in book_pages:
        relation_props["书籍"] = relation_prop([book_pages[record["book_id"]]])
    return relation_props


def test_delete_block(notion: NotionClient, books_database_id: str) -> None:
    page = notion.first_database_page(books_database_id)
    page_id = page["id"]
    marker = f"WeRead delete-block test {datetime.now(TZ).isoformat()}"
    print(f"Test DELETE /blocks using page_id={page_id}", flush=True)
    appended = notion.append_block_children(page_id, [paragraph_block(marker)])
    if not appended or not appended[0].get("id"):
        raise RuntimeError("Notion append test block did not return a block id")
    block_id = appended[0]["id"]
    print(f"  appended temporary block_id={block_id}", flush=True)
    started = time.monotonic()
    notion.delete_block(block_id)
    elapsed = time.monotonic() - started
    print(f"  deleted temporary block_id={block_id} in {elapsed:.1f}s", flush=True)


def upsert_records(
    notion: NotionClient,
    database_id: str,
    records: list[dict],
    record_lookup_key,
    page_lookup_key,
    properties_for,
    summary: dict,
    bucket: str,
    cover_url=None,
    icon_url=None,
    index: PageIndex | None = None,
    archive_summary: dict | None = None,
    archive_stale: bool = False,
    force_update_existing: bool = False,
) -> UpsertResult:
    page_ids: dict[str, str] = {}
    created_keys: set[str] = set()
    updated_keys: set[str] = set()
    summary["created"].setdefault(bucket, 0)
    summary["updated"].setdefault(bucket, 0)
    summary["skipped"].setdefault(bucket, 0)
    summary.setdefault("failed", {}).setdefault(bucket, {})
    existing_pages_by_key: dict[str, list[dict]] = {}
    for page in notion.list_pages(database_id):
        key = page_lookup_key(page)
        if key:
            existing_pages_by_key.setdefault(key, []).append(page)
    existing_by_key = {
        key: sorted(pages, key=lambda page: page.get("last_edited_time") or "", reverse=True)[0]
        for key, pages in existing_pages_by_key.items()
    }
    archived_duplicate_page_ids: set[str] = set()
    for pos, record in enumerate(records, start=1):
        log_progress(f"entities {bucket}", pos, len(records))
        lookup_key = record_lookup_key(record)
        properties = properties_for(record, index)
        cover = cover_url(record) if cover_url else ""
        icon = icon_url(record) if icon_url else ""
        if lookup_key in existing_by_key:
            existing_pages = existing_pages_by_key.get(lookup_key) or [existing_by_key[lookup_key]]
            existing_page = choose_existing_page(existing_pages, properties, cover, icon)
            for duplicate_page in existing_pages:
                duplicate_page_id = duplicate_page.get("id") or ""
                if duplicate_page_id == existing_page.get("id") or duplicate_page_id in archived_duplicate_page_ids:
                    continue
                if page_select(duplicate_page, "来源") != "WeRead":
                    continue
                safe_archive_page(notion, duplicate_page_id)
                archived_duplicate_page_ids.add(duplicate_page_id)
                archive_summary = archive_summary if archive_summary is not None else {}
                archive_summary[bucket] = archive_summary.get(bucket, 0) + 1
            page_id = existing_page["id"]
            if not force_update_existing and not page_needs_update(existing_page, properties, cover, icon):
                summary["skipped"][bucket] += 1
                page_ids[record["key"]] = page_id
                continue
            try:
                notion.update_page(page_id, properties, cover, icon)
            except RuntimeError as exc:
                summary["failed"][bucket][lookup_key] = str(exc)
                page_ids[record["key"]] = page_id
                print(f"  skip {bucket} {lookup_key}: {exc}", file=sys.stderr, flush=True)
                continue
            summary["updated"][bucket] += 1
            updated_keys.add(record["key"])
        else:
            try:
                page = notion.create_page(database_id, properties, cover, icon)
            except RuntimeError as exc:
                summary["failed"][bucket][lookup_key] = str(exc)
                print(f"  skip {bucket} {lookup_key}: {exc}", file=sys.stderr, flush=True)
                continue
            page_id = page["id"]
            existing_by_key[lookup_key] = page
            summary["created"][bucket] += 1
            created_keys.add(record["key"])
        page_ids[record["key"]] = page_id
    if archive_stale:
        archive_stale_pages(notion, existing_by_key, {record_lookup_key(record) for record in records}, archive_summary or {}, bucket)
    return UpsertResult(page_ids, created_keys, updated_keys)


def choose_existing_page(pages: list[dict], properties: dict, cover: str, icon: str) -> dict:
    for page in sorted(pages, key=lambda item: item.get("last_edited_time") or "", reverse=True):
        if not page_needs_update(page, properties, cover, icon):
            return page
    return sorted(pages, key=lambda item: item.get("last_edited_time") or "", reverse=True)[0]


def archive_stale_pages(notion: NotionClient, existing_by_key: dict[str, dict], desired_keys: set[str], summary: dict, bucket: str) -> None:
    summary.setdefault(bucket, 0)
    stale_pages = [
        page
        for key, page in existing_by_key.items()
        if key not in desired_keys and page_select(page, "来源") == "WeRead"
    ]
    if not stale_pages:
        return
    print(f"Archive stale pages: {bucket}")
    for pos, page in enumerate(stale_pages, start=1):
        log_progress(f"archive {bucket}", pos, len(stale_pages))
        notion.archive_page(page["id"])
        summary[bucket] += 1


def log_progress(label: str, pos: int, total: int) -> None:
    if pos == 1 or pos == total or pos % 100 == 0:
        print(f"  {label}: {pos}/{total}", flush=True)


def page_needs_update(page: dict, desired_properties: dict, desired_cover_url: str = "", desired_icon_url: str = "") -> bool:
    current_properties = page.get("properties") or {}
    if "最后同步" in desired_properties and not page_last_synced(page):
        return True
    for name, desired in desired_properties.items():
        if name == "最后同步":
            continue
        if notion_property_value(current_properties.get(name) or {}) != desired_property_value(desired):
            return True
    if desired_cover_url and external_url(page.get("cover")) != desired_cover_url:
        return True
    if desired_icon_url and external_url(page.get("icon")) != desired_icon_url:
        return True
    return False


def page_last_synced(page: dict) -> str:
    prop = ((page.get("properties") or {}).get("最后同步") or {})
    if prop.get("type") != "date":
        return ""
    date = prop.get("date") or {}
    return date.get("start") or ""


def desired_property_value(prop: dict):
    if "title" in prop:
        return "".join(item.get("text", {}).get("content", "") for item in prop.get("title") or [])
    if "rich_text" in prop:
        return "".join(item.get("text", {}).get("content", "") for item in prop.get("rich_text") or [])
    if "url" in prop:
        return prop.get("url") or ""
    if "number" in prop:
        return prop.get("number")
    if "select" in prop:
        select = prop.get("select") or {}
        return select.get("name") or ""
    if "checkbox" in prop:
        return bool(prop.get("checkbox"))
    if "date" in prop:
        date = prop.get("date") or {}
        return date.get("start") or ""
    if "relation" in prop:
        return sorted(item.get("id") for item in prop.get("relation") or [] if item.get("id"))
    return prop


def notion_property_value(prop: dict):
    prop_type = prop.get("type")
    if prop_type == "title":
        return "".join(item.get("plain_text") or "" for item in prop.get("title") or [])
    if prop_type == "rich_text":
        return "".join(item.get("plain_text") or "" for item in prop.get("rich_text") or [])
    if prop_type == "url":
        return prop.get("url") or ""
    if prop_type == "number":
        return prop.get("number")
    if prop_type == "select":
        select = prop.get("select") or {}
        return select.get("name") or ""
    if prop_type == "checkbox":
        return bool(prop.get("checkbox"))
    if prop_type == "date":
        date = prop.get("date") or {}
        return date.get("start") or ""
    if prop_type == "relation":
        return sorted(item.get("id") for item in prop.get("relation") or [] if item.get("id"))
    return None


def external_url(value: dict | None) -> str:
    if not value or value.get("type") != "external":
        return ""
    return (value.get("external") or {}).get("url") or ""


def load_notebooks(client: WeReadClient, raw_root: Path, source_raw_root: Path, force_fetch: bool, from_raw: bool) -> list[dict]:
    all_path = source_raw_root / "notebooks.all.json"
    if from_raw and all_path.exists():
        return load_json(all_path)
    target_path = raw_root / "notebooks.all.json"
    if target_path.exists() and not force_fetch:
        return load_json(target_path)

    books: list[dict] = []
    last_sort = None
    page = 1
    while True:
        body = {"count": 100}
        if last_sort:
            body["lastSort"] = last_sort
        data = client.api("/user/notebooks", body)
        write_json(raw_root / f"notebooks.page-{page}.json", data)
        page_books = data.get("books") or []
        books.extend(page_books)
        if not data.get("hasMore") or not page_books:
            break
        last_sort = page_books[-1].get("sort")
        page += 1
    write_json(target_path, books)
    return books


def load_shelf(client: WeReadClient, raw_root: Path, source_raw_root: Path, workspace_root: Path, force_fetch: bool, from_raw: bool) -> dict | None:
    for candidate in [
        source_raw_root / "shelf-sync.json" if from_raw else None,
        raw_root / "shelf-sync.json" if not force_fetch else None,
        find_cached_file(workspace_root, "shelf-sync.json"),
    ]:
        if candidate and candidate.exists():
            return load_json(candidate)
    if not client.api_key:
        return None
    data = client.api("/shelf/sync")
    write_json(raw_root / "shelf-sync.json", data)
    return data


def load_note_bundle(client: WeReadClient, raw_root: Path, source_raw_root: Path, notebooks: list[dict], force_fetch: bool, from_raw: bool) -> dict[str, dict]:
    def _load_one(notebook: dict) -> tuple[str, dict] | None:
        book = notebook.get("book") or {}
        book_id = str(notebook.get("bookId") or book.get("bookId") or "")
        if not book_id:
            return None
        info = load_or_fetch_json(
            client,
            raw_root,
            source_raw_root,
            f"book-info.{book_id}.json",
            "/book/info",
            {"bookId": book_id},
            force_fetch,
            from_raw,
            default={},
        )
        bookmarks = load_or_fetch_json(
            client,
            raw_root,
            source_raw_root,
            f"bookmarklist.{book_id}.json",
            "/book/bookmarklist",
            {"bookId": book_id},
            force_fetch,
            from_raw,
            default={},
        )
        reviews = load_reviews(client, raw_root, source_raw_root, book_id, force_fetch, from_raw)
        return book_id, {"info": info or {}, "bookmarks": bookmarks or {}, "reviews": reviews}

    bundle: dict[str, dict] = {}
    try:
        with ThreadPoolExecutor(max_workers=WEREAD_MAX_WORKERS) as executor:
            futures = [executor.submit(_load_one, notebook) for notebook in notebooks]
            raw_results = [future.result() for future in futures]
        results = [r for r in raw_results if r is not None]
        title_by_id: dict[str, str] = {}
        for notebook in notebooks:
            book = notebook.get("book") or {}
            book_id = str(notebook.get("bookId") or book.get("bookId") or "")
            if book_id:
                title_by_id[book_id] = clean_text(book.get("title") or f"Book {book_id}")
        for index, (book_id, data) in enumerate(results, start=1):
            title = title_by_id.get(book_id, book_id)
            print(f"[{index}/{len(results)}] 读取微信读书笔记数据: {title}", flush=True)
            bundle[book_id] = data
        return bundle
    except Exception:
        pass

    # Fall back to sequential execution
    bundle.clear()
    for index, notebook in enumerate(notebooks, start=1):
        result = _load_one(notebook)
        if result is None:
            continue
        book_id, data = result
        book = notebook.get("book") or {}
        title = clean_text(book.get("title") or f"Book {book_id}")
        print(f"[{index}/{len(notebooks)}] 读取微信读书笔记数据: {title}", flush=True)
        bundle[book_id] = data
    return bundle


def load_progress_bundle(client: WeReadClient, raw_root: Path, source_raw_root: Path, book_ids: set[str], force_fetch: bool, from_raw: bool) -> dict[str, dict]:
    def _load_one(book_id: str) -> tuple[str, dict]:
        progress = load_or_fetch_json(
            client,
            raw_root,
            source_raw_root,
            f"book-progress.{book_id}.json",
            "/book/getprogress",
            {"bookId": book_id},
            force_fetch,
            from_raw,
            default={},
        )
        return book_id, progress or {}

    bundle: dict[str, dict] = {}
    sorted_ids = sorted(book_ids)
    try:
        with ThreadPoolExecutor(max_workers=WEREAD_MAX_WORKERS) as executor:
            futures = [executor.submit(_load_one, book_id) for book_id in sorted_ids]
            results = [future.result() for future in futures]
        for index, (book_id, progress) in enumerate(results, start=1):
            print(f"[{index}/{len(results)}] 读取微信读书阅读进度: {book_id}", flush=True)
            bundle[book_id] = progress
        return bundle
    except Exception:
        pass

    # Fall back to sequential execution
    bundle.clear()
    for index, book_id in enumerate(sorted_ids, start=1):
        print(f"[{index}/{len(sorted_ids)}] 读取微信读书阅读进度: {book_id}", flush=True)
        bundle[book_id] = _load_one(book_id)[1]
    return bundle


def load_or_fetch_json(
    client: WeReadClient,
    raw_root: Path,
    source_raw_root: Path,
    file_name: str,
    api_name: str,
    params: dict,
    force_fetch: bool,
    from_raw: bool,
    default=None,
):
    source_path = source_raw_root / file_name
    target_path = raw_root / file_name
    if from_raw and source_path.exists():
        return load_json(source_path)
    if target_path.exists() and not force_fetch:
        return load_json(target_path)
    if not client.api_key:
        return default
    try:
        data = client.api(api_name, params)
    except RuntimeError as exc:
        print(f"  {api_name} failed for {params}: {exc}", file=sys.stderr)
        return default
    write_json(target_path, data)
    return data


def load_reviews(client: WeReadClient, raw_root: Path, source_raw_root: Path, book_id: str, force_fetch: bool, from_raw: bool) -> list[dict]:
    if from_raw:
        return load_reviews_from_raw(source_raw_root, book_id)
    existing = [] if force_fetch else load_reviews_from_raw(raw_root, book_id)
    if existing:
        return existing
    if not client.api_key:
        return []

    reviews: list[dict] = []
    synckey = 0
    page = 1
    while True:
        data = client.api("/review/list/mine", {"bookid": book_id, "synckey": synckey, "count": 100})
        write_json(raw_root / f"reviews.{book_id}.page-{page}.json", data)
        page_reviews = data.get("reviews") or []
        reviews.extend(page_reviews)
        if not data.get("hasMore") or not page_reviews:
            return reviews
        synckey = data.get("synckey", 0)
        page += 1




def build_records(
    notebooks: list[dict],
    note_bundle: dict[str, dict],
    progress_bundle: dict[str, dict],
    shelf: dict | None,
    shelf_groups_by_book_id: dict[str, list[str]],
    reading_bundle: dict,
) -> dict[str, list[dict]]:
    now = datetime.now(TZ).isoformat()
    shelf_book_ids = shelf_book_id_set(shelf)
    notebooks = filter_notebooks_by_book_ids(notebooks, shelf_book_ids)
    reading_time_days = build_reading_records(reading_bundle, now)
    books = build_book_records(notebooks, note_bundle, progress_bundle, shelf, shelf_groups_by_book_id, reading_bundle, shelf_book_ids, now)
    notes = build_note_records(notebooks, note_bundle, shelf_book_ids, now)
    return {
        "books": books,
        "notes": notes,
        "reading_time_days": reading_time_days,
    }


def build_book_records(
    notebooks: list[dict],
    note_bundle: dict[str, dict],
    progress_bundle: dict[str, dict],
    shelf: dict | None,
    shelf_groups_by_book_id: dict[str, list[str]],
    reading_bundle: dict,
    shelf_book_ids: set[str],
    synced_at: str,
) -> list[dict]:
    by_id: dict[str, dict] = {}
    for notebook in notebooks:
        raw_book = notebook.get("book") or {}
        book_id = str(notebook.get("bookId") or raw_book.get("bookId") or "")
        if not book_id or book_id not in shelf_book_ids:
            continue
        info = (note_bundle.get(book_id) or {}).get("info") or {}
        progress = ((progress_bundle.get(book_id) or {}).get("book")) or {}
        book = {**raw_book, **info}
        bookmarks = ((note_bundle.get(book_id) or {}).get("bookmarks") or {}).get("updated") or []
        by_id[book_id] = {
            "key": book_id,
            "book_id": book_id,
            "name": clean_text(book.get("title") or f"Book {book_id}"),
            "author": clean_text(book.get("author") or ""),
            "isbn": clean_text(book.get("isbn") or ""),
            "cover": clean_text(book.get("cover") or raw_book.get("cover") or ""),
            "category": clean_text(book.get("category") or ""),
            "shelf_groups": shelf_groups_by_book_id.get(book_id, []),
            "reading_progress": first_number(progress, notebook, "progress", "readingProgress") or 0,
            "reading_status": reading_status(notebook, book, progress),
            "highlight_count": len(bookmarks) or number_or_zero(notebook.get("noteCount")),
            "review_count": number_or_zero(notebook.get("reviewCount")),
            "bookmark_count": number_or_zero(notebook.get("bookmarkCount")),
            "total_note_count": total_note_count(notebook),
            "reading_time": first_number(progress, {}, "readingTime", "recordReadingTime") or first_number(book, notebook, "readingTime"),
            "reading_days": first_number(book, notebook, "totalReadDay"),
            "start_reading_date": first_date(progress, book, "startReadingTime", "beginReadingDate", "readingBookDate"),
            "last_reading_date": first_date(progress, book, "updateTime", "lastReadingDate", "readUpdateTime", "lectureReadUpdateTime"),
            "finish_date": first_date(progress, book, "finishTime", "finishedDate", "finishTime"),
            "rating": number_or_none(book.get("newRating")),
            "my_rating": my_rating_label(book, notebook),
            "intro": clean_text(book.get("intro") or ""),
            "weread_link": f"weread://reading?bId={book_id}",
            "synced_at": synced_at,
        }

    for book in (shelf or {}).get("books", []):
        book_id = str(book.get("bookId") or "")
        if book_id and book_id in shelf_book_ids and book_id not in by_id:
            progress = ((progress_bundle.get(book_id) or {}).get("book")) or {}
            by_id[book_id] = sparse_book_record(book_id, book, progress, shelf_groups_by_book_id, synced_at)

    for album in (shelf or {}).get("albums", []):
        book_id = str(album.get("albumId") or album.get("bookId") or "")
        if book_id and book_id in shelf_book_ids and book_id not in by_id:
            progress = ((progress_bundle.get(book_id) or {}).get("book")) or {}
            by_id[book_id] = sparse_book_record(book_id, album, progress, shelf_groups_by_book_id, synced_at)

    for book in iter_reading_books(reading_bundle):
        book_id = str(book.get("bookId") or book.get("albumId") or "")
        if book_id and book_id in shelf_book_ids and book_id not in by_id:
            progress = ((progress_bundle.get(book_id) or {}).get("book")) or {}
            by_id[book_id] = sparse_book_record(book_id, book, progress, shelf_groups_by_book_id, synced_at)

    for book_id, stats in book_reading_stats(reading_bundle).items():
        if book_id not in by_id:
            continue
        record = by_id[book_id]
        record["reading_time"] = record.get("reading_time") or stats.get("reading_time")
        if stats.get("intro") and not record.get("intro"):
            record["intro"] = stats["intro"]

    return sorted(by_id.values(), key=lambda record: (record["name"], record["book_id"]))


def sparse_book_record(book_id: str, book: dict, progress: dict, shelf_groups_by_book_id: dict[str, list[str]], synced_at: str) -> dict:
    title = clean_text(book.get("title") or book.get("name") or f"Book {book_id}")
    return {
        "key": book_id,
        "book_id": book_id,
        "name": title,
        "author": clean_text(book.get("author") or book.get("authorName") or ""),
        "isbn": clean_text(book.get("isbn") or ""),
        "cover": clean_text(book.get("cover") or ""),
        "category": clean_text(book.get("category") or ""),
        "shelf_groups": shelf_groups_by_book_id.get(book_id, []),
        "reading_progress": first_number(progress, {}, "progress") or (100 if number_or_zero(book.get("finishReading")) else 0),
        "reading_status": reading_status({}, book, progress),
        "highlight_count": 0,
        "review_count": 0,
        "bookmark_count": 0,
        "total_note_count": 0,
        "reading_time": first_number(progress, {}, "readingTime", "recordReadingTime") or first_number(book, {}, "readingTime"),
        "reading_days": first_number(book, {}, "totalReadDay"),
        "start_reading_date": first_date(progress, book, "startReadingTime", "beginReadingDate", "readingBookDate"),
        "last_reading_date": first_date(progress, book, "updateTime", "lastReadingDate", "readUpdateTime", "lectureReadUpdateTime"),
        "finish_date": first_date(progress, book, "finishTime", "finishedDate", "finishTime"),
        "rating": number_or_none(book.get("newRating")),
        "my_rating": my_rating_label(book, {}),
        "intro": clean_text(book.get("intro") or ""),
        "weread_link": f"weread://reading?bId={book_id}",
        "synced_at": synced_at,
    }


def iter_reading_books(reading_bundle: dict):
    datasets = [reading_bundle.get("overall") or {}]
    datasets.extend((reading_bundle.get("annual") or {}).values())
    datasets.extend((reading_bundle.get("monthly") or {}).values())
    for data in datasets:
        for item in data.get("readLongest") or []:
            book = item.get("book") or item.get("albumInfo") or {}
            if book:
                yield book


def book_reading_stats(reading_bundle: dict) -> dict[str, dict]:
    stats: dict[str, dict] = {}
    for item in (reading_bundle.get("overall") or {}).get("readLongest") or []:
        book = item.get("book") or item.get("albumInfo") or {}
        book_id = str(book.get("bookId") or book.get("albumId") or "")
        if not book_id:
            continue
        stats[book_id] = {
            "reading_time": number_or_none(item.get("readTime")),
            "intro": clean_text(book.get("intro") or ""),
        }
    return stats


def build_note_records(notebooks: list[dict], note_bundle: dict[str, dict], shelf_book_ids: set[str], synced_at: str) -> list[dict]:
    records: list[dict] = []
    for notebook in notebooks:
        raw_book = notebook.get("book") or {}
        book_id = str(notebook.get("bookId") or raw_book.get("bookId") or "")
        if not book_id or book_id not in shelf_book_ids:
            continue
        bundle = note_bundle.get(book_id) or {}
        bookmarks = bundle.get("bookmarks") or {}
        chapter_by_uid = {str(ch.get("chapterUid")): ch for ch in bookmarks.get("chapters") or []}
        for mark in bookmarks.get("updated") or []:
            created = date_from_timestamp(mark.get("createTime"))
            note_id = f"highlight:{mark.get('bookmarkId') or book_id + ':' + str(mark.get('chapterUid')) + ':' + str(mark.get('range'))}"
            chapter = chapter_by_uid.get(str(mark.get("chapterUid"))) or {}
            content = clean_text(mark.get("markText") or "")
            chapter_uid = number_or_none(mark.get("chapterUid"))
            mark_range = clean_text(mark.get("range") or "")
            records.append({
                "key": note_id,
                "note_id": note_id,
                "name": note_title(content),
                "type": "划线",
                "book_id": book_id,
                "chapter": clean_text(chapter.get("title") or mark.get("chapterName") or ""),
                "content": content,
                "related_text": "",
                "created_date": created,
                "created_year": int(created[:4]) if created else None,
                "created_month": created[:7] if created else "",
                "star": None,
                "chapter_uid": chapter_uid,
                "range": mark_range,
                "bookmark_id": clean_text(mark.get("bookmarkId") or ""),
                "review_id": "",
                "book_version": number_or_none(mark.get("bookVersion")),
                "color_style": number_or_none(mark.get("colorStyle")),
                "style": number_or_none(mark.get("style")),
                "block_id": clean_text(mark.get("blockId") or ""),
                "position_link": weread_position_link(book_id, chapter_uid, mark_range),
                "synced_at": synced_at,
            })
        for item in bundle.get("reviews") or []:
            review = item.get("review") or item
            if not review:
                continue
            created = date_from_timestamp(review.get("createTime"))
            review_id = review.get("reviewId") or review.get("id") or f"{book_id}:{review.get('createTime')}:{hash_text(review.get('content') or '')}"
            content = clean_text(review.get("content") or "")
            related = clean_text(review.get("abstract") or "")
            chapter_uid = number_or_none(review.get("chapterUid"))
            review_range = clean_text(review.get("range") or "")
            records.append({
                "key": f"review:{review_id}",
                "note_id": f"review:{review_id}",
                "name": note_title(content or related),
                "type": "想法",
                "book_id": book_id,
                "chapter": clean_text(review.get("chapterName") or "整本书"),
                "content": content,
                "related_text": related,
                "created_date": created,
                "created_year": int(created[:4]) if created else None,
                "created_month": created[:7] if created else "",
                "star": number_or_none(review.get("star")),
                "chapter_uid": chapter_uid,
                "range": review_range,
                "bookmark_id": "",
                "review_id": clean_text(review.get("reviewId") or review.get("id") or ""),
                "book_version": number_or_none(review.get("bookVersion")),
                "color_style": number_or_none(review.get("colorStyle")),
                "style": number_or_none(review.get("style")),
                "block_id": clean_text(review.get("blockId") or ""),
                "position_link": weread_position_link(book_id, chapter_uid, review_range),
                "synced_at": synced_at,
            })
    return records


def build_reading_records(reading_bundle: dict, synced_at: str) -> list[dict]:
    reading_time_days: list[dict] = []
    for date, item in sorted((reading_bundle.get("days") or {}).items()):
        seconds = number_or_zero(item.get("seconds"))
        if seconds <= 0:
            continue
        week_key = iso_week(date)
        level = heat_level(seconds)
        row = {
            "key": f"day:{date}",
            "detail_id": f"day:{date}",
            "name": date,
            "detail_type": "每日总时长",
            "grain": "Day",
            "date": date,
            "year_key": date[:4],
            "month_key": date[:7],
            "week_key": week_key,
            "date_key": date,
            "period_key": date,
            "book_id": "",
            "book_title": "",
            "author": "",
            "read_seconds": seconds,
            "read_minutes": round(seconds / 60, 2),
            "read_hours": round(seconds / 3600, 2),
            "duration_text": format_duration(seconds),
            "rank": None,
            "tags": "",
            "heat_level": level,
            "heat_cell": heat_cell(level),
            "heat_label": heat_label(level),
            "synced_at": synced_at,
        }
        row.update(reading_time_dashboard_fields(row))
        reading_time_days.append(row)
    return reading_time_days


def period_record(key: str, period_type: str, start_date: str, end_date: str, data: dict, synced_at: str, day_seconds: dict[str, int] | None = None) -> dict:
    seconds_by_day = period_day_seconds(key, period_type, day_seconds or {})
    total_seconds = sum(seconds_by_day.values()) or number_or_zero(data.get("totalReadTime"))
    level = heat_level(total_seconds) if period_type == "Day" else None
    record = {
        "key": key,
        "name": {"overall": "Overall"}.get(key, key),
        "period_key": key,
        "period_type": period_type,
        "start_date": start_date,
        "end_date": end_date,
        "total_read_seconds": total_seconds,
        "read_days": len([seconds for seconds in seconds_by_day.values() if seconds > 0]),
        "duration_text": format_duration(total_seconds) if total_seconds else "",
        "heatmap": period_heatmap(key, period_type, seconds_by_day),
        "heat_level": level,
        "synced_at": synced_at,
    }
    record.update(period_dashboard_fields(key, period_type))
    return record


def book_time_detail_records(period_key: str, period_type: str, items: list[dict], shelf_book_ids: set[str], synced_at: str) -> list[dict]:
    rows: list[dict] = []
    for rank, item in enumerate(items, start=1):
        book = item.get("book") or item.get("albumInfo") or {}
        book_id = str(book.get("bookId") or book.get("albumId") or "")
        if not book_id or book_id not in shelf_book_ids:
            continue
        title = clean_text(book.get("title") or book.get("name") or "未知书籍")
        seconds = number_or_zero(item.get("readTime"))
        detail_type = {
            "Month": "月度书籍排行",
            "Year": "年度书籍排行",
            "Overall": "总览书籍排行",
        }.get(period_type, "月度书籍排行")
        grain = period_type
        detail_id = {
            "Month": f"book:month:{period_key}:{book_id}",
            "Year": f"book:year:{period_key}:{book_id}",
            "Overall": f"book:overall:{book_id}",
        }.get(period_type, f"book:{period_key}:{book_id}")
        row = {
            "key": detail_id,
            "detail_id": detail_id,
            "name": {"Overall": "Overall"}.get(period_key, period_key),
            "detail_type": detail_type,
            "grain": grain,
            "date": "",
            "year_key": period_key if period_type == "Year" else period_key[:4] if period_type == "Month" else "",
            "month_key": period_key if period_type == "Month" else "",
            "week_key": "",
            "date_key": "",
            "period_key": period_key,
            "book_id": book_id,
            "book_title": title,
            "author": clean_text(book.get("author") or book.get("authorName") or ""),
            "read_seconds": seconds,
            "read_minutes": round(seconds / 60, 2),
            "read_hours": round(seconds / 3600, 2),
            "duration_text": format_duration(seconds),
            "rank": rank,
            "tags": "、".join(item.get("tags") or []),
            "heat_level": None,
            "heat_cell": "",
            "heat_label": "",
            "synced_at": synced_at,
        }
        row.update(reading_time_dashboard_fields(row))
        rows.append(row)
    return rows


def book_properties(record: dict) -> dict:
    return {
        "书名": title_prop(record["name"]),
        "书籍ID": rich_text_prop(record["book_id"]),
        "作者": rich_text_prop(record["author"]),
        "ISBN": rich_text_prop(record["isbn"]),
        "封面": url_prop(record["cover"]),
        "分类": rich_text_prop(record["category"]),
        "书架分组": rich_text_prop("、".join(record["shelf_groups"])),
        "阅读进度": number_prop(record["reading_progress"]),
        "阅读状态": select_prop(record["reading_status"]),
        "划线数": number_prop(record["highlight_count"]),
        "想法数": number_prop(record["review_count"]),
        "书签数": number_prop(record["bookmark_count"]),
        "笔记总数": number_prop(record["total_note_count"]),
        "阅读时长": number_prop(record.get("reading_time")),
        "阅读天数": number_prop(record.get("reading_days")),
        "开始阅读时间": date_prop(record.get("start_reading_date")),
        "最后阅读时间": date_prop(record.get("last_reading_date")),
        "完成时间": date_prop(record.get("finish_date")),
        "评分": number_prop(record.get("rating")),
        "我的评分": select_prop(record.get("my_rating") or ""),
        "简介": rich_text_prop(record.get("intro") or ""),
        "微信读书链接": url_prop(record["weread_link"]),
        "来源": select_prop("WeRead"),
        "最后同步": date_prop(record["synced_at"], is_datetime=True),
    }


def note_properties(record: dict, index: PageIndex | None) -> dict:
    props = {
        "标题": title_prop(record["name"]),
        "笔记ID": rich_text_prop(record["note_id"]),
        "类型": select_prop(record["type"]),
        "书籍ID": rich_text_prop(record["book_id"]),
        "章节": rich_text_prop(record["chapter"]),
        "内容": rich_text_prop(record["content"]),
        "相关原文": rich_text_prop(record["related_text"]),
        "创建日期": date_prop(record["created_date"]),
        "创建年份": number_prop(record["created_year"]),
        "创建月份": rich_text_prop(record["created_month"]),
        "评分": number_prop(record["star"]),
        "chapterUid": number_prop(record.get("chapter_uid")),
        "range": rich_text_prop(record.get("range")),
        "bookmarkId": rich_text_prop(record.get("bookmark_id")),
        "reviewId": rich_text_prop(record.get("review_id")),
        "bookVersion": number_prop(record.get("book_version")),
        "colorStyle": number_prop(record.get("color_style")),
        "style": number_prop(record.get("style")),
        "blockId": rich_text_prop(record.get("block_id")),
        "微信读书位置链接": url_prop(record.get("position_link")),
        "来源": select_prop("WeRead"),
        "最后同步": date_prop(record["synced_at"], is_datetime=True),
    }
    if index and record["book_id"] in index.books:
        props["书籍"] = relation_prop([index.books[record["book_id"]]])
    return props


def reading_period_properties(record: dict) -> dict:
    return {
        "周期": title_prop(record["name"]),
        "周期键": rich_text_prop(record["period_key"]),
        "周期类型": select_prop(record["period_type"]),
        "开始日期": date_prop(record["start_date"]),
        "结束日期": date_prop(record["end_date"]),
        "总阅读秒数": number_prop(record.get("total_read_seconds")),
        "阅读天数": number_prop(record.get("read_days")),
        "总阅读时长": rich_text_prop(record.get("duration_text")),
        "阅读热力图": rich_text_prop(record.get("heatmap")),
        "热力等级": number_prop(record.get("heat_level")),
        "年份": number_prop(record.get("year")),
        "月份": number_prop(record.get("month")),
        "周序号": number_prop(record.get("week")),
        "月份键": rich_text_prop(record.get("month_key")),
        "周键": rich_text_prop(record.get("week_key")),
        "排序键": rich_text_prop(record.get("sort_key")),
        "是否当前周期": checkbox_prop(record.get("is_current_period")),
        "来源": select_prop("WeRead"),
        "最后同步": date_prop(record["synced_at"], is_datetime=True),
    }


def reading_time_detail_properties(record: dict, index: PageIndex | None) -> dict:
    props = {
        "标题": title_prop(record["name"]),
        "明细ID": rich_text_prop(record["detail_id"]),
        "明细类型": select_prop(record["detail_type"]),
        "粒度": select_prop(record["grain"]),
        "日期": date_prop(record["date"]),
        "年份键": rich_text_prop(record["year_key"]),
        "月份键": rich_text_prop(record["month_key"]),
        "周键": rich_text_prop(record.get("week_key")),
        "日期键": rich_text_prop(record.get("date_key")),
        "周期键": rich_text_prop(record["period_key"]),
        "书籍ID": rich_text_prop(record["book_id"]),
        "书名": rich_text_prop(record["book_title"]),
        "作者": rich_text_prop(record["author"]),
        "阅读秒数": number_prop(record["read_seconds"]),
        "阅读分钟": number_prop(record["read_minutes"]),
        "阅读小时": number_prop(record["read_hours"]),
        "时长": rich_text_prop(record["duration_text"]),
        "排名": number_prop(record["rank"]),
        "年份": number_prop(record.get("year")),
        "月份": number_prop(record.get("month")),
        "排序键": rich_text_prop(record.get("sort_key")),
        "是否当前年": checkbox_prop(record.get("is_current_year")),
        "是否当前月": checkbox_prop(record.get("is_current_month")),
        "标签": rich_text_prop(record["tags"]),
        "热力等级": number_prop(record.get("heat_level")),
        "热力图": rich_text_prop(record.get("heat_cell")),
        "热力标签": select_prop(record.get("heat_label") or ""),
        "来源": select_prop("WeRead"),
        "最后同步": date_prop(record["synced_at"], is_datetime=True),
    }
    if index and record.get("book_id") in index.books:
        props["书籍"] = relation_prop([index.books[record["book_id"]]])
    return props


def reading_time_detail_icon_url(record: dict) -> str:
    if record.get("grain") == "Day" and record.get("date"):
        return wolai_icon_url(2, date=record["date"])
    return reading_period_icon_url({"period_key": record.get("period_key") or "", "period_type": record.get("grain") or ""})


def reading_period_icon_url(record: dict) -> str:
    period_key = record.get("period_key") or record.get("key") or ""
    period_type = record.get("period_type") or period_type_from_key(period_key)
    if period_type == "Day" and re.fullmatch(r"\d{4}-\d{2}-\d{2}", period_key):
        return wolai_icon_url(2, date=period_key)
    if period_type == "Month" and re.fullmatch(r"\d{4}-\d{2}", period_key):
        return wolai_icon_url(4, date=f"{period_key}-15")
    if period_type == "Year" and re.fullmatch(r"\d{4}", period_key):
        return wolai_icon_url(9, content=period_key)
    if period_type == "Week" and re.fullmatch(r"\d{4}-W\d{2}", period_key):
        return wolai_icon_url(10, date=iso_week_monday(period_key))
    return wolai_icon_url(9, content="总")


def group_notes_by_book(notes: list[dict]) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = {}
    for note in notes:
        book_id = note.get("book_id") or ""
        if not book_id:
            continue
        grouped.setdefault(book_id, []).append(note)
    for book_notes in grouped.values():
        book_notes.sort(key=lambda item: (item.get("created_date") or "", item.get("chapter") or "", item.get("note_id") or ""))
    return grouped


def book_notes_body_hash(notes: list[dict]) -> str:
    payload = {
        "renderVersion": BOOK_NOTES_RENDER_VERSION,
        "notes": [
            {
                "id": note.get("note_id") or "",
                "type": note.get("type") or "",
                "date": note.get("created_date") or "",
                "chapter": note.get("chapter") or "",
                "content": note.get("content") or "",
                "related": note.get("related_text") or "",
            }
            for note in notes
        ],
    }
    return hash_text(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def book_notes_blocks(notes: list[dict], body_hash: str) -> list[dict]:
    blocks: list[dict] = []
    highlights = [note for note in notes if note.get("type") == "划线"]
    thoughts = [note for note in notes if note.get("type") == "想法"]
    if highlights:
        blocks.append(heading_block(2, "划线"))
        blocks.extend(note_callout_block(note) for note in highlights)
    if thoughts:
        blocks.append(heading_block(2, "想法"))
        blocks.extend(note_callout_block(note) for note in thoughts)
    return blocks


def note_callout_block(note: dict) -> dict:
    chapter = note.get("chapter") or "未分章节"
    children: list[dict] = []
    related = clean_text(note.get("related_text") or "")
    content = clean_text(note.get("content") or "")
    if related:
        children.extend(quote_blocks(related))
    if content:
        children.extend(paragraph_blocks(content))
    if not children:
        children.append(paragraph_block(note.get("name") or "笔记"))
    return {
        "object": "block",
        "type": "callout",
        "callout": {
            "rich_text": block_rich_text(chapter, bold=True),
            "icon": {"type": "emoji", "emoji": "📝"},
            "color": BOOK_NOTES_CALLOUT_COLOR,
            "children": children,
        },
    }


def legacy_book_notes_callout_blocks(children: list[dict], notes: list[dict]) -> list[dict]:
    note_chapters = {note.get("chapter") or "未分章节" for note in notes}
    legacy_blocks: list[dict] = []
    for block in children:
        block_type = block.get("type") or ""
        text = block_plain_text(block)
        if block_type != "callout":
            continue
        callout = block.get("callout") or {}
        if callout.get("color") not in LEGACY_BOOK_NOTES_CALLOUT_COLORS:
            continue
        if text in note_chapters:
            legacy_blocks.append(block)
    return legacy_blocks


def managed_book_notes_section(children: list[dict]) -> dict | None:
    start_index = -1
    body_hash = ""
    for index, block in enumerate(children):
        text = block_plain_text(block)
        if text.startswith(BOOK_NOTES_MARKER_PREFIX):
            start_index = index
            match = re.search(r"hash:([0-9]+)", text)
            body_hash = match.group(1) if match else ""
            break
    if start_index < 0:
        return None

    end_index = -1
    for index in range(start_index + 1, len(children)):
        if block_plain_text(children[index]).startswith(BOOK_NOTES_END_MARKER):
            end_index = index
            break
    if end_index < 0:
        return None

    if start_index > 0 and block_plain_text(children[start_index - 1]) == OLD_BOOK_NOTES_HEADING:
        start_index -= 1
    return {"blocks": children[start_index : end_index + 1], "hash": body_hash}


def safe_delete_block(notion: NotionClient, block_id: str) -> None:
    try:
        notion.delete_block(block_id)
    except RuntimeError as exc:
        message = str(exc)
        if (
            "HTTP 404" not in message
            and "Could not find block" not in message
            and "Can't edit block that is archived" not in message
            and "archived ancestor" not in message
        ):
            raise


def has_orphan_book_notes_marker(children: list[dict]) -> bool:
    has_start = any(block_plain_text(block).startswith(BOOK_NOTES_MARKER_PREFIX) for block in children)
    has_end = any(block_plain_text(block).startswith(BOOK_NOTES_END_MARKER) for block in children)
    return has_start != has_end


def heading_block(level: int, text: str) -> dict:
    block_type = f"heading_{level}"
    return {
        "object": "block",
        "type": block_type,
        block_type: {"rich_text": block_rich_text(text)},
    }


def paragraph_blocks(text: str) -> list[dict]:
    return [paragraph_block(chunk) for chunk in text_chunks(text, 1900, 200)]


def quote_blocks(text: str) -> list[dict]:
    return [
        {
            "object": "block",
            "type": "quote",
            "quote": {"rich_text": block_rich_text(chunk), "color": "default"},
        }
        for chunk in text_chunks(text, 1900, 200)
    ]


def paragraph_block(text: str, color: str = "default") -> dict:
    return {
        "object": "block",
        "type": "paragraph",
        "paragraph": {"rich_text": block_rich_text(text), "color": color},
    }


def block_rich_text(text: str, bold: bool = False) -> list[dict]:
    return [
        {
            "type": "text",
            "text": {"content": chunk},
            "annotations": {"bold": bold, "italic": False, "strikethrough": False, "underline": False, "code": False, "color": "default"},
        }
        for chunk in text_chunks(text, 1900, 20)
    ]


def block_plain_text(block: dict) -> str:
    block_type = block.get("type") or ""
    rich_text = ((block.get(block_type) or {}).get("rich_text") or [])
    return "".join(item.get("plain_text") or (item.get("text") or {}).get("content") or "" for item in rich_text)


def period_type_from_key(period_key: str) -> str:
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", period_key):
        return "Day"
    if re.fullmatch(r"\d{4}-\d{2}", period_key):
        return "Month"
    if re.fullmatch(r"\d{4}", period_key):
        return "Year"
    if re.fullmatch(r"\d{4}-W\d{2}", period_key):
        return "Week"
    return "Overall"


def iso_week_monday(period_key: str) -> str:
    year, week = period_key.split("-W", 1)
    return datetime.fromisocalendar(int(year), int(week), 1).strftime("%Y-%m-%d")


def wolai_icon_url(icon_type: int, date: str = "", content: str = "", color: str = "red") -> str:
    params = {"type": str(icon_type), "locale": "cn", "pro": "0", "color": color}
    if date:
        params["date"] = date
    if content:
        params["content"] = content
    return "https://api.wolai.com/v1/icon?" + urllib.parse.urlencode(params)


def title_prop(value: str) -> dict:
    return {"title": [{"type": "text", "text": {"content": truncate(value, 2000)}}]}


def rich_text_prop(value: str | None) -> dict:
    text = "" if value is None else str(value)
    return {"rich_text": [{"type": "text", "text": {"content": chunk}} for chunk in text_chunks(text, 1900, 10)]}


def url_prop(value: str | None) -> dict:
    return {"url": value or None}


def number_prop(value) -> dict:
    return {"number": value if value is not None else None}


def select_prop(value: str) -> dict:
    if not value:
        return {"select": None}
    return {"select": {"name": value}}


def checkbox_prop(value) -> dict:
    return {"checkbox": bool(value)}


def date_prop(value: str | None, is_datetime: bool = False) -> dict:
    if not value:
        return {"date": None}
    if is_datetime:
        return {"date": {"start": value}}
    return {"date": {"start": value[:10]}}


def relation_prop(page_ids: list[str]) -> dict:
    return {"relation": [{"id": page_id} for page_id in page_ids if page_id]}


def plain_text_from_rich_text(chunks: list[dict]) -> str:
    return "".join(chunk.get("plain_text") or "" for chunk in chunks)


def page_title(page: dict, property_name: str) -> str:
    chunks = ((page.get("properties") or {}).get(property_name) or {}).get("title") or []
    return plain_text_from_rich_text(chunks)


def page_rich_text(page: dict, property_name: str) -> str:
    chunks = ((page.get("properties") or {}).get(property_name) or {}).get("rich_text") or []
    return plain_text_from_rich_text(chunks)


def page_select(page: dict, property_name: str) -> str:
    prop = ((page.get("properties") or {}).get(property_name) or {})
    select = prop.get("select") or {}
    return select.get("name") or ""


def load_notion_ids(config_path: str) -> dict[str, str]:
    ids = dict(DEFAULT_NOTION_IDS)
    if config_path:
        ids.update(load_json(Path(config_path)))
    else:
        user_config = Path.home() / ".weread-notion-ids.json"
        if user_config.exists():
            ids.update(load_json(user_config))
        else:
            generated = find_cached_file(Path.cwd(), GENERATED_NOTION_IDS_FILE)
            if generated:
                ids.update(load_json(generated))
    return ids


def write_records(records_root: Path, records: dict[str, list[dict]]) -> None:
    generated_buckets = set(DEFAULT_NOTION_IDS) | LEGACY_BUCKETS | ACTIVE_BUCKETS
    for bucket in generated_buckets - set(records):
        stale_path = records_root / f"{bucket}.json"
        if stale_path.exists():
            stale_path.unlink()
    for name, values in records.items():
        write_json(records_root / f"{name}.json", values)


def parse_only_buckets(value: str) -> set[str]:
    buckets = {item.strip() for item in value.split(",") if item.strip()}
    unknown = buckets - set(DEFAULT_NOTION_IDS) - ACTIVE_BUCKETS - LEGACY_BUCKETS
    if unknown:
        raise SystemExit(f"Unknown --only-buckets value: {', '.join(sorted(unknown))}")
    return buckets


def parse_reset_buckets(value: str) -> set[str]:
    if not value.strip():
        return set(ACTIVE_BUCKETS)
    buckets = parse_only_buckets(value)
    legacy = buckets & LEGACY_BUCKETS
    if legacy:
        raise SystemExit(f"Legacy buckets cannot be reset with --reset-buckets: {', '.join(sorted(legacy))}")
    return buckets


def select_sync_records(records: dict[str, list[dict]], selected_buckets: set[str]) -> dict[str, list[dict]]:
    if not selected_buckets:
        return records
    return {name: (values if name in selected_buckets else []) for name, values in records.items()}


def should_sync_heatmap(skip_heatmap: bool, selected_buckets: set[str]) -> bool:
    if skip_heatmap:
        return False
    return not selected_buckets or "reading_time_days" in selected_buckets


def render_reading_heatmap_artifacts(records_root: Path, data_root: Path, year: int) -> dict:
    import render_reading_heatmap as heatmap

    input_path = records_root / "reading_time_days.json"
    day_values = heatmap.load_day_values(input_path)
    values_by_day = {
        value.day: value.seconds
        for value in day_values
        if value.day.year == year and value.seconds > 0
    }
    minutes = [int(round(seconds / 60)) for seconds in values_by_day.values()]
    thresholds = heatmap.minute_thresholds(minutes, None)
    svg_path = data_root / f"reading-heatmap-{year}.svg"
    png_path = data_root / f"reading-heatmap-{year}.png"
    json_path = data_root / f"github-poster-reading-{year}.json"
    title = f"{year} WeRead Reading Heatmap"

    json_path.write_text(
        json.dumps(heatmap.github_json(values_by_day, year), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    svg_path.write_text(
        heatmap.render_svg(
            values_by_day=values_by_day,
            year=year,
            title=title,
            me="WeRead",
            thresholds=thresholds,
            cell_size=12,
            cell_gap=3,
            track_color=heatmap.DEFAULT_COLORS["empty"],
            special_color1=heatmap.DEFAULT_COLORS["level3"],
            special_color2=heatmap.DEFAULT_COLORS["level4"],
        ),
        encoding="utf-8",
    )
    png_written = heatmap.render_png(
        values_by_day=values_by_day,
        year=year,
        title=title,
        me="WeRead",
        thresholds=thresholds,
        cell_size=12,
        cell_gap=3,
        track_color=heatmap.DEFAULT_COLORS["empty"],
        special_color1=heatmap.DEFAULT_COLORS["level3"],
        special_color2=heatmap.DEFAULT_COLORS["level4"],
        output=png_path,
    )
    image_path = png_path if png_written else svg_path
    summary = {
        "year": year,
        "input": str(input_path),
        "svg": str(svg_path),
        "json": str(json_path),
        "image": str(image_path),
        "readingDays": sum(1 for value in values_by_day.values() if value > 0),
    }
    if png_written:
        summary["png"] = str(png_path)
    else:
        summary["png"] = ""
        summary["pngSkipped"] = "Pillow is not installed"
    print(f"Rendered reading heatmap: {image_path}", flush=True)
    return summary


def sync_reading_heatmap_to_dashboard(
    notion: NotionClient,
    database_ids: dict[str, str],
    heatmap_summary: dict,
    year: int,
    dashboard_page_id: str,
    heading_text: str = "",
) -> dict:
    image_path = Path(heatmap_summary["image"])
    if not image_path.exists():
        raise FileNotFoundError(image_path)
    page_id = dashboard_page_id or configured_dashboard_page_id(database_ids) or infer_reading_dashboard_page_id(notion, database_ids)
    heading_text = heading_text or f"{year} 阅读热力图"
    removed = remove_existing_heatmap_blocks(notion, page_id, heading_text)
    content_type = mimetypes.guess_type(str(image_path))[0] or "image/png"
    upload_id = notion.create_file_upload(image_path.name, content_type)
    notion.send_file_upload(upload_id, image_path, content_type)
    notion.request(
        "PATCH",
        f"/blocks/{page_id}/children",
        {
            "children": [
                heading_block(2, heading_text),
                {"type": "image", "image": {"type": "file_upload", "file_upload": {"id": upload_id}}},
            ]
        },
        notion_version=NOTION_FILE_UPLOAD_VERSION,
    )
    print(f"Inserted reading heatmap into dashboard page {page_id}; removed old blocks: {removed}", flush=True)
    return {"pageId": page_id, "image": str(image_path), "removedBlocks": removed}


def configured_dashboard_page_id(database_ids: dict[str, str]) -> str:
    for key in ("reading_dashboard", "reading_dashboard_page", "reading_dashboard_page_id", "dashboard", "dashboard_page", "dashboard_page_id"):
        value = clean_text(database_ids.get(key) or "")
        if value:
            return value
    return ""


def infer_reading_dashboard_page_id(notion: NotionClient, database_ids: dict[str, str]) -> str:
    database_id = database_ids.get("reading_time_days") or database_ids.get("reading_time_details") or ""
    if not database_id:
        raise RuntimeError("reading_time_days database id is missing; cannot infer dashboard page.")
    database = notion.retrieve_database(database_id)
    parent = database.get("parent") or {}
    if parent.get("type") == "page_id" and parent.get("page_id"):
        return parent["page_id"]
    raise RuntimeError(f"Could not infer dashboard page from reading_time_days parent: {parent}")


def remove_existing_heatmap_blocks(notion: NotionClient, page_id: str, heading_text: str) -> int:
    children = notion.list_block_children(page_id)
    removed = 0
    index = 0
    while index < len(children):
        block = children[index]
        if block.get("type") == "heading_2" and block_plain_text(block) == heading_text:
            safe_delete_block(notion, block["id"])
            removed += 1
            next_index = index + 1
            if next_index < len(children) and children[next_index].get("type") == "image":
                safe_delete_block(notion, children[next_index]["id"])
                removed += 1
            index = next_index + 1
            continue
        index += 1
    return removed



def reading_status(notebook: dict, book: dict, progress_book: dict | None = None) -> str:
    progress_book = progress_book or {}
    marked_status = number_or_zero(first_non_empty(book, notebook, "markedStatus"))
    if (
        number_or_zero(progress_book.get("finishTime")) > 0
        or number_or_zero(progress_book.get("progress")) >= 100
        or marked_status == 4
        or number_or_zero(book.get("finishReading")) == 1
    ):
        return "已读"
    progress = number_or_zero(first_non_empty(progress_book, notebook, "progress", "readingProgress"))
    if progress >= 100:
        return "已读"
    if (
        number_or_zero(progress_book.get("isStartReading")) == 1
        or progress > 0
        or number_or_zero(first_non_empty(progress_book, book, "readingTime", "recordReadingTime")) >= 60
        or number_or_zero(first_non_empty(progress_book, book, "updateTime", "readUpdateTime", "lectureReadUpdateTime")) > 0
        or number_or_zero(book.get("readUpdateTime")) > 0
        or number_or_zero(book.get("lectureReadUpdateTime")) > 0
    ):
        return "在读"
    return "未读"


def first_non_empty(primary: dict, secondary: dict, *keys: str):
    for source in (primary, secondary):
        for key in keys:
            value = source.get(key)
            if value not in (None, "", []):
                return value
    return None


def first_number(primary: dict, secondary: dict, *keys: str) -> int | None:
    value = first_non_empty(primary, secondary, *keys)
    return number_or_none(value)


def first_date(primary: dict, secondary: dict, *keys: str) -> str:
    for source in (primary, secondary):
        for key in keys:
            value = source.get(key)
            if value in (None, "", []):
                continue
            parsed = date_from_maybe_timestamp(value)
            if parsed:
                return parsed
    return ""


def my_rating_label(book: dict, notebook: dict) -> str:
    detail = book.get("newRatingDetail") or notebook.get("newRatingDetail") or {}
    rating = clean_text(detail.get("myRating") or detail.get("myRatingText") or "")
    mapping = {
        "poor": "⭐️",
        "fair": "⭐️⭐️⭐️",
        "good": "⭐️⭐️⭐️⭐️⭐️",
        "1": "⭐️",
        "3": "⭐️⭐️⭐️",
        "5": "⭐️⭐️⭐️⭐️⭐️",
    }
    if rating in mapping:
        return mapping[rating]
    numeric = number_or_none(detail.get("myRating") or book.get("myRating") or notebook.get("myRating"))
    if numeric:
        if numeric <= 2:
            return "⭐️"
        if numeric <= 4:
            return "⭐️⭐️⭐️"
        return "⭐️⭐️⭐️⭐️⭐️"
    if reading_status(notebook, book) == "已读":
        return "未评分"
    return ""


def month_end(month_key: str) -> str:
    year, month = map(int, month_key.split("-"))
    next_month = datetime(year + (1 if month == 12 else 0), 1 if month == 12 else month + 1, 1, tzinfo=timezone.utc)
    last_day = (next_month - datetime(year, month, 1, tzinfo=timezone.utc)).days
    return f"{month_key}-{last_day:02d}"


def iso_week(date: str) -> str:
    parsed = datetime.fromisoformat(date)
    year, week, _ = parsed.isocalendar()
    return f"{year}-W{week:02d}"


def current_period_keys() -> dict[str, str]:
    today = datetime.now(TZ)
    date_key = format_date(today)
    return {
        "year": date_key[:4],
        "month": date_key[:7],
        "week": iso_week(date_key),
        "day": date_key,
    }


def period_dashboard_fields(period_key: str, period_type: str) -> dict:
    current = current_period_keys()
    year = None
    month = None
    week = None
    month_key = ""
    week_key = ""
    sort_key = period_key
    if period_type == "Year" and re.fullmatch(r"\d{4}", period_key):
        year = int(period_key)
    elif period_type == "Month" and re.fullmatch(r"\d{4}-\d{2}", period_key):
        year = int(period_key[:4])
        month = int(period_key[5:7])
        month_key = period_key
    elif period_type == "Week" and re.fullmatch(r"\d{4}-W\d{2}", period_key):
        year = int(period_key[:4])
        week = int(period_key[-2:])
        week_key = period_key
        start_date, _ = iso_week_range(period_key)
        month_key = start_date[:7]
        sort_key = start_date
    elif period_type == "Day" and re.fullmatch(r"\d{4}-\d{2}-\d{2}", period_key):
        year = int(period_key[:4])
        month = int(period_key[5:7])
        month_key = period_key[:7]
        week_key = iso_week(period_key)
    elif period_type == "Overall":
        sort_key = "0000-overall"

    current_key_by_type = {
        "Year": current["year"],
        "Month": current["month"],
        "Week": current["week"],
        "Day": current["day"],
    }
    return {
        "year": year,
        "month": month,
        "week": week,
        "month_key": month_key,
        "week_key": week_key,
        "sort_key": sort_key,
        "is_current_period": current_key_by_type.get(period_type) == period_key,
    }


def reading_time_dashboard_fields(record: dict) -> dict:
    current = current_period_keys()
    year_key = clean_text(record.get("year_key") or "")
    month_key = clean_text(record.get("month_key") or "")
    date_key = clean_text(record.get("date_key") or "")
    period_key = clean_text(record.get("period_key") or "")
    sort_key = date_key or period_key
    year = int(year_key) if re.fullmatch(r"\d{4}", year_key) else None
    month = int(month_key[5:7]) if re.fullmatch(r"\d{4}-\d{2}", month_key) else None
    return {
        "year": year,
        "month": month,
        "sort_key": sort_key,
        "is_current_year": year_key == current["year"],
        "is_current_month": month_key == current["month"],
    }


def iso_week_range(period_key: str) -> tuple[str, str]:
    monday = datetime.fromisoformat(iso_week_monday(period_key))
    sunday = monday + timedelta(days=6)
    return monday.strftime("%Y-%m-%d"), sunday.strftime("%Y-%m-%d")


def period_day_seconds(period_key: str, period_type: str, day_seconds: dict[str, int]) -> dict[str, int]:
    if not day_seconds:
        return {}
    if period_type == "Day":
        return {period_key: day_seconds.get(period_key, 0)} if period_key in day_seconds else {}
    if period_type == "Week":
        start_date, end_date = iso_week_range(period_key)
        return {
            date: seconds
            for date, seconds in day_seconds.items()
            if start_date <= date <= end_date
        }
    if period_type == "Month":
        return {date: seconds for date, seconds in day_seconds.items() if date.startswith(f"{period_key}-")}
    if period_type == "Year":
        return {date: seconds for date, seconds in day_seconds.items() if date.startswith(f"{period_key}-")}
    return day_seconds if period_key == "overall" else {}


def period_heatmap(period_key: str, period_type: str, seconds_by_day: dict[str, int]) -> str:
    if not seconds_by_day:
        return ""
    if period_type == "Day":
        return heat_cell(heat_level(next(iter(seconds_by_day.values()))))
    if period_type == "Week":
        start_date, _ = iso_week_range(period_key)
        start = datetime.fromisoformat(start_date)
        return "".join(heat_cell(heat_level(seconds_by_day.get((start + timedelta(days=offset)).strftime("%Y-%m-%d"), 0))) for offset in range(7))
    if period_type == "Month":
        start = datetime.fromisoformat(f"{period_key}-01")
        days = int(month_end(period_key)[-2:])
        cells = [
            heat_cell(heat_level(seconds_by_day.get((start + timedelta(days=offset)).strftime("%Y-%m-%d"), 0)))
            for offset in range(days)
        ]
        return "\n".join("".join(cells[index : index + 7]) for index in range(0, len(cells), 7))
    if period_type == "Year":
        rows = []
        for month in range(1, 13):
            month_key = f"{period_key}-{month:02d}"
            row = period_heatmap(month_key, "Month", {date: seconds for date, seconds in seconds_by_day.items() if date.startswith(f"{month_key}-")})
            rows.append(f"{month:02d} {row.replace(chr(10), ' ')}")
        return "\n".join(rows)
    return ""


def heat_cell(level: int) -> str:
    return ["□", "▁", "▃", "▅", "█"][max(0, min(4, int(level)))]


def heat_label(level: int) -> str:
    return {
        0: "0 无阅读",
        1: "1 轻度",
        2: "2 中等",
        3: "3 较高",
        4: "4 很高",
    }[max(0, min(4, int(level)))]


def weread_position_link(book_id: str, chapter_uid: int | None, range_value: str) -> str:
    if not book_id or chapter_uid is None or not range_value:
        return ""
    match = re.fullmatch(r"\s*(\d+)\s*-\s*(\d+)\s*", range_value)
    if not match:
        return ""
    params = {
        "bId": book_id,
        "chapterUid": str(chapter_uid),
        "rangeStart": match.group(1),
        "rangeEnd": match.group(2),
    }
    return "weread://reading?" + urllib.parse.urlencode(params)


def note_heat_level(count: int) -> int:
    if count <= 0:
        return 0
    if count < 3:
        return 1
    if count < 8:
        return 2
    if count < 15:
        return 3
    return 4


class TeeStream:
    def __init__(self, stream, log_file):
        self.stream = stream
        self.log_file = log_file

    def write(self, value: str) -> int:
        self.stream.write(value)
        self.log_file.write(value)
        return len(value)

    def flush(self) -> None:
        self.stream.flush()
        self.log_file.flush()

    def isatty(self) -> bool:
        return False


class SyncLogger:
    """Encapsulates file-backed logging with sys.stdout/stderr tee."""

    def __init__(self, log_path: Path):
        log_path.parent.mkdir(parents=True, exist_ok=True)
        self._file_handle = log_path.open("a", encoding="utf-8")
        self._original_stdout: TextIO | None = None
        self._original_stderr: TextIO | None = None

    def start(self) -> None:
        timestamp = datetime.now(TZ).isoformat()
        self._file_handle.write(f"\n===== sync log started {timestamp} =====\n")
        self._file_handle.flush()
        self._original_stdout = sys.stdout
        self._original_stderr = sys.stderr
        sys.stdout = TeeStream(self._original_stdout, self._file_handle)
        sys.stderr = TeeStream(self._original_stderr, self._file_handle)

    def close(self) -> None:
        if self._original_stdout is not None:
            sys.stdout = self._original_stdout
        if self._original_stderr is not None:
            sys.stderr = self._original_stderr
        self._file_handle.close()

    def log_detail(self, message: str) -> None:
        self._file_handle.write(f"[{datetime.now(TZ).isoformat()}] {message}\n")
        self._file_handle.flush()


def load_book_body_state(state_path: Path) -> dict:
    if state_path.exists():
        return load_json(state_path)

    data_root = state_path.parent.parent.parent
    if not data_root.exists():
        return {}

    candidates = sorted(
        (
            path
            for path in data_root.glob("*/notion-sync/book-body-state.json")
            if path != state_path and path.is_file()
        ),
        reverse=True,
    )
    for candidate in candidates:
        try:
            state = load_json(candidate)
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(state.get("bookBodies"), dict):
            return state
    return {}


if __name__ == "__main__":
    raise SystemExit(main())
