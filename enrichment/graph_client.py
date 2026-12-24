import asyncio
import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

class GraphAPIError(RuntimeError):
    pass

class GraphClient:
    def __init__(
        self,
        base_url: str,
        x_api_key: str,
        interval: float = 1.0,
        guide_refresh_hours: int = 6,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        if not x_api_key:
            raise ValueError("X_API_KEY is required")
        self.base_url = base_url.rstrip("/")
        self.x_api_key = x_api_key
        self.interval = interval
        self.guide_refresh_seconds = guide_refresh_hours * 3600
        self._guide_fetched_at = 0.0
        self.guide_version: str | None = None
        self._lock = asyncio.Lock()
        self._guide_lock = asyncio.Lock()
        self._last_call = 0.0
        self._client = httpx.AsyncClient(
            headers={"X-API-Key": x_api_key},
            timeout=httpx.Timeout(30.0),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            transport=transport,
        )
        registry_path = Path(__file__).resolve().parent.parent / "config" / "endpoint_registry.json"
        self.registry = json.loads(registry_path.read_text(encoding="utf-8"))

    async def close(self):
        await self._client.aclose()

    async def _paced_request(self, method: str, path: str, **kwargs: Any):
        if path != "/guide":
            await self._refresh_guide_if_needed()
        async with self._lock:
            elapsed = time.monotonic() - self._last_call
            if elapsed < self.interval:
                await asyncio.sleep(self.interval - elapsed)
            response = await self._client.request(method, f"{self.base_url}{path}", **kwargs)
            self._last_call = time.monotonic()

        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After", "1")
            try:
                delay = max(1.0, float(retry_after))
            except ValueError:
                delay = 1.0
            await asyncio.sleep(delay)
            return await self._paced_request(method, path, **kwargs)

        if response.status_code in (409, 422, 503) and method.upper() == "POST":
            try:
                detail = response.json()
            except Exception:
                detail = response.text
            return response, detail
        if response.status_code >= 400:
            try:
                detail = response.json()
            except Exception:
                detail = response.text
            if response.status_code in (400, 405) and path != "/guide":
                await self.get_guide(force=True)
            raise GraphAPIError(
                f"{method} {path} failed with HTTP {response.status_code}: {detail}"
            )
        return response, None

    async def _refresh_guide_if_needed(self):
        if time.monotonic() - self._guide_fetched_at < self.guide_refresh_seconds:
            return
        async with self._guide_lock:
            if time.monotonic() - self._guide_fetched_at >= self.guide_refresh_seconds:
                await self.get_guide(force=True)

    async def get_guide(self, force: bool = False):
        if not force and time.monotonic() - self._guide_fetched_at < self.guide_refresh_seconds:
            return None, self.guide_version
        response, detail = await self._paced_request("GET", "/guide")
        response.raise_for_status()
        self._guide_fetched_at = time.monotonic()
        self.guide_version = response.headers.get("X-Guide-Version")
        return response, self.guide_version

    async def get_business(self, business_id: str):
        return await self._get(f"/business/{quote(business_id, safe='')}")

    async def search(self, **params: Any):
        return await self._get("/search", params=params)

    async def search_all(self, **params: Any) -> list[dict[str, Any]]:
        params.pop("page", None)
        results: list[dict[str, Any]] = []
        page = 1
        while page <= 5:
            status, data = await self.search(**params, page=page)
            if status != 200:
                raise GraphAPIError(f"Search failed: {data}")
            page_results = data.get("results", [])
            results.extend(page_results)
            next_page = data.get("next_page")
            if next_page is None:
                break
            page = int(next_page)
        return results

    async def free_text_search(self, query: str, **params: Any):
        params = {"q": query, **params}
        marker = "/business_graph/api/v1"
        if marker in self.base_url:
            v2_url = self.base_url.split(marker, 1)[0] + "/business_graph/api/v2/search"
            return await self._get_absolute(v2_url, params=params)
        return await self._get("/api/v2/search", params=params)

    async def free_text_search_all(self, query: str, **params: Any) -> list[dict[str, Any]]:
        params.pop("page", None)
        results: list[dict[str, Any]] = []
        page = 1
        while page <= 5:
            status, data = await self.free_text_search(query, **params, page=page)
            if status != 200:
                raise GraphAPIError(f"Free-text search failed: {data}")
            results.extend(data.get("results", []))
            next_page = data.get("next_page")
            if next_page is None:
                break
            page = int(next_page)
        return results

    async def match(self, name: str, pincode: str | None = None):
        params = {"name": name}
        if pincode:
            params["pincode"] = pincode
        return await self._get("/match", params=params)

    async def match_batch(self, items: list[dict[str, str]]):
        if not 1 <= len(items) <= 100:
            raise ValueError("Match batch size must be between 1 and 100")
        return await self._post("/match/batch", json={"items": items})

    async def lookup_batch(self, cins: list[str] | None = None, gstins: list[str] | None = None):
        cins = cins or []
        gstins = gstins or []
        if not cins and not gstins:
            raise ValueError("At least one CIN or GSTIN is required")
        if len(cins) + len(gstins) > 100:
            raise ValueError("Lookup batch accepts at most 100 identifiers")
        return await self._post("/lookup/batch", json={"cins": cins, "gstins": gstins})

    async def lookup(self, **identifier: str):
        supported = {"phone", "email", "website", "pan", "cin", "gstin"}
        if len(identifier) != 1 or next(iter(identifier)) not in supported:
            raise ValueError(f"Lookup requires exactly one of: {', '.join(sorted(supported))}")
        return await self._get("/lookup", params=identifier)

    async def categories(self):
        return await self._get("/categories")

    async def random_pincodes(self, count: int = 20):
        if not 1 <= count <= 500:
            raise ValueError("Pincode count must be between 1 and 500")
        return await self._get("/pincodes/random", params={"count": count})

    async def enrich_batch(self, items: list[dict[str, Any]]):
        if not 1 <= len(items) <= 100:
            raise ValueError("Batch size must be between 1 and 100")
        return await self._post("/enrich/batch", json={"items": items})

    async def new_business(self, payload: dict[str, Any]):
        return await self._post("/business/new", json=payload)

    async def new_business_batch(self, items: list[dict[str, Any]]):
        if not 1 <= len(items) <= 100:
            raise ValueError("New-business batch size must be between 1 and 100")
        return await self._post("/business/new/batch", json={"items": items})

    async def merge(self, business_ids: list[str], source: str):
        if not 2 <= len(business_ids) <= 20:
            raise ValueError("A merge requires between 2 and 20 business IDs")
        return await self._post("/merge", json={"business_ids": business_ids, "source": source})

    async def remove(self, business_id: str, payload: dict[str, Any]):
        return await self._post(f"/business/{quote(business_id, safe='')}/remove", json=payload)

    async def post_field(self, business_id: str, field: str, payload: dict[str, Any]):
        endpoint = self.registry["writes"].get(field)
        if not endpoint:
            raise ValueError(f"Unknown or unsupported Graph field: {field}")
        missing = [key for key in endpoint["required"] if key not in payload]
        required_any = endpoint.get("required_any", [])
        if required_any and not any(key in payload for key in required_any):
            missing.append(f"one of {', '.join(required_any)}")
        if missing:
            raise ValueError(f"Missing required payload field(s) for {field}: {', '.join(missing)}")
        path = endpoint["path"].replace("{business_id}", quote(business_id, safe=""))
        return await self._post(path, json=payload)

    async def _get(self, path: str, **kwargs: Any):
        response, detail = await self._paced_request("GET", path, **kwargs)
        if detail is not None:
            return response.status_code, detail
        return response.status_code, response.json()

    async def _get_absolute(self, url: str, **kwargs: Any):
        await self._refresh_guide_if_needed()
        async with self._lock:
            elapsed = time.monotonic() - self._last_call
            if elapsed < self.interval:
                await asyncio.sleep(self.interval - elapsed)
            response = await self._client.request("GET", url, **kwargs)
            self._last_call = time.monotonic()
        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After", "1")
            try:
                delay = max(1.0, float(retry_after))
            except ValueError:
                delay = 1.0
            await asyncio.sleep(delay)
            return await self._get_absolute(url, **kwargs)
        if response.status_code in (409, 422, 503):
            try:
                detail = response.json()
            except Exception:
                detail = response.text
            return response.status_code, detail
        if response.status_code >= 400:
            try:
                detail = response.json()
            except Exception:
                detail = response.text
            if response.status_code in (400, 405):
                await self.get_guide(force=True)
            raise GraphAPIError(f"GET {url} failed with HTTP {response.status_code}: {detail}")
        response.raise_for_status()
        return response.status_code, response.json()

    async def _post(self, path: str, **kwargs: Any):
        response, detail = await self._paced_request("POST", path, **kwargs)
        if detail is not None:
            return response.status_code, detail
        return response.status_code, response.json()
