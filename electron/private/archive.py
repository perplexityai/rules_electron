"""Reproducible app archives from validated file and ZIP inventories."""

import bz2
import gzip
import json
import lzma
import os
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import zipfile
import zlib
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

from electron.private.files import read_directories


@dataclass
class Entry:
    kind: str
    mode: int
    size: int = 0
    source: object = None
    target: str = ""
    archive_path: Path | None = None


def relative(name):
    path = PurePosixPath(name)
    if (
        not path.parts
        or path.is_absolute()
        or str(path) != name
        or ".." in path.parts
        or "\\" in name
        or ":" in name
        or "\0" in name
    ):
        raise ValueError(f"Invalid archive path: {name!r}")
    return name


def validate(entries, platform):
    for name in list(entries):
        relative(name)
        for parent in PurePosixPath(name).parents:
            if str(parent) == ".":
                continue
            entries.setdefault(str(parent), Entry("directory", 0o755))
    if platform in ("windows", "macos") and len(
        {name.casefold() for name in entries}
    ) != len(entries):
        raise ValueError("Case-insensitive archive path collision")
    for name, entry in entries.items():
        if any(
            entries[str(p)].kind != "directory"
            for p in PurePosixPath(name).parents
            if str(p) != "."
        ):
            raise ValueError(f"Archive file/directory collision: {name}")
        if entry.kind != "symlink":
            continue
        resolve(entries, name)


def resolve(entries, name):
    pending = list(PurePosixPath(relative(name)).parts)
    resolved: Any = []
    expansions = 0
    while pending:
        component = pending.pop(0)
        if component in ("", "."):
            continue
        if component == "..":
            if not resolved:
                raise ValueError(f"Escaping archive symlink: {name}")
            resolved.pop()
            continue
        node = entries.get("/".join(resolved + [component]))
        if node is None:
            raise ValueError(f"Dangling archive symlink: {name}")
        if node.kind == "symlink":
            expansions += 1
            if expansions > 40:
                raise ValueError(f"Cyclic archive symlink: {name}")
            target = node.target
            if (
                not target
                or PurePosixPath(target).is_absolute()
                or any(c in target for c in ("\\", ":", "\0"))
            ):
                raise ValueError(f"Invalid archive symlink: {name}")
            pending = target.split("/") + pending
        else:
            if pending and node.kind != "directory":
                raise ValueError(f"Archive symlink traverses a file: {name}")
            resolved.append(component)
    return "/".join(resolved)


