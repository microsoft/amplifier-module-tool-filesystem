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
            info.creation.high, info.creation.low, info.links)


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


def _filesystem_path(path):
    """Normalize comparison spelling only, never before OS resolution."""
    value = str(path)
    if value.startswith("\\\\?\\"):
        tail = value[4:]
        if re.match(r"^[A-Za-z]:\\", tail):
            value = tail
        elif tail[:4].upper() == "UNC\\":
            value = "\\\\" + tail[4:]
        else:
            raise ValueError("Only filesystem disk paths can be read")
    if value.startswith("\\\\.\\"):
        raise ValueError("Only filesystem disk paths can be read")
    return Path(value)


def _disk_path(path):
    path = _filesystem_path(path)
    drive = path.drive
    if (not path.is_absolute()
            or not (re.fullmatch(r"[A-Za-z]:", drive)
                    or re.fullmatch(r"\\\\[^\\:.?][^\\:]*\\[^\\:]+", drive))
            or any(":" in part for part in path.parts[1:])):
        raise ValueError("Only filesystem disk paths can be read")
    return path


def _native_path(path):
    value = str(_disk_path(path))
    return "\\\\?\\UNC\\" + value[2:] if value.startswith("\\\\") else "\\\\?\\" + value


def _resolve(path, *, strict=False):
    try:
        original = Path(path)
        _disk_path(original.absolute())  # Validate namespaces/ADS before resolution.
        # Keep extended DOS/UNC semantics for long paths and literal trailing
        # dots/spaces. Strip the prefix only from the resolved comparison name;
        # all handle opens restore it with _native_path(), preserving components.
        return _disk_path(original.resolve(strict=strict))
    except (OSError, RuntimeError) as exc:
        # Policy paths are private. execute() serializes the exception message.
        if isinstance(exc, FileNotFoundError):
            raise FileNotFoundError("Windows read path is unavailable") from None
        raise PermissionError("Cannot verify Windows read path") from None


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
            "ReOpenFile": (HANDLE, [HANDLE, DWORD, DWORD, DWORD]),
            "GetVolumePathNameW": (BOOL, [C.c_wchar_p, C.c_wchar_p, DWORD]),
            "FindFirstFileNameW": (HANDLE, [C.c_wchar_p, DWORD, C.POINTER(DWORD), C.c_wchar_p]),
            "FindNextFileNameW": (BOOL, [HANDLE, C.POINTER(DWORD), C.c_wchar_p]),
            "FindClose": (BOOL, [HANDLE]),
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
            _native_path(path), access, 3, None, 3, 0x02000000 | 0x00200000, None,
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

    def image_handle(self, handle):
        # Handle-relative, NOT another pathname open. Reject existing writers
        # and prevent new writers/deleters for the entire decode/staging await.
        copied = self.ReOpenFile(handle, 0x80000000, 1, 0x00200000)
        if copied == INVALID_HANDLE_VALUE:
            raise PermissionError("Image source is busy or unavailable")
        return copied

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
        return _disk_path(buffer.value)

    def hardlinks(self, path):
        """Return the complete volume-relative link set, or refuse."""
        volume = C.create_unicode_buffer(32768)
        self._ok(self.GetVolumePathNameW(_native_path(path), volume, len(volume)))
        root = _disk_path(volume.value)
        buffer = C.create_unicode_buffer(32768)
        length = DWORD(len(buffer))
        handle = self.FindFirstFileNameW(_native_path(path), 0, C.byref(length), buffer)
        if handle == INVALID_HANDLE_VALUE:
            raise PermissionError("Cannot verify all source hardlinks")
        try:
            result = []
            while True:
                name = buffer.value
                if not name.startswith("\\") or name.startswith("\\\\"):
                    raise PermissionError("Cannot verify all source hardlinks")
                link = _disk_path(root / name[1:])
                if not _within(link, root):
                    raise PermissionError("Cannot verify all source hardlinks")
                result.append(link)
                length.value = len(buffer)
                if not self.FindNextFileNameW(handle, C.byref(length), buffer):
                    if C.get_last_error() == 38:  # ERROR_HANDLE_EOF, not truncation
                        return result
                    raise PermissionError("Cannot verify all source hardlinks")
        finally:
            self._ok(self.FindClose(handle))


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
    resolved = _disk_path(resolved)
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
            resolved = _resolve(original)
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
        if _spelling(_resolve(root.original)) != _spelling(root.resolved):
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


