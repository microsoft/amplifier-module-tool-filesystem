"""Native NTFS tests plus platform-independent policy identity regressions.

These are source-reader tests, not qualification of Foundation's private media
store or model delivery. RecordingMedia witnesses the unchanged stream contract.
"""

import asyncio
from contextlib import ExitStack
import ctypes as C
import io
import os
from pathlib import Path, PureWindowsPath
import shutil
import subprocess
import traceback
from types import SimpleNamespace

import pytest

from amplifier_module_tool_filesystem import _windows_read as win
from amplifier_module_tool_filesystem.read import ReadTool
from .test_read_images import RecordingMedia, coordinator


native = pytest.mark.skipif(os.name != "nt", reason="requires native Windows NTFS")


def info(index=1, *, volume=7, attributes=0):
    result = win.FILE_INFO()
    result.volume, result.index_low = volume, index
    result.attributes, result.links = attributes, 1
    return result


@pytest.mark.parametrize("denial", [False, True])
@pytest.mark.parametrize("alias", ["case", "short", "hardlink", "other-volume"])
def test_held_identity_authorization_is_not_windows_casefold(denial, alias):
    root = PureWindowsPath(r"C:\Allowed\Secret.png")
    target = {
        "case": PureWindowsPath(r"C:\allowed\SECRET.PNG"),
        "short": PureWindowsPath(r"C:\ALLOWED\SECRET~1.PNG"),
        "hardlink": PureWindowsPath(r"C:\elsewhere\copy.png"),
        "other-volume": root,
    }[alias]
    actual = info(volume=8 if alias == "other-volume" else 7)
    pins = [win._Pin(target, 123, actual, False)]
    roots = [win._Root(denial, root, root, [win._Pin(root, 456, info(), False)])]
    tool = SimpleNamespace(allowed_read_paths=None if denial else [str(root)])
    # Denials cover every physical alias. Allows need exact canonical spelling
    # AND volume/index identity. A lexical lookalike alone must never grant.
    assert win._authorized(tool, pins, roots) is False


def test_allow_ordinary_authorized_hardlink_and_deny_precedence():
    root = PureWindowsPath(r"C:\workspace")
    leaf = root / "picture.png"
    root_pin = win._Pin(root, 1, info(attributes=win.DIRECTORY), True)
    image_pin = win._Pin(leaf, 2, info(2), False)
    image_pin.info.links = 3  # Source hardlinks are not private media files.
    allow = win._Root(False, root, root, [root_pin])
    deny = win._Root(True, leaf, leaf, [image_pin])
    tool = SimpleNamespace(allowed_read_paths=[str(root)])
    assert win._authorized(tool, [root_pin, image_pin], [allow])
    assert not win._authorized(tool, [root_pin, image_pin], [allow, deny])
    assert not win._authorized(tool, [root_pin, image_pin], [deny, allow])


def test_native_information_layout_and_timestamp_precision():
    assert C.sizeof(win.FILE_INFO) == 52
    first, second = info(), info()
    assert win._version(first) == win._version(second)
    for field in ("size_high", "size_low", "links"):
        before = getattr(second, field)
        setattr(second, field, before + 1)
        assert win._version(first) != win._version(second)
        setattr(second, field, before)
    for field in ("creation", "write"):
        getattr(second, field).low = 1
        assert win._version(first) != win._version(second)
        getattr(second, field).low = 0