@contextmanager
def inventory(source, platform, declared_tree=False):
    entries = {}
    if source.is_dir():
        for directory, directories, files in os.walk(source, followlinks=False):
            for name in sorted(directories + files):
                path = Path(directory) / name
                mode = path.lstat().st_mode
                key = path.relative_to(source).as_posix()
                if stat.S_ISLNK(mode):
                    target = os.readlink(path)
                    if declared_tree and os.path.isabs(target) and path.is_file():
                        # Local Bazel sandboxes project declared tree leaves as absolute file links.
                        metadata = path.stat()
                        entries[key] = Entry(
                            "file",
                            0o755 if metadata.st_mode & 0o111 else 0o644,
                            metadata.st_size,
                            path,
                        )
                    else:
                        entries[key] = Entry("symlink", 0o777, target=target)
                elif stat.S_ISDIR(mode):
                    entries[key] = Entry("directory", 0o755)
                elif stat.S_ISREG(mode):
                    entries[key] = Entry(
                        "file",
                        0o755 if mode & 0o111 else 0o644,
                        path.stat().st_size,
                        path,
                    )
                else:
                    raise ValueError(f"Unsupported archive file type: {key}")
        validate(entries, platform)
        yield entries, lambda entry: entry.source.open("rb")
    else:
        if platform not in ("macos", "linux"):
            raise ValueError("Only Linux and macOS app inputs may be ZIPs")
        with ZipFile(source) as archive:
            stripped = [
                info.filename[:-1] if info.is_dir() else info.filename
                for info in archive.infolist()
            ]
            for name in stripped:
                relative(name)
            root_names = {name.split("/", 1)[0] for name in stripped}
            linux_root = (
                next(iter(root_names))
                if platform == "linux"
                and len(root_names) == 1
                and all(
                    "/" in name or info.is_dir()
                    for name, info in zip(stripped, archive.infolist())
                )
                else None
            )
            roots = set()
            names = set()
            for info in archive.infolist():
                name = relative(info.filename[:-1] if info.is_dir() else info.filename)
                if name in names:
                    raise ValueError(f"Duplicate archive path: {name}")
                names.add(name)
                parts = name.split("/", 1)
                roots.add(parts[0])
                if platform == "macos" and not parts[0].endswith(".app"):
                    raise ValueError("Expected one macOS app bundle")
                mode = info.external_attr >> 16
                kind = stat.S_IFMT(mode)
                strip_root = platform == "macos" or linux_root is not None
                if strip_root and len(parts) == 1:
                    if not info.is_dir():
                        raise ValueError("App bundle root must be a directory")
                    continue
                key = parts[1] if strip_root else name
                if info.is_dir() and kind in (0, stat.S_IFDIR):
                    entries[key] = Entry("directory", 0o755)
                elif stat.S_ISLNK(mode):
                    if info.file_size > 65536:
                        raise ValueError("Archive symlink target too large")
                    entries[key] = Entry(
                        "symlink", 0o777, target=archive.read(info).decode("utf-8")
                    )
                elif kind in (0, stat.S_IFREG) and not info.is_dir():
                    entries[key] = Entry(
                        "file",
                        0o755 if mode & 0o111 else 0o644,
                        info.file_size,
                        info,
                        archive_path=source,
                    )
                else:
                    raise ValueError(f"Unsupported archive file type: {name}")
            if platform == "macos" and len(roots) != 1:
                raise ValueError("Expected one macOS app bundle")
            validate(entries, platform)
            yield entries, lambda entry: archive.open(entry.source)


SEVENZIP_THREADS = "8"


def sevenzip_archive(members, open_entry, tool, level, output):
    if not tool:
        raise ValueError("7z archives require a declared execution tool")
    tool, output = str(Path(tool).resolve()), str(Path(output).resolve())
    with tempfile.TemporaryDirectory(prefix="electron-7z-") as temporary:
        root = Path(temporary)
        copy_jobs = []
        created_dirs = set()
        for name, entry in members:
            destination = root / name
            if entry.kind == "symlink":
                continue
            if destination.parent not in created_dirs:
                destination.parent.mkdir(parents=True, exist_ok=True)
                created_dirs.add(destination.parent)
            if entry.kind == "directory":
                destination.mkdir(exist_ok=True)
                destination.chmod(entry.mode)
            elif isinstance(entry.source, Path):
                copy_jobs.append((entry.source, destination, entry.mode))
            else:
                with open_entry(entry) as source, destination.open("wb") as target:
                    shutil.copyfileobj(source, target, 1024**2)
                destination.chmod(entry.mode)

        def _stage_file(job):
            src, dst, mode = job
            shutil.copyfile(src, dst)
            dst.chmod(mode)

        workers = min(32, max(1, (os.cpu_count() or 4) * 2))
        if len(copy_jobs) > 1 and workers > 1:
            with ThreadPoolExecutor(max_workers=min(workers, len(copy_jobs))) as pool:
                list(pool.map(_stage_file, copy_jobs))
        else:
            for job in copy_jobs:
                _stage_file(job)
        for name, entry in members:
            if entry.kind == "symlink":
                (root / name).symlink_to(entry.target)
        for name, entry in reversed(members):
            os.utime(root / name, (315532800, 315532800), follow_symlinks=False)
        Path(output).unlink(missing_ok=True)
        subprocess.run(
            [
                tool,
                "a",
                "-t7z",
                "-snl",
                "-mx=" + str(level),
                "-m0=Copy" if not level else "-m0=LZMA2:d1m",
                "-mmt=" + SEVENZIP_THREADS,
                "-ms=off",
                "-mtc=off",
                "-mta=off",
                "-mtm=off",
                "-bd",
                "-bso0",
                "-bsp0",
                output,
                "./" + members[0][0],
            ],
            cwd=root,
            env={
                "PATH": "",
                "LC_ALL": "C.UTF-8",
                "TZ": "UTC",
                "SOURCE_DATE_EPOCH": "0",
            },
            check=True,
        )


