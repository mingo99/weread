"""Tests for pure functions in weread_common.py."""

from datetime import datetime, timezone, timedelta

from weread_common import (
    TZ,
    clean_text,
    escape_html,
    escape_yaml,
    filter_notebooks_by_book_ids,
    format_date,
    format_duration,
    hash_text,
    heat_level,
    list_chunks,
    note_title,
    number_or_none,
    number_or_zero,
    shelf_book_id_set,
    text_chunks,
    total_note_count,
    truncate,
)


# --- number_or_zero ---

class TestNumberOrZero:
    def test_none(self):
        assert number_or_zero(None) == 0

    def test_zero(self):
        assert number_or_zero(0) == 0

    def test_string_number(self):
        assert number_or_zero("5") == 5

    def test_string_float(self):
        assert number_or_zero("3.14") == 3

    def test_non_numeric_string(self):
        assert number_or_zero("abc") == 0

    def test_empty_string(self):
        assert number_or_zero("") == 0

    def test_float_input(self):
        assert number_or_zero(3.9) == 3

    def test_negative_int(self):
        assert number_or_zero(-5) == -5

    def test_negative_string(self):
        assert number_or_zero("-7") == -7


# --- number_or_none ---

class TestNumberOrNone:
    def test_none(self):
        assert number_or_none(None) is None

    def test_zero(self):
        assert number_or_none(0) == 0

    def test_negative_one(self):
        assert number_or_none(-1) is None

    def test_positive_int(self):
        assert number_or_none(5) == 5

    def test_non_numeric(self):
        assert number_or_none("abc") is None

    def test_negative_string(self):
        assert number_or_none("-3") is None

    def test_string_positive(self):
        assert number_or_none("42") == 42

    def test_string_zero(self):
        assert number_or_none("0") == 0


# --- clean_text ---

class TestCleanText:
    def test_none(self):
        assert clean_text(None) == ""

    def test_plain(self):
        assert clean_text("hello") == "hello"

    def test_spaces(self):
        assert clean_text("  spaces  ") == "spaces"

    def test_carriage_return_newline(self):
        assert clean_text("line1\r\nline2") == "line1\nline2"

    def test_carriage_return_only(self):
        assert clean_text("a\rb") == "a\nb"

    def test_empty_string(self):
        assert clean_text("") == ""

    def test_leading_trailing_whitespace(self):
        assert clean_text("\n\tfoo\n\t") == "foo"


# --- format_date ---

class TestFormatDate:
    def test_known_datetime(self):
        dt = datetime(2026, 6, 6, 12, 0, tzinfo=TZ)
        assert format_date(dt) == "2026-06-06"

    def test_utc_datetime(self):
        utc = timezone.utc
        dt = datetime(2026, 6, 6, 12, 0, tzinfo=utc)
        # 2026-06-06 12:00 UTC = 2026-06-06 20:00 Asia/Shanghai
        result = format_date(dt)
        assert result == "2026-06-06"

    def test_utc_crosses_midnight(self):
        utc = timezone.utc
        # 2026-06-06 16:00 UTC = 2026-06-07 00:00 Asia/Shanghai
        dt = datetime(2026, 6, 6, 16, 0, tzinfo=utc)
        result = format_date(dt)
        assert result == "2026-06-07"

    def test_date_only_keeps_year_month_day(self):
        dt = datetime(2026, 6, 6, 12, 0, tzinfo=TZ)
        assert format_date(dt) == "2026-06-06"


# --- format_duration ---

class TestFormatDuration:
    def test_zero(self):
        assert format_duration(0) == "0分钟"

    def test_one_minute(self):
        assert format_duration(60) == "1分钟"

    def test_one_hour(self):
        assert format_duration(3600) == "1小时0分钟"

    def test_one_hour_one_minute(self):
        assert format_duration(3661) == "1小时1分钟"

    def test_none(self):
        assert format_duration(None) == "0分钟"

    def test_negative(self):
        assert format_duration(-100) == "0分钟"

    def test_two_hours_thirty(self):
        assert format_duration(9000) == "2小时30分钟"


# --- heat_level ---