@pytest.fixture
def image(tmp_path):
    # Valid PNG generated without a runtime decoder dependency.
    import struct
    import zlib

    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    data = (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\0\x12\x34\x56")) + chunk(b"IEND", b""))
    path = tmp_path / "image.png"
    path.write_bytes(data)
    return path


@native
@pytest.mark.asyncio
@pytest.mark.parametrize("fmt,mime", [
    ("PNG", "image/png"), ("JPEG", "image/jpeg"), ("GIF", "image/gif"), ("WEBP", "image/webp"),
])
async def test_native_image_streams_and_real_decoder(tmp_path, fmt, mime):
    # Opt-in decoder evidence, like test_read_media_integration. The ordinary
    # stream/policy tests need no decoder; the runtime imports no image library.
    Image = pytest.importorskip("PIL.Image", reason="optional real-decoder qualification")

    output = io.BytesIO()
    Image.new("RGB", (3, 2), (12, 34, 56)).save(output, format=fmt)
    path = tmp_path / "source.bin"
    path.write_bytes(output.getvalue())
    media = RecordingMedia()
    ingest = media.ingest

    async def decode(value, **kwargs):
        stream = value["stream"]
        assert stream.seekable()
        assert os.fstat(stream.fileno()).st_size == len(output.getvalue())
        with Image.open(stream) as decoded:
            decoded.load()
            assert decoded.size == (3, 2)
            assert decoded.format == fmt
        stream.seek(0)
        return await ingest(value, **kwargs)

    media.ingest = decode
    reader = ReadTool({"allowed_read_paths": [str(tmp_path)]}, coordinator(media))
    with reader._open_authorized(path) as (source, secure):
        assert secure is True
        assert source.read() == output.getvalue()
    result = await reader.execute({"file_path": str(path)})
    assert result.success, result
    assert result.output["experimental.media.v1"]["refs"][0]["mime"] == mime
    assert media.observed == output.getvalue()
    assert media.source.closed
    path.unlink()  # Fails immediately if a leaf handle leaked.


@native
@pytest.mark.asyncio
@pytest.mark.parametrize("media,reason", [
    (None, "compatible session media handling is not installed"),
    (RecordingMedia(enabled=False), "session media delivery is not enabled"),
])
async def test_native_missing_media_is_not_unsupported_platform(image, media, reason):
    result = await ReadTool({}, coordinator(media)).execute({"file_path": str(image)})
    assert not result.success
    assert result.output["content"] == f"Image unavailable: {reason}; no pixels were sent."


@native
@pytest.mark.parametrize("leaf", [False, True])
def test_native_canonical_reparse_swap_never_admitted(tmp_path, image, monkeypatch, leaf):
    target = image if leaf else tmp_path / "public" / "image.png"
    if not leaf:
        target.parent.mkdir()
        target.write_bytes(image.read_bytes())
    secret = tmp_path / "private"
    secret.mkdir()
    (secret / "image.png").write_bytes(b"private")
    original = win._API.open
    swapped = False

    def race(api, path, **kwargs):
        nonlocal swapped
        trigger = target if leaf else target.parent
        if path == trigger and not swapped:
            if leaf:
                target.unlink()
                junction(target, secret)
            else:
                target.parent.rename(tmp_path / "previous")
                junction(target.parent, secret)
            assert trigger.lstat().st_file_attributes & win.REPARSE_POINT
            swapped = True
        return original(api, path, **kwargs)

    monkeypatch.setattr(win._API, "open", race)
    with pytest.raises(PermissionError, match="Reparse point"):
        with ReadTool({}, coordinator())._open_authorized(target):
            pytest.fail("canonical reparse point admitted")
    assert swapped


def junction(link, destination):
    result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(destination)],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


@native
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["case", "junction", "short", "hardlink"])
async def test_native_deny_aliases_override_allow(tmp_path, image, kind, record_property):
    private = tmp_path / "Private Pictures"
    private.mkdir()
    secret = private / "private.png"
    image.rename(secret)
    root = private
    if kind == "case":
        root = Path(str(private).swapcase())
    elif kind == "junction":
        root = tmp_path / "alias"
        junction(root, private)
    elif kind == "short":
        api = C.WinDLL("kernel32", use_last_error=True)
        api.GetShortPathNameW.argtypes = [C.c_wchar_p, C.c_wchar_p, win.DWORD]
        api.GetShortPathNameW.restype = win.DWORD
        buffer = C.create_unicode_buffer(32768)
        assert api.GetShortPathNameW(str(private), buffer, len(buffer))
        root = Path(buffer.value)
        # Some volumes disable 8.3 creation; still exercise the API-resolved
        # spelling and disclose that fact rather than inventing an alias.
        record_property("short_path", str(root))
        record_property("distinct_short_alias", str(root) != str(private))
    else:
        root = tmp_path / "denied-hardlink.png"
        root.hardlink_to(secret)
    media = RecordingMedia()
    reader = ReadTool({"allowed_read_paths": [str(tmp_path)],
                       "denied_read_paths": [str(root)]}, coordinator(media))
    # Exercise the handle-bound decision too, independently of execute's
    # preliminary pathname check.
    with pytest.raises(PermissionError):
        with reader._open_authorized(secret):
            pytest.fail("denied alias admitted")
    assert not (await reader.execute({"file_path": str(secret)})).success
    assert media.calls == []