def write_tar(members, open_entry, stream):
    with tarfile.open(
        fileobj=stream,
        mode="w|",
        format=tarfile.PAX_FORMAT,
        bufsize=1024 * 1024,
    ) as archive:
        for name, entry in members:
            info = tarfile.TarInfo(name)
            info.mode = entry.mode
            info.type = {
                "file": tarfile.REGTYPE,
                "directory": tarfile.DIRTYPE,
                "symlink": tarfile.SYMTYPE,
            }[entry.kind]
            info.linkname = entry.target
            info.size = entry.size if entry.kind == "file" else 0
            if entry.kind == "file":
                with open_entry(entry) as content:
                    archive.addfile(info, content)
            else:
                archive.addfile(info)


def compressed_tar(members, open_entry, format, tool, level, output):
    if not tool:
        raise ValueError(format + " archives require a declared execution tool")
    tool, output = str(Path(tool).resolve()), Path(output).resolve()
    environment = {
        "PATH": "",
        "LC_ALL": "C.UTF-8",
        "TZ": "UTC",
        "SOURCE_DATE_EPOCH": "0",
    }
    with tempfile.TemporaryDirectory(
        prefix="electron-tar-", dir=output.parent
    ) as temporary:
        directory = Path(temporary)
        tar = directory / (members[0][0] + ".tar")
        with tar.open("wb") as destination:
            write_tar(members, open_entry, destination)
        tar.chmod(0o644)
        os.utime(tar, (0, 0))
        compressed = directory / ("release." + format)
        if format == "tar.lz":
            with compressed.open("wb") as destination:
                subprocess.run(
                    [tool, "-c", "-" + str(level), "./" + tar.name],
                    cwd=directory,
                    env=environment,
                    stdout=destination,
                    check=True,
                )
        else:
            subprocess.run(
                [
                    tool,
                    "a",
                    "-t7z",
                    "-mx=" + str(level),
                    "-m0=Copy" if not level else "-m0=LZMA2:d1m",
                    "-mmt=" + SEVENZIP_THREADS,
                    "-ms=off",
                    "-mtc=off",
                    "-mta=off",
                    "-mtm=off",
                    "-bd",
                    "-bso0",
                    "-bsp0",
                    str(compressed),
                    "./" + tar.name,
                ],
                cwd=directory,
                env=environment,
                check=True,
            )
        os.replace(compressed, output)


_CRC32_POLY = 0xEDB88320
_DEFLATE_BLOCK_SIZE = 8 * 1024 * 1024


def _gf2_matrix_times(mat, vec):
    total = 0
    idx = 0
    while vec:
        if vec & 1:
            total ^= mat[idx]
        vec >>= 1
        idx += 1
    return total


def _gf2_matrix_square(mat):
    return [_gf2_matrix_times(mat, row) for row in mat]


def _crc32_combine(crc1, crc2, len2):
    if len2 <= 0:
        return crc1 & 0xFFFFFFFF
    odd = [_CRC32_POLY] + [1 << i for i in range(31)]
    even = _gf2_matrix_square(odd)
    odd = _gf2_matrix_square(even)
    crc1 &= 0xFFFFFFFF
    crc2 &= 0xFFFFFFFF
    while True:
        even = _gf2_matrix_square(odd)
        if len2 & 1:
            crc1 = _gf2_matrix_times(even, crc1)
        len2 >>= 1
        if len2 == 0:
            break
        odd = _gf2_matrix_square(even)
        if len2 & 1:
            crc1 = _gf2_matrix_times(odd, crc1)
        len2 >>= 1
        if len2 == 0:
            break
    return (crc1 ^ crc2) & 0xFFFFFFFF


def _has_pread() -> bool:
    return callable(getattr(os, "pread", None))