class TestHeatLevel:
    def test_zero(self):
        assert heat_level(0) == 0

    def test_one_hundred(self):
        # 100 seconds < 15*60 = 900
        assert heat_level(100) == 1

    def test_below_fifteen_minutes(self):
        assert heat_level(899) == 1

    def test_exactly_fifteen_minutes(self):
        assert heat_level(900) == 2

    def test_above_fifteen_below_fortyfive(self):
        assert heat_level(1000) == 2

    def test_exactly_fortyfive_minutes(self):
        assert heat_level(2700) == 3

    def test_above_fortyfive_below_ninety(self):
        assert heat_level(3000) == 3

    def test_exactly_ninety_minutes(self):
        assert heat_level(5400) == 4

    def test_above_ninety(self):
        assert heat_level(6000) == 4

    def test_none(self):
        assert heat_level(None) == 0

    def test_negative(self):
        assert heat_level(-10) == 0


# --- hash_text ---

class TestHashText:
    def test_length_sixteen(self):
        result = hash_text("hello")
        assert len(result) == 16

    def test_deterministic(self):
        assert hash_text("hello") == hash_text("hello")

    def test_different_inputs(self):
        assert hash_text("hello") != hash_text("world")

    def test_hex_chars_only(self):
        result = hash_text("test")
        assert all(c in "0123456789abcdef" for c in result)

    def test_empty_string(self):
        result = hash_text("")
        assert len(result) == 16


# --- escape_html ---

class TestEscapeHtml:
    def test_ampersand(self):
        assert escape_html("a&b") == "a&amp;b"

    def test_less_than(self):
        assert escape_html("<tag>") == "&lt;tag&gt;"

    def test_double_quote(self):
        assert escape_html('say "hi"') == "say &quot;hi&quot;"

    def test_all_together(self):
        expected = "&lt;a href=&quot;x&amp;y&quot;&gt;"
        assert escape_html('<a href="x&y">') == expected

    def test_no_special_chars(self):
        assert escape_html("hello world") == "hello world"


# --- escape_yaml ---

class TestEscapeYaml:
    def test_backslash(self):
        assert escape_yaml("a\\b") == "a\\\\b"

    def test_double_quote(self):
        assert escape_yaml('say "hi"') == 'say \\"hi\\"'

    def test_both(self):
        assert escape_yaml('a\\"b') == 'a\\\\\\"b'

    def test_no_special_chars(self):
        assert escape_yaml("hello") == "hello"


# --- total_note_count ---

class TestTotalNoteCount:
    def test_all_present(self):
        notebook = {"reviewCount": 2, "noteCount": 5, "bookmarkCount": 3}
        assert total_note_count(notebook) == 10

    def test_partial(self):
        notebook = {"reviewCount": 1, "bookmarkCount": 4}
        assert total_note_count(notebook) == 5

    def test_empty(self):
        assert total_note_count({}) == 0

    def test_string_values(self):
        notebook = {"reviewCount": "2", "noteCount": "3", "bookmarkCount": "1"}
        assert total_note_count(notebook) == 6

    def test_none_values(self):
        notebook = {"reviewCount": None, "noteCount": None, "bookmarkCount": None}
        assert total_note_count(notebook) == 0


# --- shelf_book_id_set ---

class TestShelfBookIdSet:
    def test_returns_set(self):
        result = shelf_book_id_set(None)
        assert isinstance(result, set)

    def test_with_books(self):
        shelf = {"books": [{"bookId": "b1"}, {"bookId": "b2"}]}
        assert shelf_book_id_set(shelf) == {"b1", "b2"}

    def test_with_albums(self):
        shelf = {"albums": [{"albumId": "a1"}, {"bookId": "a2"}]}
        assert shelf_book_id_set(shelf) == {"a1", "a2"}

    def test_with_archive(self):
        shelf = {"archive": [{"bookIds": ["b1", "b2"], "albumIds": ["a1"]}]}
        assert shelf_book_id_set(shelf) == {"b1", "b2", "a1"}

    def test_all_together(self):
        shelf = {
            "books": [{"bookId": "b1"}, {"bookId": "b2"}],
            "albums": [{"albumId": "a1"}],
            "archive": [{"bookIds": ["b3"], "albumIds": ["a2", "a3"]}],
        }
        assert shelf_book_id_set(shelf) == {"b1", "b2", "b3", "a1", "a2", "a3"}

    def test_empty_lists(self):
        shelf = {"books": [], "albums": [], "archive": []}
        assert shelf_book_id_set(shelf) == set()

    def test_missing_book_id(self):
        shelf = {"books": [{"noId": "x"}]}
        assert shelf_book_id_set(shelf) == set()

    def test_missing_sections(self):
        shelf = {"books": [{"bookId": "b1"}]}
        # albums and archive are missing entirely
        assert shelf_book_id_set(shelf) == {"b1"}