@native
def test_native_ordinary_hardlink_and_resolved_junction_allowed(tmp_path, image):
    alias = tmp_path / "copy.png"
    alias.hardlink_to(image)
    directory = tmp_path / "junction"
    junction(directory, tmp_path)
    for path in (alias, directory / image.name):
        with ReadTool({"allowed_read_paths": [str(tmp_path)]}, coordinator())._open_authorized(path) as (source, secure):
            assert secure
            assert source.read() == image.read_bytes()
    directory.rmdir()


@native
@pytest.mark.parametrize("kind", ["directory", "NUL", "pipe", "globalroot", "volume"])
def test_native_nonregular_namespace_refusal(tmp_path, image, kind):
    target = {"directory": tmp_path, "NUL": Path("NUL"),
              "pipe": Path(r"\\.\pipe\amp-fs-nonexistent"),
              "globalroot": Path(r"\\?\GLOBALROOT\Device\HarddiskVolume1\image.png"),
              "volume": Path(r"\\?\Volume{00000000-0000-0000-0000-000000000000}\image.png")}[kind]
    with pytest.raises((OSError, ValueError)):
        with ReadTool({}, coordinator())._open_authorized(target):
            pytest.fail("nonregular object admitted")


@native
@pytest.mark.asyncio
async def test_native_existing_ads_refused(image):
    ads = Path(str(image) + ":hidden")
    payload = image.read_bytes()
    ads.write_bytes(payload)
    assert ads.exists() and ads.read_bytes() == payload  # Real NTFS ADS, not ENOENT.
    reader = ReadTool({}, coordinator(RecordingMedia()))
    with pytest.raises(ValueError, match="filesystem disk paths"):
        with reader._open_authorized(ads):
            pytest.fail("existing ADS admitted")
    result = await reader.execute({"file_path": str(ads)})
    assert not result.success and result.error["type"] == "ValueError"


@native
@pytest.mark.parametrize("prefix", [
    r"\\.\C:\Windows", r"\\?\GLOBALROOT\Device", r"\\?\PIPE\name",
    r"\\?\Volume{00000000-0000-0000-0000-000000000000}",
])
def test_native_device_prefix_rejected_before_open(prefix, monkeypatch):
    api = win._API()
    monkeypatch.setattr(api, "CreateFileW", lambda *a: pytest.fail("device reached CreateFileW"))
    with pytest.raises(ValueError, match="filesystem disk paths"):
        api.open(Path(prefix))


@native
@pytest.mark.asyncio
@pytest.mark.parametrize("extended", ["target", "policy", "long"])
async def test_native_extended_dos_and_long_paths(tmp_path, image, extended):
    policy = str(tmp_path)
    if extended == "long":
        directory = Path(win._native_path(tmp_path / ("a" * 120) / ("b" * 120)))
        directory.mkdir(parents=True)
        target = directory / "long-image.png"
        target.write_bytes(image.read_bytes())
        assert len(str(target)) > 260
    else:
        target = image
    request = win._native_path(target) if extended != "policy" else str(target)
    if extended == "policy":
        policy = win._native_path(tmp_path)
    media = RecordingMedia()
    result = await ReadTool({"allowed_read_paths": [policy]}, coordinator(media)).execute(
        {"file_path": request}
    )
    assert result.success, result
    assert media.observed == image.read_bytes()


@native
@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", [".", " "])
async def test_native_extended_literal_suffix_never_reads_ordinary_sibling(tmp_path, suffix):
    ordinary = tmp_path / "file.txt"
    ordinary.write_bytes(b"ordinary sibling")
    target = Path(win._native_path(ordinary) + suffix)
    # This must not silently resolve to the existing ordinary-name sibling.
    with pytest.raises(FileNotFoundError):
        win._resolve(target, strict=True)
    media = RecordingMedia()
    reader = ReadTool({"allowed_read_paths": [win._native_path(tmp_path)]}, coordinator(media))
    assert not (await reader.execute({"file_path": str(target)})).success
    assert media.calls == []

    # NTFS also supports an ACTUAL distinct file with the literal suffix.
    # Keep extended syntax for creation/removal; normal Win32 spelling trims it.
    target.write_bytes(b"literal suffix file")
    alias = Path(win._native_path(tmp_path / "alias") + suffix)
    try:
        resolved = win._resolve(target, strict=True)
        assert str(resolved).endswith("file.txt" + suffix)
        assert win._spelling(resolved) != win._spelling(win._resolve(ordinary, strict=True))
        api = win._API()
        handle = api.open(target, payload=True)
        try:
            assert win._spelling(api.final_path(handle)) == win._spelling(resolved)
        finally:
            api.close(handle)
        # Exercise native hardlink-name re-resolution with the same suffix.
        os.link(target, alias)
        reader = ReadTool({"allowed_read_paths": [win._native_path(tmp_path)],
                           "denied_read_paths": [str(ordinary)]}, coordinator())
        result = await reader.execute({"file_path": str(target)})
        assert result.success and result.output["content"] == "     1\tliteral suffix file", result
        # Neither sibling can borrow the other's file-specific allow or deny.
        reader = ReadTool({"allowed_read_paths": [str(ordinary)]}, coordinator())
        assert not (await reader.execute({"file_path": str(target)})).success
        reader = ReadTool({"denied_read_paths": [str(target)]}, coordinator())
        result = await reader.execute({"file_path": str(ordinary)})
        assert result.success and result.output["content"] == "     1\tordinary sibling", result
    finally:
        alias.unlink(missing_ok=True)
        target.unlink()


