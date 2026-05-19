#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ENDPOINT = "https://i.weread.qq.com/api/agent/gateway"
SKILL_VERSION = "1.0.3"
TZ = ZoneInfo("Asia/Shanghai")


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate WeRead reading-time dashboards for Obsidian.")
    parser.add_argument("obsidian_root", nargs="?", default="/Users/chengzi/Code/weread-note")
    args = parser.parse_args()

    api_key = os.environ.get("WEREAD_API_KEY", "")
    if not api_key:
        print("WEREAD_API_KEY is not set.")
        return 1

    workspace_root = Path.cwd()
    obsidian_root = Path(args.obsidian_root)
    run_date = format_date(datetime.now(TZ))
    data_root = workspace_root / "weread-reading-data" / run_date / "reading-time"
    raw_root = data_root / "raw"
    dashboard_root = obsidian_root / "Reading Time"
    years_dir = dashboard_root / "Years"
    months_dir = dashboard_root / "Months"
    days_dir = dashboard_root / "Days"

    raw_root.mkdir(parents=True, exist_ok=True)
    years_dir.mkdir(parents=True, exist_ok=True)
    months_dir.mkdir(parents=True, exist_ok=True)
    days_dir.mkdir(parents=True, exist_ok=True)
    install_reading_time_css(obsidian_root)

    client = WeReadClient(api_key)
    book_links = load_book_links(workspace_root, obsidian_root, run_date)
    overall = cached_api(client, raw_root, "overall.json", "/readdata/detail", {"mode": "overall"})

    years = sorted(
        [{"year": date_parts(int(ts))["year"], "seconds": int(seconds or 0)} for ts, seconds in (overall.get("readTimes") or {}).items() if int(seconds or 0) > 0],
        key=lambda item: item["year"],
    )
    year_data: dict[int, dict] = {}
    month_data: dict[str, dict] = {}
    day_data: dict[str, dict] = {}

    for item in years:
        year = item["year"]
        annual = cached_api(
            client,
            raw_root,
            f"annual-{year}.json",
            "/readdata/detail",
            {"mode": "annually", "baseTime": timestamp_for_date(f"{year}-01-02")},
        )
        year_data[year] = annual

        for timestamp, seconds in (annual.get("readTimes") or {}).items():
            if int(seconds or 0) <= 0:
                continue
            parts = date_parts(int(timestamp))
            month_key = f"{parts['year']}-{parts['month']:02d}"
            monthly = cached_api(
                client,
                raw_root,
                f"monthly-{month_key}.json",
                "/readdata/detail",
                {"mode": "monthly", "baseTime": timestamp_for_date(f"{month_key}-02")},
            )
            month_data[month_key] = monthly

        for timestamp, seconds in (annual.get("dailyReadTimes") or {}).items():
            date = format_date(datetime.fromtimestamp(int(timestamp), TZ))
            day_data[date] = {"date": date, "seconds": int(seconds or 0), "year": year, "month": date[:7]}

    for month_key, monthly in month_data.items():
        for timestamp, seconds in (monthly.get("readTimes") or {}).items():
            date = format_date(datetime.fromtimestamp(int(timestamp), TZ))
            day_data.setdefault(date, {"date": date, "seconds": int(seconds or 0), "year": int(date[:4]), "month": month_key})

    (dashboard_root / "阅读时间总览.md").write_text(render_overview(overall, years, year_data, month_data, day_data, book_links), encoding="utf-8")

    for item in years:
        year = item["year"]
        (years_dir / f"{year}.md").write_text(render_year_page(year, year_data, month_data, day_data, book_links), encoding="utf-8")

    for month_key in sorted(month_data):
        (months_dir / f"{month_key}.md").write_text(render_month_page(month_key, month_data, day_data, book_links), encoding="utf-8")

    active_days = sorted([day for day in day_data.values() if day["seconds"] > 0], key=lambda item: item["date"])
    for day in active_days:
        (days_dir / f"{day['date']}.md").write_text(render_day_page(day), encoding="utf-8")

    summary = {
        "syncedAt": datetime.now(TZ).isoformat(),
        "years": len(years),
        "months": len(month_data),
        "days": len(active_days),
        "totalReadTime": overall.get("totalReadTime"),
        "readDays": overall.get("readDays"),
        "note": "WeRead /readdata/detail does not expose per-book per-day reading time. Book-time tables use each period's readLongest ranking returned by the API.",
    }
    write_json(data_root / "summary.json", summary)
    print(f"Generated reading time dashboards in {dashboard_root}")
    return 0


