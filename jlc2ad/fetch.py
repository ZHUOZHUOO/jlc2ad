"""Fetch EasyEDA Standard component data and optional STEP models in memory."""

from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import gzip
import json
import math
import re
import threading
import time
import zlib
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from . import __version__
from .models import FetchedModel, FetchedPart

_PART_ID = re.compile(r"[Cc][1-9][0-9]{0,11}")
_MODEL_UUID = re.compile(r"[a-fA-F0-9]{32}")
_MAX_DOWNLOAD = 80 * 1024 * 1024
_MODEL_HOSTS = ("modules.lceda.cn", "modules.easyeda.com")
_API_HOSTS = ("lceda.cn", "easyeda.com")
_API_PREF_LOCK = threading.Lock()
_PREFERRED_API_HOST: str | None = None


class _DownloadAborted(Exception):
    """Internal signal raised when a slower raced host is canceled after another host wins."""


def normalize_part_id(value: str) -> str:
    if not isinstance(value, str) or not _PART_ID.fullmatch(value.strip()):
        raise ValueError(f"Invalid LCSC number {value!r}. Expected a number such as C25804.")
    return value.strip().upper()


def parse_part_text(text: str) -> list[str]:
    content = "\n".join(line.partition("#")[0] for line in text.splitlines())
    return [normalize_part_id(value) for value in re.findall(r"[^\s,;，；]+", content)]


def parse_part_list(path: str | Path) -> list[str]:
    path = Path(path)
    suffix = path.suffix.casefold()
    if suffix not in {".txt", ".json"}:
        raise ValueError(f"Part list must be a .txt or .json file: {path}")
    content = path.read_text(encoding="utf-8-sig")
    if suffix == ".txt":
        return parse_part_text(content)
    values = json.loads(content)
    if isinstance(values, dict):
        values = values.get("parts")
    if not isinstance(values, list):
        raise ValueError('Part list JSON must contain an array or an object with a "parts" array.')
    return [normalize_part_id(value) for value in values]


def valid_step(data: bytes) -> bool:
    """Reject HTML and truncated downloads before handing a model to OpenCASCADE."""
    return data.lstrip().startswith(b"ISO-10303-21;") and b"END-ISO-10303-21;" in data[-256:]


def valid_obj(data: bytes) -> bool:
    """Verify lightweight EasyEDA OBJ 3D preview payloads (reject HTML/error pages)."""
    if not data:
        return False
    head = data[:256].lstrip().lower()
    if head.startswith((b"<html", b"<!doctype", b"{", b"<?xml")):
        return False
    has_v = data.startswith(b"v ") or b"\nv " in data
    has_f = data.startswith(b"f ") or b"\nf " in data
    return has_v and has_f


def _decompress_response(data: bytes, response, limit: int) -> bytes:
    headers = getattr(response, "headers", None)
    encoding = str(headers.get("Content-Encoding") or "").strip().lower() if headers is not None else ""
    if encoding == "gzip":
        data = gzip.decompress(data)
    elif encoding == "deflate":
        try:
            data = zlib.decompress(data)
        except zlib.error:
            data = zlib.decompress(data, -zlib.MAX_WBITS)
    if len(data) > limit:
        raise ValueError(f"Download exceeds {limit // (1024 * 1024)} MiB")
    return data


def _download(url, timeout, retries, decode, *, stop_event: threading.Event | None = None):
    request = Request(url, headers={
        "User-Agent": f"jlc2ad/{__version__}",
        "Accept": "*/*",
        "Accept-Encoding": "gzip, deflate",
    })
    for attempt in range(retries + 1):
        if stop_event is not None and stop_event.is_set():
            raise _DownloadAborted()
        try:
            with urlopen(request, timeout=timeout) as response:
                chunks = []
                total = 0
                while True:
                    if stop_event is not None and stop_event.is_set():
                        raise _DownloadAborted()
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > _MAX_DOWNLOAD:
                        raise ValueError("Download exceeds 80 MiB")
                    chunks.append(chunk)
                data = _decompress_response(b"".join(chunks), response, _MAX_DOWNLOAD)
            return decode(data)
        except _DownloadAborted:
            raise
        except (OSError, HTTPException, ValueError, zlib.error, EOFError) as exc:
            permanent = isinstance(exc, HTTPError) and exc.code in (400, 401, 403, 404)
            if permanent or attempt == retries or (stop_event is not None and stop_event.is_set()):
                raise RuntimeError(f"{url}: {exc}") from exc
            time.sleep(0.5 * (attempt + 1))