@native
def test_native_extended_unc_normalization():
    # A remote SMB share is not a test prerequisite. Exercise the exact same
    # path conversion used by native final_path/open/policy comparisons.
    ordinary = Path(r"\\server\share\folder\image.png")
    assert win._disk_path(r"\\?\UNC\server\share\folder\image.png") == ordinary
    assert win._native_path(ordinary) == r"\\?\UNC\server\share\folder\image.png"


@native
@pytest.mark.parametrize("value", [
    r"\\?\C:\folder\literal. ", r"\\?\UNC\server\share\folder\literal. ",
])
def test_native_extended_prefix_reaches_resolver_unchanged(value, monkeypatch):
    calls = []
    def resolve(path, *, strict):
        calls.append(str(path))
        assert strict
        return path
    monkeypatch.setattr(Path, "resolve", resolve)
    assert str(win._resolve(value, strict=True)).endswith("literal. ")
    assert calls == [value]


@native
@pytest.mark.asyncio
@pytest.mark.parametrize("denied_kind", ["directory", "junction", "case", "none"])
async def test_native_public_hardlink_cannot_escape_denied_directory(tmp_path, image, denied_kind):
    private = tmp_path / "private"
    private.mkdir()
    secret = private / "secret.png"
    image.rename(secret)
    public = tmp_path / "public.png"
    os.link(secret, public)
    denied = private
    if denied_kind == "junction":
        denied = tmp_path / "private-alias"
        junction(denied, private)
    elif denied_kind == "case":
        denied = Path(str(private).swapcase())
    elif denied_kind == "none":
        denied = tmp_path / "unrelated"
        denied.mkdir()
    media = RecordingMedia()
    reader = ReadTool({"allowed_read_paths": [str(tmp_path)],
                       "denied_read_paths": [str(denied)]}, coordinator(media))
    assert reader._is_allowed(public)  # The preliminary pathname check cannot see this.
    result = await reader.execute({"file_path": str(public)})
    assert result.success is (denied_kind == "none"), result
    if denied_kind == "none":
        assert media.observed == secret.read_bytes()
    else:
        assert media.calls == []
        assert str(private) not in str(result)  # Do not leak private policy paths.
    public.unlink()
    secret.unlink()


@native
@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["enumeration", "incomplete", "different-file", "unreadable"])
async def test_native_hardlink_enumeration_must_be_complete(tmp_path, image, monkeypatch, failure):
    os.link(image, tmp_path / "copy.png")
    denied = tmp_path / "unrelated"
    denied.mkdir()
    if failure == "enumeration":
        def unavailable(*args):
            raise PermissionError("Cannot verify all source hardlinks")
        monkeypatch.setattr(win._API, "hardlinks", unavailable)
    elif failure == "incomplete":
        monkeypatch.setattr(win._API, "hardlinks", lambda *a: [image])
    elif failure == "different-file":
        other = tmp_path / "other"
        other.write_bytes(b"decoy")
        monkeypatch.setattr(win._API, "hardlinks", lambda *a: [image, other])
    else:
        original = win._API.open
        def inaccessible(api, path, **kwargs):
            if path == denied:
                raise PermissionError("Cannot verify policy")
            return original(api, path, **kwargs)
        monkeypatch.setattr(win._API, "open", inaccessible)
    media = RecordingMedia()
    result = await ReadTool({"denied_read_paths": [str(denied)]}, coordinator(media)).execute(
        {"file_path": str(image)}
    )
    assert not result.success
    assert media.calls == []
    image.unlink()
    (tmp_path / "copy.png").unlink()


