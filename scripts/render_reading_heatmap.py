#!/usr/bin/env python3
"""Render a GitHubPoster-style reading heatmap from local WeRead records."""

from __future__ import annotations

import argparse
import calendar
import html
import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import quantiles
from typing import Iterable

DEFAULT_COLORS = {
    "empty": "#ECEEEF",
    "level1": "#A7D7FA",
    "level2": "#80C6FC",
    "level3": "#5BB6FD",
    "level4": "#34A7FF",
    "text": "#24292f",
    "muted": "#57606a",
    "line": "#d0d7de",
    "background": "#ffffff",
}


@dataclass(frozen=True)
class DayValue:
    day: date
    seconds: int


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate a local GitHubPoster-style SVG for WeRead reading time."
    )
    parser.add_argument("--input", type=Path, help="reading_time_days.json or date-value JSON.")
    parser.add_argument("--year", type=int, default=date.today().year)
    parser.add_argument("--output", type=Path, help="Output SVG path.")
    parser.add_argument("--png-output", type=Path, help="Optional output PNG path.")
    parser.add_argument("--no-png", action="store_true", help="Skip PNG generation.")
    parser.add_argument(
        "--json-output",
        type=Path,
        help="Optional GitHubPoster-compatible JSON output path.",
    )
    parser.add_argument("--title", default="WeRead Reading Heatmap")
    parser.add_argument("--me", default="WeRead")
    parser.add_argument(
        "--thresholds",
        help="Comma-separated minute thresholds for levels 1-4, e.g. 15,30,60,120.",
    )
    parser.add_argument("--cell-size", type=int, default=12)
    parser.add_argument("--cell-gap", type=int, default=3)
    parser.add_argument("--track-color", default=DEFAULT_COLORS["empty"])
    parser.add_argument("--special-color1", default=DEFAULT_COLORS["level3"])
    parser.add_argument("--special-color2", default=DEFAULT_COLORS["level4"])
    parser.add_argument("--base-dir", type=Path, default=Path("weread-reading-data"))
    return parser.parse_args()


def latest_reading_time_file(base_dir: Path) -> Path:
    candidates = sorted(
        base_dir.glob("*/notion-sync/records/reading_time_days.json"),
        reverse=True,
    )
    if not candidates:
        raise FileNotFoundError(
            "No reading_time_days.json found. Pass --input explicitly or run dry-run first."
        )
    return candidates[0]


def output_dir_for_input(input_path: Path) -> Path:
    if input_path.name == "reading_time_days.json" and input_path.parent.name == "records":
        return input_path.parent.parent
    return input_path.parent


def parse_date(value: str) -> date:
    return datetime.strptime(value[:10], "%Y-%m-%d").date()


def load_day_values(path: Path) -> list[DayValue]:
    data = json.loads(path.read_text(encoding="utf-8"))
    values: list[DayValue] = []

    if isinstance(data, dict):
        for key, raw_value in data.items():
            if raw_value is None:
                continue
            minutes = float(raw_value)
            values.append(DayValue(parse_date(key), int(round(minutes * 60))))
        return values

    if not isinstance(data, list):
        raise ValueError("Input must be a list of records or a date-value JSON object.")

    for row in data:
        if not isinstance(row, dict) or not row.get("date"):
            continue
        seconds = row.get("read_seconds", row.get("seconds", row.get("value", 0))) or 0
        values.append(DayValue(parse_date(str(row["date"])), int(round(float(seconds)))))
    return values


def year_days(year: int) -> Iterable[date]:
    current = date(year, 1, 1)
    end = date(year, 12, 31)
    while current <= end:
        yield current
        current += timedelta(days=1)


def minute_thresholds(values: list[int], explicit: str | None) -> tuple[float, float, float, float]:
    if explicit:
        parts = [float(part.strip()) for part in explicit.split(",") if part.strip()]
        if len(parts) != 4:
            raise ValueError("--thresholds must contain exactly four comma-separated numbers.")
        return tuple(parts)  # type: ignore[return-value]

    positive = sorted(value for value in values if value > 0)
    if not positive:
        return (15.0, 30.0, 60.0, 120.0)
    if len(positive) < 4:
        high = max(positive)
        return (max(1.0, high * 0.25), high * 0.5, high * 0.75, high)

    q1, q2, q3 = quantiles(positive, n=4, method="inclusive")
    return (max(1.0, q1), max(q1 + 1.0, q2), max(q2 + 1.0, q3), max(q3 + 1.0, max(positive)))


def level_for(minutes: float, thresholds: tuple[float, float, float, float]) -> int:
    if minutes <= 0:
        return 0
    for index, threshold in enumerate(thresholds, start=1):
        if minutes <= threshold:
            return index
    return 4


def format_duration(seconds: int) -> str:
    minutes = int(round(seconds / 60))
    hours, mins = divmod(minutes, 60)
    if hours and mins:
        return f"{hours}h {mins}m"
    if hours:
        return f"{hours}h"
    return f"{mins}m"


