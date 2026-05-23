#!/usr/bin/env python3
from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

WEREAD_ENDPOINT = "https://i.weread.qq.com/api/agent/gateway"
WEREAD_SKILL_VERSION = "1.0.3"
NOTION_API = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"
TZ = ZoneInfo("Asia/Shanghai")
OLD_BOOK_NOTES_HEADING = "笔记与划线"
BOOK_NOTES_MARKER_PREFIX = "WeRead 自动同步内容"
BOOK_NOTES_END_MARKER = "WeRead 自动同步结束"
BOOK_NOTES_CALLOUT_COLOR = "blue_background"
BOOK_NOTES_RENDER_VERSION = "book-body-v3-split-highlights-notes"


DEFAULT_NOTION_IDS = {
    "books": "5a1ff4b2f629403b8b8cceae547c83f9",
    "notes": "a0431ace3e934b858ef27539f6b86535",
    "reading_periods": "4415abf7f09d4676bc75c5cdb73ee819",
    "reading_time_details": "19863eb4a7304f8d91f9d09582bfcdaa",
}

LEGACY_BUCKETS = {"reading_days", "period_book_time", "daily_activity"}


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync WeRead data into Notion databases.")
    parser.add_argument("--config", default="", help="Optional JSON file overriding Notion database ids.")
    parser.add_argument("--from-raw", default="", help="Reuse Obsidian raw data directory instead of fetching notes again.")
    parser.add_argument("--reading-time-raw", default="", help="Reuse reading-time raw directory instead of fetching reading stats.")
    parser.add_argument("--limit-books", type=int, default=0, help="Only sync the first N books, useful for testing.")
    parser.add_argument("--dry-run", action="store_true", help="Build records and write local artifacts without writing Notion.")
    parser.add_argument("--force-fetch", action="store_true", help="Ignore local notion-sync raw cache and call WeRead again.")
    parser.add_argument("--force-update-existing", action="store_true", help="Update existing Notion pages even when no field changed.")
    parser.add_argument("--rewrite-book-bodies", action="store_true", help="Rewrite book page note/highlight blocks even when note content did not change.")
    parser.add_argument("--only-buckets", default="", help="Comma-separated record buckets to sync, e.g. books,notes,reading_periods,reading_time_details.")
    parser.add_argument("--skip-relations", action="store_true", help="Skip relation patching after entity sync.")
    args = parser.parse_args()

    workspace_root = Path.cwd()
    run_date = format_date(datetime.now(TZ))
    data_root = workspace_root / "weread-reading-data" / run_date / "notion-sync"
    raw_root = data_root / "raw"
    records_root = data_root / "records"
    raw_root.mkdir(parents=True, exist_ok=True)
    records_root.mkdir(parents=True, exist_ok=True)

    notion_ids = load_notion_ids(args.config)
    source_raw_root = Path(args.from_raw) if args.from_raw else raw_root
    reading_time_raw = Path(args.reading_time_raw) if args.reading_time_raw else raw_root / "reading-time"
    reading_time_raw.mkdir(parents=True, exist_ok=True)

    weread_key = os.environ.get("WEREAD_API_KEY", "")
    notion_token = os.environ.get("NOTION_TOKEN", "")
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
    reading_bundle = load_reading_bundle(weread, reading_time_raw, args.force_fetch)

    records = build_records(notebooks, note_bundle, shelf, shelf_groups_by_book_id, reading_bundle)
    write_records(records_root, records)

    selected_buckets = parse_only_buckets(args.only_buckets)
    sync_records = select_sync_records(records, selected_buckets)
    active_buckets = selected_buckets or set(DEFAULT_NOTION_IDS)

    summary = {
        "syncedAt": datetime.now(TZ).isoformat(),
        "dryRun": args.dry_run,
        "databaseIds": notion_ids,
        "selectedBuckets": sorted(selected_buckets) if selected_buckets else [],
        "counts": {name: len(values) for name, values in records.items()},
        "syncCounts": {name: len(values) for name, values in sync_records.items()},
    }

    if args.dry_run:
        write_json(data_root / "summary.json", summary)
        print(f"Built Notion records in {records_root}")
        return 0

    notion = NotionClient(notion_token)
    sync_summary = sync_notion(
        notion,
        notion_ids,
        sync_records,
        book_body_state_path=data_root / "book-body-state.json",
        active_buckets=active_buckets,
        rewrite_book_bodies=args.rewrite_book_bodies,
        force_update_existing=args.force_update_existing,
        skip_relations=args.skip_relations,
    )
    summary["notion"] = sync_summary
    write_json(data_root / "summary.json", summary)
    print(f"Synced WeRead data into Notion. Summary: {data_root / 'summary.json'}")
    return 0


