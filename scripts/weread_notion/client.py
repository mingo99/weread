"""Notion API client with retry and rate-limiting."""

from __future__ import annotations

import http.client
import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from weread_common import list_chunks

NOTION_API = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"
NOTION_FILE_UPLOAD_VERSION = "2026-03-11"
NOTION_REQUEST_TIMEOUT_SECONDS = 25
NOTION_REQUEST_ATTEMPTS = 6


def _multipart_body(boundary: str, file_path: Path, content_type: str) -> bytes:
    header = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{file_path.name}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode("utf-8")
    footer = f"\r\n--{boundary}--\r\n".encode("utf-8")
    return header + file_path.read_bytes() + footer


class NotionClient:
    """Notion API client with retry, throttling, and file upload support."""

    def __init__(self, token: str, logger=None):
        self.token = token
        self.logger = logger
        self._last_request_at = 0.0

    def request(
        self,
        method: str,
        path: str,
        payload: dict | None = None,
        headers: dict[str, str] | None = None,
        raw_body: bytes | None = None,
        notion_version: str = NOTION_VERSION,
    ) -> dict:
        self._throttle()
        data = raw_body if raw_body is not None else json.dumps(payload or {}, ensure_ascii=False).encode("utf-8") if payload is not None else None
        request_headers = {
            "Authorization": f"Bearer {self.token}",
            "Notion-Version": notion_version,
        }
        if raw_body is not None:
            request_headers.update(headers or {})
        else:
            request_headers["Content-Type"] = "application/json"
            request_headers.update(headers or {})
        request = urllib.request.Request(
            f"{NOTION_API}{path}",
            data=data,
            method=method,
            headers=request_headers,
        )
        started = time.monotonic()
        for attempt in range(NOTION_REQUEST_ATTEMPTS):
            attempt_started = time.monotonic()
            if self.logger:
                self.logger.log_detail(f"notion {method} {path} attempt {attempt + 1}/{NOTION_REQUEST_ATTEMPTS}")
            try:
                with urllib.request.urlopen(request, timeout=NOTION_REQUEST_TIMEOUT_SECONDS) as response:
                    self._last_request_at = time.monotonic()
                    text = response.read().decode("utf-8")
                    elapsed = time.monotonic() - attempt_started
                    if self.logger:
                        self.logger.log_detail(f"notion {method} {path} ok in {elapsed:.1f}s")
                    return json.loads(text) if text else {}
            except urllib.error.HTTPError as exc:
                text = exc.read().decode("utf-8", errors="replace")
                elapsed = time.monotonic() - attempt_started
                if self.logger:
                    self.logger.log_detail(f"notion {method} {path} HTTP {exc.code} after {elapsed:.1f}s")
                if exc.code in (301, 429, 502, 503, 504) and attempt < NOTION_REQUEST_ATTEMPTS - 1:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise RuntimeError(f"Notion {method} {path} HTTP {exc.code}: {text[:500]}") from exc
            except (urllib.error.URLError, http.client.RemoteDisconnected, ConnectionResetError, TimeoutError, socket.timeout) as exc:
                elapsed = time.monotonic() - attempt_started
                if self.logger:
                    self.logger.log_detail(f"notion {method} {path} network error after {elapsed:.1f}s: {exc}")
                if attempt < NOTION_REQUEST_ATTEMPTS - 1:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise RuntimeError(f"Notion {method} {path} network error: {exc}") from exc

        elapsed = time.monotonic() - started
        raise RuntimeError(f"Notion {method} {path} failed after retries in {elapsed:.1f}s")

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

    def first_database_page(self, database_id: str) -> dict:
        data = self.request("POST", f"/databases/{database_id}/query", {"page_size": 1})
        results = data.get("results") or []
        if not results:
            raise RuntimeError(f"Notion database {database_id} did not return any pages")
        return results[0]

    def retrieve_page(self, page_id: str) -> dict:
        return self.request("GET", f"/pages/{page_id}")

    def retrieve_database(self, database_id: str) -> dict:
        return self.request("GET", f"/databases/{database_id}")

    def update_database(self, database_id: str, properties: dict) -> dict:
        return self.request("PATCH", f"/databases/{database_id}", {"properties": properties})

    def update_database_title(self, database_id: str, title: str) -> dict:
        return self.request("PATCH", f"/databases/{database_id}", {"title": [{"type": "text", "text": {"content": title}}]})

    def create_database(self, parent: dict, title: str, properties: dict) -> dict:
        return self.request(
            "POST",
            "/databases",
            {
                "parent": parent,
                "title": [{"type": "text", "text": {"content": title}}],
                "properties": properties,
            },
        )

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

    def retrieve_block(self, block_id: str) -> dict:
        return self.request("GET", f"/blocks/{block_id}")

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

    def create_file_upload(self, filename: str, content_type: str) -> str:
        data = self.request(
            "POST",
            "/file_uploads",
            {"filename": filename, "content_type": content_type},
            notion_version=NOTION_FILE_UPLOAD_VERSION,
        )
        return data["id"]

    def send_file_upload(self, upload_id: str, file_path: Path, content_type: str) -> None:
        boundary = f"----weread-heatmap-{uuid.uuid4().hex}"
        self.request(
            "POST",
            f"/file_uploads/{upload_id}/send",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            raw_body=_multipart_body(boundary, file_path, content_type),
            notion_version=NOTION_FILE_UPLOAD_VERSION,
        )