def _matches(pins, root):
    target = pins[-1].path
    # Lexical membership alone must never grant access on Windows: pathlib
    # compares Windows paths case-insensitively even in case-sensitive dirs.
    if root.denial and _within(target, root.resolved):
        return True
    if root.pins:
        identity = _identity(root.pins[-1].info)
        return any(_identity(pin.info) == identity and (
            root.denial or _spelling(pin.path) == _spelling(root.resolved)
        ) for pin in pins)
    return False


def _authorized(tool, pins, roots):
    allowed = tool.allowed_read_paths is None
    for root in roots:
        if _matches(pins, root):
            if root.denial:
                return False
            allowed = True
    return allowed


def _check_hardlinks(api, stack, pins, roots):
    leaf = pins[-1]
    denials = [root for root in roots if root.denial]
    if not denials or leaf.info.links <= 1:
        return
    if any(root.pins is False for root in denials):
        raise PermissionError("Cannot verify all source hardlinks")
    # Pin every sibling's canonical ancestors, not just the leaf identity:
    # a public hardlink must not disguise membership in a denied directory.
    links = api.hardlinks(leaf.path)
    if len({_spelling(link) for link in links}) != leaf.info.links:
        raise PermissionError("Source hardlink set changed")
    for link in links:
        # READ_ATTRIBUTES does not participate in sharing checks. Each sibling
        # needs a read-access pin of its OWN name to prevent unlink/rename of
        # that link while checking the rest (Windows sharing is name-specific).
        siblings = _pin_chain(api, stack, _resolve(_native_path(link), strict=True), payload=True)
        if (_identity(siblings[-1].info) != _identity(leaf.info)
                or any(_matches(siblings, root) for root in denials)):
            raise PermissionError("Access denied by read policy")
        _verify_chain(api, siblings)
    if api.info(leaf.handle).links != leaf.info.links:
        raise PermissionError("Source hardlink set changed")


def source_version(source):
    """Track native size/FILETIMEs/link count, not stat/fstat conversions."""
    import msvcrt

    return _version(_API().info(msvcrt.get_osfhandle(source.fileno())))


@contextmanager
def image_source(source):
    """Acquire a no-write-sharing stream from the already authorized handle."""
    import msvcrt

    api = _API()
    original = msvcrt.get_osfhandle(source.fileno())
    expected = api.info(original)
    if _version(expected) != source._windows_authorized_version:
        raise PermissionError("Image source changed after authorization")
    with ExitStack() as stack:
        handle = api.image_handle(original)
        stack.callback(api.close, handle)
        actual = api.info(handle)
        if _identity(actual) != _identity(expected) or _version(actual) != _version(expected):
            raise PermissionError("Image source changed before staging")
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        stack.pop_all()  # CRT owns the no-write-sharing handle.
    try:
        stream = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    with stream:
        yield stream


@contextmanager
def open_authorized(tool, path):
    api = _API()
    with ExitStack() as stack:
        roots = _snapshot_policy(tool, api, stack)
        resolved = _resolve(path, strict=True)
        pins = _pin_chain(api, stack, resolved, payload=True)
        if not _authorized(tool, pins, roots):
            raise PermissionError("Access denied by read policy")
        _check_hardlinks(api, stack, pins, roots)
        _policy_unchanged(api, stack, roots)
        _verify_chain(api, pins)
        if _spelling(_resolve(path, strict=True)) != _spelling(resolved):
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
            source._windows_authorized_version = _version(pins[-1].info)
            yield source, all(root.pins is not False for root in roots)