def _read_exact_pread(fd, offset, length):
    chunks = []
    remaining = length
    pos = offset
    while remaining > 0:
        chunk = os.pread(fd, remaining, pos)
        if not chunk:
            raise EOFError("Unexpected EOF while reading archive entry")
        chunks.append(chunk)
        remaining -= len(chunk)
        pos += len(chunk)
    return chunks[0] if len(chunks) == 1 else b"".join(chunks)


def _deflate_block(data, level, final):
    compressor = zlib.compressobj(level, zlib.DEFLATED, -15)
    crc = zlib.crc32(data) & 0xFFFFFFFF
    out = compressor.compress(data)
    out += compressor.flush(zlib.Z_FINISH if final else zlib.Z_FULL_FLUSH)
    return len(data), crc, out


def _deflate_fd_block(fd, offset, length, level, final):
    return _deflate_block(_read_exact_pread(fd, offset, length), level, final)


class _ZipSourceReader:
    """Thread-safe reader for ZIP entries (pread for ZIP_STORED, TLS ZipFile otherwise)."""

    def __init__(self, members):
        self._fds: dict[Path, int] = {}
        self._tls = threading.local()
        self._lock = threading.Lock()
        self._opened_zips: list[ZipFile] = []
        self._archive_paths = sorted(
            {
                entry.archive_path
                for _, entry in members
                if entry.kind == "file"
                and isinstance(entry.source, ZipInfo)
                and entry.archive_path is not None
                and entry.source.compress_type == ZIP_STORED
            }
        )

    def __enter__(self):
        if _has_pread():
            for path in self._archive_paths:
                self._fds[path] = os.open(path, os.O_RDONLY)
        return self

    def __exit__(self, *_exc):
        for fd in self._fds.values():
            os.close(fd)
        self._fds.clear()
        for zf in self._opened_zips:
            zf.close()
        self._opened_zips.clear()

    def stored_fd(self, archive_path):
        return self._fds[archive_path]

    def stored_data_offset(self, archive_path, info):
        fd = self._fds[archive_path]
        header = _read_exact_pread(fd, info.header_offset, 30)
        if header[:4] != b"PK\x03\x04":
            raise ValueError(f"Invalid local ZIP header: {info.filename}")
        name_len, extra_len = struct.unpack_from("<HH", header, 26)
        return info.header_offset + 30 + name_len + extra_len

    def thread_zip(self, archive_path):
        by_path = getattr(self._tls, "archives", None)
        if by_path is None:
            by_path = {}
            self._tls.archives = by_path
        zf = by_path.get(archive_path)
        if zf is None:
            zf = ZipFile(archive_path, "r")
            by_path[archive_path] = zf
            with self._lock:
                self._opened_zips.append(zf)
        return zf


def _deflate_stream(stream, level):
    compressor = zlib.compressobj(level, zlib.DEFLATED, -15)
    spooled = tempfile.SpooledTemporaryFile(  # noqa: SIM115
        max_size=32 * 1024 * 1024
    )
    crc = 0
    file_size = 0
    compress_size = 0
    try:
        while block := stream.read(1024 * 1024):
            file_size += len(block)
            crc = zlib.crc32(block, crc)
            chunk = compressor.compress(block)
            if chunk:
                spooled.write(chunk)
                compress_size += len(chunk)
        tail = compressor.flush()
        if tail:
            spooled.write(tail)
            compress_size += len(tail)
        spooled.seek(0)
        return file_size, crc & 0xFFFFFFFF, compress_size, spooled
    except Exception:
        spooled.close()
        raise


def _deflate_stored_fd(fd, data_offset, size, level):
    compressor = zlib.compressobj(level, zlib.DEFLATED, -15)
    spooled = tempfile.SpooledTemporaryFile(  # noqa: SIM115
        max_size=32 * 1024 * 1024
    )
    crc = 0
    compress_size = 0
    pos = 0
    try:
        while pos < size:
            block = _read_exact_pread(
                fd, data_offset + pos, min(1024 * 1024, size - pos)
            )
            pos += len(block)
            crc = zlib.crc32(block, crc)
            chunk = compressor.compress(block)
            if chunk:
                spooled.write(chunk)
                compress_size += len(chunk)
        tail = compressor.flush()
        if tail:
            spooled.write(tail)
            compress_size += len(tail)
        spooled.seek(0)
        return size, crc & 0xFFFFFFFF, compress_size, spooled
    except Exception:
        spooled.close()
        raise