class WeReadClient:
    def __init__(self, api_key: str):
        self.api_key = api_key

    def api(self, api_name: str, params: dict | None = None) -> dict:
        payload = json.dumps(
            {"api_name": api_name, **(params or {}), "skill_version": WEREAD_SKILL_VERSION},
            ensure_ascii=False,
        ).encode("utf-8")
        request = urllib.request.Request(
            WEREAD_ENDPOINT,
            data=payload,
            method="POST",
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                text = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"{api_name} HTTP {exc.code}: {text[:300]}") from exc

        data = json.loads(text)
        if data.get("upgrade_info"):
            upgrade = data["upgrade_info"]
            raise RuntimeError(f"skill upgrade required: {upgrade.get('message') or upgrade}")
        if data.get("errcode") not in (None, 0):
            raise RuntimeError(f"{api_name} errcode {data.get('errcode')}: {data.get('errmsg') or data.get('message') or 'unknown error'}")
        return data


class NotionClient:
    def __init__(self, token: str):
        self.token = token
        self._last_request_at = 0.0

    def request(self, method: str, path: str, payload: dict | None = None) -> dict:
        self._throttle()
        data = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(
            f"{NOTION_API}{path}",
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "Notion-Version": NOTION_VERSION,
            },
        )
        for attempt in range(6):
            try:
                with urllib.request.urlopen(request, timeout=60) as response:
                    self._last_request_at = time.monotonic()
                    text = response.read().decode("utf-8")
                    return json.loads(text) if text else {}
            except urllib.error.HTTPError as exc:
                text = exc.read().decode("utf-8", errors="replace")
                if exc.code in (429, 502, 503, 504) and attempt < 5:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise RuntimeError(f"Notion {method} {path} HTTP {exc.code}: {text[:500]}") from exc
            except (urllib.error.URLError, http.client.RemoteDisconnected, TimeoutError, socket.timeout) as exc:
                if attempt < 5:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise RuntimeError(f"Notion {method} {path} network error: {exc}") from exc

        raise RuntimeError(f"Notion {method} {path} failed after retries")

    def _throttle(self) -> None:
        elapsed = time.monotonic() - self._last_request_at
        if elapsed < 0.35:
            time.sleep(0.35 - elapsed)

    def list_pages(self, database_id: str) -> list[dict]:
        results: list[dict] = []
        payload: dict = {"page_size": 100}
        while True:
            data = self.request("POST", f"/databases/{database_id}/query", payload)
            results.extend(data.get("results") or [])
            if not data.get("has_more"):
                return results
            payload["start_cursor"] = data.get("next_cursor")

    def create_page(self, database_id: str, properties: dict, cover_url: str = "", icon_url: str = "") -> dict:
        payload: dict = {"parent": {"database_id": database_id}, "properties": properties}
        if cover_url:
            payload["cover"] = {"type": "external", "external": {"url": cover_url}}
        if icon_url:
            payload["icon"] = {"type": "external", "external": {"url": icon_url}}
        return self.request("POST", "/pages", payload)

    def update_page(self, page_id: str, properties: dict, cover_url: str = "", icon_url: str = "") -> dict:
        payload: dict = {"properties": properties}
        if cover_url:
            payload["cover"] = {"type": "external", "external": {"url": cover_url}}
        if icon_url:
            payload["icon"] = {"type": "external", "external": {"url": icon_url}}
        return self.request("PATCH", f"/pages/{page_id}", payload)

    def archive_page(self, page_id: str) -> dict:
        return self.request("PATCH", f"/pages/{page_id}", {"archived": True})

    def list_block_children(self, block_id: str) -> list[dict]:
        results: list[dict] = []
        query = "?page_size=100"
        while True:
            data = self.request("GET", f"/blocks/{block_id}/children{query}")
            results.extend(data.get("results") or [])
            if not data.get("has_more"):
                return results
            cursor = urllib.parse.quote(data.get("next_cursor") or "")
            query = f"?page_size=100&start_cursor={cursor}"

    def append_block_children(self, block_id: str, children: list[dict]) -> list[dict]:
        appended: list[dict] = []
        for batch in list_chunks(children, 80):
            data = self.request("PATCH", f"/blocks/{block_id}/children", {"children": batch})
            appended.extend(data.get("results") or [])
        return appended

    def delete_block(self, block_id: str) -> None:
        self.request("DELETE", f"/blocks/{block_id}")


@dataclass
class PageIndex:
    books: dict[str, str]
    notes: dict[str, str]
    reading_periods: dict[str, str]
    reading_time_details: dict[str, str]


