"""Run one program once inside a Windows app container that holds no capabilities.

The child gets a new, unregistered container identity, no privileges, one
environment variable, three pipe ends and a job that allows a single process. It
is created suspended. Its real token is read back and checked before it may run
an instruction, so a container that was not applied is never used.

Nothing is registered, installed or granted: the identity is only a number and
goes away with the process. See docs/isolation.md.
"""

from __future__ import annotations

import ctypes as c
import msvcrt
import os
import subprocess
import threading
from ctypes import wintypes as w
from dataclasses import dataclass
from typing import Callable, Sequence

from .protocol import new_id

STOP_SECONDS = 10  # to confirm that a stopped process has gone


class NotRun(Exception):
    """Proof that the program never ran an instruction."""


class Unconfirmed(Exception):
    """It ran, and this machine could not confirm how it ended."""


@dataclass(frozen=True)
class Ended:
    """The process has gone. `output` is None if it wrote more than was allowed."""

    exit_code: int | None  # None: stopped because its time was up
    output: bytes | None


class _Startup(c.Structure):  # STARTUPINFOEXW
    _fields_ = [("cb", w.DWORD), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR),
                ("title", w.LPWSTR), ("sizes", w.DWORD * 7), ("flags", w.DWORD),
                ("show", w.WORD), ("reserved_size", w.WORD), ("reserved_data", c.c_void_p),
                ("stdin", w.HANDLE), ("stdout", w.HANDLE), ("stderr", w.HANDLE),
                ("attributes", c.c_void_p)]


class _Process(c.Structure):  # PROCESS_INFORMATION
    _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]


class _JobLimits(c.Structure):  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
    _fields_ = [("process_time", c.c_int64), ("job_time", c.c_int64), ("flags", w.DWORD),
                ("min_working_set", c.c_size_t), ("max_working_set", c.c_size_t),
                ("active_processes", w.DWORD), ("affinity", c.c_size_t), ("priority", w.DWORD),
                ("scheduling", w.DWORD), ("io", c.c_uint64 * 6),
                ("process_memory", c.c_size_t), ("job_memory", c.c_size_t),
                ("peak_process", c.c_size_t), ("peak_job", c.c_size_t)]


class _ObjectAttributes(c.Structure):
    _fields_ = [("length", w.ULONG), ("root", w.HANDLE), ("name", c.c_void_p),
                ("attributes", w.ULONG), ("security", c.c_void_p), ("quality", c.c_void_p)]


_kernel = c.WinDLL("kernel32", use_last_error=True)
_advapi = c.WinDLL("advapi32", use_last_error=True)
_userenv = c.WinDLL("userenv")
_nt = c.WinDLL("ntdll")


def _bind(library: c.WinDLL, name: str, result: type, *arguments: type) -> Callable:
    function = getattr(library, name)
    function.restype, function.argtypes = result, arguments
    return function