def _is_parallel_source(entry):
    if entry.kind != "file":
        return False
    if isinstance(entry.source, Path):
        return True
    return isinstance(entry.source, ZipInfo) and entry.archive_path is not None


def _deflate_small_entry(entry, reader, level):
    if isinstance(entry.source, Path):
        with entry.source.open("rb") as content:
            return _deflate_stream(content, level)
    assert isinstance(entry.source, ZipInfo) and entry.archive_path is not None
    if entry.source.compress_type == ZIP_STORED and _has_pread():
        fd = reader.stored_fd(entry.archive_path)
        data_offset = reader.stored_data_offset(entry.archive_path, entry.source)
        return _deflate_stored_fd(fd, data_offset, entry.size, level)
    with reader.thread_zip(entry.archive_path).open(entry.source) as content:
        return _deflate_stream(content, level)


def _iter_fd_block_tasks(fd, base_offset, total, level, block_size):
    last_start = (total - 1) // block_size * block_size
    for start in range(0, total, block_size):
        length = min(block_size, total - start)
        yield (
            _deflate_fd_block,
            (fd, base_offset + start, length, level, start == last_start),
        )


def _iter_stream_block_tasks(stream, total, level, block_size):
    remaining = total
    while remaining > 0:
        want = min(block_size, remaining)
        buf = bytearray()
        while len(buf) < want:
            piece = stream.read(want - len(buf))
            if not piece:
                raise EOFError("Unexpected EOF while reading archive entry")
            buf.extend(piece)
        remaining -= want
        yield (_deflate_block, (bytes(buf), level, remaining == 0))


def _run_block_tasks(tasks, pool, window):
    if pool is None:
        for fn, args in tasks:
            yield fn(*args)
        return
    pending: deque[Any] = deque()
    task_iter = iter(tasks)

    def _enqueue():
        while len(pending) < window:
            try:
                fn, args = next(task_iter)
            except StopIteration:
                break
            pending.append(pool.submit(fn, *args))

    try:
        _enqueue()
        while pending:
            fut = pending.popleft()
            _enqueue()
            yield fut.result()
    finally:
        for fut in pending:
            fut.cancel()
        for fut in pending:
            try:
                fut.result()
            except Exception:
                pass


def _deflate_large_entry(
    entry,
    open_entry,
    reader,
    level,
    pool=None,
    window=1,
    block_size=_DEFLATE_BLOCK_SIZE,
):
    """Deflate a file > block_size in deterministic fixed-size RFC 1951 blocks."""
    spooled = tempfile.SpooledTemporaryFile(  # noqa: SIM115
        max_size=32 * 1024 * 1024
    )
    crc = 0
    file_size = 0
    compress_size = 0
    try:
        with ExitStack() as stack:
            if _has_pread() and isinstance(entry.source, Path):
                owned_fd = os.open(entry.source, os.O_RDONLY)
                stack.callback(os.close, owned_fd)
                fd: int | None = owned_fd
                base_offset = 0
            elif (
                _has_pread()
                and isinstance(entry.source, ZipInfo)
                and entry.archive_path is not None
                and entry.source.compress_type == ZIP_STORED
            ):
                fd = reader.stored_fd(entry.archive_path)
                base_offset = reader.stored_data_offset(
                    entry.archive_path, entry.source
                )
            else:
                fd = None
                base_offset = 0

            if fd is not None:
                tasks = _iter_fd_block_tasks(
                    fd, base_offset, entry.size, level, block_size
                )
            else:
                stream = stack.enter_context(open_entry(entry))
                tasks = _iter_stream_block_tasks(stream, entry.size, level, block_size)

            for block_len, block_crc, compressed in _run_block_tasks(
                tasks, pool, window
            ):
                crc = (
                    _crc32_combine(crc, block_crc, block_len)
                    if file_size
                    else block_crc
                )
                file_size += block_len
                spooled.write(compressed)
                compress_size += len(compressed)

        spooled.seek(0)
        return file_size, crc & 0xFFFFFFFF, compress_size, spooled
    except Exception:
        spooled.close()
        raise


