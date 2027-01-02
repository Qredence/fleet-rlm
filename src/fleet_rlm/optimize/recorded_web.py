"""Answer a case's web calls from recorded pages, and count them."""

import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from fleet_rlm.rlm import module as rlm_module
from fleet_rlm.rlm import tools as tool_api
from fleet_rlm.skills import registry


@dataclass
class CaseTelemetry(rlm_module.TurnTelemetry):
    web_calls: int = 0
    repeated_web_opens: int = 0
    web_exhausted: bool = False


class RecordedWeb:
    """Deterministic recorded web_search/web_open matching skills/web-research host_tools.py."""

    def __init__(self, fixture: Mapping[str, Any], telemetry: CaseTelemetry) -> None:
        path = registry.bundled_skills_dir() / "web-research" / "SKILL.md"
        module = registry.load_host_module(registry.load_skill(path, bundled=True))
        self._web = module.WebResearch(self._fetch, limit=max(0, int(fixture.get("limit", 8))))
        self._searches: dict[str, list[dict[str, Any]]] = {
            str(k): list(v)
            for k, v in (fixture.get("searches") or {}).items()
            if isinstance(v, list)
        }
        self._pages: dict[str, dict[str, Any]] = {
            str(k): dict(v)
            for k, v in (fixture.get("pages") or {}).items()
            if isinstance(v, Mapping)
        }
        self._telemetry = telemetry
        self._opened_targets: set[str] = set()
        self._lock = threading.Lock()

    def _fetch(self, endpoint: str, payload: dict) -> dict:
        if endpoint == "search":
            return {
                "results": [
                    {
                        "title": str(item.get("title", "")),
                        "url": str(item.get("url", "")),
                        "content": str(item.get("snippet", item.get("content", ""))),
                    }
                    for item in self._match_search(payload["query"])[:5]
                    if isinstance(item, Mapping)
                ]
            }
        url = payload["urls"][0]
        page = self._match_page(url)
        if page is None:
            return {"results": []}
        if "error" in page:
            error = {"url": url, "error": str(page["error"])}
            if "error_code" in page:
                error["error_code"] = page["error_code"]
            return error
        content = str(page.get("markdown", page.get("raw_content", "")))
        return {"results": [{**page, "raw_content": content}]}

    def _match_search(self, query: str) -> list[dict[str, Any]]:
        cleaned = query.strip()
        if cleaned in self._searches:
            return self._searches[cleaned]
        folded = cleaned.casefold()
        for key, items in self._searches.items():
            if key != "*" and key.casefold() == folded:
                return items
        query_tokens = set(re.findall(r"\w+", folded))
        best_score = (0, 0)
        best_items: list[dict[str, Any]] | None = None
        for key, items in self._searches.items():
            if key == "*":
                continue
            key_folded = key.casefold()
            substr = int(key_folded in folded or folded in key_folded)
            key_tokens = set(re.findall(r"\w+", key_folded))
            overlap = len(query_tokens & key_tokens)
            score = (substr, overlap)
            if score > best_score and (substr or overlap > 0):
                best_score = score
                best_items = items
        if best_items is not None:
            return best_items
        return self._searches.get("*", [])

    def _match_page(self, url: str) -> dict[str, Any] | None:
        if url in self._pages:
            return self._pages[url]
        trimmed = url.rstrip("/")
        for candidate in (trimmed, f"{trimmed}/", tool_api.web_target("web_open", url)):
            if candidate and candidate in self._pages:
                return self._pages[candidate]
        for key, value in self._pages.items():
            if key != "*" and key.rstrip("/") == trimmed:
                return value
        return self._pages.get("*")

    def _observe(self, result: dict, url: str | None = None) -> dict:
        with self._lock:
            self._telemetry.web_calls += int(result["budget"]["requested"])
            self._telemetry.web_exhausted |= result.get("error_code") == "allowance_exhausted"
            if url and "markdown" in result and not result.get("reused"):
                target = tool_api.web_target("web_open", url) or url.strip()
                if target in self._opened_targets:
                    self._telemetry.repeated_web_opens += 1
                self._opened_targets.add(target)
        return result

    def web_search(self, query: str) -> dict:
        return self._observe(self._web.web_search(query))

    def web_open(self, url: str) -> dict:
        return self._observe(self._web.web_open(url), url)