@native
@pytest.mark.asyncio
async def test_native_open_writer_refuses_image_but_text_log_remains_readable(tmp_path, image):
    api = win._API()
    kernel = C.WinDLL("kernel32", use_last_error=True)
    kernel.WriteFile.argtypes = [win.HANDLE, C.c_void_p, win.DWORD, C.POINTER(win.DWORD), C.c_void_p]
    kernel.WriteFile.restype = win.BOOL
    log = tmp_path / "active.log"
    log.write_text("active log\n")
    for path in (image, log):
        # Existing writable handle shares reads/writes but not delete, just like
        # a live editor/logger. No timestamps need change for this exclusion.
        writer = api.CreateFileW(win._native_path(path), 0x40000000, 3, None, 3, 0, None)
        assert writer != win.INVALID_HANDLE_VALUE, C.WinError(C.get_last_error())
        try:
            if path == log:
                written = win.DWORD()
                assert kernel.WriteFile(writer, b"updated log\n", 12, C.byref(written), None)
                assert written.value == 12  # Write while the logger stays open.
            media = RecordingMedia()
            result = await ReadTool({}, coordinator(media)).execute({"file_path": str(path)})
            if path == image:
                assert not result.success
                assert "image source is busy or unavailable" in result.output["content"]
                assert media.calls == []
            else:
                assert result.success and "updated log" in result.output["content"]
        finally:
            api.close(writer)
    # No leaked narrower handle after refusal; retry succeeds when writer exits.
    assert (await ReadTool({}, coordinator(RecordingMedia())).execute({"file_path": str(image)})).success


@native
@pytest.mark.asyncio
async def test_native_image_staging_blocks_new_writers_and_closes_handle(image, monkeypatch):
    media = RecordingMedia()
    ingest = media.ingest
    observed = False
    api = win._API()
    async def protected(value, **kwargs):
        nonlocal observed
        for path in (image, image.with_name("alias.png")):
            # Opening either name for writing must fail while ingest awaits.
            writer = api.CreateFileW(win._native_path(path), 0x40000000, 3, None, 3, 0, None)
            if writer != win.INVALID_HANDLE_VALUE:
                api.close(writer)
                pytest.fail("writer admitted during image staging")
            assert C.get_last_error() == 32  # ERROR_SHARING_VIOLATION
        observed = True
        return await ingest(value, **kwargs)
    os.link(image, image.with_name("alias.png"))
    media.ingest = protected
    # ReOpenFile is handle-relative; no payload pathname may be reopened.
    original = win._API.image_handle
    def reopen(api, handle):
        result = original(api, handle)
        monkeypatch.setattr(win._API, "open", lambda *a, **k: pytest.fail("late pathname open"))
        return result
    monkeypatch.setattr(win._API, "image_handle", reopen)
    result = await ReadTool({}, coordinator(media)).execute({"file_path": str(image)})
    assert result.success, result
    assert observed and media.observed == image.read_bytes()
    image.unlink()
    image.with_name("alias.png").unlink()


@native
def test_native_hardlink_siblings_pinned_and_growth_detected(tmp_path, image):
    alias = tmp_path / "copy.png"
    os.link(image, alias)
    denied = tmp_path / "private"
    denied.mkdir()
    reader = ReadTool({"denied_read_paths": [str(denied)]}, coordinator())
    with reader._open_authorized(image) as (source, _):
        with pytest.raises(OSError) as refusal:
            alias.unlink()
        assert refusal.value.winerror == 32
        before = reader._source_version(source)
        # Windows still permits adding names. Versioning must detect growth,
        # rather than assume that no-delete sharing locks the entire link set.
        os.link(image, denied / "new-link.png")
        assert before != reader._source_version(source)
    alias.unlink()