def _download_fastest(urls: list[str], timeout: float, retries: int, decode):
    """Race mirror URLs concurrently and return (payload, winning_url) from the fastest valid host."""
    if len(urls) == 1:
        return _download(urls[0], timeout, retries, decode), urls[0]

    stop_event = threading.Event()
    pool = ThreadPoolExecutor(max_workers=len(urls), thread_name_prefix="jlc2ad-dl")
    future_to_url = {
        pool.submit(_download, url, timeout, retries, decode, stop_event=stop_event): url
        for url in urls
    }
    pending = set(future_to_url)
    errors: list[str] = []
    try:
        while pending:
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            for fut in done:
                url = future_to_url[fut]
                try:
                    result = fut.result()
                except _DownloadAborted:
                    continue
                except Exception as exc:
                    errors.append(str(exc))
                else:
                    stop_event.set()
                    return result, url
        raise RuntimeError(" | ".join(errors) if errors else "All model hosts failed")
    finally:
        stop_event.set()
        pool.shutdown(wait=False, cancel_futures=True)


def _object(value, label):
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, dict):
        raise ValueError(f"{label} is absent or malformed")
    return value


def _decode_component(data, cid):
    payload = _object(json.loads(data), "Component response")
    if payload.get("success") is False:
        raise ValueError("No EasyEDA Standard CAD data")
    result = _object(payload.get("result"), "Component")
    returned_ids = [
        result[key].get("number") for key in ("lcsc", "szlcsc") if isinstance(result.get(key), dict)
    ]
    if cid not in returned_ids:
        raise ValueError(f"Part identity mismatch for {cid}: {returned_ids}")
    package = _object(result.get("packageDetail"), "Footprint record")
    symbol = _object(result.get("dataStr"), "Symbol")
    footprint = _object(package.get("dataStr"), "Footprint")
    for label, obj in (("Symbol", symbol), ("Footprint", footprint)):
        if not isinstance(obj.get("head"), dict) or not isinstance(obj.get("shape"), list):
            raise ValueError(f"{label} has malformed head or shape data")
    subparts: list[dict] = []
    raw_subparts = result.get("subparts")
    if isinstance(raw_subparts, list):
        for idx, sub in enumerate(raw_subparts):
            if not isinstance(sub, dict) or not sub.get("dataStr"):
                continue
            sub_data = _object(sub.get("dataStr"), f"Symbol subpart {idx + 1}")
            if not isinstance(sub_data.get("head"), dict) or not isinstance(sub_data.get("shape"), list):
                raise ValueError(f"Symbol subpart {idx + 1} has malformed head or shape data")
            subparts.append(sub_data)
    return result, package, symbol, footprint, subparts


def _decode_step(data):
    if not valid_step(data):
        raise ValueError("Invalid or incomplete STEP response")
    return data


def _decode_obj(data):
    if not valid_obj(data):
        raise ValueError("Invalid or incomplete OBJ response")
    return data


def extract_model_refs(
    footprint: Mapping, warnings: list[str] | None = None
) -> list[tuple[str, dict]]:
    """Return validated (uuid, attrs) 3D model references declared in footprint shapes."""
    refs: list[tuple[str, dict]] = []
    shapes = footprint.get("shape") if isinstance(footprint, Mapping) else None
    if not isinstance(shapes, list):
        return refs
    for shape in shapes:
        if not isinstance(shape, str) or not shape.startswith("SVGNODE~"):
            continue
        try:
            node = _object(shape.partition("~")[2], "3D model node")
            attrs = _object(node.get("attrs", {}), "3D model attributes")
        except ValueError as exc:
            if warnings is not None:
                warnings.append(f"Invalid 3D model metadata: {exc}")
            continue
        uid = attrs.get("uuid")
        if not uid:
            continue
        if not isinstance(uid, str) or not _MODEL_UUID.fullmatch(uid):
            if warnings is not None:
                warnings.append(f"Unexpected 3D model UUID: {uid!r}")
            continue
        refs.append((uid, attrs))
    return refs