_P = c.c_void_p
_current_process = _bind(_kernel, "GetCurrentProcess", w.HANDLE)
_close = _bind(_kernel, "CloseHandle", w.BOOL, w.HANDLE)
_create_job = _bind(_kernel, "CreateJobObjectW", w.HANDLE, _P, w.LPCWSTR)
_set_job = _bind(_kernel, "SetInformationJobObject", w.BOOL, w.HANDLE, c.c_int, _P, w.DWORD)
_in_job = _bind(_kernel, "IsProcessInJob", w.BOOL, w.HANDLE, w.HANDLE, c.POINTER(w.BOOL))
_end_job = _bind(_kernel, "TerminateJobObject", w.BOOL, w.HANDLE, w.UINT)
_resume = _bind(_kernel, "ResumeThread", w.DWORD, w.HANDLE)
_wait = _bind(_kernel, "WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
_exit_code = _bind(_kernel, "GetExitCodeProcess", w.BOOL, w.HANDLE, c.POINTER(w.DWORD))
_begin_attributes = _bind(_kernel, "InitializeProcThreadAttributeList", w.BOOL, _P, w.DWORD,
                          w.DWORD, c.POINTER(c.c_size_t))
_set_attribute = _bind(_kernel, "UpdateProcThreadAttribute", w.BOOL, _P, w.DWORD, c.c_size_t,
                       _P, c.c_size_t, _P, _P)
_end_attributes = _bind(_kernel, "DeleteProcThreadAttributeList", None, _P)
_open_token = _bind(_advapi, "OpenProcessToken", w.BOOL, w.HANDLE, w.DWORD, c.POINTER(w.HANDLE))
_restrict = _bind(_advapi, "CreateRestrictedToken", w.BOOL, w.HANDLE, w.DWORD, w.DWORD, _P,
                  w.DWORD, _P, w.DWORD, _P, c.POINTER(w.HANDLE))
_token_information = _bind(_advapi, "GetTokenInformation", w.BOOL, w.HANDLE, c.c_int, _P,
                           w.DWORD, c.POINTER(w.DWORD))
_equal_sid = _bind(_advapi, "EqualSid", w.BOOL, _P, _P)
_free_sid = _bind(_advapi, "FreeSid", _P, _P)
_create_process = _bind(_advapi, "CreateProcessAsUserW", w.BOOL, w.HANDLE, w.LPCWSTR, w.LPWSTR,
                        _P, _P, w.BOOL, w.DWORD, _P, w.LPCWSTR, _P, _P)
_container_sid = _bind(_userenv, "DeriveAppContainerSidFromAppContainerName", w.LONG,
                       w.LPCWSTR, c.POINTER(_P))
# The one call here that Microsoft does not document. The documented route needs the
# container registered in the owner's profile. `_verify` checks what it produced.
_low_box = _bind(_nt, "NtCreateLowBoxToken", w.LONG, c.POINTER(w.HANDLE), w.HANDLE, w.DWORD,
                 _P, _P, w.ULONG, _P, w.ULONG, _P)

_TOKEN_ALL, _TOKEN_QUERY = 0xF01FF, 0x0008
_DISABLE_MAX_PRIVILEGE = 0x1
_JOB_LIMITS = 0x2000 | 0x0400 | 0x0200 | 0x0008  # kill on close, no fault dialog, memory, processes
_JOB_UI_ALL = 0xFF  # clipboard, desktops, global atoms, others' windows, settings, sign-out
_HANDLE_LIST, _JOB_LIST = 0x20002, 0x2000D
_FLAGS = 0x4 | 0x400 | 0x80000 | 0x08000000  # suspended, Unicode, extended startup, no window
_APP_CONTAINER, _CAPABILITIES, _APP_CONTAINER_SID = 29, 30, 31


def _need(ok: object, step: str) -> None:
    if not ok:
        raise NotRun(f"{step}: {c.get_last_error()}")


def run(command: Sequence[str], packet: bytes, *, seconds: float, memory: int,
        max_output: int) -> Ended:
    """Give `packet` to a new process on standard input and wait for it to end."""
    handles: list[int] = []  # Windows handles to close, whatever happens
    ends: list[int] = []  # Python pipe ends still ours to close
    sid = _P()
    attributes = None
    process = _Process()
    resumed = False

    def token(create: Callable, *arguments: object) -> w.HANDLE:
        made = w.HANDLE()
        _need(create(*arguments, c.byref(made)), create.__name__)
        handles.append(made.value)
        return made

    try:
        # Who it is: this user with no privileges, inside a container made for this run.
        _need(_container_sid(f"swarm.isolated.{new_id()}", c.byref(sid)) == 0, "container id")
        own = token(_open_token, _current_process(), _TOKEN_ALL)
        plain = token(_restrict, own, _DISABLE_MAX_PRIVILEGE, 0, None, 0, None, 0, None)
        boxed, shape = w.HANDLE(), _ObjectAttributes(c.sizeof(_ObjectAttributes))
        _need(_low_box(c.byref(boxed), plain, _TOKEN_ALL, c.byref(shape), sid, 0, None, 0, None)
              == 0, "container token")
        handles.append(boxed.value)

        # What it may use
        job = _create_job(None, None)
        _need(job, "job")
        handles.append(job)
        limits = _JobLimits(flags=_JOB_LIMITS, active_processes=1, job_memory=memory)
        ui = w.DWORD(_JOB_UI_ALL)
        _need(_set_job(job, 9, c.byref(limits), c.sizeof(limits)), "job limits")
        _need(_set_job(job, 4, c.byref(ui), c.sizeof(ui)), "job interface limits")

        # What it is handed. Standard error goes nowhere.
        child_in, our_out = os.pipe()
        ends += [child_in, our_out]
        our_in, child_out = os.pipe()
        ends += [our_in, child_out]
        nowhere = os.open("NUL", os.O_WRONLY)
        ends.append(nowhere)
        given = [msvcrt.get_osfhandle(end) for end in (child_in, child_out, nowhere)]
        for handle in given:
            os.set_handle_inheritable(handle, True)

        size = c.c_size_t()
        _begin_attributes(None, 2, 0, c.byref(size))
        block = c.create_string_buffer(size.value)
        _need(_begin_attributes(block, 2, 0, c.byref(size)), "attributes")
        attributes = block
        values = ((_HANDLE_LIST, (w.HANDLE * 3)(*given)), (_JOB_LIST, (w.HANDLE * 1)(job)))
        for kind, value in values:
            _need(_set_attribute(block, 0, kind, c.byref(value), c.sizeof(value), None, None),
                  "attribute")
        startup = _Startup(cb=c.sizeof(_Startup), flags=0x100, stdin=given[0], stdout=given[1],
                           stderr=given[2], attributes=c.addressof(block))
        root = os.environ["SystemRoot"]
        _need(_create_process(
            boxed, command[0], c.create_unicode_buffer(subprocess.list2cmdline(command)), None,
            None, True, _FLAGS, c.create_unicode_buffer(f"SystemRoot={root}\0"), root,
            c.byref(startup), c.byref(process)), "create process")
        handles += [process.process, process.thread]
        for end in (child_in, child_out, nowhere):
            os.close(end)
            ends.remove(end)

        _verify(process.process, job, sid)
        _need(_resume(process.thread) == 1, "resume")
        resumed = True
        ends.clear()  # `_converse` owns both now
        return _converse(process.process, job, our_out, our_in, packet, seconds, max_output)
    except OSError as exc:
        raise (Unconfirmed if resumed else NotRun)(type(exc).__name__) from exc
    finally:
        # Closing the job ends a process that is still in it, resumed or not.
        for handle in handles:
            _close(handle)
        for end in ends:
            os.close(end)
        if attributes is not None:
            _end_attributes(attributes)
        if sid:
            _free_sid(sid)


def _verify(process: int, job: int, sid: c.c_void_p) -> None:
    """Read the suspended child's own token. What was asked for is not evidence."""
    inside, token = w.BOOL(), w.HANDLE()
    _need(_in_job(process, job, c.byref(inside)) and inside.value, "verify job")
    _need(_open_token(process, _TOKEN_QUERY, c.byref(token)), "verify token")
    try:
        def read(what: int) -> c.Array:
            answer, size = c.create_string_buffer(1024), w.DWORD()
            _need(_token_information(token, what, answer, len(answer), c.byref(size)), "verify")
            return answer

        _need(w.DWORD.from_buffer(read(_APP_CONTAINER)).value == 1, "verify container")
        _need(w.DWORD.from_buffer(read(_CAPABILITIES)).value == 0, "verify capabilities")
        found = read(_APP_CONTAINER_SID)
        _need(_equal_sid(_P.from_buffer(found), sid), "verify container id")
    finally:
        _close(token)


def _converse(process: int, job: int, our_out: int, our_in: int, packet: bytes, seconds: float,
              max_output: int) -> Ended:
    received: list[bytes] = []

    def send() -> None:
        try:
            with open(our_out, "wb") as pipe:
                pipe.write(packet)
        except OSError:
            pass  # it stopped reading; how it ended says the rest

    def receive() -> None:
        with open(our_in, "rb") as pipe:  # closing early makes its next write fail
            received.append(pipe.read(max_output + 1))

    threads = [threading.Thread(target=task, daemon=True) for task in (send, receive)]
    for thread in threads:
        thread.start()
    late = _wait(process, int(seconds * 1000)) != 0
    if late:
        _end_job(job, 1)
    if _wait(process, STOP_SECONDS * 1000) != 0:
        raise Unconfirmed("the process could not be stopped")
    for thread in threads:
        thread.join(STOP_SECONDS)
    code = w.DWORD()
    if not received or not _exit_code(process, c.byref(code)):
        raise Unconfirmed("the output or exit code could not be read")
    output = received[0] if len(received[0]) <= max_output else None
    return Ended(None if late else code.value, output)