class WeReadClient:
    def __init__(self, api_key: str):
        self.api_key = api_key

    def api(self, api_name: str, params: dict | None = None) -> dict:
        payload = json.dumps({"api_name": api_name, **(params or {}), "skill_version": SKILL_VERSION}, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            ENDPOINT,
            data=payload,
            method="POST",
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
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


def cached_api(client: WeReadClient, raw_root: Path, file_name: str, api_name: str, params: dict) -> dict:
    file_path = raw_root / file_name
    if file_path.exists():
        return load_json(file_path)
    data = client.api(api_name, params)
    write_json(file_path, data)
    return data


def render_overview(overall: dict, years: list[dict], year_data: dict[int, dict], month_data: dict[str, dict], day_data: dict[str, dict], book_links: dict[str, str]) -> str:
    lines = with_frontmatter("WeRead Reading Time Overview", {"type": "overview"})
    lines.extend([
        "# 阅读时间总览",
        "",
        "> [!summary] 总计",
        f"> 阅读总时长：**{format_duration(overall.get('totalReadTime'))}**",
        ">",
        f"> 阅读天数：**{overall.get('readDays') or 0} 天**",
        ">",
        "> 数据口径：年/月/日总时长来自 `/readdata/detail`；书籍时长为接口返回的周期阅读排行，不是按日拆分。",
        "",
        "## 年度看板",
        "",
        "| 年份 | 总时长 | 阅读天数 | 月份 | 看板 |",
        "|---|---:|---:|---:|---|",
    ])
    for item in sorted(years, key=lambda x: x["year"], reverse=True):
        year = item["year"]
        annual = year_data.get(year, {})
        month_count = len([value for value in (annual.get("readTimes") or {}).values() if int(value or 0) > 0])
        lines.append(f"| {year} | {format_duration(item['seconds'])} | {annual.get('readDays') or 0} | {month_count} | {wikilink(f'Reading Time/Years/{year}', '打开')} |")

    lines.extend(["", "## 全部年份热力图", ""])
    for item in sorted(years, key=lambda x: x["year"], reverse=True):
        year = item["year"]
        lines.extend([f"### {year}", "", render_year_heatmap(year, day_data), ""])
    lines.extend(["## 总计书籍排行", "", render_book_table(overall.get("readLongest") or [], book_links), ""])
    return "\n".join(lines).strip() + "\n"


def render_year_page(year: int, year_data: dict[int, dict], month_data: dict[str, dict], day_data: dict[str, dict], book_links: dict[str, str]) -> str:
    annual = year_data.get(year, {})
    lines = with_frontmatter(f"{year} Reading Time", {"type": "year", "year": year})
    lines.extend([
        f"# {year} 阅读时间",
        "",
        "> [!summary] 年度统计",
        f"> 总时长：**{format_duration(annual.get('totalReadTime'))}**",
        ">",
        f"> 阅读天数：**{annual.get('readDays') or 0} 天**",
        ">",
        f"> 自然日均：**{format_duration(annual.get('dayAverageReadTime'))}**",
        "",
        "## 热力图",
        "",
        render_year_heatmap(year, day_data),
        "",
        "## 月度看板",
        "",
        "| 月份 | 总时长 | 阅读天数 | 书籍排行 | 明细 |",
        "|---|---:|---:|---:|---|",
    ])
    for timestamp, seconds in sorted((annual.get("readTimes") or {}).items(), key=lambda item: int(item[0]), reverse=True):
        if int(seconds or 0) <= 0:
            continue
        parts = date_parts(int(timestamp))
        month_key = f"{parts['year']}-{parts['month']:02d}"
        monthly = month_data.get(month_key, {})
        lines.append(f"| {month_key} | {format_duration(seconds)} | {monthly.get('readDays') or 0} | {len(monthly.get('readLongest') or [])} | {wikilink(f'Reading Time/Months/{month_key}', '打开')} |")
    lines.extend(["", "## 本年书籍时间", "", render_book_table(annual.get("readLongest") or [], book_links), ""])
    return "\n".join(lines).strip() + "\n"


def render_month_page(month_key: str, month_data: dict[str, dict], day_data: dict[str, dict], book_links: dict[str, str]) -> str:
    monthly = month_data.get(month_key, {})
    lines = with_frontmatter(f"{month_key} Reading Time", {"type": "month", "month": month_key})
    lines.extend([
        f"# {month_key} 阅读时间",
        "",
        "> [!summary] 月度统计",
        f"> 总时长：**{format_duration(monthly.get('totalReadTime'))}**",
        ">",
        f"> 阅读天数：**{monthly.get('readDays') or 0} 天**",
        ">",
        f"> 自然日均：**{format_duration(monthly.get('dayAverageReadTime'))}**",
        "",
        "## 本月热力图",
        "",
        render_month_calendar(month_key, day_data),
        "",
        "## 每日明细",
        "",
        "| 日期 | 时长 | 明细 |",
        "|---|---:|---|",
    ])
    for day in days_in_month(month_key, day_data):
        if day["seconds"] > 0:
            lines.append(f"| {day['date']} | {format_duration(day['seconds'])} | {wikilink(f'Reading Time/Days/{day['date']}', '打开')} |")
    lines.extend(["", "## 本月书籍时间", "", render_book_table(monthly.get("readLongest") or [], book_links), ""])
    return "\n".join(lines).strip() + "\n"


def render_day_page(day: dict) -> str:
    lines = with_frontmatter(f"{day['date']} Reading Time", {"type": "day", "date": day["date"]})
    lines.extend([
        f"# {day['date']} 阅读时间",
        "",
        "> [!summary] 当日统计",
        f"> 总时长：**{format_duration(day['seconds'])}**",
        ">",
        f"> {wikilink(f'Reading Time/Months/{day['month']}', '返回月度看板')} · {wikilink(f'Reading Time/Years/{day['year']}', '返回年度看板')}",
        "",
        "## 说明",
        "",
        "微信读书当前接口只返回每日总阅读时长，不返回单日按书拆分；按书时长请看对应月度或年度看板里的书籍排行。",
        "",
    ])
    return "\n".join(lines).strip() + "\n"


def render_book_table(items: list[dict], book_links: dict[str, str]) -> str:
    if not items:
        return "_该周期未返回书籍阅读时长排行。_"
    lines = ["| 书籍 | 作者 | 时长 | 标签 | 明细 |", "|---|---|---:|---|---|"]
    for item in items:
        book = item.get("book") or item.get("albumInfo") or {}
        book_id = str(book.get("bookId") or book.get("albumId") or "")
        title = clean_cell(book.get("title") or book.get("name") or "未知书籍")
        author = clean_cell(book.get("author") or book.get("authorName") or "")
        note_link = book_links.get(book_id)
        title_cell = wikilink(note_link, title) if note_link else title
        detail_cell = wikilink(note_link, "笔记") if note_link else ""
        lines.append(f"| {title_cell} | {author} | {format_duration(item.get('readTime'))} | {'、'.join(item.get('tags') or [])} | {detail_cell} |")
    return "\n".join(lines)


def render_year_heatmap(year: int, day_data: dict[str, dict]) -> str:
    lines = ['<div class="weread-heatmap year-heatmap">']
    for month in range(1, 13):
        month_key = f"{year}-{month:02d}"
        lines.extend([
            '<div class="weread-heat-month">',
            f'<div class="weread-heat-month-title">{internal_html_link(f"Reading Time/Months/{month_key}", month_key)}</div>',
            render_month_cells(month_key, day_data),
            "</div>",
        ])
    lines.extend([
        "</div>",
        "",
        '<div class="weread-heat-legend"><span>少</span><i class="level-0"></i><i class="level-1"></i><i class="level-2"></i><i class="level-3"></i><i class="level-4"></i><span>多</span></div>',
    ])
    return "\n".join(lines)


def render_month_calendar(month_key: str, day_data: dict[str, dict]) -> str:
    return "\n".join([
        '<div class="weread-heatmap single-month">',
        '<div class="weread-heat-month full">',
        render_month_cells(month_key, day_data),
        "</div>",
        "</div>",
    ])


def render_month_cells(month_key: str, day_data: dict[str, dict]) -> str:
    year, month = map(int, month_key.split("-"))
    first = datetime(year, month, 1, tzinfo=timezone.utc)
    next_month = datetime(year + (1 if month == 12 else 0), 1 if month == 12 else month + 1, 1, tzinfo=timezone.utc)
    last_day = (next_month - first).days
    offset = (first.weekday() + 1) % 7
    cells = ['<span class="weread-heat-cell empty"></span>' for _ in range(offset)]
    for day in range(1, last_day + 1):
        date = f"{month_key}-{day:02d}"
        seconds = day_data.get(date, {}).get("seconds", 0)
        level = heat_level(seconds)
        title = f"{date} · {format_duration(seconds)}"
        if seconds > 0:
            cells.append(internal_html_link(f"Reading Time/Days/{date}", "", f"weread-heat-cell level-{level}", title))
        else:
            cells.append(f'<span class="weread-heat-cell level-0" title="{escape_html(title)}"></span>')
    return f'<div class="weread-heat-cells">{"".join(cells)}</div>'


def days_in_month(month_key: str, day_data: dict[str, dict]) -> list[dict]:
    return sorted([day for day in day_data.values() if day["month"] == month_key], key=lambda item: item["date"])


def load_book_links(workspace_root: Path, obsidian_root: Path, run_date: str) -> dict[str, str]:
    candidates = [
        workspace_root / "weread-reading-data" / run_date / "obsidian-render" / "summary.json",
        workspace_root / "weread-reading-data" / "2026-05-19" / "obsidian-render" / "summary.json",
        workspace_root / "weread-reading-data" / "2026-05-18" / "obsidian-render" / "summary.json",
        workspace_root / "weread-reading-data" / "2026-05-18" / "obsidian-sync" / "summary.json",
    ]
    links: dict[str, str] = {}
    for candidate in candidates:
        summary = load_optional_json(candidate)
        for book in (summary or {}).get("books", []):
            if not book.get("bookId") or not book.get("notePath"):
                continue
            rel = Path(book["notePath"]).relative_to(obsidian_root).with_suffix("").as_posix()
            links[str(book["bookId"])] = rel
        if links:
            break
    return links


def install_reading_time_css(obsidian_root: Path) -> None:
    snippet_dir = obsidian_root / ".obsidian" / "snippets"
    snippet_dir.mkdir(parents=True, exist_ok=True)
    (snippet_dir / "weread-reading-time.css").write_text(reading_time_css(), encoding="utf-8")
    appearance_path = obsidian_root / ".obsidian" / "appearance.json"
    appearance = load_optional_json(appearance_path) or {}
    snippets = set(appearance.get("enabledCssSnippets") or [])
    snippets.add("weread-reading-time")
    appearance["enabledCssSnippets"] = sorted(snippets)
    write_json(appearance_path, appearance)


def with_frontmatter(title: str, extra: dict) -> list[str]:
    lines = ["---", "source: WeRead", "cssclasses:", "  - weread-reading-time", f'title: "{escape_yaml(title)}"']
    for key, value in extra.items():
        if isinstance(value, int):
            lines.append(f"{key}: {value}")
        else:
            lines.append(f'{key}: "{escape_yaml(value)}"')
    lines.extend([f'syncedAt: "{datetime.now(TZ).isoformat()}"', "---", ""])
    return lines


def heat_level(seconds) -> int:
    seconds = int(seconds or 0)
    if seconds <= 0:
        return 0
    if seconds < 15 * 60:
        return 1
    if seconds < 45 * 60:
        return 2
    if seconds < 90 * 60:
        return 3
    return 4


def timestamp_for_date(date: str) -> int:
    return int(datetime.fromisoformat(f"{date}T00:00:00+08:00").timestamp())


def date_parts(timestamp: int) -> dict[str, int]:
    date = datetime.fromtimestamp(timestamp, TZ)
    return {"year": date.year, "month": date.month, "day": date.day}


def format_date(date: datetime) -> str:
    return date.astimezone(TZ).strftime("%Y-%m-%d")


def format_duration(value) -> str:
    seconds = max(0, int(value or 0))
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    if hours:
        return f"{hours}小时{minutes}分钟"
    return f"{minutes}分钟"


def wikilink(target: str, label: str) -> str:
    return f"[[{target}|{label}]]"


def internal_html_link(target: str, label: str = "", class_name: str = "internal-link", title: str = "") -> str:
    attrs = [
        f'data-href="{escape_html(target)}"',
        f'href="{escape_html(target)}"',
        f'class="{escape_html(class_name)}"',
    ]
    if title:
        attrs.append(f'title="{escape_html(title)}"')
    return f"<a {' '.join(attrs)}>{escape_html(label)}</a>"


def clean_cell(value) -> str:
    return str(value or "").replace("|", "｜").replace("\n", " ").strip()


def escape_yaml(value) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


def escape_html(value) -> str:
    return str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def load_json(file_path: Path):
    return json.loads(file_path.read_text(encoding="utf-8"))


def load_optional_json(file_path: Path):
    return load_json(file_path) if file_path.exists() else None


def write_json(file_path: Path, data) -> None:
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def reading_time_css() -> str:
    return """
.markdown-preview-view.weread-reading-time {
  --wr-heat-0: rgba(127, 127, 127, 0.12);
  --wr-heat-1: rgba(47, 111, 109, 0.22);
  --wr-heat-2: rgba(47, 111, 109, 0.42);
  --wr-heat-3: rgba(47, 111, 109, 0.66);
  --wr-heat-4: rgba(47, 111, 109, 0.9);
}

.markdown-preview-view.weread-reading-time .weread-heatmap.year-heatmap {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 14px;
  margin: 12px 0 8px;
}

.markdown-preview-view.weread-reading-time .weread-heat-month {
  padding: 10px;
  border: 1px solid var(--background-modifier-border);
  border-radius: 8px;
  background: var(--background-secondary);
}

.markdown-preview-view.weread-reading-time .weread-heat-month-title {
  margin-bottom: 8px;
  font-weight: 650;
}

.markdown-preview-view.weread-reading-time .weread-heat-cells {
  display: grid;
  grid-template-columns: repeat(7, 14px);
  gap: 4px;
}

.markdown-preview-view.weread-reading-time .weread-heat-cell {
  display: block;
  width: 14px;
  height: 14px;
  border-radius: 3px;
  background: var(--wr-heat-0);
}

.markdown-preview-view.weread-reading-time a.weread-heat-cell {
  text-decoration: none;
}

.markdown-preview-view.weread-reading-time .weread-heat-cell.empty {
  background: transparent;
}

.markdown-preview-view.weread-reading-time .level-0 { background: var(--wr-heat-0); }
.markdown-preview-view.weread-reading-time .level-1 { background: var(--wr-heat-1); }
.markdown-preview-view.weread-reading-time .level-2 { background: var(--wr-heat-2); }
.markdown-preview-view.weread-reading-time .level-3 { background: var(--wr-heat-3); }
.markdown-preview-view.weread-reading-time .level-4 { background: var(--wr-heat-4); }

.markdown-preview-view.weread-reading-time .weread-heat-legend {
  display: flex;
  align-items: center;
  gap: 6px;
  color: var(--text-muted);
  font-size: 0.86em;
  margin: 8px 0 20px;
}

.markdown-preview-view.weread-reading-time .weread-heat-legend i {
  width: 14px;
  height: 14px;
  border-radius: 3px;
  display: inline-block;
}
"""


if __name__ == "__main__":
    raise SystemExit(main())