def _download_staggered(
    hosts: tuple[str, ...],
    url_for_host,
    timeout: float,
    retries: int,
    decode,
    *,
    stagger_sec: float = 0.35,
):
    """Try primary host first; if slow (> stagger_sec), race fallback host concurrently."""
    global _PREFERRED_API_HOST
    with _API_PREF_LOCK:
        pref = _PREFERRED_API_HOST
    ordered = (pref, *[h for h in hosts if h != pref]) if pref in hosts else hosts
    if len(ordered) == 1:
        url = url_for_host(ordered[0])
        return _download(url, timeout, retries, decode), url

    primary_host, backup_host = ordered[0], ordered[1]
    primary_url, backup_url = url_for_host(primary_host), url_for_host(backup_host)
    stop_event = threading.Event()
    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="jlc2ad-api")
    errors: list[str] = []
    try:
        f1 = pool.submit(_download, primary_url, timeout, retries, decode, stop_event=stop_event)
        done, pending = wait({f1}, timeout=stagger_sec)
        if done:
            try:
                return f1.result(), primary_url
            except Exception as exc:
                errors.append(str(exc))
            # Primary failed quickly; try backup host directly without updating host preference.
            try:
                return _download(backup_url, timeout, retries, decode), backup_url
            except Exception as exc:
                errors.append(str(exc))
                raise RuntimeError(" | ".join(errors)) from exc

        # Primary is slow; race backup host in parallel and remember which host wins on speed.
        f2 = pool.submit(_download, backup_url, timeout, retries, decode, stop_event=stop_event)
        fut_meta = {f1: (primary_host, primary_url), f2: (backup_host, backup_url)}
        pending = {f1, f2}
        while pending:
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            for fut in done:
                host, url = fut_meta[fut]
                try:
                    result = fut.result()
                except _DownloadAborted:
                    continue
                except Exception as exc:
                    errors.append(str(exc))
                else:
                    stop_event.set()
                    with _API_PREF_LOCK:
                        _PREFERRED_API_HOST = host
                    return result, url
        raise RuntimeError(" | ".join(errors) if errors else "All API hosts failed")
    finally:
        stop_event.set()
        pool.shutdown(wait=False, cancel_futures=True)


def _download_one_step(cid: str, uid: str, attrs: dict, timeout: float, retries: int) -> FetchedModel:
    model = FetchedModel(uuid=uid, source_transform=attrs, filename=f"{cid}_{uid[:8]}.step")
    urls = [f"https://{host}/qAxj6KHrDKw4blvCG8QJPs7Y/{uid}" for host in _MODEL_HOSTS]
    try:
        data, winning_url = _download_fastest(urls, timeout, retries, _decode_step)
    except RuntimeError as exc:
        model.source_url = urls[-1]
        model.error = str(exc)
    else:
        model.step_bytes = data
        model.source_url = winning_url
        model.status = "downloaded"
    return model


def download_preview_obj(uid: str, *, timeout: float = 15, retries: int = 1) -> tuple[bytes | None, str]:
    """Download lightweight EasyEDA OBJ bytes by racing both model hosts."""
    if not isinstance(uid, str) or not _MODEL_UUID.fullmatch(uid):
        return None, ""
    urls = [f"https://{host}/3dmodel/{uid}" for host in _MODEL_HOSTS]
    try:
        return _download_fastest(urls, timeout, retries, _decode_obj)
    except RuntimeError:
        return None, ""


