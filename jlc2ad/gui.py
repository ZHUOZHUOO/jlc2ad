"""Modern pywebview (Edge WebView2) desktop EDA workbench for jlc2ad."""

from __future__ import annotations

import argparse
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path
import sys
import threading
import uuid
import webbrowser
from typing import Any

from . import __version__, fetch
from .fetch import normalize_part_id, parse_part_list, parse_part_text
from .intlib import compile_intlib, discover_libpkg
from .library import import_parts, inspect_parts, list_library
from .models import FetchedModel, FetchedPart
from .preview import (
    preview_part,
    render_part_preview_2d_with_overlay,
    render_part_preview_3d,
)
from .search import search_parts

_PREVIEW_CACHE_LIMIT = 16


def _web_dir() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidate = Path(sys._MEIPASS) / "jlc2ad" / "web"
        if candidate.is_dir():
            return candidate
    return Path(__file__).resolve().parent / "web"


def _first_path(result: Any) -> str | None:
    if not result:
        return None
    if isinstance(result, str):
        return result
    if isinstance(result, (list, tuple)) and result:
        return str(result[0]) if result[0] else None
    return None


def _clean_path_input(value: Any) -> str:
    return str(value or "").strip().strip('"').strip("'").strip()


def _is_incomplete_unc_path(path_str: str) -> bool:
    if not path_str.startswith(("\\\\", "//")):
        return False
    parts = [part for part in path_str.lstrip("\\/").replace("/", "\\").split("\\") if part]
    return len(parts) < 2


def _format_compile_error(exc: Exception, *, altium_reload: bool) -> str:
    raw_msg = str(exc) or type(exc).__name__
    winerr = getattr(exc, "winerror", None)
    raw_lower = raw_msg.casefold()

    if "not_installed_lock" in raw_lower:
        if "avail=1" in raw_lower:
            detail = (
                "Altium Designer 当前通过非「已安装库（Installed Libraries）」途径占用了目标 .IntLib"
                "（例如打开工程中的 Project Library 引用），已自动中止热重编以避免 Altium 弹出错误弹窗并卡死。"
                "请先将该完全一致路径的 .IntLib 安装到 Altium 的 Installed Libraries 后重试，"
                "或重启 Altium Designer 后执行原生编译。"
            )
        else:
            detail = (
                "Altium Designer 当前持有目标 .IntLib 的文件句柄，但该精确路径不在「已安装库（Installed Libraries）」中"
                "（常见于已关闭工程/已卸载库的残留句柄、Project Library，或 NTFS 联接/subst 盘符别名路径不一致），"
                "已自动中止热重编以避免 Altium 弹出错误弹窗并卡死。"
                "请将该完全一致路径安装到 Altium 的 Installed Libraries，或重启 Altium Designer 后重试原生编译。"
            )
        return f"{detail}\n{raw_msg}"
    if "dirty_source_doc" in raw_lower:
        return (
            "Altium Designer 中有未保存修改的源库文档（.SchLib / .PcbLib），已自动中止以保护未保存的编辑。"
            "请在 Altium Designer 中保存或关闭后重试。\n"
            f"{raw_msg}"
        )
    if "file_attribute_readonly" in raw_lower or "read-only attribute" in raw_lower:
        return (
            "目标 .IntLib 文件带有只读（Read-Only）属性（常见于 SVN/Git 检出或目录设置），无法覆盖。"
            "请取消该文件的只读属性后重试。\n"
            f"{raw_msg}"
        )
    if "uac/uipi" in raw_lower or "different elevation level" in raw_lower:
        return (
            "检测到 jlc2ad 与 Altium Designer 的运行权限不一致（管理员与普通用户存在 UAC/UIPI 隔离），无法通信。"
            "请使用与 Altium Designer 相同的权限启动 jlc2ad 后重试。\n"
            f"{raw_msg}"
        )
    if isinstance(exc, TimeoutError) or "timed out" in raw_lower:
        return (
            "等待 Altium Designer 热重编与刷新超时（可能 AD 弹出对话框或正在执行其他操作）。"
            "请检查 Altium Designer 窗口状态后重试。\n"
            f"{raw_msg}"
        )
    if "multiple altium designer instances" in raw_lower:
        return (
            "检测到多个 Altium Designer 实例同时占用了目标 .IntLib。"
            "请关闭多余的 Altium Designer 实例，仅保留一个后重试。\n"
            f"{raw_msg}"
        )
    if "stale relocated" in raw_lower or "relocated document paths" in raw_lower:
        return (
            "当前 .LibPkg 中包含失效的重定位源库路径，无法委托 Altium Designer 热重编。"
            "请在 Altium Designer 中修正工程内的 .SchLib / .PcbLib 路径后重试。\n"
            f"{raw_msg}"
        )
    if (
        "instead of the expected" in raw_lower
        or "stale in-memory" in raw_lower
        or "stale output" in raw_lower
    ):
        return (
            "Altium Designer 热重编后的器件数或产物与磁盘库不一致"
            "（可能是 .LibPkg 存在编译错误，或正以旧内存内容打开着 .SchLib）。"
            "请检查 Altium Designer 的 Messages 面板及 .LibPkg 编译错误，或关闭或重新加载已打开的 .SchLib 后重试。\n"
            f"{raw_msg}"
        )
    if "directory permission denied" in raw_lower:
        return (
            "目标输出目录写入权限不足，无法创建 .IntLib 文件。"
            "请检查输出目录权限后重试。\n"
            f"{raw_msg}"
        )
    is_lock = (
        isinstance(exc, PermissionError)
        or winerr in (5, 32, 33)
        or "locked by another process" in raw_lower
    )
    if is_lock:
        prefix = "目标 .IntLib 文件无法覆盖。"
        if not altium_reload:
            prefix += (
                "若文件由 Altium Designer 占用，请勾选"
                "「被 AD 占用时自动委托 AD25/26 热重编并刷新」后重试。"
            )
        return f"{prefix}\n{raw_msg}"
    return raw_msg


