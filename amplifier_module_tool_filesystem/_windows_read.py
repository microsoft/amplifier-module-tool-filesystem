"""Handle-bound source reads on Windows; no private-store ACL assumptions.

Resolve permitted links once, pin the canonical chain without following reparse
points, then authorize the held objects. Names alone (including case-folded
WindowsPath comparisons) are never evidence of membership. No bytes are read
until every binding and policy snapshot has been checked.
"""

from contextlib import contextmanager, ExitStack
import ctypes as C
from dataclasses import dataclass
import os
from pathlib import Path
import re


DWORD, BOOL, HANDLE = C.c_uint32, C.c_int32, C.c_void_p
INVALID_HANDLE_VALUE = HANDLE(-1).value
DIRECTORY, REPARSE_POINT = 0x10, 0x400
FILE_TYPE_DISK = 1


class FILETIME(C.Structure):
    _fields_ = [("low", DWORD), ("high", DWORD)]


class FILE_INFO(C.Structure):
    _fields_ = [
        ("attributes", DWORD), ("creation", FILETIME), ("access", FILETIME),
        ("write", FILETIME), ("volume", DWORD), ("size_high", DWORD),
        ("size_low", DWORD), ("links", DWORD), ("index_high", DWORD),
        ("index_low", DWORD),
    ]


def _identity(info):
    return info.volume, info.index_high, info.index_low


def _version(info):
    return (info.size_high, info.size_low, info.write.high, info.write.low,
            info.creation.high, info.creation.low)


def _spelling(path):
    # Only the DOS drive letter has no case-sensitive interpretation. Every
    # other component is compared exactly, even on case-insensitive volumes.
    parts = list(path.parts)
    if parts and len(parts[0]) == 3 and parts[0][1:] == ":\\":
        parts[0] = parts[0][0].upper() + parts[0][1:]
    return tuple(parts)


def _within(target, root):
    parent, child = _spelling(root), _spelling(target)
    return child[:len(parent)] == parent


class _API:
    def __init__(self):
        if os.name != "nt":
            raise RuntimeError("Windows source reads require native Windows")
        kernel = C.WinDLL("kernel32", use_last_error=True)
        signatures = {
            "CreateFileW": (HANDLE, [C.c_wchar_p, DWORD, DWORD, C.c_void_p, DWORD, DWORD, HANDLE]),
            "CloseHandle": (BOOL, [HANDLE]),
            "GetFileType": (DWORD, [HANDLE]),
            "GetFileInformationByHandle": (BOOL, [HANDLE, C.POINTER(FILE_INFO)]),
            "GetFinalPathNameByHandleW": (DWORD, [HANDLE, C.c_wchar_p, DWORD, DWORD]),
            "DuplicateHandle": (BOOL, [HANDLE, HANDLE, HANDLE, C.POINTER(HANDLE), DWORD, BOOL, DWORD]),
        }
        for name, (result, arguments) in signatures.items():
            function = getattr(kernel, name)
            function.restype, function.argtypes = result, arguments
            setattr(self, name, function)

    @staticmethod
    def _ok(result):
        if not result:
            raise C.WinError(C.get_last_error())

    def open(self, path, *, payload=False, directory=False):
        # FILE_TRAVERSE, not FILE_LIST_DIRECTORY, permits search-only ancestors.
        # READ_ATTRIBUTES alone does NOT participate in Windows sharing checks.
        # Adding TRAVERSE makes directory pins deny delete/rename access.
        access = 0x80000000 if payload else 0x80 | (0x20 if directory else 0)
        handle = self.CreateFileW(
            str(path), access, 3, None, 3, 0x02000000 | 0x00200000, None,
        )  # SHARE_READ|WRITE, OPEN_EXISTING, BACKUP_SEMANTICS|OPEN_REPARSE_POINT
        if handle == INVALID_HANDLE_VALUE:
            raise C.WinError(C.get_last_error())
        return handle

    def close(self, handle):
        self._ok(self.CloseHandle(handle))

    def duplicate(self, handle):
        copied = HANDLE()
        process = HANDLE(-1)  # GetCurrentProcess pseudo handle
        self._ok(self.DuplicateHandle(process, handle, process, C.byref(copied), 0, False, 2))
        return copied.value

    def info(self, handle):
        if self.GetFileType(handle) != FILE_TYPE_DISK:
            raise ValueError("Only regular disk files and directories can be read")
        info = FILE_INFO()
        self._ok(self.GetFileInformationByHandle(handle, C.byref(info)))
        if info.attributes & REPARSE_POINT:
            raise PermissionError("Reparse point in canonical read path")
        if not info.links:
            raise PermissionError("Read object lost its path binding")
        return info

    def final_path(self, handle):
        buffer = C.create_unicode_buffer(32768)
        length = self.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 0)
        if not length or length >= len(buffer):
            raise OSError("Cannot verify final Windows read path")
        value = buffer.value
        if value.startswith("\\\\?\\UNC\\"):
            value = "\\\\" + value[8:]
        elif value.startswith("\\\\?\\"):
            value = value[4:]
        return Path(value)


@dataclass
class _Pin:
    path: Path
    handle: int
    info: FILE_INFO
    directory: bool