def sync_notion(
    notion: NotionClient,
    database_ids: dict[str, str],
    records: dict[str, list[dict]],
    book_body_state_path: Path,
    active_buckets: set[str],
    rewrite_book_bodies: bool = False,
    force_update_existing: bool = False,
    skip_relations: bool = False,
) -> dict:
    summary = {
        "entities": {"created": {}, "updated": {}, "skipped": {}},
        "archived": {},
        "relations": {"updated": {}, "skipped": {}},
        "bookBodies": {"updated": 0, "skipped": 0},
    }
    index = sync_entities(notion, database_ids, records, summary["entities"], summary["archived"], active_buckets, force_update_existing)
    sync_book_bodies(notion, database_ids, records, index, summary["bookBodies"], book_body_state_path, rewrite_book_bodies)
    if not skip_relations:
        sync_relations(notion, database_ids, records, index, summary["relations"])
    return summary


def sync_entities(
    notion: NotionClient,
    database_ids: dict[str, str],
    records: dict[str, list[dict]],
    summary: dict,
    archive_summary: dict,
    active_buckets: set[str],
    force_update_existing: bool,
) -> PageIndex:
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
    print("Sync entities: reading_periods")
    period_pages = upsert_records(
        notion,
        database_ids["reading_periods"],
        records["reading_periods"],
        lambda record: record["period_key"],
        lambda page: page_rich_text(page, "周期键"),
        lambda record, index: reading_period_properties(record),
        icon_url=reading_period_icon_url,
        summary=summary,
        bucket="reading_periods",
        archive_summary=archive_summary,
        archive_stale=False,
        force_update_existing=force_update_existing,
    )
    print("Sync entities: reading_time_details")
    reading_time_detail_pages = upsert_records(
        notion,
        database_ids["reading_time_details"],
        records["reading_time_details"],
        lambda record: record["detail_id"],
        lambda page: page_rich_text(page, "明细ID"),
        lambda record, idx: reading_time_detail_properties(record, None),
        icon_url=reading_time_detail_icon_url,
        summary=summary,
        bucket="reading_time_details",
        archive_summary=archive_summary,
        archive_stale="reading_time_details" in active_buckets,
        force_update_existing=force_update_existing,
    )
    return PageIndex(book_pages, note_pages, period_pages, reading_time_detail_pages)


def sync_book_bodies(
    notion: NotionClient,
    database_ids: dict[str, str],
    records: dict[str, list[dict]],
    index: PageIndex,
    summary: dict,
    state_path: Path,
    rewrite_book_bodies: bool,
) -> None:
    notes_by_book = group_notes_by_book(records.get("notes") or [])
    if not notes_by_book:
        return
    state = load_json(state_path) if state_path.exists() else {}
    body_state = state.setdefault("bookBodies", {})

    book_pages = dict(index.books)
    if len(book_pages) < len(notes_by_book):
        book_pages.update(
            {
                page_rich_text(page, "书籍ID"): page["id"]
                for page in notion.list_pages(database_ids["books"])
                if page_rich_text(page, "书籍ID")
            }
        )

    print("Sync book bodies: notes and highlights")
    for pos, (book_id, notes) in enumerate(sorted(notes_by_book.items()), start=1):
        log_progress("book bodies", pos, len(notes_by_book))
        page_id = book_pages.get(book_id)
        if not page_id:
            summary["skipped"] += 1
            continue

        body_hash = book_notes_body_hash(notes)
        children = notion.list_block_children(page_id)
        section = managed_book_notes_section(children)
        saved = body_state.get(book_id) or {}
        if section and section["hash"] == body_hash and not rewrite_book_bodies:
            summary["skipped"] += 1
            continue
        if not section and saved.get("hash") == body_hash and not rewrite_book_bodies:
            summary["skipped"] += 1
            continue
        if section is None and has_orphan_book_notes_marker(children):
            print(f"  skip book body {book_id}: found incomplete managed section", file=sys.stderr)
            summary["skipped"] += 1
            continue
        for block_id in saved.get("blockIds") or []:
            safe_delete_block(notion, block_id)
        if section:
            for block in section["blocks"]:
                safe_delete_block(notion, block["id"])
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