def _zip_info(name, entry, compression_level):
    info = ZipInfo(
        name + ("/" if entry.kind == "directory" else ""), (1980, 1, 1, 0, 0, 0)
    )
    info.create_system = 3
    mode = {
        "file": stat.S_IFREG,
        "directory": stat.S_IFDIR,
        "symlink": stat.S_IFLNK,
    }[entry.kind] | entry.mode
    info.external_attr = (mode << 16) | (0x10 if entry.kind == "directory" else 0)
    info.compress_type = ZIP_DEFLATED if compression_level else ZIP_STORED
    setattr(info, "_compresslevel", compression_level)
    return info


def _write_deflated_entry(archive, info, file_size, crc, compress_size, spooled):
    try:
        fp = archive.fp
        assert fp is not None
        info.file_size = file_size
        info.compress_size = compress_size
        info.CRC = crc
        info.header_offset = fp.tell()
        zip64 = (
            file_size > zipfile.ZIP64_LIMIT
            or compress_size > zipfile.ZIP64_LIMIT
            or info.header_offset > zipfile.ZIP64_LIMIT
        )
        if zip64:
            info.create_version = max(info.create_version, 45)
            info.extract_version = max(info.extract_version, 45)
        fp.write(info.FileHeader(zip64))
        shutil.copyfileobj(spooled, fp, 1024 * 1024)
        archive.filelist.append(info)
        archive.NameToInfo[info.filename] = info
        archive.start_dir = fp.tell()
        setattr(archive, "_didModify", True)
    finally:
        spooled.close()


def write_zip(members, open_entry, output, compression_level, workers=None):
    effective_workers = (
        max(1, workers) if workers is not None else min(16, max(1, os.cpu_count() or 4))
    )
    parallel_files = sum(1 for _, entry in members if _is_parallel_source(entry))
    has_large_file = any(
        entry.kind == "file" and entry.size > _DEFLATE_BLOCK_SIZE
        for _, entry in members
    )
    use_parallel = (
        compression_level > 0
        and effective_workers > 1
        and (parallel_files > 1 or has_large_file)
    )
    with _ZipSourceReader(members) as reader, ZipFile(output, "w") as archive:
        if not use_parallel:
            for name, entry in members:
                info = _zip_info(name, entry, compression_level)
                if entry.kind == "file":
                    if compression_level > 0 and entry.size > _DEFLATE_BLOCK_SIZE:
                        _write_deflated_entry(
                            archive,
                            info,
                            *_deflate_large_entry(
                                entry, open_entry, reader, compression_level
                            ),
                        )
                    elif compression_level > 0 and _is_parallel_source(entry):
                        _write_deflated_entry(
                            archive,
                            info,
                            *_deflate_small_entry(entry, reader, compression_level),
                        )
                    else:
                        with (
                            open_entry(entry) as content,
                            archive.open(info, "w", force_zip64=True) as destination,
                        ):
                            shutil.copyfileobj(content, destination, 1024 * 1024)
                else:
                    archive.writestr(
                        info,
                        entry.target.encode("utf-8")
                        if entry.kind == "symlink"
                        else b"",
                    )
            return

        window = max(effective_workers * 2, 8)
        member_iter = iter(members)
        pending: deque[Any] = deque()

        def _enqueue(pool):
            while len(pending) < window:
                try:
                    name, entry = next(member_iter)
                except StopIteration:
                    break
                if entry.kind == "file" and entry.size > _DEFLATE_BLOCK_SIZE:
                    pending.append((name, entry, "large"))
                    break
                if _is_parallel_source(entry):
                    pending.append(
                        (
                            name,
                            entry,
                            pool.submit(
                                _deflate_small_entry, entry, reader, compression_level
                            ),
                        )
                    )
                else:
                    pending.append((name, entry, None))

        with ThreadPoolExecutor(max_workers=effective_workers) as pool:
            _enqueue(pool)
            while pending:
                name, entry, work = pending.popleft()
                info = _zip_info(name, entry, compression_level)
                if work == "large":
                    _write_deflated_entry(
                        archive,
                        info,
                        *_deflate_large_entry(
                            entry,
                            open_entry,
                            reader,
                            compression_level,
                            pool=pool,
                            window=window,
                        ),
                    )
                    _enqueue(pool)
                elif work is not None:
                    _enqueue(pool)
                    _write_deflated_entry(archive, info, *work.result())
                elif entry.kind == "file":
                    _enqueue(pool)
                    with (
                        open_entry(entry) as content,
                        archive.open(info, "w", force_zip64=True) as destination,
                    ):
                        shutil.copyfileobj(content, destination, 1024 * 1024)
                else:
                    _enqueue(pool)
                    archive.writestr(
                        info,
                        entry.target.encode("utf-8")
                        if entry.kind == "symlink"
                        else b"",
                    )


