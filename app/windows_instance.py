"""Prevent concurrent normal Windows runners from recovering the same lectures."""

from contextlib import contextmanager
import hashlib
import os


@contextmanager
def windows_instance(data_root):
    """Hold a kernel mutex across sessions; Windows releases it on process exit."""
    if os.name != "nt":
        yield True
        return

    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.ReleaseMutex.argtypes = (wintypes.HANDLE,)
    kernel.ReleaseMutex.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    # Hash the resolved, case-normalized path; never put private paths in names.
    key = os.path.normcase(str(data_root.resolve())).encode("utf-8")
    name = "Global\\Recora-" + hashlib.sha256(key).hexdigest()
    handle = kernel.CreateMutexW(None, True, name)
    if not handle:
        raise OSError("Cannot acquire Recora instance guard.")
    acquired = ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS
    try:
        yield acquired
    finally:
        if acquired:
            kernel.ReleaseMutex(handle)
        kernel.CloseHandle(handle)
