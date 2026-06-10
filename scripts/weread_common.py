#!/usr/bin/env python3
"""Shared WeRead API client and utilities for the weread-sync project.

Used by: sync_weread_notion.py, sync_weread_obsidian.py, sync_weread_reading_time.py
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

# --- Constants ---
WEREAD_ENDPOINT = "https://i.weread.qq.com/api/agent/gateway"
WEREAD_SKILL_VERSION = "1.0.3"
TZ = ZoneInfo("Asia/Shanghai")


# --- WeRead API Client ---
class WeReadClient:
    """Unified WeRead API client."""

    def __init__(self, api_key: str):
        self.api_key = api_key

    def api(self, api_name: str, params: dict | None = None) -> dict:
        params = params or {}
        payload = json.dumps(
            {"api_name": api_name, **params, "skill_version": WEREAD_SKILL_VERSION},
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

        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"{api_name} returned non-JSON response: {text[:200]}") from exc

        if data.get("upgrade_info"):
            upgrade = data["upgrade_info"]
            raise RuntimeError(f"skill upgrade required: {upgrade.get('message') or upgrade}")
        if data.get("errcode") not in (None, 0):
            raise RuntimeError(
                f"{api_name} errcode {data.get('errcode')}: "
                f"{data.get('errmsg') or data.get('message') or 'unknown error'}"
            )
        return data


# --- Date / Time ---
def format_date(dt: datetime) -> str:
    return dt.astimezone(TZ).strftime("%Y-%m-%d")


def date_parts(timestamp: int) -> dict[str, int]:
    date = datetime.fromtimestamp(timestamp, TZ)
    return {"year": date.year, "month": date.month, "day": date.day}


def timestamp_for_date(date_str: str) -> int:
    return int(datetime.fromisoformat(f"{date_str}T00:00:00+08:00").timestamp())


def date_from_timestamp(value) -> str:
    seconds = number_or_zero(value)
    if seconds <= 0:
        return ""
    return format_date(datetime.fromtimestamp(seconds, TZ))


def date_from_maybe_timestamp(value) -> str:
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return ""
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            return text
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}T.+", text):
            return text[:10]
    return date_from_timestamp(value)


# --- Formatting ---
def format_duration(value) -> str:
    seconds = max(0, number_or_zero(value))
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    if hours:
        return f"{hours}小时{minutes}分钟"
    return f"{minutes}分钟"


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


# --- String Utilities ---
def clean_text(value) -> str:
    return str(value or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def escape_html(value) -> str:
    return str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def escape_yaml(value) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


def note_title(text: str) -> str:
    summary = re.sub(r"\s+", " ", clean_text(text))[:60]
    return summary or "笔记"


def hash_text(value: str) -> str:
    import hashlib

    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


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


# --- Numeric Utilities ---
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


# --- File I/O ---
def load_json(file_path: Path):
    return json.loads(file_path.read_text(encoding="utf-8"))


def load_optional_json(file_path: Path):
    return load_json(file_path) if file_path.exists() else None


def write_json(file_path: Path, data) -> None:
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def find_cached_file(workspace_root: Path, file_name: str) -> Path | None:
    data_root = workspace_root / "weread-reading-data"
    if not data_root.exists():
        return None
    matches = sorted(data_root.glob(f"**/{file_name}"), reverse=True)
    return matches[0] if matches else None


# --- WeRead Domain Utilities ---
def total_note_count(notebook: dict) -> int:
    return (
        number_or_zero(notebook.get("reviewCount"))
        + number_or_zero(notebook.get("noteCount"))
        + number_or_zero(notebook.get("bookmarkCount"))
    )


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


def load_reviews_from_raw(raw_root: Path, book_id: str) -> list[dict]:
    files = sorted(
        raw_root.glob(f"reviews.{book_id}.page-*.json"),
        key=lambda p: int(re.search(r"page-(\d+)", p.name).group(1))
        if re.search(r"page-(\d+)", p.name)
        else 0,
    )
    reviews: list[dict] = []
    for file_path in files:
        data = load_json(file_path)
        reviews.extend(data.get("reviews") or [])
    return reviews


def load_reading_bundle(client: WeReadClient, raw_root: Path, force_fetch: bool = False) -> dict:
    """Load reading time data from WeRead API.

    Fetches overall stats, then iterates years and months to collect
    daily reading times from dailyReadTimes and readTimes fields.
    """
    overall = _cached_weread_api(client, raw_root, "overall.json", "/readdata/detail", {"mode": "overall"}, force_fetch)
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
        annual_data = _cached_weread_api(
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
            monthly[month_key] = _cached_weread_api(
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


def _cached_weread_api(client: WeReadClient, raw_root: Path, file_name: str, api_name: str, params: dict, force_fetch: bool = False) -> dict:
    """Fetch from WeRead API with JSON file caching."""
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
