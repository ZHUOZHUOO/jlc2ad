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
import struct
import subprocess
import tempfile
import time
from typing import Callable, Iterable
import zlib


_ALTIUM_EXECUTABLES = frozenset({"x2.exe", "dxp.exe"})
_ERROR_ACCESS_DENIED = 5
_ERROR_MORE_DATA = 234
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TOKEN_QUERY = 0x0008
_TOKEN_ELEVATION = 20
_SCRIPT_PROCEDURE = "Jlc2AdCompileAndReload"


@dataclass(frozen=True)
class LockingProcess:
    pid: int
    app_name: str
    exe_path: Path | None
    is_altium: bool
    elevation_mismatch: bool = False


@dataclass(frozen=True)
class AltiumReloadResult:
    component_count: int | None
    was_open: bool | None
    restored: bool | None
    output_size_bytes: int
    status: str
    closed: bool | None = None
    reopened_docs: int = 0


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


def _get_token_elevation(handle: int) -> tuple[bool | None, int]:
    """Return (is_elevated, win_error) for a process handle using TokenElevation."""
    if os.name != "nt":
        return None, 0
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi.OpenProcessToken.restype = wintypes.BOOL
    advapi.GetTokenInformation.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ]
    advapi.GetTokenInformation.restype = wintypes.BOOL

    token = wintypes.HANDLE()
    if not advapi.OpenProcessToken(handle, _TOKEN_QUERY, ctypes.byref(token)):
        return None, ctypes.get_last_error()
    try:
        elevation = wintypes.DWORD()
        returned = wintypes.DWORD()
        if not advapi.GetTokenInformation(
            token, _TOKEN_ELEVATION, ctypes.byref(elevation), ctypes.sizeof(elevation), ctypes.byref(returned),
        ):
            return None, ctypes.get_last_error()
        return bool(elevation.value), 0
    finally:
        kernel.CloseHandle(token)


def _current_process_elevated() -> bool | None:
    if os.name != "nt":
        return None
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.argtypes = []
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    elevated, _ = _get_token_elevation(kernel.GetCurrentProcess())
    return elevated


def _check_elevation_mismatch(target_handle: int, self_elevated: bool | None) -> bool:
    """Detect UAC/UIPI elevation barrier between this process and a locking process."""
    target_elevated, err = _get_token_elevation(target_handle)
    if err == _ERROR_ACCESS_DENIED:
        # Standard user calling OpenProcessToken(TOKEN_QUERY) on an elevated process fails with ERROR_ACCESS_DENIED.
        return self_elevated is False
    if target_elevated is not None and self_elevated is not None:
        return target_elevated != self_elevated
    return False


def _inspect_process(
    process: _RmUniqueProcess,
    *,
    self_elevated: bool | None = None,
) -> tuple[Path | None, bool]:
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
        return None, False
    try:
        created, exited, system_time, user_time = (wintypes.FILETIME() for _ in range(4))
        if not kernel.GetProcessTimes(
            handle, ctypes.byref(created), ctypes.byref(exited),
            ctypes.byref(system_time), ctypes.byref(user_time),
        ):
            return None, False
        # Restart Manager includes the start time so a recycled PID cannot confirm ownership.
        original = process.ProcessStartTime
        if (created.dwHighDateTime, created.dwLowDateTime) != (original.dwHighDateTime, original.dwLowDateTime):
            return None, False

        path = ctypes.create_unicode_buffer(32768)
        length = wintypes.DWORD(len(path))
        if not kernel.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(length)):
            return None, False
        exe_path = Path(path.value)
        mismatch = False
        if exe_path.name.casefold() in _ALTIUM_EXECUTABLES:
            mismatch = _check_elevation_mismatch(handle, self_elevated)
        return exe_path, mismatch
    finally:
        kernel.CloseHandle(handle)


