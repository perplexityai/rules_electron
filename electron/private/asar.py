"""Deterministic ASAR writer; format defined by electron/asar."""

import hashlib
import json
import os
import shutil
import struct
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from electron.private.asar_paths import ArchivePaths

BLOCK_SIZE = 4 * 1024 * 1024


def _integrity(path):
    whole = hashlib.sha256()
    blocks = []
    with path.open("rb") as source:
        while block := source.read(BLOCK_SIZE):
            whole.update(block)
            blocks.append(hashlib.sha256(block).hexdigest())
    return {
        "algorithm": "SHA256",
        "hash": whole.hexdigest(),
        "blockSize": BLOCK_SIZE,
        "blocks": blocks or [hashlib.sha256(b"").hexdigest()],
    }


def _file_metadata(source, force_executable=False):
    metadata = source.stat()
    size = metadata.st_size
    if size > 0xFFFFFFFF:
        raise ValueError(f"ASAR file exceeds 4 GiB limit: {source}")
    executable = force_executable or bool(metadata.st_mode & 0o111)
    return size, executable, _integrity(source)


def create_archive(
    files,
    destination,
    unpacked=(),
    symlinks=None,
    directories=(),
    executable_files=(),
):
    """Write declared files, directories and links; hash the raw JSON header."""
    directories = set(directories)
    index = ArchivePaths(files, symlinks, directories)
    unpacked = set(unpacked)
    executable_files = set(executable_files)
    missing = unpacked - files.keys()
    if missing:
        raise ValueError(f"ASAR unpacked paths not declared: {sorted(missing)}")
    ordered_names = sorted(files.keys() | index.links.keys() | directories)
    file_names = [
        name
        for name in ordered_names
        if name not in directories and name not in index.links
    ]
    workers = min(32, max(1, (os.cpu_count() or 4) * 2))
    if len(file_names) > 1 and workers > 1:
        with ThreadPoolExecutor(max_workers=min(workers, len(file_names))) as pool:
            metadata_map = dict(
                zip(
                    file_names,
                    pool.map(
                        lambda name: _file_metadata(
                            files[name], name in executable_files
                        ),
                        file_names,
                    ),
                )
            )
    else:
        metadata_map = {
            name: _file_metadata(files[name], name in executable_files)
            for name in file_names
        }
    header: Any = {"files": {}}
    offset = 0
    packed_sources = []
    for name in ordered_names:
        node = header
        parts = name.split("/")
        for part in parts[:-1]:
            node = node["files"].setdefault(part, {"files": {}})
        if name in directories:
            node["files"].setdefault(parts[-1], {"files": {}})
            continue
        if name in index.links:
            node["files"][parts[-1]] = {"link": index.links[name]}
            continue
        source = files[name]
        size, executable, integrity = metadata_map[name]
        entry = {"size": size, "integrity": integrity}
        if name in unpacked:
            entry["unpacked"] = True
        else:
            entry["offset"] = str(offset)
            offset += size
            packed_sources.append(source)
        if executable:
            entry["executable"] = True
        node["files"][parts[-1]] = entry

    encoded = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    payload = struct.pack("<I", len(encoded)) + encoded
    payload += b"\0" * (-len(payload) % 4)
    header_pickle = struct.pack("<I", len(payload)) + payload
    destination = Path(destination)
    with destination.open("wb") as archive:
        archive.write(struct.pack("<II", 4, len(header_pickle)))
        archive.write(header_pickle)
        for source in packed_sources:
            with source.open("rb") as content:
                shutil.copyfileobj(content, archive, 1024 * 1024)
    if unpacked:
        unpacked_root = Path(str(destination) + ".unpacked")
        unpacked_jobs = []
        created_dirs = set()
        for name in sorted(unpacked):
            output = unpacked_root / name
            if output.parent not in created_dirs:
                output.parent.mkdir(parents=True, exist_ok=True)
                created_dirs.add(output.parent)
            _, executable, _ = metadata_map[name]
            unpacked_jobs.append((files[name], output, 0o755 if executable else 0o644))

        def _copy_unpacked(job):
            src, dst, mode = job
            shutil.copyfile(src, dst)
            dst.chmod(mode)

        if len(unpacked_jobs) > 1 and workers > 1:
            with ThreadPoolExecutor(
                max_workers=min(workers, len(unpacked_jobs))
            ) as pool:
                list(pool.map(_copy_unpacked, unpacked_jobs))
        else:
            for job in unpacked_jobs:
                _copy_unpacked(job)
    return hashlib.sha256(encoded).hexdigest()


def read_header(archive, size):
    """Read a framed ASAR index; return document, raw JSON and data offset."""
    prefix = archive.read(16)
    if len(prefix) != 16:
        raise ValueError("Truncated ASAR header")
    size_size, header_size, payload_size, json_size = struct.unpack("<IIII", prefix)
    if (
        size_size != 4
        or header_size != payload_size + 4
        or payload_size % 4
        or not 0 <= payload_size - 4 - json_size <= 3
        or header_size + 8 > size
    ):
        raise ValueError("Invalid ASAR header framing")
    raw = archive.read(json_size)
    document = json.loads(raw)
    if (
        len(raw) != json_size
        or not isinstance(document, dict)
        or not isinstance(document.get("files"), dict)
    ):
        raise ValueError("Invalid ASAR file index")
    return document, raw, header_size + 8


def header_hash(path):
    """Hash only the framed archive's raw JSON header."""
    path = Path(path)
    with path.open("rb") as archive:
        _, raw, _ = read_header(archive, path.stat().st_size)
    return hashlib.sha256(raw).hexdigest()
