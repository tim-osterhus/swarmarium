"""Private local files for the enrollment CLI."""

from __future__ import annotations

from contextlib import contextmanager
from functools import cache
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
from typing import Any, BinaryIO, Iterator

from .models import StrictJSONDecodeError, parse_strict_json_object


class EnrollmentFileError(Exception):
    """A local enrollment failure whose message is safe to print."""


def require_private(path: Path, *, directory: bool = False) -> None:
    try:
        info = path.lstat()
        expected_type = stat.S_ISDIR if directory else stat.S_ISREG
        if not expected_type(info.st_mode):
            raise EnrollmentFileError("Expected a regular enrollment file or directory")
        if os.name == "nt":
            if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise EnrollmentFileError("Enrollment files and directories must not be reparse points")
            private = _windows_private(path)
        else:
            private = info.st_uid == os.geteuid() and not (info.st_mode & 0o077)
    except FileNotFoundError:
        raise EnrollmentFileError("Enrollment file or directory does not exist") from None
    except OSError:
        raise EnrollmentFileError("Could not inspect enrollment file permissions") from None
    if not private:
        raise EnrollmentFileError("Enrollment files and directories require current-user-only access")


def make_private_directory(path: Path) -> None:
    try:
        if os.name == "nt":
            with _windows_security(directory=True) as attributes:
                if not _create_directory(os.fspath(path), _ct.byref(attributes)):
                    raise _ct.WinError(_ct.get_last_error())
        else:
            path.mkdir(mode=0o700)
    except FileExistsError:
        raise EnrollmentFileError("Enrollment directory already exists") from None
    except OSError:
        raise EnrollmentFileError("Could not create a private enrollment directory") from None


def open_new_private_file(path: Path) -> BinaryIO:
    try:
        if os.name == "nt":
            with _windows_security(directory=False) as attributes:
                handle = _create_file(
                    os.fspath(path), 0x40000000, 0, _ct.byref(attributes), 1, 0x80, None,
                )
                if handle == _wt.HANDLE(-1).value:
                    raise _ct.WinError(_ct.get_last_error())
            try:
                fd = _msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
            except OSError:
                _close_handle(handle)
                raise
        else:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        return os.fdopen(fd, "wb")
    except FileExistsError:
        raise EnrollmentFileError("Enrollment output file already exists") from None
    except OSError:
        raise EnrollmentFileError("Could not create a private enrollment file") from None


def json_bytes(payload: dict[str, Any]) -> bytes:
    return (json.dumps(payload, indent=2, ensure_ascii=True) + "\n").encode("ascii")


def read_private_json(path: Path) -> dict[str, Any]:
    require_private(path)
    try:
        with path.open("rb") as stream:
            raw = stream.read(16_385)
        if len(raw) <= 16_384:
            return parse_strict_json_object(raw.decode("utf-8"))
    except (OSError, UnicodeError, StrictJSONDecodeError):
        pass
    raise EnrollmentFileError("Could not read enrollment JSON")


def write_durable(stream: BinaryIO, data: bytes) -> None:
    try:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    except OSError:
        raise EnrollmentFileError("Could not write a private enrollment file") from None


def replace_private_file(path: Path, data: bytes) -> None:
    temp_path: Path | None = None
    try:
        # The caller has checked the parent. Windows creates the temp file with
        # the directory's inheritable ACL, and mkstemp uses 0600 on POSIX.
        fd, name = tempfile.mkstemp(dir=path.parent, prefix=".enrollment-")
        temp_path = Path(name)
        with os.fdopen(fd, "wb") as stream:
            require_private(temp_path)
            write_durable(stream, data)
        for left in range(9, -1, -1):
            try:
                os.replace(temp_path, path)
                break
            except PermissionError:
                # Windows refuses while a reader has the old file open for a moment.
                if os.name != "nt" or not left:
                    raise
                time.sleep(0.05)
    except OSError:
        raise EnrollmentFileError("Could not replace a private enrollment file") from None
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


