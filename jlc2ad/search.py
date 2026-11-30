"""Online component search against public EasyEDA / LCSC device endpoints."""

from __future__ import annotations

import gzip
import json
import math
import time
import zlib
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from . import __version__
from .fetch import normalize_part_id
from .models import SearchItem, SearchResult

_SEARCH_HOSTS = ("pro.lceda.cn", "pro.easyeda.com")
_MAX_RESPONSE = 20 * 1024 * 1024


def _clean_text(value: object) -> str:
    text = str(value or "").strip()
    return "" if text.lower() in ("null", "none", "undefined") else text


def _clean_url(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text:
        return ""
    if text.startswith("//"):
        text = "https:" + text
    if text.startswith(("https://", "http://")):
        return text
    return ""


def _category_from_tags(tags: object) -> str:
    if not isinstance(tags, dict):
        return ""
    parts: list[str] = []
    for key in ("parent_tag", "child_tag"):
        node = tags.get(key)
        if isinstance(node, dict):
            label = str(node.get("name_cn") or node.get("name") or "").strip()
            if label and label not in parts:
                parts.append(label)
    return " / ".join(parts)


def _parse_item(raw: object) -> SearchItem | None:
    if not isinstance(raw, dict):
        return None
    attrs = raw.get("attributes")
    if not isinstance(attrs, dict):
        attrs = {}
    raw_cid = attrs.get("Supplier Part") or attrs.get("LCSC Part") or ""
    if not isinstance(raw_cid, str) or not raw_cid.strip():
        return None
    try:
        cid = normalize_part_id(raw_cid)
    except ValueError:
        return None

    images = raw.get("images")
    image_url = _clean_url(images[0]) if isinstance(images, list) and images else ""
    mpn = str(attrs.get("Manufacturer Part") or raw.get("display_title") or raw.get("title") or "").strip()
    title = str(attrs.get("LCSC Part Name") or raw.get("display_title") or raw.get("title") or mpn).strip()
    footprint = str(attrs.get("Supplier Footprint") or "").strip()
    manufacturer = _clean_text(attrs.get("Manufacturer"))
    description = _clean_text(raw.get("description"))
    part_class = str(attrs.get("JLCPCB Part Class") or "").strip()
    model_title = str(attrs.get("3D Model Title") or "").strip()
    raw_model_uid = str(attrs.get("3D Model") or "").strip()
    model_uuid = raw_model_uid if len(raw_model_uid) == 32 and all(c in "0123456789abcdefABCDEF" for c in raw_model_uid) else ""
    has_3d = bool(raw_model_uid)
    datasheet_url = _clean_url(attrs.get("Datasheet"))

    return SearchItem(
        lcsc=cid,
        manufacturer_part=mpn or cid,
        title=title,
        manufacturer=manufacturer,
        footprint=footprint,
        description=description,
        category=_category_from_tags(raw.get("tags")),
        part_class=part_class,
        has_3d=has_3d,
        model_uuid=model_uuid,
        model_title=model_title,
        datasheet_url=datasheet_url,
        image_url=image_url,
    )


def _post_search(host: str, query: str, page: int, page_size: int, timeout: float, retries: int) -> dict:
    url = f"https://{host}/api/v2/devices/search"
    body = urlencode({"wd": query, "page": str(page), "pageSize": str(page_size)}).encode("utf-8")
    request = Request(
        url,
        data=body,
        headers={
            "User-Agent": f"jlc2ad/{__version__}",
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept-Encoding": "gzip, deflate",
        },
        method="POST",
    )
    for attempt in range(retries + 1):
        try:
            with urlopen(request, timeout=timeout) as response:
                data = response.read(_MAX_RESPONSE + 1)
                if len(data) > _MAX_RESPONSE:
                    raise ValueError("Search response exceeds size limit")
                headers = getattr(response, "headers", None)
                encoding = str(headers.get("Content-Encoding") or "").strip().lower() if headers is not None else ""
                if encoding == "gzip":
                    data = gzip.decompress(data)
                elif encoding == "deflate":
                    try:
                        data = zlib.decompress(data)
                    except zlib.error:
                        data = zlib.decompress(data, -zlib.MAX_WBITS)
            if len(data) > _MAX_RESPONSE:
                raise ValueError("Search response exceeds size limit")
            payload = json.loads(data.decode("utf-8"))
            if not isinstance(payload, dict) or payload.get("success") is False:
                raise ValueError("Search service returned an unsuccessful response")
            result = payload.get("result")
            if not isinstance(result, dict):
                raise ValueError("Search response missing result object")
            return result
        except (OSError, HTTPException, ValueError, zlib.error) as exc:
            permanent = isinstance(exc, HTTPError) and exc.code in (400, 401, 403, 404)
            if permanent or attempt == retries:
                raise RuntimeError(f"{url}: {exc}") from exc
            time.sleep(0.4 * (attempt + 1))
    raise RuntimeError(f"{url}: request failed")


def search_parts(
    query: str,
    *,
    page: int = 1,
    page_size: int = 20,
    timeout: float = 15.0,
    retries: int = 2,
) -> SearchResult:
    """Search public LCSC parts online without persisting any local cache."""
    if not isinstance(query, str) or not query.strip():
        raise ValueError("Search query must be a nonempty string.")
    if type(page) is not int or page < 1:
        raise ValueError("Page must be an integer >= 1.")
    if type(page_size) is not int or not 1 <= page_size <= 50:
        raise ValueError("Page size must be an integer between 1 and 50.")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Timeout must be positive and finite.")
    if type(retries) is not int or retries < 0:
        raise ValueError("Retries must be a nonnegative integer.")

    cleaned = query.strip()
    errors: list[str] = []
    source_host = ""
    result_obj: dict | None = None
    for host in _SEARCH_HOSTS:
        try:
            result_obj = _post_search(host, cleaned, page, page_size, timeout, retries)
            source_host = host
            break
        except RuntimeError as exc:
            errors.append(str(exc))
    if result_obj is None:
        raise RuntimeError(f"Could not search LCSC parts for {cleaned!r}: " + " | ".join(errors))

    facets = result_obj.get("facets") if isinstance(result_obj.get("facets"), dict) else {}
    lists = result_obj.get("lists") if isinstance(result_obj.get("lists"), dict) else {}
    raw_items = lists.get("lcsc") if isinstance(lists.get("lcsc"), list) else []

    seen: set[str] = set()
    items: list[SearchItem] = []
    for raw in raw_items:
        item = _parse_item(raw)
        if item is None or item.lcsc in seen:
            continue
        seen.add(item.lcsc)
        items.append(item)

    raw_total = facets.get("lcsc")
    total_count = int(raw_total) if isinstance(raw_total, int) and raw_total >= len(items) else len(items)
    return SearchResult(
        query=cleaned,
        page=page,
        page_size=page_size,
        total_count=total_count,
        items=items,
        source_host=source_host,
    )