def _download_one_preview_model(cid: str, uid: str, attrs: dict, timeout: float, retries: int) -> FetchedModel:
    """Download lightweight OBJ for fast 3D preview (racing mirrors); fall back to STEP if unavailable."""
    model = FetchedModel(uuid=uid, source_transform=attrs, filename=f"{cid}_{uid[:8]}.step")
    urls = [f"https://{host}/3dmodel/{uid}" for host in _MODEL_HOSTS]
    errors: list[str] = []
    try:
        data, winning_url = _download_fastest(urls, timeout, retries, _decode_obj)
    except RuntimeError as exc:
        errors.append(str(exc))
    else:
        model.obj_bytes = data
        model.source_url = winning_url
        model.status = "downloaded"
        return model

    # Fallback to STEP if OBJ endpoint is unavailable for this UUID
    step_model = _download_one_step(cid, uid, attrs, timeout, retries)
    if step_model.status == "downloaded":
        return step_model
    model.error = " | ".join([*errors, *([step_model.error] if step_model.error else [])])
    return model


def _fetch_models(cid, footprint, timeout, retries, warnings):
    refs = extract_model_refs(footprint, warnings)
    if not refs:
        return []
    if len(refs) == 1:
        uid, attrs = refs[0]
        models = [_download_one_step(cid, uid, attrs, timeout, retries)]
    else:
        with ThreadPoolExecutor(max_workers=min(4, len(refs))) as pool:
            models = list(
                pool.map(
                    lambda item: _download_one_step(cid, item[0], item[1], timeout, retries),
                    refs,
                )
            )
    for model in models:
        if model.status == "missing":
            warnings.append(f"3D model {model.uuid} unavailable: {model.error}")
    return models


def fetch_part_models(
    part: FetchedPart, *, timeout: float = 20, retries: int = 2
) -> tuple[list[FetchedModel], list[str]]:
    """Download full STEP models for an already-fetched FetchedPart."""
    warnings: list[str] = []
    models = _fetch_models(part.lcsc, part.footprint_data, timeout, retries, warnings)
    return models, warnings


def fetch_preview_models(
    part: FetchedPart, *, timeout: float = 15, retries: int = 1
) -> tuple[list[FetchedModel], list[str]]:
    """Download lightweight OBJ (or STEP fallback) models for fast interactive 3D preview."""
    warnings: list[str] = []
    refs = extract_model_refs(part.footprint_data, warnings)
    if not refs:
        return [], warnings
    if len(refs) == 1:
        uid, attrs = refs[0]
        models = [_download_one_preview_model(part.lcsc, uid, attrs, timeout, retries)]
    else:
        with ThreadPoolExecutor(max_workers=min(4, len(refs))) as pool:
            models = list(
                pool.map(
                    lambda item: _download_one_preview_model(part.lcsc, item[0], item[1], timeout, retries),
                    refs,
                )
            )
    for model in models:
        if model.status == "missing":
            warnings.append(f"3D model {model.uuid} unavailable: {model.error}")
    return models, warnings


def fetch_part(cid: str, *, include_3d: bool = True, timeout: float = 20, retries: int = 2) -> FetchedPart:
    cid = normalize_part_id(cid)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Timeout must be positive and finite.")
    if type(retries) is not int or retries < 0:
        raise ValueError("Retries must be a nonnegative integer.")
    try:
        (result, package, symbol, footprint, subparts), url = _download_staggered(
            _API_HOSTS,
            lambda host: f"https://{host}/api/products/{cid}/components?version=6.4.19.5",
            timeout,
            retries,
            lambda data: _decode_component(data, cid),
        )
    except RuntimeError as exc:
        raise RuntimeError(f"Could not fetch {cid}: {exc}") from exc

    warnings = []
    models = _fetch_models(cid, footprint, timeout, retries, warnings) if include_3d else []
    return FetchedPart(
        lcsc=cid,
        title=str(result.get("title") or ""),
        description=str(result.get("description") or ""),
        source_url=url,
        symbol_uuid=str(result.get("uuid") or ""),
        footprint_uuid=str(package.get("uuid") or ""),
        footprint_name=str(package.get("title") or ""),
        parameters=_object(symbol["head"].get("c_para") or {}, "Symbol parameters"),
        symbol_data=symbol,
        footprint_data=footprint,
        models=models,
        warnings=warnings,
        subparts=subparts,
    )