def _format_file_size(num_bytes: int) -> str:
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.2f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes} B"


class WorkbenchApi:
    """Thread-safe JS bridge exposed to the local WebView workbench."""

    def __init__(self) -> None:
        self._window = None
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._preview_cache: OrderedDict[tuple[str, bool, bool], dict[str, Any]] = OrderedDict()
        self._part_cache: OrderedDict[str, FetchedPart] = OrderedDict()
        self._preview_2d_cache: OrderedDict[
            tuple[str, bool], tuple[dict[str, Any], list[dict[str, Any]], list[float]]
        ] = OrderedDict()
        self._preview_3d_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._inflight_3d: dict[str, Future] = {}
        self._inflight_step: dict[str, Future] = {}
        self._known_model_uuids: OrderedDict[str, str] = OrderedDict()
        self._obj_cache: OrderedDict[str, tuple[bytes, str]] = OrderedDict()
        self._inflight_obj: dict[str, Future] = {}
        self._preview_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="jlc2ad-pv3d")
        self._step_prefetch_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="jlc2ad-step")

    def close(self) -> None:
        """Cancel pending background prefetches so process exit does not stall."""
        self._preview_pool.shutdown(wait=False, cancel_futures=True)
        self._step_prefetch_pool.shutdown(wait=False, cancel_futures=True)

    @staticmethod
    def _clone_part(part: FetchedPart) -> FetchedPart:
        return replace(
            part,
            models=[replace(model) for model in part.models],
            warnings=list(part.warnings),
        )

    def _put_lru(self, cache: OrderedDict, key: Any, value: Any) -> None:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > _PREVIEW_CACHE_LIMIT:
            cache.popitem(last=False)

    def _invalidate_part_caches(self, cid: str) -> None:
        with self._lock:
            self._part_cache.pop(cid, None)
            self._preview_3d_cache.pop(cid, None)
            self._inflight_3d.pop(cid, None)
            self._inflight_step.pop(cid, None)
            uid = self._known_model_uuids.get(cid)
            if uid:
                self._obj_cache.pop(uid, None)
                self._inflight_obj.pop(uid, None)
            for key in [k for k in self._preview_2d_cache if k[0] == cid]:
                self._preview_2d_cache.pop(key, None)
            for key in [k for k in self._preview_cache if k[0] == cid]:
                self._preview_cache.pop(key, None)

    def _get_or_fetch_part(
        self, cid: str, *, include_3d: bool = False, force_refresh: bool = False
    ) -> FetchedPart:
        normalized = normalize_part_id(cid)
        if not force_refresh:
            inflight_step: Future | None = None
            with self._lock:
                cached = self._part_cache.get(normalized)
                if cached is not None:
                    self._part_cache.move_to_end(normalized)
                    if not include_3d:
                        return self._clone_part(cached)
                    has_step = any(
                        m.status == "downloaded" and m.step_bytes for m in cached.models
                    )
                    has_refs = bool(fetch.extract_model_refs(cached.footprint_data))
                    if has_step or not has_refs:
                        return self._clone_part(cached)
                    base_part = self._clone_part(cached)
                else:
                    base_part = None
                if include_3d:
                    existing_step = self._inflight_step.get(normalized)
                    if existing_step is not None:
                        inflight_step = existing_step

            if inflight_step is not None:
                try:
                    fetched = inflight_step.result()
                except Exception:
                    fetched = None
                if fetched is not None:
                    return self._clone_part(fetched)

            if base_part is not None:
                step_models, step_warnings = fetch.fetch_part_models(base_part)
                updated = replace(
                    base_part,
                    models=step_models,
                    warnings=list(dict.fromkeys([*base_part.warnings, *step_warnings])),
                )
                with self._lock:
                    self._put_lru(self._part_cache, normalized, updated)
                return self._clone_part(updated)

        part = fetch.fetch_part(normalized, include_3d=include_3d)
        with self._lock:
            self._put_lru(self._part_cache, normalized, part)
        return self._clone_part(part)

    def _prefetch_one_step_part(self, normalized: str) -> FetchedPart:
        try:
            with self._lock:
                cached = self._part_cache.get(normalized)
                base_part = self._clone_part(cached) if cached is not None else None
            if base_part is not None:
                has_step = any(m.status == "downloaded" and m.step_bytes for m in base_part.models)
                has_refs = bool(fetch.extract_model_refs(base_part.footprint_data))
                if has_step or not has_refs:
                    return base_part
                step_models, step_warnings = fetch.fetch_part_models(base_part)
                updated = replace(
                    base_part,
                    models=step_models,
                    warnings=list(dict.fromkeys([*base_part.warnings, *step_warnings])),
                )
                with self._lock:
                    self._put_lru(self._part_cache, normalized, updated)
                return updated
            part = fetch.fetch_part(normalized, include_3d=True)
            with self._lock:
                self._put_lru(self._part_cache, normalized, part)
            return part
        finally:
            with self._lock:
                self._inflight_step.pop(normalized, None)

    def preload_queue_parts(self, part_ids: list[str], embed_3d: bool = True) -> dict[str, Any]:
        """Silently prefetch full STEP models in memory for newly queued parts."""
        if not embed_3d or not isinstance(part_ids, list):
            return {"ok": True, "data": 0}
        scheduled = 0
        for raw in part_ids[:8]:
            try:
                normalized = normalize_part_id(str(raw))
            except ValueError:
                continue
            with self._lock:
                cached = self._part_cache.get(normalized)
                if cached is not None:
                    has_step = any(m.status == "downloaded" and m.step_bytes for m in cached.models)
                    has_refs = bool(fetch.extract_model_refs(cached.footprint_data))
                    if has_step or not has_refs:
                        continue
                existing = self._inflight_step.get(normalized)
                if existing is not None and not existing.done():
                    continue
                self._inflight_step[normalized] = self._step_prefetch_pool.submit(
                    self._prefetch_one_step_part, normalized
                )
                scheduled += 1
        return {"ok": True, "data": scheduled}

    def _start_preload_uid(self, uid: str) -> None:
        if not uid:
            return
        with self._lock:
            if uid in self._obj_cache:
                return
            existing = self._inflight_obj.get(uid)
            if existing is not None and not existing.done():
                return
            self._inflight_obj[uid] = self._preview_pool.submit(fetch.download_preview_obj, uid)

    def _consume_preloaded_obj(self, uid: str) -> tuple[bytes | None, str]:
        with self._lock:
            cached = self._obj_cache.get(uid)
            if cached is not None:
                self._obj_cache.move_to_end(uid)
                return cached
            future = self._inflight_obj.pop(uid, None)
        if future is None:
            return None, ""
        try:
            obj_bytes, url = future.result()
        except Exception:
            return None, ""
        if obj_bytes:
            with self._lock:
                self._put_lru(self._obj_cache, uid, (obj_bytes, url))
            return obj_bytes, url
        return None, ""

    def _start_preload_3d(self, cid: str, part: FetchedPart) -> None:
        refs = fetch.extract_model_refs(part.footprint_data)
        if len(refs) == 1:
            uid = refs[0][0]
            with self._lock:
                already = uid in self._obj_cache or uid in self._inflight_obj
            if already:
                return
        with self._lock:
            if cid in self._preview_3d_cache:
                return
            existing = self._inflight_3d.get(cid)
            if existing is not None and not existing.done():
                return
            self._inflight_3d[cid] = self._preview_pool.submit(fetch.fetch_preview_models, part)

    def preview_part_2d(
        self,
        cid: str,
        restyle: bool = True,
        preload_3d: bool = True,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Fast Stage-1 preview: native Schematic + Footprint SVGs (~1.5s) + background 3D pre-fetch."""
        try:
            normalized = normalize_part_id(str(cid or ""))
            restyle_flag = bool(restyle)
            key = (normalized, restyle_flag)
            if force_refresh:
                self._invalidate_part_caches(normalized)
            else:
                preload_part = None
                with self._lock:
                    cached = self._preview_2d_cache.get(key)
                    cached_part = self._part_cache.get(normalized)
                    if cached is not None:
                        self._preview_2d_cache.move_to_end(key)
                        payload = dict(cached[0])
                        cached_3d = self._preview_3d_cache.get(normalized)
                        if preload_3d and cached_3d is not None:
                            payload["model_3d"] = cached_3d["model_3d"]
                            payload["embedded_model_count"] = cached_3d["embedded_model_count"]
                            payload["warnings"] = list(
                                dict.fromkeys([*payload.get("warnings", []), *cached_3d["warnings"]])
                            )
                        elif preload_3d and payload.get("has_3d_model") and cached_part is not None:
                            preload_part = cached_part
                    else:
                        payload = None
                if payload is not None:
                    if preload_part is not None:
                        self._start_preload_3d(normalized, preload_part)
                    return {"ok": True, "data": payload}

            if preload_3d:
                with self._lock:
                    known_uid = self._known_model_uuids.get(normalized, "")
                if known_uid:
                    # Speculatively fetch lightweight 3D OBJ in parallel with component JSON!
                    self._start_preload_uid(known_uid)

            part = self._get_or_fetch_part(normalized, include_3d=False, force_refresh=force_refresh)
            has_refs = bool(fetch.extract_model_refs(part.footprint_data))
            if preload_3d and has_refs:
                # Overlap lightweight 3D model download with 2D SVG rendering.
                self._start_preload_3d(normalized, part)

            preview, pad_outlines, silkscreen_lines = render_part_preview_2d_with_overlay(
                part, restyle=restyle_flag
            )
            payload = asdict(preview)
            with self._lock:
                self._put_lru(self._preview_2d_cache, key, (payload, pad_outlines, silkscreen_lines))
                cached_3d = self._preview_3d_cache.get(normalized)
            if preload_3d and cached_3d is not None:
                payload = dict(payload)
                payload["model_3d"] = cached_3d["model_3d"]
                payload["embedded_model_count"] = cached_3d["embedded_model_count"]
                payload["warnings"] = list(
                    dict.fromkeys([*payload.get("warnings", []), *cached_3d["warnings"]])
                )
            return {"ok": True, "data": payload}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def preview_part_3d(self, cid: str, force_refresh: bool = False) -> dict[str, Any]:
        """Stage-2 progressive preview: return fast OBJ (or parallel STEP fallback) 3D mesh."""
        try:
            normalized = normalize_part_id(str(cid or ""))
            if not force_refresh:
                with self._lock:
                    cached_3d = self._preview_3d_cache.get(normalized)
                    if cached_3d is not None:
                        self._preview_3d_cache.move_to_end(normalized)
                        return {"ok": True, "data": cached_3d}

            with self._lock:
                if force_refresh:
                    self._preview_3d_cache.pop(normalized, None)
                    self._inflight_3d.pop(normalized, None)
                    uid = self._known_model_uuids.get(normalized)
                    if uid:
                        self._obj_cache.pop(uid, None)
                        self._inflight_obj.pop(uid, None)
                    future = None
                else:
                    future = self._inflight_3d.pop(normalized, None)
                pad_outlines: list[dict[str, Any]] = []
                silkscreen_lines: list[float] = []
                for restyle_flag in (True, False):
                    entry = self._preview_2d_cache.get((normalized, restyle_flag))
                    if entry is not None:
                        pad_outlines = entry[1]
                        silkscreen_lines = entry[2] if len(entry) > 2 else []
                        break

            part = self._get_or_fetch_part(normalized, include_3d=False, force_refresh=False)
            if not pad_outlines:
                _, pad_outlines, silkscreen_lines = render_part_preview_2d_with_overlay(
                    part, restyle=True
                )

            fetched_models = None
            fetch_warnings: list[str] = []
            if future is not None:
                try:
                    fetched_models, fetch_warnings = future.result()
                except Exception:
                    fetched_models = None
                    fetch_warnings = []

            if fetched_models is None and not force_refresh:
                refs = fetch.extract_model_refs(part.footprint_data)
                if refs:
                    resolved: list[FetchedModel] = []
                    for uid, attrs in refs:
                        obj_bytes, url = self._consume_preloaded_obj(uid)
                        if obj_bytes:
                            resolved.append(
                                FetchedModel(
                                    uuid=uid,
                                    source_transform=attrs,
                                    status="downloaded",
                                    obj_bytes=obj_bytes,
                                    filename=f"{normalized}_{uid[:8]}.step",
                                    source_url=url,
                                )
                            )
                        else:
                            resolved = []
                            break
                    if resolved:
                        fetched_models = resolved

            model_3d, ok_count, extra_warnings = render_part_preview_3d(
                part,
                pad_outlines,
                models=fetched_models,
                silkscreen_lines_mm=silkscreen_lines,
            )
            payload = {
                "lcsc": normalized,
                "model_3d": asdict(model_3d) if model_3d is not None else None,
                "embedded_model_count": ok_count,
                "warnings": list(dict.fromkeys([*fetch_warnings, *extra_warnings])),
            }
            with self._lock:
                self._put_lru(self._preview_3d_cache, normalized, payload)
            return {"ok": True, "data": payload}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def attach_window(self, window: Any) -> None:
        self._window = window

    def get_app_info(self) -> dict[str, Any]:
        return {
            "ok": True,
            "data": {
                "name": "jlc2ad",
                "version": __version__,
            },
        }

    def parse_parts(self, text: str) -> dict[str, Any]:
        try:
            parts = parse_part_text(str(text or ""))
            deduped = list(dict.fromkeys(parts))
            return {"ok": True, "data": deduped}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def search_parts(self, query: str, page: int = 1, page_size: int = 20) -> dict[str, Any]:
        try:
            result = search_parts(str(query or ""), page=int(page), page_size=int(page_size))
            with self._lock:
                for item in result.items:
                    if item.model_uuid:
                        self._known_model_uuids[item.lcsc] = item.model_uuid
                        self._known_model_uuids.move_to_end(item.lcsc)
                while len(self._known_model_uuids) > 128:
                    self._known_model_uuids.popitem(last=False)
            return {"ok": True, "data": asdict(result)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def preview_part(
        self,
        cid: str,
        include_3d: bool = True,
        restyle: bool = True,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        try:
            normalized = normalize_part_id(str(cid or ""))
            key = (normalized, bool(include_3d), bool(restyle))
            if force_refresh:
                self._invalidate_part_caches(normalized)
            else:
                with self._lock:
                    cached = self._preview_cache.get(key)
                    if cached is not None:
                        self._preview_cache.move_to_end(key)
                        return {"ok": True, "data": cached}
            preview = preview_part(
                normalized,
                include_3d=bool(include_3d),
                restyle=bool(restyle),
            )
            payload = asdict(preview)
            with self._lock:
                self._preview_cache[key] = payload
                self._preview_cache.move_to_end(key)
                while len(self._preview_cache) > _PREVIEW_CACHE_LIMIT:
                    self._preview_cache.popitem(last=False)
            return {"ok": True, "data": payload}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def start_import(self, options: dict[str, Any]) -> dict[str, Any]:
        try:
            raw_parts = options.get("part_ids") or []
            if not isinstance(raw_parts, list) or not raw_parts:
                raise ValueError("队列为空，请先搜索添加或输入至少一个立创 C 编号。")
            parts = list(dict.fromkeys(normalize_part_id(str(item)) for item in raw_parts))

            mode = str(options.get("mode") or "library")
            step_dir = _clean_path_input(options.get("step_dir")) or None
            if mode == "directory":
                out_dir = _clean_path_input(options.get("out_dir")) or None
                per_part = bool(options.get("per_part", False))
                schlib_path = None
                pcblib_path = None
            else:
                schlib_path = _clean_path_input(options.get("schlib_path")) or None
                pcblib_path = _clean_path_input(options.get("pcblib_path")) or None
                out_dir = None
                per_part = False

            if not any((schlib_path, pcblib_path, step_dir, out_dir)):
                raise ValueError("请至少选择一个输出目标（原理图库、封装库、输出目录或 STEP 目录）。")

            on_conflict = str(options.get("on_conflict") or "skip")
            embed_3d = bool(options.get("embed_3d", True))
            require_3d = bool(options.get("require_3d", False))
            backup = bool(options.get("backup", False))
            restyle = bool(options.get("restyle", True))
            allow_duplicate_fields = bool(options.get("allow_duplicate_fields", True))
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

        job_id = uuid.uuid4().hex
        job: dict[str, Any] = {
            "id": job_id,
            "kind": "import",
            "status": "running",
            "total": len(parts),
            "completed": 0,
            "events": [],
            "result": None,
            "error": None,
        }
        with self._lock:
            self._jobs[job_id] = job

        def on_progress(outcome) -> None:
            with self._lock:
                job["completed"] += 1
                job["events"].append(asdict(outcome))

        def worker() -> None:
            try:
                summary = import_parts(
                    parts,
                    schlib_path=schlib_path,
                    pcblib_path=pcblib_path,
                    step_dir=step_dir,
                    out_dir=out_dir,
                    per_part=per_part,
                    on_conflict=on_conflict,
                    embed_3d=embed_3d,
                    require_3d=require_3d,
                    backup=backup,
                    restyle=restyle,
                    allow_duplicate_fields=allow_duplicate_fields,
                    fetcher=self._get_or_fetch_part,
                    progress_callback=on_progress,
                    parallel_fetch=True,
                )
                payload = asdict(summary)
                payload.update(
                    succeeded_count=summary.succeeded_count,
                    failed_count=summary.failed_count,
                    skipped_count=summary.skipped_count,
                )
                with self._lock:
                    job["result"] = payload
                    job["status"] = "done"
            except Exception as exc:
                with self._lock:
                    job["error"] = str(exc) or type(exc).__name__
                    job["status"] = "error"

        threading.Thread(target=worker, name=f"jlc2ad-import-{job_id[:6]}", daemon=True).start()
        return {"ok": True, "data": {"job_id": job_id, "total": len(parts)}}

    def start_inspect(self, options: dict[str, Any]) -> dict[str, Any]:
        try:
            raw_parts = options.get("part_ids") or []
            if not isinstance(raw_parts, list) or not raw_parts:
                raise ValueError("队列为空，请先添加至少一个立创 C 编号。")
            parts = list(dict.fromkeys(normalize_part_id(str(item)) for item in raw_parts))
            include_3d = bool(options.get("embed_3d", True))
            restyle = bool(options.get("restyle", True))
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

        job_id = uuid.uuid4().hex
        job: dict[str, Any] = {
            "id": job_id,
            "kind": "inspect",
            "status": "running",
            "total": len(parts),
            "completed": 0,
            "events": [],
            "result": None,
            "error": None,
        }
        with self._lock:
            self._jobs[job_id] = job

        def worker() -> None:
            try:
                results = []
                for cid in parts:
                    item = inspect_parts(
                        [cid],
                        include_3d=include_3d,
                        restyle=restyle,
                        fetcher=self._get_or_fetch_part,
                    )[0]
                    item_dict = asdict(item)
                    results.append(item_dict)
                    with self._lock:
                        job["completed"] += 1
                        job["events"].append(item_dict)
                with self._lock:
                    job["result"] = results
                    job["status"] = "done"
            except Exception as exc:
                with self._lock:
                    job["error"] = str(exc) or type(exc).__name__
                    job["status"] = "error"

        threading.Thread(target=worker, name=f"jlc2ad-inspect-{job_id[:6]}", daemon=True).start()
        return {"ok": True, "data": {"job_id": job_id, "total": len(parts)}}

    def get_job_status(self, job_id: str, cursor: int = 0) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(str(job_id))
            if job is None:
                return {"ok": False, "error": "任务不存在或已过期"}
            start = max(0, int(cursor))
            new_events = list(job["events"][start:])
            snapshot = {
                "id": job["id"],
                "kind": job["kind"],
                "status": job["status"],
                "total": job["total"],
                "completed": job["completed"],
                "cursor": start + len(new_events),
                "events": new_events,
                "result": job["result"],
                "error": job["error"],
            }
            if job["status"] in ("done", "error") and len(self._jobs) > 16:
                oldest = next(iter(self._jobs))
                if oldest != job_id:
                    self._jobs.pop(oldest, None)
            return {"ok": True, "data": snapshot}

    def list_targets(self, options: dict[str, Any]) -> dict[str, Any]:
        try:
            mode = str(options.get("mode") or "library")
            allow_duplicate_fields = bool(options.get("allow_duplicate_fields", True))
            if mode == "directory":
                raw_dir = _clean_path_input(options.get("out_dir"))
                if not raw_dir:
                    raise ValueError("请先指定库输出目录。")
                folder = Path(raw_dir)
                if not folder.is_dir():
                    raise ValueError(f"输出目录不存在：{folder}")
                if not bool(options.get("per_part", False)):
                    sch = folder / "jlc2ad.SchLib"
                    pcb = folder / "jlc2ad.PcbLib"
                    sch_arg = sch if sch.is_file() else None
                    pcb_arg = pcb if pcb.is_file() else None
                    if sch_arg is None and pcb_arg is None:
                        raise ValueError(f"目录中未找到 jlc2ad.SchLib 或 jlc2ad.PcbLib：{folder}")
                    inventory = list_library(schlib_path=sch_arg, pcblib_path=pcb_arg,
                                             allow_duplicate_fields=allow_duplicate_fields)
                    return {"ok": True, "data": [asdict(inventory)]}
                pairs: dict[str, dict[str, Path]] = {}
                for path in sorted(folder.iterdir()):
                    if path.is_file() and path.suffix.casefold() in {".schlib", ".pcblib"}:
                        try:
                            cid = normalize_part_id(path.stem)
                        except ValueError:
                            continue
                        pairs.setdefault(cid, {})[path.suffix.casefold()[1:] + "_path"] = path
                if not pairs:
                    raise ValueError(f"目录中没有按立创 C 编号命名的库文件：{folder}")
                inventories = [
                    asdict(list_library(**pair, allow_duplicate_fields=allow_duplicate_fields))
                    for pair in pairs.values()
                ]
                return {"ok": True, "data": inventories}

            schlib = _clean_path_input(options.get("schlib_path")) or None
            pcblib = _clean_path_input(options.get("pcblib_path")) or None
            if not schlib and not pcblib:
                raise ValueError("请先填写或选择至少一个 .SchLib 或 .PcbLib 文件路径。")
            inventory = list_library(schlib_path=schlib, pcblib_path=pcblib,
                                     allow_duplicate_fields=allow_duplicate_fields)
            return {"ok": True, "data": [asdict(inventory)]}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def detect_libpkg(self, options: dict[str, Any] | None = None) -> dict[str, Any]:
        """Discover parent .LibPkg files referencing the active .SchLib/.PcbLib targets."""
        try:
            opts = options if isinstance(options, dict) else {}
            mode = str(opts.get("mode") or "library").strip().casefold()
            if mode in ("export", "directory"):
                return {"ok": True, "packages": []}

            raw_targets: list[str] = []
            for key in ("schlib", "schlib_path", "pcblib", "pcblib_path"):
                value = _clean_path_input(opts.get(key))
                if value and not _is_incomplete_unc_path(value):
                    raw_targets.append(value)

            extra_targets = opts.get("target_paths")
            if isinstance(extra_targets, (list, tuple)):
                for item in extra_targets:
                    value = _clean_path_input(item)
                    if value and not _is_incomplete_unc_path(value):
                        raw_targets.append(value)
            elif isinstance(extra_targets, str):
                value = _clean_path_input(extra_targets)
                if value and not _is_incomplete_unc_path(value):
                    raw_targets.append(value)

            targets = list(dict.fromkeys(raw_targets))
            if not targets:
                return {"ok": True, "packages": []}

            pkgs = discover_libpkg(targets)
            return {"ok": True, "packages": [asdict(pkg) for pkg in pkgs]}
        except Exception as exc:
            return {"ok": False, "error": str(exc) or type(exc).__name__, "packages": []}

    def start_compile_intlib(self, options: dict[str, Any] | None = None) -> dict[str, Any]:
        """Compile an Altium .LibPkg with optional live reload in a background job."""
        try:
            opts = options if isinstance(options, dict) else {}
            raw_libpkg = _clean_path_input(opts.get("libpkg_path"))
            if not raw_libpkg:
                raise ValueError("未指定 .LibPkg 文件路径。")
            libpkg_file = Path(raw_libpkg).expanduser()
            if not libpkg_file.is_file():
                raise FileNotFoundError(f"找不到 .LibPkg 文件：{libpkg_file}")

            raw_output = _clean_path_input(opts.get("output_path"))
            output_path = raw_output or None
            backup = bool(opts.get("backup", False))
            allow_duplicate_fields = bool(opts.get("allow_duplicate_fields", True))
            altium_reload = bool(opts.get("altium_reload", True))
        except Exception as exc:
            return {"ok": False, "error": str(exc) or type(exc).__name__}

        job_id = uuid.uuid4().hex
        job: dict[str, Any] = {
            "id": job_id,
            "kind": "compile_intlib",
            "status": "running",
            "total": 1,
            "completed": 0,
            "events": [
                {
                    "level": "info",
                    "message": f"开始编译集成库：{libpkg_file.name} ({libpkg_file})",
                }
            ],
            "result": None,
            "error": None,
        }
        with self._lock:
            self._jobs[job_id] = job

        def worker() -> None:
            try:
                res = compile_intlib(
                    libpkg_file,
                    output_path=output_path,
                    backup=backup,
                    allow_duplicate_fields=allow_duplicate_fields,
                    altium_reload=altium_reload,
                )
                payload = asdict(res)
                done_events: list[dict[str, str]] = [
                    {
                        "level": "ok",
                        "message": (
                            f"编译完成：{res.intlib_path}（{_format_file_size(res.output_size_bytes)}，"
                            f"{res.component_count} 颗器件，{res.linked_footprint_count} 个已链接封装 / "
                            f"{res.unique_footprint_count} 个唯一封装，耗时 {res.elapsed_seconds:.2f}s）"
                        ),
                    }
                ]
                if res.compile_backend == "altium" and res.reloaded_in_altium:
                    done_events.append(
                        {
                            "level": "ok",
                            "message": (
                                "检测到目标 .IntLib 正被 Altium Designer 占用，"
                                "已通过运行中的 AD 原地重编并在线刷新已安装库（无需重启 AD）"
                            ),
                        }
                    )
                if res.backup_path:
                    done_events.append(
                        {"level": "info", "message": f"已备份原有集成库：{res.backup_path}"}
                    )
                if res.missing_footprints:
                    preview = ", ".join(res.missing_footprints[:5])
                    more = (
                        f" 等共 {len(res.missing_footprints)} 个"
                        if len(res.missing_footprints) > 5
                        else ""
                    )
                    done_events.append(
                        {
                            "level": "warn",
                            "message": f"未在工程封装库中找到的封装关联（{len(res.missing_footprints)}）：{preview}{more}",
                        }
                    )
                for warning in res.warnings:
                    if res.missing_footprints and "not found in package .PcbLib" in warning:
                        continue
                    done_events.append({"level": "warn", "message": f"提示：{warning}"})

                with self._lock:
                    job["events"].extend(done_events)
                    job["completed"] = 1
                    job["result"] = payload
                    job["status"] = "done"
            except Exception as exc:
                err_msg = _format_compile_error(exc, altium_reload=altium_reload)
                with self._lock:
                    job["events"].append({"level": "err", "message": f"编译失败：{err_msg}"})
                    job["error"] = err_msg
                    job["status"] = "error"

        threading.Thread(
            target=worker,
            name=f"jlc2ad-compile-{job_id[:6]}",
            daemon=True,
        ).start()
        return {"ok": True, "data": {"job_id": job_id, "total": 1}}

    def pick_file(self, kind: str, current: str = "", create_new: bool = False) -> dict[str, Any]:
        if self._window is None:
            return {"ok": False, "error": "窗口未就绪"}
        try:
            import webview

            raw_current = _clean_path_input(current)
            current_path = Path(raw_current).expanduser() if raw_current else None
            initial_dir = ""
            initial_name = ""
            if current_path is not None:
                try:
                    if current_path.is_dir():
                        initial_dir = str(current_path)
                    elif current_path.parent.is_dir():
                        initial_dir = str(current_path.parent)
                        candidate_name = current_path.name
                        if candidate_name and not any(ch in '<>:"/\\|?*\x00' for ch in candidate_name):
                            initial_name = candidate_name
                except (OSError, ValueError):
                    initial_dir = ""
                    initial_name = ""

            if kind == "directory":
                selected = self._window.create_file_dialog(
                    dialog_type=webview.FileDialog.FOLDER,
                    directory=initial_dir,
                )
                return {"ok": True, "data": _first_path(selected)}

            if kind == "parts_file":
                selected = self._window.create_file_dialog(
                    dialog_type=webview.FileDialog.OPEN,
                    directory=initial_dir,
                    file_types=("器件清单 (*.txt;*.json)", "所有文件 (*.*)"),
                )
                chosen = _first_path(selected)
                if not chosen:
                    return {"ok": True, "data": None}
                parts = list(dict.fromkeys(parse_part_list(chosen)))
                return {"ok": True, "data": {"path": chosen, "parts": parts}}

            if kind in ("schlib", "pcblib"):
                ext = ".SchLib" if kind == "schlib" else ".PcbLib"
                type_name = "SchLib" if kind == "schlib" else "PcbLib"
                label = f"Altium {type_name} (*{ext})"
                create_new_flag = bool(create_new)
                dialog_type = webview.FileDialog.SAVE if create_new_flag else webview.FileDialog.OPEN
                default_name = (initial_name or f"Library{ext}") if create_new_flag else ""
                selected = self._window.create_file_dialog(
                    dialog_type=dialog_type,
                    directory=initial_dir,
                    save_filename=default_name,
                    file_types=(label, "所有文件 (*.*)"),
                )
                chosen = _first_path(selected)
                if chosen and create_new_flag and not chosen.lower().endswith(ext.lower()):
                    chosen += ext
                return {"ok": True, "data": chosen}

            raise ValueError(f"不支持的选择类型：{kind}")
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def open_external_url(self, url: str) -> dict[str, Any]:
        cleaned = str(url or "").strip()
        if not cleaned.startswith(("https://", "http://")):
            return {"ok": False, "error": "仅允许打开 HTTP/HTTPS 链接"}
        try:
            webbrowser.open(cleaned)
            return {"ok": True, "data": cleaned}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}


def _run_self_test() -> int:
    web_root = _web_dir()
    required = ("index.html", "styles.css", "app.js")
    for name in required:
        if not (web_root / name).is_file():
            print(f"Missing web asset: {web_root / name}", file=sys.stderr)
            return 1

    api = WorkbenchApi()
    parsed = api.parse_parts("c14663，C6186; C55223571 # 测试")
    if not parsed.get("ok") or parsed.get("data") != ["C14663", "C6186", "C55223571"]:
        print(f"Bridge parse_parts failed: {parsed}", file=sys.stderr)
        return 1
    detected = api.detect_libpkg({})
    if not detected.get("ok") or detected.get("packages") != []:
        print(f"Bridge detect_libpkg failed: {detected}", file=sys.stderr)
        return 1

    import webview

    outcome = {"ready": False, "error": None}

    def check_page(window) -> None:
        try:
            import time

            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                ready = window.evaluate_js("Boolean(window.__jlc2adReady)")
                if ready:
                    checked = window.evaluate_js('Boolean(document.querySelector("#opt-allow-dup-fields:checked"))')
                    if not checked:
                        raise RuntimeError("SchLib duplicate-field compatibility checkbox is missing or unchecked")
                    reload_checked = window.evaluate_js(
                        'Boolean(document.querySelector("#libpkg-card #opt-altium-reload:checked"))'
                    )
                    if not reload_checked:
                        raise RuntimeError("Altium live-reload checkbox is missing or unchecked")
                    card_hidden = window.evaluate_js(
                        'Boolean(document.querySelector("#libpkg-card.hidden"))'
                    )
                    if not card_hidden:
                        raise RuntimeError("LibPkg compile card is missing or unexpectedly visible")
                    outcome["ready"] = True
                    break
                time.sleep(0.05)
        except Exception as exc:
            outcome["error"] = str(exc)
        finally:
            window.destroy()

    window = webview.create_window(
        f"jlc2ad {__version__}",
        url=str(web_root / "index.html"),
        js_api=api,
        width=1280,
        height=800,
        hidden=True,
        background_color="#0f1117",
    )
    api.attach_window(window)
    try:
        webview.start(check_page, window, gui="edgechromium")
    finally:
        api.close()
    if not outcome["ready"]:
        print(f"WebView self-test failed: {outcome['error'] or 'UI did not become ready'}", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="jlc2ad-gui")
    parser.add_argument("--self-test", action="store_true", help="运行离线桌面工作台自检")
    args = parser.parse_args(argv)
    if args.self_test:
        return _run_self_test()

    import webview

    web_root = _web_dir()
    api = WorkbenchApi()
    window = webview.create_window(
        f"jlc2ad {__version__} · 立创器件搜索与 Altium 入库工作台",
        url=str(web_root / "index.html"),
        js_api=api,
        width=1380,
        height=860,
        min_size=(1060, 680),
        background_color="#0f1117",
        text_select=True,
    )
    api.attach_window(window)
    try:
        webview.start(gui="edgechromium")
    finally:
        api.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