def github_json(values_by_day: dict[date, int], year: int) -> dict[str, int]:
    result: dict[str, int] = {}
    for day in year_days(year):
        minutes = int(round(values_by_day.get(day, 0) / 60))
        if minutes > 0:
            result[day.isoformat()] = minutes
    return result


def month_label_positions(year: int, start: date, cell_size: int, cell_gap: int) -> list[tuple[int, str]]:
    positions = []
    seen_months: set[int] = set()
    for day in year_days(year):
        if day.month in seen_months:
            continue
        seen_months.add(day.month)
        week = ((day - start).days) // 7
        x = week * (cell_size + cell_gap)
        positions.append((x, calendar.month_abbr[day.month]))
    return positions


def render_svg(
    values_by_day: dict[date, int],
    year: int,
    title: str,
    me: str,
    thresholds: tuple[float, float, float, float],
    cell_size: int,
    cell_gap: int,
    track_color: str,
    special_color1: str,
    special_color2: str,
) -> str:
    start = date(year, 1, 1)
    start -= timedelta(days=(start.weekday() + 1) % 7)
    end = date(year, 12, 31)
    end += timedelta(days=(5 - end.weekday()) % 7 + 1)
    weeks = ((end - start).days // 7) + 1

    left = 64
    top = 92
    grid_width = weeks * (cell_size + cell_gap) - cell_gap
    grid_height = 7 * (cell_size + cell_gap) - cell_gap
    width = left + grid_width + 56
    height = top + grid_height + 74

    colors = {
        0: track_color,
        1: DEFAULT_COLORS["level1"],
        2: DEFAULT_COLORS["level2"],
        3: special_color1,
        4: special_color2,
    }
    total_seconds = sum(values_by_day.get(day, 0) for day in year_days(year))
    read_days = sum(1 for day in year_days(year) if values_by_day.get(day, 0) > 0)
    max_seconds = max((values_by_day.get(day, 0) for day in year_days(year)), default=0)

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-label="{html.escape(title)}">',
        f'<rect width="{width}" height="{height}" rx="16" fill="{DEFAULT_COLORS["background"]}"/>',
        f'<text x="28" y="36" font-size="22" font-family="-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif" '
        f'font-weight="700" fill="{DEFAULT_COLORS["text"]}">{html.escape(title)}</text>',
        f'<text x="28" y="61" font-size="13" font-family="-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif" '
        f'fill="{DEFAULT_COLORS["muted"]}">{html.escape(me)} · {year} · '
        f'{read_days} reading days · {format_duration(total_seconds)} total · max {format_duration(max_seconds)}</text>',
    ]

    for x, label in month_label_positions(year, start, cell_size, cell_gap):
        parts.append(
            f'<text x="{left + x}" y="{top - 16}" font-size="11" '
            f'font-family="-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif" '
            f'fill="{DEFAULT_COLORS["muted"]}">{label}</text>'
        )

    for row, label in [(1, "Mon"), (3, "Wed"), (5, "Fri")]:
        y = top + row * (cell_size + cell_gap) + cell_size - 2
        parts.append(
            f'<text x="28" y="{y}" font-size="10" '
            f'font-family="-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif" '
            f'fill="{DEFAULT_COLORS["muted"]}">{label}</text>'
        )

    current = start
    while current <= end:
        week = (current - start).days // 7
        row = (current.weekday() + 1) % 7
        x = left + week * (cell_size + cell_gap)
        y = top + row * (cell_size + cell_gap)
        in_year = current.year == year
        seconds = values_by_day.get(current, 0) if in_year else 0
        minutes = seconds / 60
        level = level_for(minutes, thresholds) if in_year else 0
        opacity = "1" if in_year else "0.35"
        tooltip = f"{current.isoformat()}: {format_duration(seconds)}"
        parts.append(
            f'<rect x="{x}" y="{y}" width="{cell_size}" height="{cell_size}" rx="3" '
            f'fill="{colors[level]}" opacity="{opacity}" stroke="{DEFAULT_COLORS["line"]}" stroke-width="0.5">'
            f"<title>{html.escape(tooltip)}</title></rect>"
        )
        current += timedelta(days=1)

    parts.append("</svg>")
    return "\n".join(parts)