@native
@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["readiness", "ingest"])
async def test_native_hardlink_growth_cannot_skip_image_policy(tmp_path, image, phase):
    alias = tmp_path / "copy.png"
    os.link(image, alias)
    denied = tmp_path / "private"
    denied.mkdir()
    media = RecordingMedia()
    ingest, report = media.ingest, media.report
    if phase == "readiness":
        def add_link(*args, **kwargs):
            os.link(image, denied / "new-link.png")
            return report(*args, **kwargs)
        media.report = add_link
    else:
        async def add_during_ingest(*args, **kwargs):
            result = await ingest(*args, **kwargs)
            os.link(image, denied / "new-link.png")
            return result
        media.ingest = add_during_ingest
    host = coordinator(media)
    result = await ReadTool({"denied_read_paths": [str(denied)]}, host).execute(
        {"file_path": str(image)}
    )
    assert (denied / "new-link.png").exists()  # The mutation actually happened.
    assert not result.success
    assert "experimental.media.v1" not in result.output
    if phase == "readiness":
        assert media.calls == []
    else:
        assert "source changed" in result.output["content"]
    host.hooks.emit.assert_not_called()
    alias.unlink()


@native
def test_native_partial_enumeration_refuses_and_closes_find_handle(tmp_path, image, monkeypatch):
    os.link(image, tmp_path / "copy.png")
    api = win._API()
    closed = []
    original_close = api.FindClose
    def close(handle):
        closed.append(handle)
        return original_close(handle)
    def incomplete(*args):
        C.set_last_error(234)  # ERROR_MORE_DATA is NOT successful end-of-enumeration.
        return False
    monkeypatch.setattr(api, "FindClose", close)
    monkeypatch.setattr(api, "FindNextFileNameW", incomplete)
    with pytest.raises(PermissionError, match="Cannot verify all source hardlinks"):
        api.hardlinks(image)
    assert len(closed) == 1


@native
def test_native_policy_resolution_exception_does_not_disclose_private_path(tmp_path, image, monkeypatch):
    private = tmp_path / "unrequested-private-policy"
    original = Path.resolve
    def unavailable(path, *args, **kwargs):
        if path == private:
            raise OSError(5, "private OS error", str(private))
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, "resolve", unavailable)
    reader = ReadTool({"denied_read_paths": [str(private)]}, coordinator())
    with pytest.raises(PermissionError, match="Cannot verify Windows read path") as refusal:
        with reader._open_authorized(image):
            pytest.fail("unverifiable policy resolved")
    assert str(private) not in str(refusal.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [OSError, RuntimeError])
@pytest.mark.parametrize("policy", ["denied_read_paths", "allowed_read_paths"])
async def test_private_policy_resolution_failure_is_sanitized_everywhere(tmp_path, monkeypatch, error, policy):
    from amplifier_module_tool_filesystem import read as read_module

    private = tmp_path / "unrequested-private-policy"
    target = tmp_path / "image.png"
    original = Path.resolve
    observed = []
    def unavailable(path, *args, **kwargs):
        if path == private:
            observed.append(path)
            raise error(f"Symlink loop from '{private}'")
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, "resolve", unavailable)
    if os.name != "nt":
        # Exercise Windows error handling on POSIX without changing pathlib's
        # platform or requiring a Win32 API. Native tests retain real validation.
        monkeypatch.setattr(win, "_disk_path", lambda path: path)
        monkeypatch.setattr(read_module, "os", SimpleNamespace(name="nt"))
    media = RecordingMedia()
    reader = ReadTool({policy: [str(private)]}, coordinator(media))
    root = win._Root(policy == "denied_read_paths", private, private, False)
    with ExitStack() as stack:
        checks = [
            lambda: win._resolve(private),
            lambda: win._snapshot_policy(reader, None, stack),
            lambda: win._policy_unchanged(None, stack, [root]),
            lambda: reader._is_allowed(target),
        ]
        for check in checks:
            with pytest.raises(PermissionError) as refusal:
                check()
            assert refusal.value.__suppress_context__
            assert str(private) not in "".join(traceback.format_exception(refusal.value))
    result = await reader.execute({"file_path": str(target)})
    assert not result.success
    assert result.error["type"] == "PermissionError"
    assert str(private) not in str(result)
    assert len(observed) == 5  # Every resolution/ToolResult path was exercised.
    assert media.calls == []
    reader.coordinator.hooks.emit.assert_not_called()


