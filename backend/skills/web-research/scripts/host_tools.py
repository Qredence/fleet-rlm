"""Public web research tools with a shared allowance and truncated extracts per turn."""

from concurrent.futures import Future
from functools import partial
from ipaddress import ip_address
from threading import Lock
from urllib.parse import urlsplit

import httpx
from pydantic import SecretStr


def _public_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").rstrip(".").lower()
        if parsed.scheme not in {"http", "https"} or not host or parsed.username is not None:
            return False
        try:
            return ip_address(host).is_global
        except ValueError:
            return "." in host and not host.endswith((".localhost", ".local", ".internal"))
    except ValueError:
        return False


class WebResearch:
    def __init__(self, fetch, *, limit=8):
        self._fetch = fetch
        self._limit = self._remaining = limit
        self._lock = Lock()
        self._opens: dict[str, Future[dict | None]] = {}
        self._reused: set[str] = set()

    def _budget(self, *, requested: bool) -> dict:
        return {"used": self._limit - self._remaining, "limit": self._limit, "requested": requested}

    def _invalid(self, message: str) -> dict:
        with self._lock:
            return {
                "error": message,
                "error_code": "invalid_input",
                "budget": self._budget(requested=False),
            }

    def _request(self, endpoint: str, payload: dict) -> dict:
        with self._lock:
            if self._remaining == 0:
                limit = "eight" if self._limit == 8 else str(self._limit)
                return {
                    "error": f"Web research reached its {limit}-call limit for this turn.",
                    "error_code": "allowance_exhausted",
                    "budget": self._budget(requested=False),
                }
            self._remaining -= 1
            budget = self._budget(requested=True)
        return {**self._fetch(endpoint, payload), "budget": budget}

    def web_search(self, query: str) -> dict:
        """Find public sources. Returns titles, URLs and excerpts for discovery."""
        if not isinstance(query, str) or not query.strip():
            return self._invalid("Provide a search query.")
        data = self._request("search", {"query": query, "max_results": 5, "include_answer": False})
        if "error" in data:
            return data
        try:
            results = [
                {"title": item["title"], "url": item["url"], "snippet": item["content"][:800]}
                for item in data["results"][:5]
            ]
        except (KeyError, TypeError):
            return {
                "error": "Tavily search returned malformed results.",
                "error_code": "provider_error",
                "budget": data["budget"],
            }
        return {"results": results, "budget": data["budget"]}

    def web_open(self, url: str) -> dict:
        """Read a public page. A truncated extract permits one cached verification reopen."""
        if not isinstance(url, str) or not _public_url(url):
            return self._invalid("Provide a public HTTP or HTTPS page URL.")
        while True:
            with self._lock:
                pending = self._opens.get(url)
                if pending is None:
                    pending = self._opens[url] = Future()
                    break
            if extract := pending.result():
                with self._lock:
                    budget = self._budget(requested=False)
                    if url in self._reused:
                        return {
                            "url": extract["url"],
                            "truncated": True,
                            "error": "Repeat open suppressed. Use the saved extract, narrow the "
                            "search, or open a different primary source.",
                            "error_code": "repeat_open_suppressed",
                            "budget": budget,
                        }
                    self._reused.add(url)
                    return {**extract, "reused": True, "budget": budget}

        cached = None
        try:
            result = self._extract(url)
            if result.get("truncated"):
                cached = result.copy()
            return result
        finally:
            if cached is None:
                with self._lock:
                    del self._opens[url]
            pending.set_result(cached)

    def _extract(self, url: str) -> dict:
        data = self._request("extract", {"urls": [url], "format": "markdown"})
        if "error" in data:
            return data
        budget = data["budget"]
        results = data["results"]
        page = results[0] if results else {}
        if not isinstance(page, dict) or not isinstance(page.get("raw_content"), str):
            return {"url": url, "error": "Tavily could not extract this page.", "budget": budget}
        content = page["raw_content"]
        if not content.strip():
            return {"url": url, "error": "The page returned no readable text.", "budget": budget}
        extract = {
            "url": page.get("url") or url,
            "markdown": content[:16000],
            "truncated": len(content) > 16000 or page.get("truncated") is True,
            "budget": budget,
        }
        if extract["truncated"]:
            extract["guidance"] = (
                "If the passage is missing, narrow the search or open a different primary source. "
                "This URL allows one cached verification reopen during this turn."
            )
        return extract


def _tavily(key: SecretStr, endpoint: str, payload: dict) -> dict:
    try:
        response = httpx.post(
            f"https://api.tavily.com/{endpoint}",
            headers={"Authorization": f"Bearer {key.get_secret_value()}"},
            json=payload,
            timeout=20,
        )
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            raise ValueError("Unexpected provider response")
        return {"results": data["results"]}
    except httpx.HTTPStatusError as error:
        message = f"Tavily {endpoint} returned HTTP {error.response.status_code}."
    except (httpx.RequestError, ValueError):
        message = f"Tavily {endpoint} did not return a readable response."
    return {"error": message, "error_code": "provider_error"}


def bind_tools(settings):
    """Build a fresh shared allowance for this turn and its children."""
    if not settings.tavily_api_key:
        return {}
    web = WebResearch(partial(_tavily, settings.tavily_api_key))
    return {"web_search": web.web_search, "web_open": web.web_open}
