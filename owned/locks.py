"""flock on POSIX. On Windows, an equivalent for disposable tests of these modules only."""
import os
if os.name == 'posix':
    from fcntl import LOCK_EX, LOCK_NB, LOCK_SH, flock
else:
    import ctypes
    import msvcrt
    from ctypes import wintypes
    LOCK_SH, LOCK_EX, LOCK_NB = 1, 2, 4

    class _Overlapped(ctypes.Structure):
        _fields_ = [('Internal', ctypes.c_void_p), ('InternalHigh', ctypes.c_void_p),
                    ('Offset', wintypes.DWORD), ('OffsetHigh', wintypes.DWORD), ('hEvent', wintypes.HANDLE)]

    _lock = ctypes.WinDLL('kernel32', use_last_error=True).LockFileEx
    _lock.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                      ctypes.POINTER(_Overlapped)]
    _lock.restype = wintypes.BOOL

    def flock(file, mode):
        """Held until the file closes. One byte far past the end, so ordinary reads are not blocked."""
        flags = (2 if mode & LOCK_EX else 0) | (1 if mode & LOCK_NB else 0)
        where = _Overlapped(Offset=0, OffsetHigh=0x40000000)
        if not _lock(msvcrt.get_osfhandle(file.fileno()), flags, 0, 1, 0, ctypes.byref(where)):
            error = ctypes.get_last_error()
            raise BlockingIOError if error == 33 else ctypes.WinError(error)