def _check(api, pin):
    actual = api.info(pin.handle)
    if (bool(actual.attributes & DIRECTORY) != pin.directory
            or _identity(actual) != _identity(pin.info)
            or _spelling(api.final_path(pin.handle)) != _spelling(pin.path)):
        raise PermissionError("Path changed during read authorization")
    return actual


def _pin_chain(api, stack, resolved, *, payload=False):
    # No device namespaces, pipes, volume handles or alternate data streams.
    drive = resolved.drive
    if (not resolved.is_absolute()
            or not (re.fullmatch(r"[A-Za-z]:", drive)
                    or drive.startswith("\\\\") and drive.split("\\")[2] not in {".", "?"})
            or any(":" in part for part in resolved.parts[1:])):
        raise ValueError("Only filesystem disk paths can be read")
    chain = [*reversed(resolved.parents), resolved]
    pins = []
    for index, item in enumerate(chain):
        ancestor = index < len(chain) - 1
        handle = api.open(item, directory=ancestor, payload=payload and not ancestor)
        stack.callback(api.close, handle)
        info = api.info(handle)
        directory = bool(info.attributes & DIRECTORY)
        if (ancestor and not directory) or (payload and not ancestor and directory):
            raise ValueError("Only regular files can be read")
        pin = _Pin(item, handle, info, directory)
        _check(api, pin)
        pins.append(pin)
    return pins


def _verify_chain(api, pins):
    for pin in pins:
        _check(api, pin)
        # Re-open for metadata only, never for payload. Compare against the
        # still-held identity: an ABA pathname decoy cannot satisfy this check.
        handle = api.open(pin.path, directory=pin.directory)
        try:
            if (_identity(api.info(handle)) != _identity(pin.info)
                    or _spelling(api.final_path(handle)) != _spelling(pin.path)):
                raise PermissionError("Path changed during read authorization")
        finally:
            api.close(handle)
    if _version(api.info(pins[-1].handle)) != _version(pins[-1].info):
        raise PermissionError("File changed during read authorization")


@dataclass
class _Root:
    denial: bool
    original: Path
    resolved: Path
    pins: list | None | bool


def _snapshot_policy(tool, api, stack):
    roots = []
    for denial, values in ((True, tool.denied_read_paths),
                           (False, tool.allowed_read_paths or [])):
        for value in values:
            original = Path(value).expanduser()
            if not original.is_absolute() and tool.working_dir:
                original = Path(tool.working_dir) / original
            resolved = original.resolve()
            try:
                pins = _pin_chain(api, stack, resolved)
            except FileNotFoundError:
                pins = None
            except PermissionError:
                # Unknown aliases cannot safely participate in media policy.
                # As on POSIX, unrelated inaccessible roots still permit text.
                pins = False
            roots.append(_Root(denial, original, resolved, pins))
    return roots


def _policy_unchanged(api, stack, roots):
    for root in roots:
        if _spelling(root.original.resolve()) != _spelling(root.resolved):
            raise PermissionError("Read policy root changed")
        if root.pins:
            _verify_chain(api, root.pins)
        else:
            try:
                _pin_chain(api, stack, root.resolved)
            except FileNotFoundError:
                if root.pins is None:
                    continue
            except PermissionError:
                if root.pins is False:
                    continue
            raise PermissionError("Read policy root changed")


def _authorized(tool, pins, roots):
    allowed = tool.allowed_read_paths is None
    target = pins[-1].path
    for root in roots:
        # Lexical membership alone must never grant access on Windows: pathlib
        # compares Windows paths case-insensitively even in case-sensitive dirs.
        matches = root.denial and _within(target, root.resolved)
        if root.pins:
            identity = _identity(root.pins[-1].info)
            for pin in pins:
                if _identity(pin.info) == identity and (
                    root.denial or _spelling(pin.path) == _spelling(root.resolved)
                ):
                    matches = True
        if matches:
            if root.denial:
                return False
            allowed = True
    return allowed


def source_version(source):
    """Use the native handle's size/FILETIMEs, not stat/fstat conversions."""
    import msvcrt

    return _version(_API().info(msvcrt.get_osfhandle(source.fileno())))


@contextmanager
def open_authorized(tool, path):
    api = _API()
    with ExitStack() as stack:
        roots = _snapshot_policy(tool, api, stack)
        resolved = path.resolve(strict=True)
        pins = _pin_chain(api, stack, resolved, payload=True)
        if not _authorized(tool, pins, roots):
            raise PermissionError("Access denied by read policy")
        _policy_unchanged(api, stack, roots)
        _verify_chain(api, pins)
        if _spelling(path.resolve(strict=True)) != _spelling(resolved):
            raise PermissionError("Path changed during read authorization")
        # Transfer only a duplicate to the CRT; the original leaf and the entire
        # ancestor/policy chains remain held until the consumer exits/cancels.
        import msvcrt

        with ExitStack() as leaf_stack:
            copied = api.duplicate(pins[-1].handle)
            leaf_stack.callback(api.close, copied)
            fd = msvcrt.open_osfhandle(copied, os.O_RDONLY | os.O_BINARY)
            leaf_stack.pop_all()  # CRT now owns the duplicate.
        try:
            source = os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise
        with source:
            yield source, all(root.pins is not False for root in roots)