def sync_relations(notion: NotionClient, database_ids: dict[str, str], records: dict[str, list[dict]], index: PageIndex, summary: dict) -> None:
    for bucket in ("notes", "reading_time_details"):
        summary["updated"].setdefault(bucket, 0)
        summary["skipped"].setdefault(bucket, 0)

    book_pages = {
        page_rich_text(page, "书籍ID"): page["id"]
        for page in notion.list_pages(database_ids["books"])
        if page_rich_text(page, "书籍ID")
    }
    period_pages = {
        page_rich_text(page, "周期键"): page["id"]
        for page in notion.list_pages(database_ids["reading_periods"])
        if page_rich_text(page, "周期键")
    }
    note_pages = {
        page_rich_text(page, "笔记ID"): page
        for page in notion.list_pages(database_ids["notes"])
        if page_rich_text(page, "笔记ID")
    }
    reading_time_detail_pages = {
        page_rich_text(page, "明细ID"): page
        for page in notion.list_pages(database_ids["reading_time_details"])
        if page_rich_text(page, "明细ID")
    }

    print("Sync relations: notes")
    for pos, record in enumerate(records["notes"], start=1):
        log_progress("relations notes", pos, len(records["notes"]))
        page = note_pages.get(record["key"])
        page_id = (page or {}).get("id") or index.notes.get(record["key"])
        relation_props = {}
        if record["book_id"] in book_pages:
            relation_props["书籍"] = relation_prop([book_pages[record["book_id"]]])
        if not page_id or not relation_props:
            summary["skipped"]["notes"] += 1
            continue
        if page and not page_needs_update(page, relation_props):
            summary["skipped"]["notes"] += 1
            continue
        relation_props["最后同步"] = date_prop(datetime.now(TZ).isoformat(), is_datetime=True)
        notion.update_page(page_id, relation_props)
        summary["updated"]["notes"] += 1

    print("Sync relations: reading_time_details")
    for pos, record in enumerate(records["reading_time_details"], start=1):
        log_progress("relations reading_time_details", pos, len(records["reading_time_details"]))
        page = reading_time_detail_pages.get(record["key"])
        page_id = (page or {}).get("id") or index.reading_time_details.get(record["key"])
        relation_props = {}
        if record.get("book_id") and record["book_id"] in book_pages:
            relation_props["书籍"] = relation_prop([book_pages[record["book_id"]]])
        if record.get("year_key") and record["year_key"] in period_pages:
            relation_props["年"] = relation_prop([period_pages[record["year_key"]]])
        if record.get("month_key") and record["month_key"] in period_pages:
            relation_props["月"] = relation_prop([period_pages[record["month_key"]]])
        if not page_id:
            summary["skipped"]["reading_time_details"] += 1
            continue
        if page and relation_props and not page_needs_update(page, relation_props):
            summary["skipped"]["reading_time_details"] += 1
            continue
        if not relation_props:
            summary["skipped"]["reading_time_details"] += 1
            continue
        relation_props["最后同步"] = date_prop(datetime.now(TZ).isoformat(), is_datetime=True)
        notion.update_page(page_id, relation_props)
        summary["updated"]["reading_time_details"] += 1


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
) -> dict[str, str]:
    page_ids: dict[str, str] = {}
    summary["created"].setdefault(bucket, 0)
    summary["updated"].setdefault(bucket, 0)
    summary["skipped"].setdefault(bucket, 0)
    existing_by_key = {
        key: page
        for page in notion.list_pages(database_id)
        if (key := page_lookup_key(page))
    }
    for pos, record in enumerate(records, start=1):
        log_progress(f"entities {bucket}", pos, len(records))
        lookup_key = record_lookup_key(record)
        properties = properties_for(record, index)
        cover = cover_url(record) if cover_url else ""
        icon = icon_url(record) if icon_url else ""
        if lookup_key in existing_by_key:
            existing_page = existing_by_key[lookup_key]
            page_id = existing_page["id"]
            if not force_update_existing and not page_needs_update(existing_page, properties, cover, icon):
                summary["skipped"][bucket] += 1
                page_ids[record["key"]] = page_id
                continue
            notion.update_page(page_id, properties, cover, icon)
            summary["updated"][bucket] += 1
        else:
            page = notion.create_page(database_id, properties, cover, icon)
            page_id = page["id"]
            existing_by_key[lookup_key] = page
            summary["created"][bucket] += 1
        page_ids[record["key"]] = page_id
    if archive_stale:
        archive_stale_pages(notion, existing_by_key, {record_lookup_key(record) for record in records}, archive_summary or {}, bucket)
    return page_ids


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
    bundle: dict[str, dict] = {}
    for index, notebook in enumerate(notebooks, start=1):
        book = notebook.get("book") or {}
        book_id = str(notebook.get("bookId") or book.get("bookId") or "")
        if not book_id:
            continue
        title = clean_text(book.get("title") or f"Book {book_id}")
        print(f"[{index}/{len(notebooks)}] 读取微信读书笔记数据: {title}")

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
        bundle[book_id] = {"info": info or {}, "bookmarks": bookmarks or {}, "reviews": reviews}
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
    except Exception as exc:
        print(f"  {api_name} failed for {params}: {exc}", file=sys.stderr)
        return default
    write_json(target_path, data)
    return data


def load_reviews(client: WeReadClient, raw_root: Path, source_raw_root: Path, book_id: str, force_fetch: bool, from_raw: bool) -> list[dict]:
    if from_raw:
        reviews = load_reviews_from_raw(source_raw_root, book_id)
        if reviews:
            return reviews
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


