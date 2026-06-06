#!/usr/bin/env python3
"""Upload a generated reading heatmap image into the current Notion dashboard page."""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime
from pathlib import Path

from weread_common import TZ
from sync_weread_notion import NotionClient
from sync_weread_notion import configured_dashboard_page_id
from sync_weread_notion import infer_reading_dashboard_page_id
from sync_weread_notion import load_notion_ids
from sync_weread_notion import remove_existing_heatmap_blocks
from sync_weread_notion import sync_reading_heatmap_to_dashboard


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Insert a reading heatmap image into Notion.")
    parser.add_argument("--year", type=int, default=datetime.now(TZ).year)
    parser.add_argument("--image", type=Path, help="PNG/JPEG/SVG image to upload.")
    parser.add_argument("--config", default="", help="Optional JSON file overriding Notion ids.")
    parser.add_argument("--title", default="", help="Visible heading before the heatmap image.")
    parser.add_argument("--page-id", default="", help="Override the target dashboard page id.")
    parser.add_argument(
        "--database-id",
        default="",
        help="Override reading_time_days database id used to infer the dashboard page.",
    )
    parser.add_argument(
        "--remove-only",
        action="store_true",
        help="Only remove the existing heatmap section from the target page.",
    )
    return parser.parse_args()


def default_image_path(year: int) -> Path:
    png_candidates = sorted(
        Path("weread-reading-data").glob(f"*/notion-sync/reading-heatmap-{year}.png"),
        reverse=True,
    )
    if png_candidates:
        return png_candidates[0]
    svg_candidates = sorted(
        Path("weread-reading-data").glob(f"*/notion-sync/reading-heatmap-{year}.svg"),
        reverse=True,
    )
    if not svg_candidates:
        raise FileNotFoundError(f"No reading-heatmap-{year}.png or .svg found. Generate it first.")
    return svg_candidates[0]


def resolve_dashboard_page_id(notion: NotionClient, notion_ids: dict[str, str], page_id: str, database_id: str) -> str:
    if page_id:
        return page_id
    configured = configured_dashboard_page_id(notion_ids)
    if configured:
        return configured
    if database_id:
        notion_ids = {**notion_ids, "reading_time_days": database_id}
    return infer_reading_dashboard_page_id(notion, notion_ids)


def main() -> int:
    args = parse_args()
    token = os.environ.get("NOTION_TOKEN", "")
    if not token:
        print("NOTION_TOKEN is not set.", file=sys.stderr)
        return 2

    image_path = (args.image or default_image_path(args.year)).resolve()
    if not image_path.exists():
        raise FileNotFoundError(image_path)

    notion_ids = load_notion_ids(args.config)
    notion = NotionClient(token)
    page_id = resolve_dashboard_page_id(notion, notion_ids, args.page_id, args.database_id)
    heading_text = args.title or f"{args.year} 阅读热力图"

    if args.remove_only:
        removed = remove_existing_heatmap_blocks(notion, page_id, heading_text)
        print(f"Removed heatmap blocks from dashboard page {page_id}: {removed}", flush=True)
        return 0

    summary = {"image": str(image_path)}
    upload = sync_reading_heatmap_to_dashboard(notion, notion_ids, summary, args.year, page_id, heading_text)
    print(
        f"Inserted heatmap into dashboard page {upload['pageId']}; removed old blocks: {upload['removedBlocks']}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
