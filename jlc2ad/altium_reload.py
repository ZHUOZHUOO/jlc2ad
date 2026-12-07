"""Recompile a locked integrated library in the Altium instance using it."""

from __future__ import annotations

from codecs import BOM_UTF16_LE
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import hashlib
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import time
from typing import Callable


_ALTIUM_EXECUTABLES = frozenset({"x2.exe", "dxp.exe"})
_ERROR_MORE_DATA = 234
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SCRIPT_PROCEDURE = "Jlc2AdCompileAndReload"


@dataclass(frozen=True)
class LockingProcess:
    pid: int
    app_name: str
    exe_path: Path | None
    is_altium: bool


@dataclass(frozen=True)
class AltiumReloadResult:
    component_count: int | None
    was_open: bool | None
    restored: bool | None
    output_size_bytes: int
    status: str


class _RmUniqueProcess(ctypes.Structure):
    _fields_ = [("dwProcessId", wintypes.DWORD), ("ProcessStartTime", wintypes.FILETIME)]


class _RmProcessInfo(ctypes.Structure):
    _fields_ = [
        ("Process", _RmUniqueProcess),
        ("strAppName", ctypes.c_wchar * 256),
        ("strServiceShortName", ctypes.c_wchar * 64),
        ("ApplicationType", ctypes.c_int),
        ("AppStatus", wintypes.ULONG),
        ("TSSessionId", wintypes.DWORD),
        ("bRestartable", wintypes.BOOL),
    ]


def _process_image_path(process: _RmUniqueProcess) -> Path | None:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    filetime_ptr = ctypes.POINTER(wintypes.FILETIME)
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE, filetime_ptr, filetime_ptr, filetime_ptr, filetime_ptr]
    kernel.GetProcessTimes.restype = wintypes.BOOL
    kernel.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    ]
    kernel.QueryFullProcessImageNameW.restype = wintypes.BOOL

    handle = kernel.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, process.dwProcessId)
    if not handle:
        return None
    try:
        created, exited, system_time, user_time = (wintypes.FILETIME() for _ in range(4))
        if not kernel.GetProcessTimes(
            handle, ctypes.byref(created), ctypes.byref(exited),
            ctypes.byref(system_time), ctypes.byref(user_time),
        ):
            return None
        # Restart Manager includes the start time so a recycled PID cannot confirm ownership.
        original = process.ProcessStartTime
        if (created.dwHighDateTime, created.dwLowDateTime) != (original.dwHighDateTime, original.dwLowDateTime):
            return None

        path = ctypes.create_unicode_buffer(32768)
        length = wintypes.DWORD(len(path))
        if kernel.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(length)):
            return Path(path.value)
        return None
    finally:
        kernel.CloseHandle(handle)


def find_locking_processes(path: Path | str) -> list[LockingProcess]:
    """Inspect users of a file with Windows Restart Manager. Raise on inspection errors."""
    if os.name != "nt":
        return []

    rm = ctypes.WinDLL("rstrtmgr.dll", use_last_error=True)
    dword_ptr = ctypes.POINTER(wintypes.DWORD)
    uint_ptr = ctypes.POINTER(wintypes.UINT)
    rm.RmStartSession.argtypes = [dword_ptr, wintypes.DWORD, wintypes.LPWSTR]
    rm.RmRegisterResources.argtypes = [
        wintypes.DWORD, wintypes.UINT, ctypes.POINTER(wintypes.LPCWSTR),
        wintypes.UINT, ctypes.POINTER(_RmUniqueProcess), wintypes.UINT, ctypes.POINTER(wintypes.LPCWSTR),
    ]
    rm.RmGetList.argtypes = [wintypes.DWORD, uint_ptr, uint_ptr, ctypes.POINTER(_RmProcessInfo), dword_ptr]
    rm.RmEndSession.argtypes = [wintypes.DWORD]
    for fn in (rm.RmStartSession, rm.RmRegisterResources, rm.RmGetList, rm.RmEndSession):
        fn.restype = wintypes.DWORD

    session = wintypes.DWORD()
    session_key = ctypes.create_unicode_buffer(33)
    code = rm.RmStartSession(ctypes.byref(session), 0, session_key)
    if code:
        raise ctypes.WinError(code)
    try:
        files = (wintypes.LPCWSTR * 1)(str(Path(path).absolute()))
        code = rm.RmRegisterResources(session, len(files), files, 0, None, 0, None)
        if code:
            raise ctypes.WinError(code)

        needed = wintypes.UINT()
        count = wintypes.UINT()
        reboot_reasons = wintypes.DWORD()
        entries = None
        while True:
            code = rm.RmGetList(
                session, ctypes.byref(needed), ctypes.byref(count), entries, ctypes.byref(reboot_reasons),
            )
            if code != _ERROR_MORE_DATA:
                break
            entries = (_RmProcessInfo * needed.value)()
            count.value = needed.value
        if code:
            raise ctypes.WinError(code)

        lockers: list[LockingProcess] = []
        if entries is not None:
            for entry in entries[:count.value]:
                exe = _process_image_path(entry.Process)
                name = entry.strAppName or entry.strServiceShortName or (exe.name if exe else "Unknown process")
                lockers.append(LockingProcess(
                    pid=entry.Process.dwProcessId,
                    app_name=name,
                    exe_path=exe,
                    is_altium=exe is not None and exe.name.casefold() in _ALTIUM_EXECUTABLES,
                ))
        return lockers
    finally:
        rm.RmEndSession(session)