def load_reading_bundle(client: WeReadClient, raw_root: Path, force_fetch: bool) -> dict:
    overall = cached_weread_api(client, raw_root, "overall.json", "/readdata/detail", {"mode": "overall"}, force_fetch)
    years = sorted(
        [
            {"year": date_parts(int(ts))["year"], "seconds": number_or_zero(seconds)}
            for ts, seconds in (overall.get("readTimes") or {}).items()
            if number_or_zero(seconds) > 0
        ],
        key=lambda item: item["year"],
    )
    annual: dict[int, dict] = {}
    monthly: dict[str, dict] = {}
    days: dict[str, dict] = {}

    for item in years:
        year = item["year"]
        annual_data = cached_weread_api(
            client,
            raw_root,
            f"annual-{year}.json",
            "/readdata/detail",
            {"mode": "annually", "baseTime": timestamp_for_date(f"{year}-01-02")},
            force_fetch,
        )
        annual[year] = annual_data
        for timestamp, seconds in (annual_data.get("readTimes") or {}).items():
            if number_or_zero(seconds) <= 0:
                continue
            parts = date_parts(int(timestamp))
            month_key = f"{parts['year']}-{parts['month']:02d}"
            monthly[month_key] = cached_weread_api(
                client,
                raw_root,
                f"monthly-{month_key}.json",
                "/readdata/detail",
                {"mode": "monthly", "baseTime": timestamp_for_date(f"{month_key}-02")},
                force_fetch,
            )
        for timestamp, seconds in (annual_data.get("dailyReadTimes") or {}).items():
            date = format_date(datetime.fromtimestamp(int(timestamp), TZ))
            days[date] = {"date": date, "seconds": number_or_zero(seconds), "year": year, "month": date[:7]}

    for month_key, monthly_data in monthly.items():
        for timestamp, seconds in (monthly_data.get("readTimes") or {}).items():
            date = format_date(datetime.fromtimestamp(int(timestamp), TZ))
            days.setdefault(date, {"date": date, "seconds": number_or_zero(seconds), "year": int(date[:4]), "month": month_key})

    return {"overall": overall, "years": years, "annual": annual, "monthly": monthly, "days": days}


def cached_weread_api(client: WeReadClient, raw_root: Path, file_name: str, api_name: str, params: dict, force_fetch: bool) -> dict:
    file_path = raw_root / file_name
    if file_path.exists() and not force_fetch:
        return load_json(file_path)
    if not client.api_key:
        cached = find_cached_file(Path.cwd(), file_name)
        if cached:
            return load_json(cached)
        raise RuntimeError(f"WEREAD_API_KEY is not set and no cached {file_name} was found.")
    data = client.api(api_name, params)
    write_json(file_path, data)
    return data


def build_records(notebooks: list[dict], note_bundle: dict[str, dict], shelf: dict | None, shelf_groups_by_book_id: dict[str, list[str]], reading_bundle: dict) -> dict[str, list[dict]]:
    now = datetime.now(TZ).isoformat()
    shelf_book_ids = shelf_book_id_set(shelf)
    notebooks = filter_notebooks_by_book_ids(notebooks, shelf_book_ids)
    books = build_book_records(notebooks, note_bundle, shelf, shelf_groups_by_book_id, reading_bundle, shelf_book_ids, now)
    notes = build_note_records(notebooks, note_bundle, shelf_book_ids, now)
    reading_periods, reading_time_details = build_reading_records(reading_bundle, shelf_book_ids, now)
    return {
        "books": books,
        "notes": notes,
        "reading_periods": reading_periods,
        "reading_time_details": reading_time_details,
    }


def build_book_records(
    notebooks: list[dict],
    note_bundle: dict[str, dict],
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
            "reading_progress": number_or_zero(notebook.get("readingProgress")),
            "reading_status": reading_status(notebook, book),
            "highlight_count": len(bookmarks) or number_or_zero(notebook.get("noteCount")),
            "review_count": number_or_zero(notebook.get("reviewCount")),
            "bookmark_count": number_or_zero(notebook.get("bookmarkCount")),
            "total_note_count": total_note_count(notebook),
            "weread_link": f"weread://reading?bId={book_id}",
            "synced_at": synced_at,
        }

    for book in (shelf or {}).get("books", []):
        book_id = str(book.get("bookId") or "")
        if book_id and book_id in shelf_book_ids and book_id not in by_id:
            by_id[book_id] = sparse_book_record(book_id, book, shelf_groups_by_book_id, synced_at)

    for album in (shelf or {}).get("albums", []):
        book_id = str(album.get("albumId") or album.get("bookId") or "")
        if book_id and book_id in shelf_book_ids and book_id not in by_id:
            by_id[book_id] = sparse_book_record(book_id, album, shelf_groups_by_book_id, synced_at)

    for book in iter_reading_books(reading_bundle):
        book_id = str(book.get("bookId") or book.get("albumId") or "")
        if book_id and book_id in shelf_book_ids and book_id not in by_id:
            by_id[book_id] = sparse_book_record(book_id, book, shelf_groups_by_book_id, synced_at)

    return sorted(by_id.values(), key=lambda record: (record["name"], record["book_id"]))