def render_png(
    values_by_day: dict[date, int],
    year: int,
    title: str,
    me: str,
    thresholds: tuple[float, float, float, float],
    cell_size: int,
    cell_gap: int,
    track_color: str,
    special_color1: str,
    special_color2: str,
    output: Path,
) -> bool:
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception:
        return False

    def rgb(hex_color: str) -> tuple[int, int, int]:
        hex_color = hex_color.lstrip("#")
        return tuple(int(hex_color[index : index + 2], 16) for index in (0, 2, 4))

    def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        candidates = [
            "/System/Library/Fonts/Helvetica.ttc",
            "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
            "/System/Library/Fonts/PingFang.ttc",
        ]
        for candidate in candidates:
            try:
                return ImageFont.truetype(candidate, size=size, index=1 if bold else 0)
            except Exception:
                continue
        return ImageFont.load_default()

    start = date(year, 1, 1)
    start -= timedelta(days=(start.weekday() + 1) % 7)
    end = date(year, 12, 31)
    end += timedelta(days=(5 - end.weekday()) % 7 + 1)
    weeks = ((end - start).days // 7) + 1

    left = 64
    top = 92
    grid_width = weeks * (cell_size + cell_gap) - cell_gap
    grid_height = 7 * (cell_size + cell_gap) - cell_gap
    width = left + grid_width + 56
    height = top + grid_height + 74
    scale = 2

    colors = {
        0: rgb(track_color),
        1: rgb(DEFAULT_COLORS["level1"]),
        2: rgb(DEFAULT_COLORS["level2"]),
        3: rgb(special_color1),
        4: rgb(special_color2),
    }
    total_seconds = sum(values_by_day.get(day, 0) for day in year_days(year))
    read_days = sum(1 for day in year_days(year) if values_by_day.get(day, 0) > 0)
    max_seconds = max((values_by_day.get(day, 0) for day in year_days(year)), default=0)

    img = Image.new("RGB", (width * scale, height * scale), rgb(DEFAULT_COLORS["background"]))
    draw = ImageDraw.Draw(img)

    def sx(value: int | float) -> int:
        return int(round(value * scale))

    text_color = rgb(DEFAULT_COLORS["text"])
    muted = rgb(DEFAULT_COLORS["muted"])
    line = rgb(DEFAULT_COLORS["line"])
    draw.text((sx(28), sx(22)), title, fill=text_color, font=font(22 * scale, True))
    subtitle = (
        f"{me} · {year} · {read_days} reading days · "
        f"{format_duration(total_seconds)} total · max {format_duration(max_seconds)}"
    )
    draw.text((sx(28), sx(49)), subtitle, fill=muted, font=font(13 * scale))

    for x, label in month_label_positions(year, start, cell_size, cell_gap):
        draw.text((sx(left + x), sx(top - 27)), label, fill=muted, font=font(11 * scale))

    for row, label in [(1, "Mon"), (3, "Wed"), (5, "Fri")]:
        y = top + row * (cell_size + cell_gap) + 1
        draw.text((sx(28), sx(y)), label, fill=muted, font=font(10 * scale))

    current = start
    while current <= end:
        week = (current - start).days // 7
        row = (current.weekday() + 1) % 7
        x = left + week * (cell_size + cell_gap)
        y = top + row * (cell_size + cell_gap)
        in_year = current.year == year
        seconds = values_by_day.get(current, 0) if in_year else 0
        level = level_for(seconds / 60, thresholds) if in_year else 0
        fill = colors[level] if in_year else tuple((channel + 255) // 2 for channel in colors[0])
        draw.rounded_rectangle(
            [sx(x), sx(y), sx(x + cell_size), sx(y + cell_size)],
            radius=sx(3),
            fill=fill,
            outline=line,
            width=1,
        )
        current += timedelta(days=1)

    img = img.resize((width, height), Image.Resampling.LANCZOS)
    output.parent.mkdir(parents=True, exist_ok=True)
    img.save(output)
    return True


def main() -> None:
    args = parse_args()
    input_path = args.input or latest_reading_time_file(args.base_dir)
    input_path = input_path.resolve()
    out_dir = output_dir_for_input(input_path)
    output = args.output or out_dir / f"reading-heatmap-{args.year}.svg"
    png_output = args.png_output or out_dir / f"reading-heatmap-{args.year}.png"
    json_output = args.json_output or out_dir / f"github-poster-reading-{args.year}.json"

    day_values = load_day_values(input_path)
    values_by_day = {
        value.day: value.seconds
        for value in day_values
        if value.day.year == args.year and value.seconds > 0
    }
    minutes = [int(round(seconds / 60)) for seconds in values_by_day.values()]
    thresholds = minute_thresholds(minutes, args.thresholds)

    output.parent.mkdir(parents=True, exist_ok=True)
    json_output.parent.mkdir(parents=True, exist_ok=True)
    json_output.write_text(
        json.dumps(github_json(values_by_day, args.year), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    output.write_text(
        render_svg(
            values_by_day=values_by_day,
            year=args.year,
            title=args.title,
            me=args.me,
            thresholds=thresholds,
            cell_size=args.cell_size,
            cell_gap=args.cell_gap,
            track_color=args.track_color,
            special_color1=args.special_color1,
            special_color2=args.special_color2,
        ),
        encoding="utf-8",
    )
    png_written = False
    if not args.no_png:
        png_written = render_png(
            values_by_day=values_by_day,
            year=args.year,
            title=args.title,
            me=args.me,
            thresholds=thresholds,
            cell_size=args.cell_size,
            cell_gap=args.cell_gap,
            track_color=args.track_color,
            special_color1=args.special_color1,
            special_color2=args.special_color2,
            output=png_output,
        )

    print(f"Input: {input_path}")
    print(f"SVG: {output.resolve()}")
    if png_written:
        print(f"PNG: {png_output.resolve()}")
    elif not args.no_png:
        print("PNG: skipped because Pillow is not installed")
    print(f"GitHubPoster JSON: {json_output.resolve()}")
    print(f"Reading days: {sum(1 for value in values_by_day.values() if value > 0)}")


if __name__ == "__main__":
    main()