@native
@pytest.mark.asyncio
async def test_native_private_junction_loop_fails_closed_without_disclosure(tmp_path, image):
    private, other = tmp_path / "unrequested-private-loop", tmp_path / "loop-peer"
    junction(private, other)
    junction(other, private)
    try:
        # Python <=3.12 raises RuntimeError; later versions may return the
        # unresolved name in non-strict mode. Strict resolution must fail.
        with pytest.raises((OSError, RuntimeError)):
            private.resolve(strict=True)
        reader = ReadTool({"denied_read_paths": [str(private)]}, coordinator(RecordingMedia()))
        result = await reader.execute({"file_path": str(image)})
        assert not result.success, result
        assert str(private) not in str(result)
        assert "unrequested-private-loop" not in str(result)
        assert reader.coordinator.get_capability("").calls == []
        try:
            # Newer pathlib can retain the unresolved loop in non-strict
            # mode. Its unknown identity must still disable media staging.
            with reader._open_authorized(image) as (_, secure):
                assert not secure
        except (OSError, ValueError) as refusal:
            assert str(private) not in "".join(traceback.format_exception(refusal))
    finally:
        private.rmdir()
        other.rmdir()


@native
@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["success", "open", "info", "final", "duplicate", "crt", "fdopen",
                                   "ingest", "cancel", "body", "pagination"])
async def test_native_cleanup_all_handles(tmp_path, image, monkeypatch, failure):
    original = win._API.open
    opened, active = [], set()
    original_close = win._API.close

    def track(api, path, **kwargs):
        if failure == "open" and path == image:
            raise OSError("injected open failure")
        handle = original(api, path, **kwargs)
        opened.append(handle)
        active.add(handle)
        return handle

    def close(api, handle):
        original_close(api, handle)
        active.discard(handle)  # A failed CRT transfer also closes its duplicate.

    monkeypatch.setattr(win._API, "open", track)
    monkeypatch.setattr(win._API, "close", close)
    for name, selected in (("info", "info"), ("final_path", "final"), ("duplicate", "duplicate")):
        if failure == selected:
            monkeypatch.setattr(win._API, name, lambda *a: (_ for _ in ()).throw(OSError("injected")))
    if failure == "fdopen":
        monkeypatch.setattr(os, "fdopen", lambda *a: (_ for _ in ()).throw(OSError("injected")))
    if failure == "crt":
        import msvcrt

        monkeypatch.setattr(msvcrt, "open_osfhandle", lambda *a: (_ for _ in ()).throw(OSError("injected")))
    refusal = asyncio.CancelledError() if failure == "cancel" else ValueError("injected") if failure == "ingest" else None
    media = RecordingMedia(refusal=refusal)
    reader = ReadTool({"allowed_read_paths": [str(tmp_path)]}, coordinator(media))
    if failure == "body":
        with pytest.raises(RuntimeError):
            with reader._open_authorized(image):
                raise RuntimeError("injected body failure")
    elif failure == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await reader.execute({"file_path": str(image)})
    else:
        result = await reader.execute({"file_path": str(image), **({"offset": 1} if failure == "pagination" else {})})
        assert result.success is (failure == "success"), result
    assert opened and not active
    # Includes CRT-owned duplicates, which deliberately bypass _API.close.
    image.unlink()
    shutil.rmtree(tmp_path)
    assert not tmp_path.exists()


@native
def test_native_denied_hardlink_swap_after_preliminary_authorization(tmp_path, image, monkeypatch):
    secret = tmp_path / "secret.png"
    secret.write_bytes(b"private")
    reader = ReadTool({"denied_read_paths": [str(secret)]}, coordinator())
    assert reader._is_allowed(image)
    original = win._API.open
    swapped = False

    def race(api, path, **kwargs):
        nonlocal swapped
        if path == image and kwargs.get("payload") and not swapped:
            swapped = True
            image.unlink()
            image.hardlink_to(secret)
        return original(api, path, **kwargs)

    monkeypatch.setattr(win._API, "open", race)
    with pytest.raises(PermissionError):
        with reader._open_authorized(image):
            pytest.fail("held denied identity must override the decoy pathname")
    assert swapped


@native
def test_native_unchanged_absent_policy_root_allows_media(image, tmp_path):
    reader = ReadTool({"denied_read_paths": [str(tmp_path / "missing" / "secret")]}, coordinator())
    with reader._open_authorized(image) as (source, secure):
        assert secure
        assert source.read() == image.read_bytes()


@native
def test_native_non_disk_type_refused_before_information_query(monkeypatch):
    api = win._API()
    monkeypatch.setattr(api, "GetFileType", lambda _: 3)  # FILE_TYPE_PIPE
    monkeypatch.setattr(api, "GetFileInformationByHandle", lambda *a: pytest.fail("must not query a pipe"))
    with pytest.raises(ValueError, match="disk"):
        api.info(123)