def sparse_book_record(book_id: str, book: dict, shelf_groups_by_book_id: dict[str, list[str]], synced_at: str) -> dict:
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
        "reading_progress": 100 if number_or_zero(book.get("finishReading")) else 0,
        "reading_status": reading_status({}, book),
        "highlight_count": 0,
        "review_count": 0,
        "bookmark_count": 0,
        "total_note_count": 0,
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
            records.append({
                "key": note_id,
                "note_id": note_id,
                "name": note_title(content),
                "type": "Highlight",
                "book_id": book_id,
                "chapter": clean_text(chapter.get("title") or mark.get("chapterName") or ""),
                "content": content,
                "related_text": "",
                "created_date": created,
                "created_year": int(created[:4]) if created else None,
                "created_month": created[:7] if created else "",
                "star": None,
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
            records.append({
                "key": f"review:{review_id}",
                "note_id": f"review:{review_id}",
                "name": note_title(content or related),
                "type": "Review",
                "book_id": book_id,
                "chapter": clean_text(review.get("chapterName") or "整本书"),
                "content": content,
                "related_text": related,
                "created_date": created,
                "created_year": int(created[:4]) if created else None,
                "created_month": created[:7] if created else "",
                "star": number_or_none(review.get("star")),
                "synced_at": synced_at,
            })
    return records


def build_reading_records(reading_bundle: dict, shelf_book_ids: set[str], synced_at: str) -> tuple[list[dict], list[dict]]:
    reading_time_details: list[dict] = []
    for date, item in sorted((reading_bundle.get("days") or {}).items()):
        seconds = number_or_zero(item.get("seconds"))
        if seconds <= 0:
            continue
        reading_time_details.append({
            "key": f"day:{date}",
            "detail_id": f"day:{date}",
            "name": date,
            "detail_type": "每日总时长",
            "grain": "Day",
            "date": date,
            "year_key": date[:4],
            "month_key": date[:7],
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
            "synced_at": synced_at,
        })

    periods: list[dict] = []
    overall = reading_bundle.get("overall") or {}
    periods.append(period_record("overall", "Overall", "", "", overall, synced_at))
    reading_time_details.extend(book_time_detail_records("overall", "Overall", overall.get("readLongest") or [], shelf_book_ids, synced_at))

    for year, data in sorted((reading_bundle.get("annual") or {}).items()):
        key = str(year)
        periods.append(period_record(key, "Year", f"{year}-01-01", f"{year}-12-31", data, synced_at))
        reading_time_details.extend(book_time_detail_records(key, "Year", data.get("readLongest") or [], shelf_book_ids, synced_at))

    for month_key, data in sorted((reading_bundle.get("monthly") or {}).items()):
        periods.append(period_record(month_key, "Month", f"{month_key}-01", month_end(month_key), data, synced_at))
        reading_time_details.extend(book_time_detail_records(month_key, "Month", data.get("readLongest") or [], shelf_book_ids, synced_at))

    return periods, reading_time_details


def period_record(key: str, period_type: str, start_date: str, end_date: str, data: dict, synced_at: str) -> dict:
    return {
        "key": key,
        "name": {"overall": "Overall"}.get(key, key),
        "period_key": key,
        "period_type": period_type,
        "start_date": start_date,
        "end_date": end_date,
        "synced_at": synced_at,
    }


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
        rows.append({
            "key": detail_id,
            "detail_id": detail_id,
            "name": {"Overall": "Overall"}.get(period_key, period_key),
            "detail_type": detail_type,
            "grain": grain,
            "date": "",
            "year_key": period_key if period_type == "Year" else period_key[:4] if period_type == "Month" else "",
            "month_key": period_key if period_type == "Month" else "",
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
            "synced_at": synced_at,
        })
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
        "周期键": rich_text_prop(record["period_key"]),
        "书籍ID": rich_text_prop(record["book_id"]),
        "书名": rich_text_prop(record["book_title"]),
        "作者": rich_text_prop(record["author"]),
        "阅读秒数": number_prop(record["read_seconds"]),
        "阅读分钟": number_prop(record["read_minutes"]),
        "阅读小时": number_prop(record["read_hours"]),
        "时长": rich_text_prop(record["duration_text"]),
        "排名": number_prop(record["rank"]),
        "标签": rich_text_prop(record["tags"]),
        "来源": select_prop("WeRead"),
        "最后同步": date_prop(record["synced_at"], is_datetime=True),
    }
    if index and record.get("book_id") in index.books:
        props["书籍"] = relation_prop([index.books[record["book_id"]]])
    if index and record.get("year_key") in index.reading_periods:
        props["年"] = relation_prop([index.reading_periods[record["year_key"]]])
    if index and record.get("month_key") in index.reading_periods:
        props["月"] = relation_prop([index.reading_periods[record["month_key"]]])
    return props


def reading_time_detail_icon_url(record: dict) -> str:
    if record.get("grain") == "Day" and record.get("date"):
        return wolai_icon_url(2, date=record["date"])
    return reading_period_icon_url({"period_key": record.get("period_key") or "", "period_type": record.get("grain") or ""})


def reading_period_icon_url(record: dict) -> str:
    period_key = record.get("period_key") or record.get("key") or ""
    period_type = record.get("period_type") or period_type_from_key(period_key)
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
    highlights = [note for note in notes if note.get("type") == "Highlight"]
    reviews = [note for note in notes if note.get("type") != "Highlight"]
    if highlights:
        blocks.append(heading_block(2, "划线"))
        blocks.extend(note_callout_block(note) for note in highlights)
    if reviews:
        blocks.append(heading_block(2, "笔记"))
        blocks.extend(note_callout_block(note) for note in reviews)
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
        if "HTTP 404" not in message and "Could not find block" not in message and "Can't edit block that is archived" not in message:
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
    return {"select": {"name": value}}


def date_prop(value: str | None, is_datetime: bool = False) -> dict:
    if not value:
        return {"date": None}
    if is_datetime:
        return {"date": {"start": value}}
    return {"date": {"start": value[:10]}}


def relation_prop(page_ids: list[str]) -> dict:
    return {"relation": [{"id": page_id} for page_id in page_ids if page_id]}


def page_title(page: dict, property_name: str) -> str:
    chunks = ((page.get("properties") or {}).get(property_name) or {}).get("title") or []
    return "".join(chunk.get("plain_text") or "" for chunk in chunks)


def page_rich_text(page: dict, property_name: str) -> str:
    chunks = ((page.get("properties") or {}).get(property_name) or {}).get("rich_text") or []
    return "".join(chunk.get("plain_text") or "" for chunk in chunks)


def page_select(page: dict, property_name: str) -> str:
    prop = ((page.get("properties") or {}).get(property_name) or {})
    select = prop.get("select") or {}
    return select.get("name") or ""


def load_notion_ids(config_path: str) -> dict[str, str]:
    ids = dict(DEFAULT_NOTION_IDS)
    if config_path:
        ids.update(load_json(Path(config_path)))
    return ids


def write_records(records_root: Path, records: dict[str, list[dict]]) -> None:
    for name, values in records.items():
        write_json(records_root / f"{name}.json", values)


def parse_only_buckets(value: str) -> set[str]:
    buckets = {item.strip() for item in value.split(",") if item.strip()}
    unknown = buckets - set(DEFAULT_NOTION_IDS) - LEGACY_BUCKETS
    if unknown:
        raise SystemExit(f"Unknown --only-buckets value: {', '.join(sorted(unknown))}")
    return buckets


def select_sync_records(records: dict[str, list[dict]], selected_buckets: set[str]) -> dict[str, list[dict]]:
    if not selected_buckets:
        return records
    return {name: (values if name in selected_buckets else []) for name, values in records.items()}


def load_reviews_from_raw(raw_root: Path, book_id: str) -> list[dict]:
    files = sorted(
        raw_root.glob(f"reviews.{book_id}.page-*.json"),
        key=lambda p: int(re.search(r"page-(\d+)", p.name).group(1)) if re.search(r"page-(\d+)", p.name) else 0,
    )
    reviews: list[dict] = []
    for file_path in files:
        data = load_json(file_path)
        reviews.extend(data.get("reviews") or [])
    return reviews


def build_shelf_groups_by_book_id(shelf: dict | None) -> dict[str, list[str]]:
    by_book_id: dict[str, list[str]] = {}
    for archive in (shelf or {}).get("archive", []):
        group_name = clean_text(archive.get("name", ""))
        if not group_name:
            continue
        for book_id in archive.get("bookIds") or []:
            by_book_id.setdefault(str(book_id), []).append(group_name)
    return by_book_id


def shelf_book_id_set(shelf: dict | None) -> set[str]:
    ids: set[str] = set()
    for book in (shelf or {}).get("books", []):
        book_id = str(book.get("bookId") or "")
        if book_id:
            ids.add(book_id)
    for album in (shelf or {}).get("albums", []):
        album_id = str(album.get("albumId") or album.get("bookId") or "")
        if album_id:
            ids.add(album_id)
    for archive in (shelf or {}).get("archive", []):
        for book_id in archive.get("bookIds") or []:
            if book_id:
                ids.add(str(book_id))
        for album_id in archive.get("albumIds") or []:
            if album_id:
                ids.add(str(album_id))
    return ids


def filter_notebooks_by_book_ids(notebooks: list[dict], book_ids: set[str]) -> list[dict]:
    if not book_ids:
        return []
    filtered = []
    for notebook in notebooks:
        raw_book = notebook.get("book") or {}
        book_id = str(notebook.get("bookId") or raw_book.get("bookId") or "")
        if book_id in book_ids:
            filtered.append(notebook)
    return filtered


def find_cached_file(workspace_root: Path, file_name: str) -> Path | None:
    data_root = workspace_root / "weread-reading-data"
    if not data_root.exists():
        return None
    matches = sorted(data_root.glob(f"**/{file_name}"), reverse=True)
    return matches[0] if matches else None


def total_note_count(notebook: dict) -> int:
    return number_or_zero(notebook.get("reviewCount")) + number_or_zero(notebook.get("noteCount")) + number_or_zero(notebook.get("bookmarkCount"))


def reading_status(notebook: dict, book: dict) -> str:
    if number_or_zero(notebook.get("markedStatus")) == 1 or number_or_zero(book.get("finishReading")) == 1:
        return "已读"
    progress = number_or_zero(notebook.get("readingProgress"))
    if progress >= 100:
        return "已读"
    if progress > 0 or number_or_zero(book.get("readUpdateTime")) > 0 or number_or_zero(book.get("lectureReadUpdateTime")) > 0:
        return "在读"
    return "未读"


def number_or_zero(value) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def number_or_none(value) -> int | None:
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return None
    return None if number < 0 else number


def clean_text(value) -> str:
    return str(value or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def note_title(text: str) -> str:
    summary = re.sub(r"\s+", " ", clean_text(text))[:60]
    return summary or "笔记"


def hash_text(value: str) -> str:
    total = 0
    for char in value:
        total = (total * 131 + ord(char)) % 1_000_000_007
    return str(total)


def truncate(value: str, limit: int) -> str:
    text = str(value or "")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def text_chunks(value: str, chunk_size: int, max_chunks: int) -> list[str]:
    text = str(value or "")
    if not text:
        return []
    chunks = [text[index : index + chunk_size] for index in range(0, len(text), chunk_size)]
    if len(chunks) > max_chunks:
        chunks = chunks[:max_chunks]
        chunks[-1] = chunks[-1][: max(1, chunk_size - 1)] + "…"
    return chunks


def list_chunks(values: list, chunk_size: int) -> list[list]:
    return [values[index : index + chunk_size] for index in range(0, len(values), chunk_size)]


def date_from_timestamp(value) -> str:
    seconds = number_or_zero(value)
    if seconds <= 0:
        return ""
    return format_date(datetime.fromtimestamp(seconds, TZ))


def timestamp_for_date(date: str) -> int:
    return int(datetime.fromisoformat(f"{date}T00:00:00+08:00").timestamp())


def date_parts(timestamp: int) -> dict[str, int]:
    date = datetime.fromtimestamp(timestamp, TZ)
    return {"year": date.year, "month": date.month, "day": date.day}


def month_end(month_key: str) -> str:
    year, month = map(int, month_key.split("-"))
    next_month = datetime(year + (1 if month == 12 else 0), 1 if month == 12 else month + 1, 1, tzinfo=timezone.utc)
    last_day = (next_month - datetime(year, month, 1, tzinfo=timezone.utc)).days
    return f"{month_key}-{last_day:02d}"


def iso_week(date: str) -> str:
    parsed = datetime.fromisoformat(date)
    year, week, _ = parsed.isocalendar()
    return f"{year}-W{week:02d}"


def heat_level(seconds) -> int:
    seconds = number_or_zero(seconds)
    if seconds <= 0:
        return 0
    if seconds < 15 * 60:
        return 1
    if seconds < 45 * 60:
        return 2
    if seconds < 90 * 60:
        return 3
    return 4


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


def format_duration(value) -> str:
    seconds = max(0, number_or_zero(value))
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    if hours:
        return f"{hours}小时{minutes}分钟"
    return f"{minutes}分钟"


def format_date(date: datetime) -> str:
    return date.astimezone(TZ).strftime("%Y-%m-%d")


def load_json(file_path: Path):
    return json.loads(file_path.read_text(encoding="utf-8"))


def write_json(file_path: Path, data) -> None:
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
