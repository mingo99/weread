"""Tests for Notion property helper functions in sync_weread_notion.py."""

from sync_weread_notion import (
    desired_property_value,
    notion_property_value,
    page_needs_update,
)


# --- page_needs_update ---

class TestPageNeedsUpdate:
    def test_same_properties_no_update_needed(self):
        page = {
            "properties": {
                "书名": {
                    "type": "title",
                    "title": [{"type": "text", "plain_text": "My Book", "text": {"content": "My Book"}}],
                },
                "作者": {
                    "type": "rich_text",
                    "rich_text": [{"type": "text", "plain_text": "Author", "text": {"content": "Author"}}],
                },
                "来源": {
                    "type": "select",
                    "select": {"name": "WeRead"},
                },
            },
        }
        desired = {
            "书名": {"title": [{"type": "text", "text": {"content": "My Book"}}]},
            "作者": {"rich_text": [{"type": "text", "text": {"content": "Author"}}]},
            "来源": {"select": {"name": "WeRead"}},
        }
        assert page_needs_update(page, desired) is False

    def test_different_rich_text_needs_update(self):
        page = {
            "properties": {
                "作者": {
                    "type": "rich_text",
                    "rich_text": [{"type": "text", "plain_text": "Old", "text": {"content": "Old"}}],
                },
            },
        }
        desired = {"作者": {"rich_text": [{"type": "text", "text": {"content": "New"}}]}}
        assert page_needs_update(page, desired) is True

    def test_different_cover_needs_update(self):
        page = {
            "properties": {},
            "cover": {"type": "external", "external": {"url": "https://old.cover.jpg"}},
        }
        desired = {}
        assert page_needs_update(page, desired, desired_cover_url="https://new.cover.jpg") is True

    def test_same_cover_no_update(self):
        page = {
            "properties": {},
            "cover": {"type": "external", "external": {"url": "https://same.cover.jpg"}},
        }
        desired = {}
        assert page_needs_update(page, desired, desired_cover_url="https://same.cover.jpg") is False

    def test_different_icon_needs_update(self):
        page = {
            "properties": {},
            "icon": {"type": "external", "external": {"url": "https://old.icon.png"}},
        }
        desired = {}
        assert page_needs_update(page, desired, desired_icon_url="https://new.icon.png") is True

    def test_missing_最后同步_on_page_with_desired_trigger(self):
        page = {
            "properties": {
                "来源": {
                    "type": "select",
                    "select": {"name": "WeRead"},
                },
            },
        }
        desired = {
            "来源": {"select": {"name": "WeRead"}},
            "最后同步": {"date": {"start": "2026-06-06T12:00:00"}},
        }
        # page has no "最后同步" property at all so page_last_synced returns ""
        assert page_needs_update(page, desired) is True

    def test_最后同步_present_matches_trigger(self):
        page = {
            "properties": {
                "最后同步": {
                    "type": "date",
                    "date": {"start": "2026-06-06T12:00:00"},
                },
            },
        }
        desired = {
            "最后同步": {"date": {"start": "2026-06-06T12:00:00"}},
        }
        # "最后同步" is excluded from comparison, and there are no other differing props
        assert page_needs_update(page, desired) is False

    def test_empty_desired_properties_no_change(self):
        page = {"properties": {}}
        assert page_needs_update(page, {}) is False


# --- notion_property_value ---

class TestNotionPropertyValue:
    def test_title(self):
        prop = {
            "type": "title",
            "title": [
                {"type": "text", "plain_text": "Hello "},
                {"type": "text", "plain_text": "World"},
            ],
        }
        assert notion_property_value(prop) == "Hello World"

    def test_rich_text(self):
        prop = {
            "type": "rich_text",
            "rich_text": [{"type": "text", "plain_text": "Some text"}],
        }
        assert notion_property_value(prop) == "Some text"

    def test_url(self):
        prop = {"type": "url", "url": "https://example.com"}
        assert notion_property_value(prop) == "https://example.com"

    def test_url_none(self):
        prop = {"type": "url", "url": None}
        assert notion_property_value(prop) == ""

    def test_number_int(self):
        prop = {"type": "number", "number": 42}
        assert notion_property_value(prop) == 42

    def test_number_none(self):
        prop = {"type": "number", "number": None}
        assert notion_property_value(prop) is None

    def test_select(self):
        prop = {"type": "select", "select": {"name": "WeRead"}}
        assert notion_property_value(prop) == "WeRead"

    def test_select_none(self):
        prop = {"type": "select", "select": None}
        assert notion_property_value(prop) == ""

    def test_checkbox_true(self):
        prop = {"type": "checkbox", "checkbox": True}
        assert notion_property_value(prop) is True

    def test_checkbox_false(self):
        prop = {"type": "checkbox", "checkbox": False}
        assert notion_property_value(prop) is False

    def test_date(self):
        prop = {"type": "date", "date": {"start": "2026-06-06"}}
        assert notion_property_value(prop) == "2026-06-06"

    def test_date_none(self):
        prop = {"type": "date", "date": None}
        assert notion_property_value(prop) == ""

    def test_relation(self):
        prop = {
            "type": "relation",
            "relation": [{"id": "aaa"}, {"id": "bbb"}],
        }
        assert notion_property_value(prop) == ["aaa", "bbb"]

    def test_relation_empty(self):
        prop = {"type": "relation", "relation": []}
        assert notion_property_value(prop) == []

    def test_unknown_type(self):
        prop = {"type": "unknown_thing"}
        assert notion_property_value(prop) is None


# --- desired_property_value ---

class TestDesiredPropertyValue:
    def test_title(self):
        prop = {
            "title": [
                {"type": "text", "text": {"content": "Desired "}},
                {"type": "text", "text": {"content": "Title"}},
            ],
        }
        assert desired_property_value(prop) == "Desired Title"

    def test_rich_text(self):
        prop = {"rich_text": [{"type": "text", "text": {"content": "Desired text"}}]}
        assert desired_property_value(prop) == "Desired text"

    def test_url(self):
        prop = {"url": "https://desired.com"}
        assert desired_property_value(prop) == "https://desired.com"

    def test_url_none(self):
        prop = {"url": None}
        assert desired_property_value(prop) == ""

    def test_number(self):
        prop = {"number": 99}
        assert desired_property_value(prop) == 99

    def test_number_none(self):
        prop = {"number": None}
        assert desired_property_value(prop) is None

    def test_select(self):
        prop = {"select": {"name": "已读"}}
        assert desired_property_value(prop) == "已读"

    def test_select_none(self):
        prop = {"select": None}
        assert desired_property_value(prop) == ""

    def test_checkbox_true(self):
        prop = {"checkbox": True}
        assert desired_property_value(prop) is True

    def test_checkbox_false(self):
        prop = {"checkbox": False}
        assert desired_property_value(prop) is False

    def test_date(self):
        prop = {"date": {"start": "2026-06-06"}}
        assert desired_property_value(prop) == "2026-06-06"

    def test_date_none(self):
        prop = {"date": None}
        assert desired_property_value(prop) == ""

    def test_relation(self):
        prop = {"relation": [{"id": "ccc"}, {"id": "ddd"}]}
        assert desired_property_value(prop) == ["ccc", "ddd"]

    def test_relation_order(self):
        prop = {"relation": [{"id": "zzz"}, {"id": "aaa"}]}
        assert desired_property_value(prop) == ["aaa", "zzz"]

    def test_fallback_raw(self):
        prop = {"some_key": "raw_value"}
        assert desired_property_value(prop) == prop