def _short_path(path: Path) -> Path:
    if os.name != "nt":
        return path
    get_short_path = ctypes.WinDLL("kernel32").GetShortPathNameW
    get_short_path.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    get_short_path.restype = wintypes.DWORD
    length = get_short_path(str(path), None, 0)
    if not length:
        return path
    short = ctypes.create_unicode_buffer(length)
    copied = get_short_path(str(path), short, length)
    return Path(short.value) if 0 < copied < length else path


def _delphi_path(path: Path) -> str:
    """Encode a path into an ASCII DelphiScript expression, even for Unicode TEMP paths."""
    parts = []
    for segment in re.findall(r"[\x20-\x7e]+|[^\x20-\x7e]+", str(path)):
        if segment.isascii() and segment.isprintable():
            parts.append("'" + segment.replace("'", "''") + "'")
        else:
            units = segment.encode("utf-16-le", errors="surrogatepass")
            parts.append("".join(
                f"#{int.from_bytes(units[i:i + 2], 'little')}" for i in range(0, len(units), 2)
            ))
    return " + ".join(parts)


def _make_delphi_script(config: Path, status: Path) -> str:
    return f"""Function Jlc2AdHasProject(WS : IWorkspace; ProjectPath : WideString) : Boolean;
Var
  I : Integer;
  Project : IProject;
Begin
  Result := False;
  For I := 0 To WS.DM_ProjectCount - 1 Do
  Begin
    Project := WS.DM_Projects(I);
    If Project <> Nil Then
      If WideSameText(Project.DM_ProjectFullPath, ProjectPath) Then
      Begin
        Result := True;
        Exit;
      End;
  End;
End;

Function Jlc2AdCompileAndRefresh(CfgPath : WideString) : String;
Var
  Cfg : TStringList;
  LibPkgPath, IntLibPath, OrigPath : WideString;
  WS : IWorkspace;
  OrigFocused, Focused : IProject;
  IntMan : IIntegratedLibraryManager;
  WasOpen, Closed : Boolean;
  OpenFlag, Restored, Count : Integer;
Begin
  Result := 'ERR|load_config|Could not load reload configuration';
  Try
    Cfg := TStringList.Create;
    Try
      Cfg.LoadFromFile(CfgPath);
      If Cfg.Count <> 2 Then Exit;
      LibPkgPath := Cfg.Strings[0];
      IntLibPath := Cfg.Strings[1];
    Finally
      Cfg.Free;
    End;

    Result := 'ERR|workspace_unavailable|Altium workspace unavailable';
    WS := GetWorkspace;
    If WS = Nil Then Exit;
    OrigFocused := WS.DM_FocusedProject;
    OrigPath := '';
    If OrigFocused <> Nil Then OrigPath := OrigFocused.DM_ProjectFullPath;
    WasOpen := Jlc2AdHasProject(WS, LibPkgPath);
    OpenFlag := 0;
    If WasOpen Then OpenFlag := 1;
    Restored := -1;
    Closed := True;

    Try
      Result := 'ERR|open_project|Could not open the LibPkg';
      ResetParameters;
      AddStringParameter('ObjectKind', 'Project');
      AddStringParameter('FileName', LibPkgPath);
      RunProcess('WorkspaceManager:OpenObject');

      Result := 'ERR|focus_mismatch|LibPkg is not the focused project';
      Focused := WS.DM_FocusedProject;
      If Focused = Nil Then Exit;
      If Not WideSameText(Focused.DM_ProjectFullPath, LibPkgPath) Then Exit;

      Result := 'ERR|request_expired|Reload configuration was removed';
      If Not FileExists(CfgPath) Then Exit;
      Result := 'ERR|compile|Altium could not compile the LibPkg';
      ResetParameters;
      AddStringParameter('ObjectKind', 'Project');
      AddStringParameter('Action', 'Compile');
      RunProcess('WorkspaceManager:Compile');
    Finally
      If Not WasOpen Then
      Begin
        Try
          If Jlc2AdHasProject(WS, LibPkgPath) Then
          Begin
            ResetParameters;
            AddStringParameter('ObjectKind', 'Project');
            AddStringParameter('FileName', LibPkgPath);
            RunProcess('WorkspaceManager:CloseObject');
          End;
          Closed := Not Jlc2AdHasProject(WS, LibPkgPath);
        Except
          Closed := False;
        End;
      End;

      If OrigFocused <> Nil Then
      Begin
        Restored := 0;
        Try
          If OrigPath <> '' Then
          Begin
            If Not WideSameText(OrigPath, LibPkgPath) Then
            Begin
              ResetParameters;
              AddStringParameter('ObjectKind', 'Project');
              AddStringParameter('FileName', OrigPath);
              RunProcess('WorkspaceManager:OpenObject');
            End;
            Focused := WS.DM_FocusedProject;
            If Focused <> Nil Then
              If WideSameText(Focused.DM_ProjectFullPath, OrigPath) Then Restored := 1;
          End;
        Except
          Restored := 0;
        End;
      End;
    End;

    Result := 'ERR|refresh_libraries|Could not refresh installed libraries';
    ResetParameters;
    RunProcess('IntegratedLibrary:RefreshInstalledLibraries');
    If Not Closed Then
    Begin
      Result := 'ERR|close_project|Could not close the temporarily opened LibPkg';
      Exit;
    End;

    Count := -1;
    Try
      IntMan := IntegratedLibraryManager;
      If IntMan <> Nil Then Count := IntMan.GetComponentCount(IntLibPath);
    Except
      Count := -1;
    End;
    Result := 'OK|wasOpen=' + IntToStr(OpenFlag) + '|count=' + IntToStr(Count)
      + '|restored=' + IntToStr(Restored);
  Except
    Exit;
  End;
End;

Procedure {_SCRIPT_PROCEDURE};
Var
  Reply : String;
  Status : TStringList;
Begin
  Reply := Jlc2AdCompileAndRefresh({_delphi_path(config)});
  Status := TStringList.Create;
  Try
    Try
      Status.Add(Reply);
      Status.SaveToFile({_delphi_path(status)});
    Except
      // The waiting process can remove the temporary directory after a timeout.
      Exit;
    End;
  Finally
    Status.Free;
  End;
End;
"""


