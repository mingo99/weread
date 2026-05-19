#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ENDPOINT = "https://i.weread.qq.com/api/agent/gateway"
SKILL_VERSION = "1.0.3"
TZ = ZoneInfo("Asia/Shanghai")


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync WeRead notes into an Obsidian vault.")
    parser.add_argument("obsidian_root", nargs="?", default="/Users/chengzi/Code/weread-note")
    parser.add_argument("--from-raw", dest="source_data_root", default="")
    args = parser.parse_args()

    workspace_root = Path.cwd()
    obsidian_root = Path(args.obsidian_root)
    source_data_root = Path(args.source_data_root) if args.source_data_root else None
    run_date = format_date(datetime.now(TZ))
    data_root = workspace_root / "weread-reading-data" / run_date / ("obsidian-render" if source_data_root else "obsidian-sync")
    raw_root = data_root / "raw"
    source_raw_root = source_data_root / "raw" if source_data_root else raw_root
    books_dir = obsidian_root / "Books"
    covers_dir = obsidian_root / "assets" / "covers"

    api_key = os.environ.get("WEREAD_API_KEY", "")
    if not source_data_root and not api_key:
      print("WEREAD_API_KEY is not set.", file=sys.stderr)
      return 1

    raw_root.mkdir(parents=True, exist_ok=True)
    books_dir.mkdir(parents=True, exist_ok=True)
    covers_dir.mkdir(parents=True, exist_ok=True)
    install_obsidian_css_snippet(obsidian_root)

    summary = {
        "syncedAt": datetime.now(TZ).isoformat(),
        "obsidianRoot": str(obsidian_root),
        "books": [],
        "errors": [],
    }

    client = WeReadClient(api_key)
    notebooks = load_json(source_raw_root / "notebooks.all.json") if source_data_root else fetch_all_notebooks(client, raw_root)
    if not source_data_root:
        write_json(raw_root / "notebooks.all.json", notebooks)

    previous_summary = load_optional_json(source_data_root / "summary.json") if source_data_root else None
    previous_books_by_id = {str(book.get("bookId")): book for book in (previous_summary or {}).get("books", [])}

    shelf = load_shelf(client, raw_root, source_raw_root, workspace_root, summary)
    shelf_groups_by_book_id = build_shelf_groups_by_book_id(shelf)
    summary["shelfGroupCount"] = len({group for groups in shelf_groups_by_book_id.values() for group in groups})

    for index, notebook in enumerate(notebooks, start=1):
        book = notebook.get("book") or {}
        book_id = str(notebook.get("bookId") or book.get("bookId") or "")
        if not book_id:
            continue

        title = clean_text(book.get("title") or f"Book {book_id}")
        author = clean_text(book.get("author") or "")
        print(f"[{index}/{len(notebooks)}] {title}")

        try:
            if source_data_root:
                info = load_optional_json(source_raw_root / f"book-info.{book_id}.json")
                bookmarks = load_optional_json(source_raw_root / f"bookmarklist.{book_id}.json") or {}
                reviews = load_reviews_from_raw(source_raw_root, book_id)
            else:
                info = safe_api(client, "/book/info", {"bookId": book_id}, raw_root / f"book-info.{book_id}.json", summary) or {}
                bookmarks = safe_api(client, "/book/bookmarklist", {"bookId": book_id}, raw_root / f"bookmarklist.{book_id}.json", summary) or {}
                reviews = fetch_all_reviews(client, raw_root, book_id)

            merged_book = {**book, **(info or {})}
            if source_data_root:
                cover_path = previous_books_by_id.get(book_id, {}).get("coverPath") or find_existing_cover(obsidian_root, book_id)
            else:
                cover_path = download_cover(obsidian_root, book_id, merged_book.get("cover") or book.get("cover"))

            shelf_groups = shelf_groups_by_book_id.get(book_id, [])
            markdown = render_book_note(notebook, merged_book, bookmarks, reviews, cover_path, shelf_groups)
            file_name = f"{safe_file_name(title)}{f' - {safe_file_name(author)}' if author else ''} ({book_id}).md"
            note_path = books_dir / file_name
            note_path.write_text(markdown, encoding="utf-8")

            summary["books"].append({
                "bookId": book_id,
                "title": title,
                "author": author,
                "notePath": str(note_path),
                "coverPath": cover_path,
                "highlights": len(bookmarks.get("updated") or []),
                "reviews": len(reviews),
                "totalNoteCount": total_note_count(notebook),
                "shelfGroups": shelf_groups,
            })
        except Exception as exc:
            summary["errors"].append({"bookId": book_id, "title": title, "message": str(exc)})
            print(f"  failed: {exc}", file=sys.stderr)

    write_json(data_root / "summary.json", summary)
    (data_root / "README.md").write_text(render_sync_readme(summary, run_date), encoding="utf-8")
    print(f"Synced {len(summary['books'])} books to {books_dir}")
    if summary["errors"]:
        print(f"{len(summary['errors'])} books failed; see {data_root / 'summary.json'}")
    return 0