# --- filter_notebooks_by_book_ids ---

class TestFilterNotebooksByBookIds:
    def test_filters_correctly(self):
        notebooks = [
            {"bookId": "b1", "book": {"bookId": "b1"}},
            {"bookId": "b2", "book": {"bookId": "b2"}},
            {"bookId": "b3", "book": {"bookId": "b3"}},
        ]
        result = filter_notebooks_by_book_ids(notebooks, {"b1", "b3"})
        assert len(result) == 2
        assert result[0]["bookId"] == "b1"
        assert result[1]["bookId"] == "b3"

    def test_empty_book_ids(self):
        notebooks = [{"bookId": "b1"}]
        assert filter_notebooks_by_book_ids(notebooks, set()) == []

    def test_no_match(self):
        notebooks = [{"bookId": "b1"}]
        assert filter_notebooks_by_book_ids(notebooks, {"b2"}) == []

    def test_falls_back_to_book_dot_book_id(self):
        notebooks = [{"book": {"bookId": "b1"}}]
        result = filter_notebooks_by_book_ids(notebooks, {"b1"})
        assert len(result) == 1

    def test_empty_notebooks(self):
        assert filter_notebooks_by_book_ids([], {"b1"}) == []


# --- note_title ---

class TestNoteTitle:
    def test_short_text(self):
        assert note_title("hello") == "hello"

    def test_truncation_at_60_chars(self):
        long = "a" * 70
        result = note_title(long)
        assert len(result) == 60

    def test_whitespace_normalization(self):
        assert note_title("hello   world") == "hello world"

    def test_empty_string(self):
        assert note_title("") == "笔记"

    def test_whitespace_only(self):
        assert note_title("   ") == "笔记"

    def test_strips_whitespace(self):
        assert note_title("  hello  ") == "hello"


# --- truncate ---

class TestTruncate:
    def test_short_string_no_ellipsis(self):
        assert truncate("hello", 10) == "hello"

    def test_long_string_with_ellipsis(self):
        result = truncate("hello world this is long", 10)
        assert result == "hello wor…"
        assert len(result) == 10

    def test_exact_length(self):
        assert truncate("hello", 5) == "hello"

    def test_none(self):
        assert truncate(None, 10) == ""

    def test_zero_limit(self):
        result = truncate("hello", 0)
        assert result == "hell…"


# --- text_chunks ---

class TestTextChunks:
    def test_basic_split(self):
        assert text_chunks("abcdef", 3, 10) == ["abc", "def"]

    def test_within_max_chunks(self):
        result = text_chunks("abcdefgh", 4, 10)
        assert result == ["abcd", "efgh"]

    def test_exceeds_max_chunks_ellipsis(self):
        # "aabbccddee" chunked by 3 -> ["aab", "bcc", "dde", "e"]
        result = text_chunks("aabbccddee", 3, 3)
        assert len(result) == 3
        assert result[0] == "aab"
        assert result[1] == "bcc"
        assert result[2].endswith("…")

    def test_empty(self):
        assert text_chunks("", 10, 10) == []

    def test_none(self):
        assert text_chunks(None, 10, 10) == []

    def test_exact_max_chunks(self):
        result = text_chunks("abcdef", 2, 3)
        assert result == ["ab", "cd", "ef"]

    def test_last_chunk_when_truncated(self):
        # chunk_size=4, max_chunks=2
        # "abcdefghij" -> ["abcd", "efgh", "ij"] but max is 2
        # The last chunk should be truncated to chunk_size-1=3 plus "…"
        result = text_chunks("abcdefghij", 4, 2)
        assert result == ["abcd", "efg…"]


# --- list_chunks ---

class TestListChunks:
    def test_basic_split(self):
        result = list_chunks([1, 2, 3, 4, 5], 2)
        assert result == [[1, 2], [3, 4], [5]]

    def test_exact_divisible(self):
        result = list_chunks([1, 2, 3, 4], 2)
        assert result == [[1, 2], [3, 4]]

    def test_empty(self):
        assert list_chunks([], 3) == []

    def test_single_chunk(self):
        result = list_chunks([1, 2, 3], 5)
        assert result == [[1, 2, 3]]

    def test_strings(self):
        result = list_chunks(["a", "b", "c", "d"], 3)
        assert result == [["a", "b", "c"], ["d"]]