def _process_image_path(process: _RmUniqueProcess) -> Path | None:
    exe, _ = _inspect_process(process)
    return exe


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
            self_elevated = _current_process_elevated()
            for entry in entries[:count.value]:
                exe, elevation_mismatch = _inspect_process(entry.Process, self_elevated=self_elevated)
                name = entry.strAppName or entry.strServiceShortName or (exe.name if exe else "Unknown process")
                lockers.append(LockingProcess(
                    pid=entry.Process.dwProcessId,
                    app_name=name,
                    exe_path=exe,
                    is_altium=exe is not None and exe.name.casefold() in _ALTIUM_EXECUTABLES,
                    elevation_mismatch=elevation_mismatch,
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
    return f"""Function Jlc2AdFindProject(WS : IWorkspace; ProjectPath : WideString) : IProject;
Var
  I : Integer;
  Project : IProject;
Begin
  Result := Nil;
  For I := 0 To WS.DM_ProjectCount - 1 Do
  Begin
    Project := WS.DM_Projects(I);
    If Project <> Nil Then
      If WideSameText(Project.DM_ProjectFullPath, ProjectPath) Then
      Begin
        Result := Project;
        Exit;
      End;
  End;
End;

Function Jlc2AdIsInstalledLibrary(IntMan : IIntegratedLibraryManager; TargetPath : WideString) : Boolean;
Var
  I : Integer;
Begin
  Result := False;
  If IntMan = Nil Then Exit;
  For I := 0 To IntMan.InstalledLibraryCount - 1 Do
  Begin
    If WideSameText(IntMan.InstalledLibraryPath(I), TargetPath) Then
    Begin
      Result := True;
      Exit;
    End;
  End;
End;

Function Jlc2AdIsAvailableLibrary(IntMan : IIntegratedLibraryManager; TargetPath : WideString) : Boolean;
Var
  I : Integer;
Begin
  Result := False;
  If IntMan = Nil Then Exit;
  Try
    For I := 0 To IntMan.AvailableLibraryCount - 1 Do
    Begin
      If WideSameText(IntMan.AvailableLibraryPath(I), TargetPath) Then
      Begin
        Result := True;
        Exit;
      End;
    End;
  Except
    Result := False;
  End;
End;

Function Jlc2AdCompileAndRefresh(CfgPath : WideString) : String;
Var
  Cfg, ClosedKinds, ClosedPaths : TStringList;
  LibPkgPath, IntLibPath, SrcPath, OrigPath, OrigDocPath, DocKindUpper, DocPath : WideString;
  WS : IWorkspace;
  OrigFocused, TargetPrj, Focused : IProject;
  LogDoc : IDocument;
  OrigDoc, Doc, Reopened : IServerDocument;
  IntMan : IIntegratedLibraryManager;
  WasOpen, NeedRestorePrj : Boolean;
  I, AvailFlag, OpenFlag, ClosedFlag, Restored, Count, ReopenedCount : Integer;
Begin
  Result := 'ERR|load_config|Could not load reload configuration';
  Try
    Cfg := TStringList.Create;
    Try
      Cfg.LoadFromFile(CfgPath);
      If Cfg.Count < 2 Then Exit;
      LibPkgPath := Trim(Cfg.Strings[0]);
      IntLibPath := Trim(Cfg.Strings[1]);
      If (LibPkgPath = '') Or (IntLibPath = '') Then Exit;

      Result := 'ERR|workspace_unavailable|Altium workspace unavailable';
      WS := GetWorkspace;
      If WS = Nil Then Exit;

      Result := 'ERR|intman_unavailable|Altium integrated library manager unavailable';
      IntMan := IntegratedLibraryManager;
      If IntMan = Nil Then Exit;
      If Not Jlc2AdIsInstalledLibrary(IntMan, IntLibPath) Then
      Begin
        AvailFlag := 0;
        If Jlc2AdIsAvailableLibrary(IntMan, IntLibPath) Then AvailFlag := 1;
        Result := 'ERR|not_installed_lock|avail=' + IntToStr(AvailFlag) + '|' + IntLibPath;
        Exit;
      End;

      Result := 'ERR|inspect_docs|Could not inspect open source documents';
      If Client <> Nil Then
      Begin
        For I := 2 To Cfg.Count - 1 Do
        Begin
          SrcPath := Trim(Cfg.Strings[I]);
          If (SrcPath <> '') And Client.IsDocumentOpen(SrcPath) Then
          Begin
            Doc := Client.GetDocumentByPath(SrcPath);
            If Doc <> Nil Then
              If Doc.Modified Then
              Begin
                Result := 'ERR|dirty_source_doc|' + SrcPath;
                Exit;
              End;
          End;
        End;
      End;
    Finally
      Cfg.Free;
    End;

    OrigFocused := WS.DM_FocusedProject;
    OrigPath := '';
    If OrigFocused <> Nil Then OrigPath := Trim(OrigFocused.DM_ProjectFullPath);
    If WideSameText(OrigPath, 'Free Documents') Then OrigPath := '';
    If (OrigPath <> '') And (Not FileExists(OrigPath)) Then OrigPath := '';
    NeedRestorePrj := (OrigPath <> '') And (Not WideSameText(OrigPath, LibPkgPath));

    OrigDoc := Nil;
    OrigDocPath := '';
    If Client <> Nil Then
      If Client.CurrentView <> Nil Then
      Begin
        OrigDoc := Client.CurrentView.OwnerDocument;
        If OrigDoc <> Nil Then OrigDocPath := OrigDoc.FileName;
      End;

    TargetPrj := Jlc2AdFindProject(WS, LibPkgPath);
    WasOpen := TargetPrj <> Nil;
    OpenFlag := 0;
    If WasOpen Then OpenFlag := 1;
    ClosedFlag := -1;
    Restored := -1;
    ReopenedCount := 0;

    ClosedKinds := TStringList.Create;
    ClosedPaths := TStringList.Create;
    Try
      Try
        If Not WasOpen Then
        Begin
          Result := 'ERR|open_project|Could not open the LibPkg';
          ResetParameters;
          AddStringParameter('ObjectKind', 'Project');
          AddStringParameter('FileName', LibPkgPath);
          RunProcess('WorkspaceManager:OpenObject');
          TargetPrj := Jlc2AdFindProject(WS, LibPkgPath);
          If TargetPrj = Nil Then Exit;
        End;

        Result := 'ERR|inspect_docs|Could not inspect open source documents';
        If Client <> Nil Then
        Begin
          For I := 0 To TargetPrj.DM_LogicalDocumentCount - 1 Do
          Begin
            LogDoc := TargetPrj.DM_LogicalDocuments(I);
            If LogDoc <> Nil Then
            Begin
              DocKindUpper := UpperCase(LogDoc.DM_DocumentKind);
              If (DocKindUpper = 'SCHLIB') Or (DocKindUpper = 'PCBLIB') Then
              Begin
                DocPath := LogDoc.DM_FullPath;
                If (DocPath <> '') And Client.IsDocumentOpen(DocPath) Then
                Begin
                  Doc := Client.GetDocumentByPath(DocPath);
                  If Doc <> Nil Then
                    If Doc.Modified Then
                    Begin
                      Result := 'ERR|dirty_source_doc|' + DocPath;
                      Exit;
                    End;
                End;
              End;
            End;
          End;

          For I := 0 To TargetPrj.DM_LogicalDocumentCount - 1 Do
          Begin
            LogDoc := TargetPrj.DM_LogicalDocuments(I);
            If LogDoc <> Nil Then
            Begin
              DocKindUpper := UpperCase(LogDoc.DM_DocumentKind);
              If (DocKindUpper = 'SCHLIB') Or (DocKindUpper = 'PCBLIB') Then
              Begin
                DocPath := LogDoc.DM_FullPath;
                If (DocPath <> '') And Client.IsDocumentOpen(DocPath) Then
                Begin
                  Doc := Client.GetDocumentByPath(DocPath);
                  If Doc <> Nil Then
                  Begin
                    ClosedKinds.Add(Doc.Kind);
                    ClosedPaths.Add(DocPath);
                    If (OrigDoc <> Nil) And WideSameText(DocPath, OrigDocPath) Then
                      OrigDoc := Nil;
                    Client.CloseDocument(Doc);
                  End;
                End;
              End;
            End;
          End;
        End;

        Result := 'ERR|request_expired|Reload configuration was removed';
        If Not FileExists(CfgPath) Then Exit;

        Result := 'ERR|compile|Altium could not compile the LibPkg';
        TargetPrj.DM_Compile;
      Finally
        If Not WasOpen Then
        Begin
          ClosedFlag := 0;
          Try
            If Jlc2AdFindProject(WS, LibPkgPath) <> Nil Then
            Begin
              ResetParameters;
              AddStringParameter('ObjectKind', 'Project');
              AddStringParameter('FileName', LibPkgPath);
              RunProcess('WorkspaceManager:CloseObject');
            End;
            If Jlc2AdFindProject(WS, LibPkgPath) = Nil Then ClosedFlag := 1;
          Except
            ClosedFlag := 0;
          End;
        End;

        If Client <> Nil Then
        Begin
          For I := 0 To ClosedPaths.Count - 1 Do
          Begin
            Try
              Reopened := Client.OpenDocument(ClosedKinds.Strings[I], ClosedPaths.Strings[I]);
              If Reopened <> Nil Then
              Begin
                Client.ShowDocument(Reopened);
                ReopenedCount := ReopenedCount + 1;
                If (OrigDocPath <> '') And WideSameText(ClosedPaths.Strings[I], OrigDocPath) Then
                  OrigDoc := Reopened;
              End;
            Except
              // Best-effort reopen
            End;
          End;
        End;

        If NeedRestorePrj Then
        Begin
          Restored := 0;
          Try
            ResetParameters;
            AddStringParameter('ObjectKind', 'Project');
            AddStringParameter('FileName', OrigPath);
            RunProcess('WorkspaceManager:OpenObject');
            If (OrigDoc <> Nil) And (Client <> Nil) Then
              Client.ShowDocument(OrigDoc);
            Focused := WS.DM_FocusedProject;
            If Focused <> Nil Then
              If WideSameText(Focused.DM_ProjectFullPath, OrigPath) Then Restored := 1;
          Except
            Restored := 0;
          End;
        End
        Else If (OrigDoc <> Nil) And (Client <> Nil) Then
        Begin
          Try
            Client.ShowDocument(OrigDoc);
          Except
            // Best-effort tab restore when no project switch is needed
          End;
        End;
      End;
    Finally
      ClosedKinds.Free;
      ClosedPaths.Free;
    End;

    Result := 'ERR|refresh_libraries|Could not refresh installed libraries';
    ResetParameters;
    RunProcess('IntegratedLibrary:RefreshInstalledLibraries');

    Count := -1;
    Try
      IntMan := IntegratedLibraryManager;
      If IntMan <> Nil Then Count := IntMan.GetComponentCount(IntLibPath);
    Except
      Count := -1;
    End;
    Result := 'OK|wasOpen=' + IntToStr(OpenFlag) + '|closed=' + IntToStr(ClosedFlag)
      + '|count=' + IntToStr(Count) + '|restored=' + IntToStr(Restored)
      + '|reopened=' + IntToStr(ReopenedCount);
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


def _read_complete_status(status_path: Path) -> str | None:
    try:
        raw = status_path.read_bytes()
    except (FileNotFoundError, PermissionError):
        return None
    # TStringList appends CRLF. Do not accept a status still being written.
    if raw.endswith(b"\n"):
        return raw.decode("utf-8", errors="replace").strip()
    return None


def _wait_for_status(
    status_path: Path,
    deadline: float,
    process: subprocess.Popen[bytes] | None,
    *,
    exit_grace_seconds: float = 0.5,
) -> str:
    exit_code: int | None = None
    exit_grace_deadline: float | None = None
    while True:
        text = _read_complete_status(status_path)
        if text is not None:
            return text

        now = time.monotonic()
        if process is not None:
            code = process.poll()
            if code not in (None, 0):
                if exit_code is None:
                    exit_code = code
                    exit_grace_deadline = min(deadline, now + exit_grace_seconds)
                if exit_grace_deadline is not None and now >= exit_grace_deadline:
                    raise PermissionError(f"Altium script launcher exited with code {exit_code}")

        remaining = deadline - now
        if remaining <= 0:
            if exit_code is not None:
                raise PermissionError(f"Altium script launcher exited with code {exit_code}")
            raise TimeoutError("Timed out waiting for Altium to compile and refresh the integrated library")
        if exit_grace_deadline is not None:
            remaining = min(remaining, max(0.0, exit_grace_deadline - now))
        time.sleep(min(0.05, max(0.005, remaining)))


def _sha256(path: Path) -> bytes:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").digest()


def _parse_uncompressed_libcrossref_count(raw: bytes) -> int | None:
    """Validate an uncompressed LibCrossRef.Txt payload and return its component count."""
    total = len(raw)
    if total < 4:
        return None
    pos = 0

    def read_u32() -> int | None:
        nonlocal pos
        if pos + 4 > total:
            return None
        val = struct.unpack_from("<I", raw, pos)[0]
        pos += 4
        return val

    def skip_short_str() -> bool:
        nonlocal pos
        blen = read_u32()
        if blen is None or pos + blen > total:
            return False
        if blen > 0 and raw[pos] + 1 > blen:
            return False
        pos += blen
        return True

    count = read_u32()
    if count is None or count > (total - pos) // 24:
        return None
    for _ in range(count):
        if not (skip_short_str() and skip_short_str()):
            return None
        if read_u32() is None:
            return None
        if not (skip_short_str() and skip_short_str()):
            return None
        model_count = read_u32()
        if model_count is None or model_count > (total - pos) // 12:
            return None
        for _ in range(model_count):
            if not (skip_short_str() and skip_short_str()):
                return None
            has_src = read_u32()
            if has_src is None or has_src not in (0, 1):
                return None
            if has_src and not (skip_short_str() and skip_short_str()):
                return None
    return count if pos == total else None


def _read_disk_intlib_component_count(path: Path) -> int | None:
    """Best-effort read of the actual compiled component count from on-disk LibCrossRef.Txt."""
    try:
        from altium_monkey.altium_ole import AltiumOleFile
    except Exception:
        return None

    raw: bytes | None = None
    for attempt in range(3):
        try:
            with AltiumOleFile(str(path)) as ole:
                for entry in ole.listdir(streams=True, storages=False):
                    if "/".join(entry).casefold() == "libcrossref.txt":
                        raw = ole.openstream(entry)
                        break
            break
        except OSError:
            if attempt + 1 < 3:
                time.sleep(0.1)
                continue
            return None
        except Exception:
            return None

    if not raw:
        return None
    if raw[:1] == b"\x02":
        if len(raw) < 3:
            return None
        cmf, flg = raw[1], raw[2]
        if (cmf & 0x0F) != 8 or ((cmf << 8) | flg) % 31 != 0:
            return None
        try:
            data = zlib.decompress(raw[1:])
        except zlib.error:
            return None
        if len(data) >= 4:
            return struct.unpack_from("<I", data, 0)[0]
        return None
    return _parse_uncompressed_libcrossref_count(raw)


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


def _fallback_temp_roots(target: Path) -> list[tuple[Path, bool]]:
    """Return candidate fallback temp directories as (path, create_if_missing)."""
    candidates: list[tuple[Path, bool]] = []
    if os.name == "nt":
        program_data = os.environ.get("ProgramData")
        if program_data:
            candidates.append((Path(program_data) / "jlc2ad_tmp", True))
        public_dir = os.environ.get("PUBLIC")
        if public_dir:
            candidates.append((Path(public_dir) / "AppData" / "Local" / "Temp", False))
        system_root = os.environ.get("SystemRoot")
        if system_root:
            candidates.append((Path(system_root) / "Temp", False))
    candidates.append((target.parent, False))
    return candidates


def _create_safe_work_dir(target: Path) -> tuple[Path, Path, Path, Path | None]:
    """Create a temp work directory whose routed script path has no ')' or '|'.

    Returns (work_dir, script_path, routed_script_path, created_parent_or_none).
    """
    attempts: list[tuple[Path | None, bool]] = [(None, False), *_fallback_temp_roots(target)]
    seen_roots: set[str] = set()
    last_unsafe: str | None = None

    for base_dir, create_if_missing in attempts:
        created_parent: Path | None = None
        if base_dir is not None:
            key = os.path.normcase(os.path.abspath(base_dir))
            if key in seen_roots:
                continue
            seen_roots.add(key)
            if not base_dir.is_dir():
                if not create_if_missing:
                    continue
                try:
                    base_dir.mkdir(parents=True, exist_ok=True)
                    created_parent = base_dir
                except OSError:
                    continue
        else:
            seen_roots.add(os.path.normcase(os.path.abspath(tempfile.gettempdir())))

        try:
            work_dir = Path(tempfile.mkdtemp(prefix="jlc2ad_altium_", dir=str(base_dir) if base_dir else None))
        except OSError:
            if created_parent is not None:
                try:
                    created_parent.rmdir()
                except OSError:
                    pass
            continue

        script = work_dir / "reload.pas"
        try:
            script.touch()
            routed_script = _short_path(script)
        except OSError:
            _cleanup_temp_dir(work_dir)
            if created_parent is not None:
                try:
                    created_parent.rmdir()
                except OSError:
                    pass
            continue

        routed_script_str = str(routed_script)
        if ")" not in routed_script_str and "|" not in routed_script_str:
            return work_dir, script, routed_script, created_parent

        last_unsafe = routed_script_str
        _cleanup_temp_dir(work_dir)
        if created_parent is not None:
            try:
                created_parent.rmdir()
            except OSError:
                pass

    raise PermissionError(
        "Temporary script path contains ')' or '|', which breaks Altium's "
        f"-RScriptingSystem:RunScriptFile argument (8.3 short paths may be disabled): {last_unsafe or tempfile.gettempdir()}"
    )


def compile_and_reload_in_altium(
    libpkg_path: Path | str,
    target_intlib_path: Path | str,
    x2_exe_path: Path | str,
    *,
    source_paths: Iterable[Path | str] = (),
    expected_component_count: int | None = None,
    min_output_mtime_ns: int | None = None,
    timeout_seconds: float = 120.0,
    runner: Callable[[list[str], Path], None] | None = None,
    disk_count_reader: Callable[[Path], int | None] | None = None,
) -> AltiumReloadResult:
    """Route a script to the running Altium and verify the result on disk.

    A test runner replaces process launch and receives the argv list and temporary
    directory. It can update the target and write a newline-terminated status.txt
    in that directory to simulate Altium's reply.
    """
    if not math.isfinite(timeout_seconds) or timeout_seconds < 0:
        raise ValueError("timeout_seconds must be finite and non-negative")

    libpkg = Path(os.path.abspath(libpkg_path))
    target = Path(os.path.abspath(target_intlib_path))
    before = target.stat()
    before_sha256 = _sha256(target)

    work_dir, script, routed_script, created_parent = _create_safe_work_dir(target)
    try:
        config = work_dir / "cfg.txt"
        status_path = work_dir / "status.txt"
        config_lines = [str(libpkg), str(target)]
        seen_sources: set[str] = set()
        for raw_src in source_paths:
            text = str(raw_src).strip()
            if not text:
                continue
            src_abs = os.path.abspath(text)
            key = os.path.normcase(src_abs)
            if key not in seen_sources:
                seen_sources.add(key)
                config_lines.append(src_abs)
        config.write_bytes(BOM_UTF16_LE + ("\r\n".join(config_lines) + "\r\n").encode("utf-16-le"))
        routed_script_str = str(routed_script)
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
        if created_parent is not None:
            try:
                created_parent.rmdir()
            except OSError:
                pass

    result_code, _, details = status.partition("|")
    if result_code != "OK" or "\n" in status:
        raise PermissionError(f"Altium script reported {status}")
    fields = dict(field.split("=", 1) for field in details.split("|") if "=" in field)
    try:
        intman_count = int(fields.get("count", "-1"))
    except ValueError:
        intman_count = -1
    try:
        reopened_docs = max(0, int(fields.get("reopened", "0")))
    except ValueError:
        reopened_docs = 0

    try:
        after = target.stat()
    except FileNotFoundError as exc:
        raise PermissionError(f"Altium did not write the integrated library: {target}") from exc
    if not stat.S_ISREG(after.st_mode) or after.st_size <= 0:
        raise PermissionError(f"Altium did not write a non-empty integrated library: {target}")

    reader = disk_count_reader or _read_disk_intlib_component_count
    disk_count = reader(target)
    if disk_count is not None:
        effective_count: int | None = disk_count
    elif intman_count > 0 or (intman_count == 0 and expected_component_count == 0):
        effective_count = intman_count
    else:
        effective_count = None

    if (
        expected_component_count is not None
        and effective_count is not None
        and effective_count != expected_component_count
    ):
        raise PermissionError(
            f"Altium compiled {effective_count} component(s) instead of the expected {expected_component_count} "
            f"(an edited .SchLib may be open with stale in-memory contents or the .LibPkg has compile errors — "
            f"check Altium's Messages panel or close or reload the .SchLib in Altium and retry): {target}"
        )

    changed = (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size)
    coarse_fs = (
        (after.st_mtime_ns % 1_000_000_000 == 0)
        or (min_output_mtime_ns is not None and min_output_mtime_ns % 1_000_000_000 == 0)
    )
    mtime_tolerance_ns = 2_000_000_000 if coarse_fs else 0
    not_stale = (
        min_output_mtime_ns is None
        or (after.st_mtime_ns + mtime_tolerance_ns) >= min_output_mtime_ns
    )
    count_confirmed = (
        expected_component_count is not None
        and effective_count is not None
        and effective_count == expected_component_count
        and (effective_count > 0 or expected_component_count == 0)
        and not_stale
    )
    if not changed and _sha256(target) == before_sha256 and not count_confirmed:
        if (
            expected_component_count is not None
            and effective_count is not None
            and effective_count == expected_component_count
            and (effective_count > 0 or expected_component_count == 0)
            and not not_stale
        ):
            raise PermissionError(
                f"Altium reported success but the integrated library did not change and remains older than "
                f"its source files (stale output; an edited .SchLib may be open with stale in-memory contents "
                f"in Altium or compile was skipped): {target}"
            )
        reported = effective_count if effective_count is not None else intman_count
        raise PermissionError(
            f"Altium reported success but the integrated library did not change and the live component count "
            f"did not confirm the expected output (expected {expected_component_count}, reported {reported}): {target}"
        )

    return AltiumReloadResult(
        component_count=effective_count,
        was_open=_status_flag(fields.get("wasOpen", "")),
        restored=_status_flag(fields.get("restored", "")),
        output_size_bytes=after.st_size,
        status=status,
        closed=_status_flag(fields.get("closed", "")),
        reopened_docs=reopened_docs,
    )