class WeReadClient:
    def __init__(self, api_key: str):
        self.api_key = api_key

    def api(self, api_name: str, params: dict | None = None) -> dict:
        params = params or {}
        payload = json.dumps({"api_name": api_name, **params, "skill_version": SKILL_VERSION}, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            ENDPOINT,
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
            raise RuntimeError(f"{api_name} errcode {data.get('errcode')}: {data.get('errmsg') or data.get('message') or 'unknown error'}")
        return data


def fetch_all_notebooks(client: WeReadClient, raw_root: Path) -> list[dict]:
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
    return books


def fetch_all_reviews(client: WeReadClient, raw_root: Path, book_id: str) -> list[dict]:
    reviews: list[dict] = []
    synckey = 0
    page = 1
    while True:
        data = client.api("/review/list/mine", {"bookid": book_id, "synckey": synckey, "count": 100})
        write_json(raw_root / f"reviews.{book_id}.page-{page}.json", data)
        page_reviews = data.get("reviews") or []
        reviews.extend(page_reviews)
        if not data.get("hasMore") or not page_reviews:
            break
        synckey = data.get("synckey", 0)
        page += 1
    return reviews


def safe_api(client: WeReadClient, api_name: str, params: dict, raw_path: Path, summary: dict) -> dict | None:
    try:
        data = client.api(api_name, params)
        write_json(raw_path, data)
        return data
    except Exception as exc:
        summary["errors"].append({"apiName": api_name, "params": params, "message": str(exc)})
        return None


def load_shelf(client: WeReadClient, raw_root: Path, source_raw_root: Path, workspace_root: Path, summary: dict) -> dict | None:
    existing = load_optional_json(source_raw_root / "shelf-sync.json")
    if existing:
        return existing
    cached = find_cached_shelf(workspace_root)
    if cached:
        write_json(raw_root / "shelf-sync.json", cached)
        return cached
    if not client.api_key:
        summary["errors"].append({"apiName": "/shelf/sync", "message": "WEREAD_API_KEY is not set; shelf groups were not loaded."})
        return None
    data = client.api("/shelf/sync")
    write_json(raw_root / "shelf-sync.json", data)
    return data


def find_cached_shelf(workspace_root: Path) -> dict | None:
    data_root = workspace_root / "weread-reading-data"
    if not data_root.exists():
        return None
    for date_dir in sorted([p for p in data_root.iterdir() if p.is_dir()], reverse=True):
        shelf = load_optional_json(date_dir / "obsidian-render" / "raw" / "shelf-sync.json")
        if shelf:
            return shelf
    return None


def build_shelf_groups_by_book_id(shelf: dict | None) -> dict[str, list[str]]:
    by_book_id: dict[str, list[str]] = {}
    for archive in (shelf or {}).get("archive", []):
        group_name = clean_text(archive.get("name", ""))
        if not group_name:
            continue
        for book_id in archive.get("bookIds") or []:
            by_book_id.setdefault(str(book_id), []).append(group_name)
    return by_book_id


def load_reviews_from_raw(source_raw_root: Path, book_id: str) -> list[dict]:
    files = sorted(
        source_raw_root.glob(f"reviews.{book_id}.page-*.json"),
        key=lambda p: int(re.search(r"page-(\d+)", p.name).group(1)) if re.search(r"page-(\d+)", p.name) else 0,
    )
    reviews: list[dict] = []
    for file_path in files:
        data = load_json(file_path)
        reviews.extend(data.get("reviews") or [])
    return reviews


def download_cover(obsidian_root: Path, book_id: str, cover_url: str | None) -> str:
    if not cover_url or not re.match(r"^https?://", cover_url):
        return ""
    try:
        request = urllib.request.Request(cover_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(request, timeout=60) as response:
            content_type = response.headers.get("content-type", "")
            data = response.read()
    except Exception:
        return ""
    ext = "png" if "png" in content_type else "webp" if "webp" in content_type else "jpg"
    rel_path = f"assets/covers/{book_id}.{ext}"
    abs_path = obsidian_root / rel_path
    abs_path.parent.mkdir(parents=True, exist_ok=True)
    abs_path.write_bytes(data)
    return rel_path


def find_existing_cover(obsidian_root: Path, book_id: str) -> str:
    for ext in ("jpg", "jpeg", "png", "webp"):
        rel_path = f"assets/covers/{book_id}.{ext}"
        if (obsidian_root / rel_path).exists():
            return rel_path
    return ""


def render_book_note(notebook: dict, book: dict, bookmarks: dict, reviews: list[dict], cover_path: str, shelf_groups: list[str]) -> str:
    book_id = str(notebook.get("bookId") or book.get("bookId"))
    title = clean_text(book.get("title") or f"Book {book_id}")
    author = clean_text(book.get("author") or "")
    highlights = bookmarks.get("updated") or []
    chapter_by_uid = {str(ch.get("chapterUid")): ch for ch in bookmarks.get("chapters") or []}
    review_items = [(item.get("review") or item) for item in reviews if (item.get("review") or item)]
    progress = number_or_zero(notebook.get("readingProgress"))
    note_total = total_note_count(notebook)

    lines: list[str] = [
        "---",
        "source: WeRead",
        "cssclasses:",
        "  - weread-book",
        "tags:",
        "  - weread",
        f'bookId: "{escape_yaml(book_id)}"',
        f'title: "{escape_yaml(title)}"',
    ]
    if author:
        lines.append(f'author: "{escape_yaml(author)}"')
    if book.get("category"):
        lines.append(f'category: "{escape_yaml(book["category"])}"')
    if book.get("publisher"):
        lines.append(f'publisher: "{escape_yaml(book["publisher"])}"')
    if book.get("isbn"):
        lines.append(f'isbn: "{escape_yaml(book["isbn"])}"')
    if cover_path:
        lines.append(f'cover: "{escape_yaml(cover_path)}"')
    if shelf_groups:
        lines.append("shelfGroups:")
        lines.extend([f'  - "{escape_yaml(group)}"' for group in shelf_groups])
    lines.extend([
        f"readingProgress: {progress}",
        f"markedStatus: {number_or_zero(notebook.get('markedStatus'))}",
        f"reviewCount: {number_or_zero(notebook.get('reviewCount'))}",
        f"highlightCount: {number_or_zero(notebook.get('noteCount'))}",
        f"bookmarkCount: {number_or_zero(notebook.get('bookmarkCount'))}",
        f"totalNoteCount: {note_total}",
        f'syncedAt: "{datetime.now(TZ).isoformat()}"',
        "---",
        "",
        "<!-- weread-sync:managed -->",
        "",
        f"# {title}",
        "",
        "> [!weread-book] 书籍信息",
    ])
    if cover_path:
        lines.extend([f"> ![[{cover_path}|160]]", ">"])
    if author:
        lines.append(f"> **作者**：{author}")
    if book.get("category"):
        lines.append(f"> **分类**：{book['category']}")
    if book.get("publisher"):
        lines.append(f"> **出版社**：{book['publisher']}")
    if book.get("publishTime"):
        lines.append(f"> **出版时间**：{book['publishTime']}")
    if book.get("isbn"):
        lines.append(f"> **ISBN**：{book['isbn']}")
    if shelf_groups:
        lines.append(f"> **书架分组**：{'、'.join(shelf_groups)}")
    lines.extend([
        f"> **阅读进度**：{progress}%",
        f"> **笔记统计**：{note_total} 条（想法/点评 {number_or_zero(notebook.get('reviewCount'))}，划线 {number_or_zero(notebook.get('noteCount'))}，书签 {number_or_zero(notebook.get('bookmarkCount'))}）",
        f"> [打开微信读书](weread://reading?bId={book_id})",
        "",
        "> [!summary] 本书摘要",
        f"> 划线 **{len(highlights)}** 条，想法/点评 **{len(review_items)}** 条，统计笔记总数 **{note_total}** 条。",
        "",
    ])

    if book.get("intro"):
        lines.extend(["## 简介", "", "> [!info]- 展开简介", blockquote(clean_text(book["intro"])), ""])

    lines.extend(["## 划线", ""])
    if not highlights:
        lines.extend(["_暂无可导出的划线。_", ""])
    else:
        current_chapter = ""
        def highlight_key(mark: dict) -> tuple[int, int]:
            return (number_or_zero(mark.get("chapterUid")), number_or_zero(mark.get("createTime")))
        for mark in sorted(highlights, key=highlight_key):
            chapter = chapter_by_uid.get(str(mark.get("chapterUid"))) or {}
            chapter_title = clean_text(chapter.get("title") or mark.get("chapterName") or f"章节 {mark.get('chapterUid') or ''}")
            if chapter_title != current_chapter:
                current_chapter = chapter_title
                lines.extend([f"### {chapter_title}", ""])
            mark_date = format_date(datetime.fromtimestamp(mark["createTime"], TZ)) if mark.get("createTime") else "未知时间"
            lines.extend([f"> [!weread-highlight] {mark_date}", blockquote(mark.get("markText") or ""), ""])

    lines.extend(["## 想法与点评", ""])
    if not review_items:
        lines.extend(["_暂无可导出的想法或点评。_", ""])
    else:
        for review in sorted(review_items, key=lambda item: number_or_zero(item.get("createTime"))):
            title_text = clean_text(review.get("chapterName") or "整本书")
            review_date = format_date(datetime.fromtimestamp(review["createTime"], TZ)) if review.get("createTime") else "未知时间"
            lines.append(f"> [!weread-note]+ {review_date} · {title_text}")
            if review.get("abstract"):
                lines.extend(["> **相关原文**", ">", blockquote(review["abstract"]), ">"])
            if review.get("content"):
                lines.extend(["> **我的想法**", ">", blockquote(review["content"])])
            meta = []
            if review.get("star") is not None and review.get("star") != -1:
                meta.append(f"评分：{review['star']}")
            if meta:
                lines.extend([">", f"> <span class=\"weread-meta\">{escape_html(' · '.join(meta))}</span>"])
            lines.append("")

    return re.sub(r"\n{4,}", "\n\n\n", "\n".join(lines).strip()) + "\n"


def install_obsidian_css_snippet(obsidian_root: Path) -> None:
    snippet_dir = obsidian_root / ".obsidian" / "snippets"
    snippet_dir.mkdir(parents=True, exist_ok=True)
    (snippet_dir / "weread.css").write_text(weread_css(), encoding="utf-8")
    appearance_path = obsidian_root / ".obsidian" / "appearance.json"
    appearance = load_optional_json(appearance_path) or {}
    snippets = set(appearance.get("enabledCssSnippets") or [])
    snippets.add("weread")
    appearance["enabledCssSnippets"] = sorted(snippets)
    write_json(appearance_path, appearance)


def render_sync_readme(result: dict, run_date: str) -> str:
    return f"""# WeRead Obsidian Sync

Date: {run_date}

## Output

- Obsidian vault: `{result['obsidianRoot']}`
- Book notes: `{Path(result['obsidianRoot']) / 'Books'}`
- Cover images: `{Path(result['obsidianRoot']) / 'assets' / 'covers'}`

## Result

- Synced books: {len(result['books'])}
- Errors: {len(result['errors'])}
- Shelf groups: {result.get('shelfGroupCount', 0)}

## Raw Data

Raw API responses are stored under `raw/`.

Authentication uses `WEREAD_API_KEY` from the environment. The key is not written to disk.
"""


def total_note_count(notebook: dict) -> int:
    return number_or_zero(notebook.get("reviewCount")) + number_or_zero(notebook.get("noteCount")) + number_or_zero(notebook.get("bookmarkCount"))


def number_or_zero(value) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def clean_text(value) -> str:
    return str(value or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def blockquote(value) -> str:
    text = clean_text(value)
    if not text:
        return ">"
    return "\n".join(f"> {line}" for line in text.split("\n"))


def safe_file_name(value) -> str:
    cleaned = re.sub(r"\s+", " ", re.sub(r'[\\/:*?"<>|#^\[\]]', " ", clean_text(value))).strip()
    return (cleaned or "Untitled")[:80]


def escape_yaml(value) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


def escape_html(value) -> str:
    return str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def format_date(date: datetime) -> str:
    return date.astimezone(TZ).strftime("%Y-%m-%d")


def load_json(file_path: Path):
    return json.loads(file_path.read_text(encoding="utf-8"))


def load_optional_json(file_path: Path):
    return load_json(file_path) if file_path and file_path.exists() else None


def write_json(file_path: Path, data) -> None:
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def weread_css() -> str:
    return """
.markdown-preview-view.weread-book,
.markdown-source-view.weread-book {
  --weread-accent: #2f6f6d;
  --weread-accent-soft: rgba(47, 111, 109, 0.12);
  --weread-accent-line: rgba(47, 111, 109, 0.28);
  --weread-note: #8a5a14;
  --weread-note-soft: rgba(196, 137, 45, 0.14);
  --weread-note-line: rgba(138, 90, 20, 0.28);
}

.markdown-preview-view.weread-book h2 {
  margin-top: 2.4em;
  padding-bottom: 0.25em;
  border-bottom: 1px solid var(--background-modifier-border);
}

.markdown-preview-view.weread-book h3 {
  margin-top: 1.8em;
  margin-bottom: 0.7em;
  color: var(--text-muted);
  font-size: 1.02em;
}

.markdown-preview-view.weread-book .callout {
  margin: 0.85em 0;
}

.markdown-preview-view.weread-book .callout-title {
  align-items: center;
}

.markdown-preview-view.weread-book .callout-title-inner {
  font-weight: 650;
  letter-spacing: 0;
}

.markdown-preview-view.weread-book .callout[data-callout="weread-book"] {
  --callout-color: 47, 111, 109;
  --callout-icon: book-open;
  border-radius: 10px;
  background: var(--background-secondary);
  border: 1px solid var(--background-modifier-border);
}

.markdown-preview-view.weread-book .callout[data-callout="weread-book"] .callout-content {
  line-height: 1.8;
}

.markdown-preview-view.weread-book .callout[data-callout="weread-book"] img {
  width: 160px;
  max-height: 230px;
  object-fit: cover;
  border-radius: 6px;
  box-shadow: 0 10px 24px rgba(0, 0, 0, 0.18);
}

.markdown-preview-view.weread-book .callout[data-callout="weread-highlight"] {
  --callout-color: 47, 111, 109;
  --callout-icon: quote;
  border-radius: 10px;
  background: var(--weread-accent-soft);
  border: 1px solid var(--weread-accent-line);
  border-left-width: 4px;
}

.markdown-preview-view.weread-book .callout[data-callout="weread-highlight"] .callout-content {
  font-size: 1.03em;
  line-height: 1.85;
  padding-top: 0.25em;
}

.markdown-preview-view.weread-book .callout[data-callout="weread-note"] {
  --callout-color: 138, 90, 20;
  --callout-icon: pen-line;
  border-radius: 10px;
  background: var(--weread-note-soft);
  border: 1px solid var(--weread-note-line);
  border-left-width: 4px;
}

.markdown-preview-view.weread-book .callout[data-callout="weread-note"] .callout-content {
  line-height: 1.75;
}

.markdown-preview-view.weread-book .weread-meta {
  color: var(--text-faint);
  font-size: 0.86em;
  font-family: var(--font-monospace);
}
"""


if __name__ == "__main__":
    raise SystemExit(main())