@contextmanager
def locked_device_key(path: Path) -> Iterator[BinaryIO]:
    require_private(path)
    try:
        stream = path.open("r+b")
        try:
            if os.name == "nt":
                _msvcrt.locking(stream.fileno(), _msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            stream.close()
            raise
    except OSError:
        raise EnrollmentFileError("Could not lock the device credential for renewal") from None
    with stream:
        yield stream


if os.name == "nt":
    import ctypes as _ct
    from ctypes import wintypes as _wt
    import msvcrt as _msvcrt

    _kernel = _ct.WinDLL("kernel32", use_last_error=True)
    _advapi = _ct.WinDLL("advapi32", use_last_error=True)

    class _SecurityAttributes(_ct.Structure):
        _fields_ = [
            ("nLength", _wt.DWORD),
            ("lpSecurityDescriptor", _wt.LPVOID),
            ("bInheritHandle", _wt.BOOL),
        ]

    def _win_function(dll, name, result, *arguments):
        function = getattr(dll, name)
        function.restype = result
        function.argtypes = arguments
        return function

    _void_out = _ct.POINTER(_wt.LPVOID)
    _dword_out = _ct.POINTER(_wt.DWORD)
    _attributes_ptr = _ct.POINTER(_SecurityAttributes)
    _close_handle = _win_function(_kernel, "CloseHandle", _wt.BOOL, _wt.HANDLE)
    _local_free = _win_function(_kernel, "LocalFree", _wt.HLOCAL, _wt.HLOCAL)
    _create_directory = _win_function(
        _kernel, "CreateDirectoryW", _wt.BOOL, _wt.LPCWSTR, _attributes_ptr,
    )
    _create_file = _win_function(
        _kernel, "CreateFileW", _wt.HANDLE, _wt.LPCWSTR, _wt.DWORD, _wt.DWORD,
        _attributes_ptr, _wt.DWORD, _wt.DWORD, _wt.HANDLE,
    )
    _token_information = _win_function(
        _advapi, "GetTokenInformation", _wt.BOOL, _wt.HANDLE, _ct.c_int,
        _wt.LPVOID, _wt.DWORD, _dword_out,
    )
    _sid_to_string = _win_function(
        _advapi, "ConvertSidToStringSidW", _wt.BOOL, _wt.LPVOID, _void_out,
    )
    _from_sddl = _win_function(
        _advapi, "ConvertStringSecurityDescriptorToSecurityDescriptorW", _wt.BOOL,
        _wt.LPCWSTR, _wt.DWORD, _void_out, _dword_out,
    )
    _to_sddl = _win_function(
        _advapi, "ConvertSecurityDescriptorToStringSecurityDescriptorW", _wt.BOOL,
        _wt.LPVOID, _wt.DWORD, _wt.DWORD, _void_out, _dword_out,
    )
    _security_info = _win_function(
        _advapi, "GetNamedSecurityInfoW", _wt.DWORD, _wt.LPCWSTR, _ct.c_int, _wt.DWORD,
        _void_out, _void_out, _void_out, _void_out, _void_out,
    )

    @cache
    def _current_user_sid() -> str:
        # The process-token pseudo handle (-4) requires no CloseHandle. A
        # TOKEN_USER contains a SID pointer followed by account attributes.
        token_user = _ct.create_string_buffer(256)
        size = _wt.DWORD()
        if not _token_information(_wt.HANDLE(-4), 1, token_user, len(token_user), _ct.byref(size)):
            raise _ct.WinError(_ct.get_last_error())
        sid = _ct.cast(token_user, _void_out).contents
        return _sid_string(sid)

    def _sid_string(sid) -> str:
        text = _wt.LPVOID()
        if not _sid_to_string(sid, _ct.byref(text)):
            raise _ct.WinError(_ct.get_last_error())
        try:
            return _ct.wstring_at(text)
        finally:
            _local_free(text)

    @contextmanager
    def _windows_security(*, directory: bool) -> Iterator[_SecurityAttributes]:
        sid = _current_user_sid()
        inheritance = "OICI" if directory else ""
        sddl = f"O:{sid}D:P(A;{inheritance};FA;;;{sid})"
        descriptor = _wt.LPVOID()
        if not _from_sddl(sddl, 1, _ct.byref(descriptor), None):
            raise _ct.WinError(_ct.get_last_error())
        try:
            yield _SecurityAttributes(_ct.sizeof(_SecurityAttributes), descriptor, False)
        finally:
            _local_free(descriptor)

    def _windows_private(path: Path) -> bool:
        owner = _wt.LPVOID()
        descriptor = _wt.LPVOID()
        result = _security_info(
            os.fspath(path), 1, 5, _ct.byref(owner), None, None, None, _ct.byref(descriptor),
        )
        if result:
            raise _ct.WinError(result)
        try:
            sid = _current_user_sid()
            if _sid_string(owner) != sid:
                return False
            text = _wt.LPVOID()
            if not _to_sddl(descriptor, 1, 5, _ct.byref(text), None):
                raise _ct.WinError(_ct.get_last_error())
            try:
                acl = _ct.wstring_at(text)
            finally:
                _local_free(text)
            # SDDL can abbreviate built-in SIDs. Compare the ACE with the
            # owner spelling in the same descriptor. This allows inheritance.
            owner_label, _, acl = acl.removeprefix("O:").partition("D:")
            ace = rf"\(A;[A-Z]*;[^;]+;;;{re.escape(owner_label)}\)"
            return bool(owner_label and re.fullmatch(r"[A-Z]*(?:" + ace + r")+", acl))
        finally:
            _local_free(descriptor)