def split_archive(source, output, part_size=64 * 1024**2):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    count = 0
    with Path(source).open("rb") as content:
        while block := content.read(part_size):
            (output / f"{count:08d}").write_bytes(block)
            count += 1
    (output / "index.json").write_text(
        json.dumps({"parts": count, "size": Path(source).stat().st_size}) + "\n"
    )


def create_archive(
    source,
    platform,
    root_name,
    format,
    compression_level,
    output,
    directory_manifest="",
    sevenzip="",
    lzip="",
    split_zip_output=False,
    source_is_tree=False,
):
    relative(root_name)
    if "/" in root_name or platform not in ("linux", "windows", "macos"):
        raise ValueError("Expected one archive root and a supported platform")
    if platform == "macos" and not root_name.endswith(".app"):
        raise ValueError("macOS archive root must end in .app")
    if (
        format
        not in ("zip", "tar", "tar.gz", "tar.xz", "tar.bz2", "7z", "tar.lz", "tar.7z")
        or not 0 <= compression_level <= 9
    ):
        raise ValueError("Invalid archive format or compression level")
    if format == "tar.bz2" and compression_level == 0:
        raise ValueError("tar.bz2 compression level must be between 1 and 9")
    with inventory(Path(source), platform, declared_tree=source_is_tree) as (
        entries,
        open_entry,
    ):
        if directory_manifest:
            for path in read_directories(directory_manifest):
                path = str(path)
                if path in entries and entries[path].kind != "directory":
                    raise ValueError(f"Archive file/directory collision: {path}")
                entries[path] = Entry("directory", 0o755)
            validate(entries, platform)
        members = [(root_name, Entry("directory", 0o755))] + [
            (root_name + "/" + name, entry) for name, entry in sorted(entries.items())
        ]
        if format == "7z":
            sevenzip_archive(members, open_entry, sevenzip, compression_level, output)
        elif format in ("tar.lz", "tar.7z"):
            compressed_tar(
                members,
                open_entry,
                format,
                lzip if format == "tar.lz" else sevenzip,
                compression_level,
                output,
            )
        elif format == "zip":
            if split_zip_output:
                with tempfile.TemporaryDirectory() as work:
                    archive = Path(work) / "archive.zip"
                    write_zip(members, open_entry, archive, compression_level)
                    split_archive(archive, output)
            else:
                write_zip(members, open_entry, output, compression_level)
        else:
            with Path(output).open("wb") as raw:
                stream: Any
                if format == "tar.gz":
                    stream = gzip.GzipFile(
                        filename="",
                        mode="wb",
                        fileobj=raw,
                        mtime=0,
                        compresslevel=compression_level,
                    )
                elif format == "tar.xz":
                    stream = lzma.LZMAFile(  # noqa: SIM115
                        raw,
                        mode="w",
                        format=lzma.FORMAT_XZ,
                        check=lzma.CHECK_CRC64,
                        preset=compression_level,
                    )
                elif format == "tar.bz2":
                    stream = bz2.BZ2File(raw, mode="w", compresslevel=compression_level)
                else:
                    stream = nullcontext(raw)
                with stream as compressed:
                    write_tar(members, open_entry, compressed)


if __name__ == "__main__":
    create_archive(**json.loads(Path(sys.argv[1]).read_text()), output=sys.argv[2])