def _wait_for_status(status_path: Path, deadline: float, process: subprocess.Popen[bytes] | None) -> str:
    while True:
        try:
            raw = status_path.read_bytes()
        except (FileNotFoundError, PermissionError):
            raw = b""
        # TStringList appends CRLF. Do not accept a status still being written.
        if raw.endswith(b"\n"):
            return raw.decode("utf-8", errors="replace").strip()

        if process is not None and (code := process.poll()) not in (None, 0):
            raise PermissionError(f"Altium script launcher exited with code {code}")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Timed out waiting for Altium to compile and refresh the integrated library")
        time.sleep(min(0.05, remaining))


def _sha256(path: Path) -> bytes:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").digest()


def _status_flag(value: str) -> bool | None:
    return {"1": True, "0": False, "true": True, "false": False}.get(value.casefold())


def _cleanup_temp_dir(path: Path, *, attempts: int = 5, delay_seconds: float = 0.05) -> None:
    """Best-effort cleanup that tolerates brief Windows file locks without masking results."""
    for attempt in range(attempts):
        if not path.exists():
            return
        try:
            shutil.rmtree(path)
            return
        except OSError:
            if attempt + 1 < attempts:
                time.sleep(delay_seconds)


def compile_and_reload_in_altium(
    libpkg_path: Path | str,
    target_intlib_path: Path | str,
    x2_exe_path: Path | str,
    *,
    expected_component_count: int | None = None,
    min_output_mtime_ns: int | None = None,
    timeout_seconds: float = 60.0,
    runner: Callable[[list[str], Path], None] | None = None,
) -> AltiumReloadResult:
    """Route a script to the running Altium and verify the result on disk.

    A test runner replaces process launch and receives the argv list and temporary
    directory. It can update the target and write a newline-terminated status.txt
    in that directory to simulate Altium's reply.
    """
    if not math.isfinite(timeout_seconds) or timeout_seconds < 0:
        raise ValueError("timeout_seconds must be finite and non-negative")

    libpkg = Path(libpkg_path).absolute()
    target = Path(target_intlib_path).absolute()
    before = target.stat()
    before_sha256 = _sha256(target)

    with tempfile.TemporaryDirectory(prefix="jlc2ad_altium_", ignore_cleanup_errors=True) as temp:
        work_dir = Path(temp)
        try:
            config = work_dir / "cfg.txt"
            script = work_dir / "reload.pas"
            status_path = work_dir / "status.txt"
            config.write_bytes(BOM_UTF16_LE + f"{libpkg}\r\n{target}\r\n".encode("utf-16-le"))
            script.touch()
            routed_script = _short_path(script)
            routed_script_str = str(routed_script)
            if ")" in routed_script_str or "|" in routed_script_str:
                raise PermissionError(
                    "Temporary script path contains ')' or '|', which breaks Altium's "
                    f"-RScriptingSystem:RunScriptFile argument (8.3 short paths may be disabled): {routed_script_str}"
                )
            pascal = _make_delphi_script(
                routed_script.with_name(config.name),
                routed_script.with_name(status_path.name),
            )
            script.write_text(pascal, encoding="ascii")
            command = [
                str(x2_exe_path),
                f"-RScriptingSystem:RunScriptFile(FileName={routed_script_str}|ProcName={_SCRIPT_PROCEDURE})",
            ]
            deadline = time.monotonic() + timeout_seconds
            process = None
            try:
                if runner is None:
                    process = subprocess.Popen(
                        command,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                else:
                    runner(command, work_dir)
                status = _wait_for_status(status_path, deadline, process)
            finally:
                if process is not None:
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
        finally:
            _cleanup_temp_dir(work_dir)

    result_code, _, details = status.partition("|")
    if result_code != "OK" or "\n" in status:
        raise PermissionError(f"Altium script reported {status}")
    fields = dict(field.split("=", 1) for field in details.split("|") if "=" in field)
    try:
        count = int(fields.get("count", "-1"))
    except ValueError:
        count = -1

    try:
        after = target.stat()
    except FileNotFoundError as exc:
        raise PermissionError(f"Altium did not write the integrated library: {target}") from exc
    if not stat.S_ISREG(after.st_mode) or after.st_size <= 0:
        raise PermissionError(f"Altium did not write a non-empty integrated library: {target}")

    if expected_component_count is not None and count >= 0 and count != expected_component_count:
        raise PermissionError(
            f"Altium compiled {count} component(s) instead of the expected {expected_component_count} "
            f"(an edited .SchLib may be open with stale in-memory contents in Altium — close or reload "
            f"the .SchLib in Altium and retry): {target}"
        )

    changed = (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size)
    not_stale = min_output_mtime_ns is None or after.st_mtime_ns >= min_output_mtime_ns
    count_confirmed = count > 0 and count == expected_component_count and not_stale
    if not changed and _sha256(target) == before_sha256 and not count_confirmed:
        if count > 0 and count == expected_component_count and not not_stale:
            raise PermissionError(
                f"Altium reported success but the integrated library did not change and remains older than "
                f"its source files (stale output; an edited .SchLib may be open with stale in-memory contents "
                f"in Altium or compile was skipped): {target}"
            )
        raise PermissionError(
            f"Altium reported success but the integrated library did not change and the live component count "
            f"did not confirm the expected output (expected {expected_component_count}, reported {count}): {target}"
        )

    return AltiumReloadResult(
        component_count=count if count >= 0 else None,
        was_open=_status_flag(fields.get("wasOpen", "")),
        restored=_status_flag(fields.get("restored", "")),
        output_size_bytes=after.st_size,
        status=status,
    )