@native
@pytest.mark.asyncio
async def test_native_inaccessible_policy_root_disables_staging_not_text(tmp_path, image, monkeypatch):
    denied = tmp_path / "unsearchable"
    denied.mkdir()
    text = tmp_path / "text"
    text.write_text("readable")
    original = win._API.open

    def inaccessible(api, path, **kwargs):
        if path == denied:
            raise PermissionError("injected access denied")
        return original(api, path, **kwargs)

    monkeypatch.setattr(win._API, "open", inaccessible)
    media = RecordingMedia()
    reader = ReadTool({"denied_read_paths": [str(denied)]}, coordinator(media))
    assert (await reader.execute({"file_path": str(text)})).success
    with reader._open_authorized(image) as (_, secure):
        assert not secure
    result = await reader.execute({"file_path": str(image)})
    assert not result.success and "no pixels were sent" in result.output["content"]
    assert media.calls == []


@native
@pytest.mark.parametrize("change", ["absent", "policy-junction", "ancestor-final", "leaf-identity"])
def test_native_policy_and_binding_changes_fail_closed(tmp_path, image, monkeypatch, change):
    denied = tmp_path / "absent"
    policy_alias = tmp_path / "policy"
    junction(policy_alias, tmp_path)
    reader = ReadTool({"denied_read_paths": [str(denied)],
                       "allowed_read_paths": [str(policy_alias)]}, coordinator())
    original = win._API.open
    triggered = False
    final = win._API.final_path
    native_info = win._API.info

    def race(api, path, **kwargs):
        nonlocal triggered
        if path == image and kwargs.get("payload") and not triggered:
            triggered = True
            if change == "absent":
                denied.mkdir()
            elif change == "policy-junction":
                policy_alias.rmdir()
                other = tmp_path / "other"
                other.mkdir()
                junction(policy_alias, other)
            elif change == "ancestor-final":
                monkeypatch.setattr(win._API, "final_path", lambda a, h: tmp_path / "decoy" if final(a, h) == tmp_path else final(a, h))
            else:
                def wrong_identity(a, h):
                    result = native_info(a, h)
                    if final(a, h) == image:
                        result.index_low += 1
                    return result
                # Snapshot -> recheck disagrees, not an actual payload open.
                calls = 0
                def altered(a, h):
                    nonlocal calls
                    if final(a, h) == image:
                        calls += 1
                        if calls > 1:
                            return wrong_identity(a, h)
                    return native_info(a, h)
                monkeypatch.setattr(win._API, "info", altered)
        return original(api, path, **kwargs)

    monkeypatch.setattr(win._API, "open", race)
    with pytest.raises((OSError, ValueError)):
        with reader._open_authorized(image):
            pytest.fail("changed policy/binding admitted")
    assert triggered


@native
def test_native_directory_pins_prevent_rename_while_held(tmp_path, image):
    reader = ReadTool({}, coordinator())
    with reader._open_authorized(image):
        with pytest.raises(OSError):
            tmp_path.rename(tmp_path.with_name(tmp_path.name + "-renamed"))
        with pytest.raises(OSError):
            image.rename(tmp_path / "renamed.png")
    image.rename(tmp_path / "renamed.png")


@native
def test_native_case_sensitive_sibling_cannot_gain_allow(tmp_path):
    result = subprocess.run(["fsutil.exe", "file", "setCaseSensitiveInfo", str(tmp_path), "enable"],
                            capture_output=True, text=True)
    if result.returncode:
        pytest.skip("NTFS per-directory case sensitivity unavailable: " + result.stdout + result.stderr)
    try:
        upper, lower = tmp_path / "Allowed", tmp_path / "allowed"
        upper.mkdir()
        lower.mkdir()
        assert not upper.samefile(lower)
        (upper / "image").write_bytes(b"authorized")
        target = lower / "image"
        target.write_bytes(b"not-authorized")
        with pytest.raises(PermissionError):
            with ReadTool({"allowed_read_paths": [str(upper)]}, coordinator())._open_authorized(target):
                pytest.fail("casefold granted an unrelated object")
    finally:
        # Test-owned files only. Restore before pytest attempts ordinary cleanup.
        for name in ("Allowed", "allowed"):
            directory = tmp_path / name
            if directory.exists():
                shutil.rmtree(directory)
        subprocess.run(["fsutil.exe", "file", "setCaseSensitiveInfo", str(tmp_path), "disable"],
                       capture_output=True, check=True)