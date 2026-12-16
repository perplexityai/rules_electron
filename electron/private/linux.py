"""Deterministic Linux application payload and freedesktop metadata."""

import gzip
import io
import json
import os
import re
import shlex
import struct
import subprocess
import sys
import tarfile
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any

from electron.private.archive import Entry, inventory, resolve
from electron.private.files import read_directories, relative_path
from electron.private.icons import png_dimensions
from electron.private.update import _version

_RE_1 = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_RE_2 = re.compile(r"[A-Za-z0-9.+~]+")
_RE_3 = re.compile(r"[a-z][a-z0-9+.-]*")
_RE_4 = re.compile(r"[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*")
_RE_5 = re.compile(r"[A-Za-z0-9._+/-]+")
_RE_6 = re.compile(r"[1-9][0-9]*")


def _identifier(value, field):
    if not _RE_1.fullmatch(value):
        raise ValueError(f"Invalid {field}")
    return value


def _desktop_string(value):
    return (
        value.replace("\\", "\\\\")
        .replace("\n", r"\n")
        .replace("\r", r"\r")
        .replace("\t", r"\t")
    )


def _available_cpus():
    cpu_count = os.cpu_count() or 8
    try:
        cpu_count = min(cpu_count, len(os.sched_getaffinity(0)))
    except (AttributeError, OSError):
        pass
    cgroup_checked = False
    try:
        for line in Path("/proc/self/cgroup").read_text(encoding="utf-8").splitlines():
            parts = line.split(":", 2)
            if len(parts) == 3 and parts[0] == "0":
                cgroup_rel = parts[2].lstrip("/")
                for candidate in (
                    Path("/sys/fs/cgroup") / cgroup_rel / "cpu.max",
                    Path("/sys/fs/cgroup/cpu.max"),
                ):
                    if candidate.is_file():
                        cgroup_checked = True
                        quota_str, period_str = (
                            candidate.read_text(encoding="utf-8").strip().split()[:2]
                        )
                        if quota_str != "max":
                            quota, period = int(quota_str), int(period_str)
                            if quota > 0 and period > 0:
                                return max(
                                    1, min(cpu_count, (quota + period - 1) // period)
                                )
                        break
                break
    except (OSError, ValueError):
        pass
    try:
        quota_file = Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us")
        period_file = Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us")
        if quota_file.is_file() and period_file.is_file():
            cgroup_checked = True
            quota = int(quota_file.read_text(encoding="utf-8").strip())
            period = int(period_file.read_text(encoding="utf-8").strip())
            if quota > 0 and period > 0:
                return max(1, min(cpu_count, (quota + period - 1) // period))
    except (OSError, ValueError):
        pass
    # In Linux sandboxes where /sys/fs/cgroup is hidden, os.cpu_count() reflects
    # the host rather than the container quota; cap to 8 to avoid oversubscribing
    # xz memory and CFS quota on standard 8-vCPU workers.
    if sys.platform.startswith("linux") and not cgroup_checked:
        return max(1, min(cpu_count, 8))
    return max(1, min(cpu_count, 16))


@contextmanager
def _compressed_output(output, compression, level, xz="", zstd="", threads=0):
    with Path(output).open("wb") as raw:
        if compression == "gzip":
            with gzip.GzipFile(
                filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=level
            ) as compressed:
                yield compressed
        elif compression == "zstd":
            # Pin thread count to match _zstd_resources so output stays byte-identical
            # across executors (and omit ZSTD_CLEVEL / ZSTD_NBTHREADS from env).
            effective_threads = threads if threads > 0 else 4
            process = subprocess.Popen(
                [
                    str(Path(zstd).resolve()),
                    f"-{level}",
                    f"-T{effective_threads}",
                    "--no-progress",
                    "--stdout",
                    "-q",
                ],
                stdin=subprocess.PIPE,
                stdout=raw,
                env={"LC_ALL": "C", "TZ": "UTC"},
            )
            try:
                assert process.stdin is not None
                yield process.stdin
                process.stdin.close()
                if process.wait():
                    raise ValueError("ZSTD payload compression failed")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
        else:
            # Always keep at least 2 threads so xz uses its multithreaded
            # --block-size=16MiB encoder on 1-CPU executors too, preserving
            # byte-identical output across executor core counts.
            effective_threads = max(
                2, threads if threads > 0 else min(_available_cpus(), 16)
            )
            process = subprocess.Popen(
                [
                    str(Path(xz).resolve()),
                    "--format=xz",
                    f"--threads={effective_threads}",
                    "--block-size=16MiB",
                    "--memlimit-compress=0",
                    "--no-adjust",
                    "--check=crc64",
                    "--stdout",
                    "-" + str(level),
                ],
                stdin=subprocess.PIPE,
                stdout=raw,
                env={"LC_ALL": "C", "TZ": "UTC", "XZ_OPT": "", "XZ_DEFAULTS": ""},
            )
            try:
                assert process.stdin is not None
                yield process.stdin
                process.stdin.close()
                if process.wait():
                    raise ValueError("XZ payload compression failed")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()


def create_payload(
    app,
    package_json,
    app_id,
    product_name,
    executable_name,
    architecture,
    revision,
    description,
    categories,
    protocols,
    file_associations,
    icons,
    output,
    version_output,
    directory_manifest="",
    setuid_sandbox=False,
    file_association_icons=(),
    package_type="deb",
    install_directory="",
    payload_files=(),
    desktop_id="",
    startup_wm_class="",
    app_is_tree=False,
    compression="gzip",
    compression_level=9,
    xz="",
    zstd="",
    bin_wrapper=True,
):
    min_level = 1 if compression == "zstd" else 0
    max_level = 19 if compression == "zstd" else 9
    if (
        compression not in ("gzip", "xz", "zstd")
        or not isinstance(compression_level, int)
        or isinstance(compression_level, bool)
        or not min_level <= compression_level <= max_level
    ):
        raise ValueError("Invalid Linux payload compression")
    if compression == "xz" and not xz:
        raise ValueError("XZ payloads require a declared execution tool")
    if compression == "zstd" and not zstd:
        raise ValueError("ZSTD payloads require a declared execution tool")
    with inventory(Path(app), "linux", declared_tree=app_is_tree) as (
        app_entries,
        open_app,
    ):
        _create_payload(
            app_entries,
            open_app,
            package_json,
            app_id,
            product_name,
            executable_name,
            architecture,
            revision,
            description,
            categories,
            protocols,
            file_associations,
            icons,
            output,
            version_output,
            directory_manifest,
            setuid_sandbox,
            file_association_icons,
            package_type,
            install_directory,
            payload_files,
            desktop_id,
            startup_wm_class,
            compression,
            compression_level,
            xz,
            zstd,
            bin_wrapper,
        )


def _create_payload(
    app_entries,
    open_app,
    package_json,
    app_id,
    product_name,
    executable_name,
    architecture,
    revision,
    description,
    categories,
    protocols,
    file_associations,
    icons,
    output,
    version_output,
    directory_manifest,
    setuid_sandbox,
    file_association_icons,
    package_type,
    install_directory,
    payload_files,
    desktop_id,
    startup_wm_class,
    compression,
    compression_level,
    xz,
    zstd="",
    bin_wrapper=True,
):
    if package_type not in ("deb", "rpm"):
        raise ValueError("Unsupported Linux package type")
    _identifier(app_id, "app_id")
    desktop_id = _identifier(desktop_id or app_id, "desktop_id")
    _identifier(executable_name, "executable_name")
    if architecture not in ("amd64", "arm64"):
        raise ValueError("Unsupported Linux package architecture")
    if revision != "" and not _RE_2.fullmatch(revision):
        raise ValueError("Invalid Linux package revision")
    package = json.loads(Path(package_json).read_text(encoding="utf-8"))
    version = _version(package.get("version"))
    upstream, separator, prerelease = version.partition("-")
    deb_version = upstream + ("~" + prerelease if separator else "")
    if revision != "":
        deb_version += "-" + revision
    executable = app_entries.get(executable_name)
    if (
        executable is None
        or app_entries.get(
            resolve(app_entries, executable_name), Entry("directory", 0)
        ).kind
        != "file"
    ):
        raise ValueError("App executable missing")
    if setuid_sandbox:
        helper = app_entries.get("chrome-sandbox")
        if (
            executable_name == "chrome-sandbox"
            or helper is None
            or helper.kind != "file"
            or not helper.mode & 0o111
        ):
            raise ValueError(
                "Setuid sandbox requires a separate regular executable chrome-sandbox"
            )
        with open_app(helper) as source:
            header = source.read(20)
        if (
            len(header) != 20
            or header[:6] != b"\x7fELF\x02\x01"
            or struct.unpack_from("<H", header, 16)[0] not in (2, 3)
            or struct.unpack_from("<H", header, 18)[0]
            != {"amd64": 62, "arm64": 183}[architecture]
        ):
            raise ValueError(
                "Setuid sandbox must be an ELF64 executable matching the Linux package architecture"
            )
    for scheme in protocols:
        if not _RE_3.fullmatch(scheme):
            raise ValueError("Invalid URI protocol")
    for category in categories:
        _identifier(category, "desktop category")
    namespace = "http://www.freedesktop.org/standards/shared-mime-info"
    ET.register_namespace("", namespace)
    mime_info = ET.Element("{" + namespace + "}mime-info")
    for mime_type, patterns in sorted(file_associations.items()):
        if not _RE_4.fullmatch(mime_type) or not patterns:
            raise ValueError("Invalid MIME association")
        node = ET.SubElement(
            mime_info, "{" + namespace + "}mime-type", {"type": mime_type}
        )
        ET.SubElement(node, "{" + namespace + "}comment").text = (
            product_name + " document"
        )
        for pattern in patterns:
            if (
                not pattern
                or "/" in pattern
                or "\\" in pattern
                or any(ord(c) < 32 for c in pattern)
            ):
                raise ValueError("Invalid MIME filename glob")
            ET.SubElement(node, "{" + namespace + "}glob", {"pattern": pattern})
    prefix = install_directory or "opt/" + app_id
    relative_path(prefix)
    if not _RE_5.fullmatch(prefix):
        raise ValueError("Invalid Linux install directory")
    launch = "/" + prefix + "/" + executable_name
    desktop = {
        "Type": "Application",
        "Name": product_name,
        "Comment": description,
        "Exec": launch + " %U",
        "TryExec": launch,
        "Icon": desktop_id,
        "Terminal": "false",
        "Categories": ";".join(categories) + (";" if categories else ""),
        "MimeType": ";".join(
            ["x-scheme-handler/" + p for p in protocols] + sorted(file_associations)
        )
        + (";" if protocols or file_associations else ""),
        "StartupWMClass": startup_wm_class or package.get("name", executable_name),
    }
    generated = {
        prefix + "/resources/package-type": ((package_type + "\n").encode(), 0o644),
        "usr/share/applications/" + desktop_id + ".desktop": (
            (
                "[Desktop Entry]\n"
                + "\n".join(k + "=" + _desktop_string(v) for k, v in desktop.items())
                + "\n"
            ).encode(),
            0o644,
        ),
    }
    if bin_wrapper:
        generated["usr/bin/" + executable_name] = (
            ("#!/bin/sh\nexec " + shlex.quote(launch) + ' "$@"\n').encode(),
            0o755,
        )
    if file_associations:
        generated["usr/share/mime/packages/" + app_id + ".xml"] = (
            ET.tostring(mime_info, encoding="utf-8", xml_declaration=True),
            0o644,
        )
    entries = {}
    empty: Any = set()
    if directory_manifest:
        empty.update(
            prefix + "/" + str(path) for path in read_directories(directory_manifest)
        )
    for relative, entry in app_entries.items():
        if entry.kind == "directory":
            empty.add(prefix + "/" + relative)
            continue
        destination = prefix + "/" + relative
        if destination in generated:
            if entry.kind != "file":
                raise ValueError("App has conflicting package-type resource")
            with open_app(entry) as source:
                if source.read().strip() != package_type.encode():
                    raise ValueError("App has conflicting package-type resource")
            continue
        entries[destination] = (entry, open_app)
    for icon in icons:
        source = Path(icon["source"])
        size = icon["size"]
        if size == "scalable" and source.suffix.lower() == ".svg":
            extension = ".svg"
        elif _RE_6.fullmatch(size) and source.suffix.lower() == ".png":
            size += "x" + size
            extension = ".png"
        else:
            raise ValueError("Icons require PNG pixel size or scalable SVG")
        destination = (
            "usr/share/icons/hicolor/" + size + "/apps/" + desktop_id + extension
        )
        if destination in entries:
            raise ValueError("Duplicate icon size")
        entries[destination] = (
            Entry(
                "file",
                0o755 if source.stat().st_mode & 0o111 else 0o644,
                source.stat().st_size,
                source,
            ),
            lambda entry: entry.source.open("rb"),
        )
    for icon in file_association_icons:
        source, mime_type = Path(icon["source"]), icon["mime_type"]
        if mime_type not in file_associations:
            raise ValueError("File-type icon requires a registered MIME association")
        if source.suffix.lower() == ".png":
            width, height = png_dimensions(source)
            if width != height:
                raise ValueError("File-type PNG icons must be square")
            size = str(width) + "x" + str(height)
        elif source.suffix.lower() == ".svg":
            try:
                tag = ET.parse(source).getroot().tag
            except ET.ParseError as error:
                raise ValueError("Invalid SVG file-type icon") from error
            if tag not in ("svg", "{http://www.w3.org/2000/svg}svg"):
                raise ValueError("Expected an SVG file-type icon")
            size = "scalable"
        else:
            raise ValueError("File-type icons require PNG or SVG")
        destination = (
            "usr/share/icons/hicolor/"
            + size
            + "/mimetypes/"
            + mime_type.replace("/", "-")
            + source.suffix.lower()
        )
        if destination in entries:
            raise ValueError("Duplicate file-type icon size")
        entries[destination] = (
            Entry("file", 0o644, source.stat().st_size, source),
            lambda entry: entry.source.open("rb"),
        )
    for mapping in payload_files:
        destination = str(relative_path(mapping["path"]))
        if destination in entries or destination in generated or destination in empty:
            raise ValueError("Linux payload destination collision")
        source = Path(mapping["source"])
        if not source.is_file():
            raise ValueError("Linux payload source must be a file")
        entries[destination] = (
            Entry(
                "file",
                0o755 if source.stat().st_mode & 0o111 else 0o644,
                source.stat().st_size,
                source,
            ),
            lambda entry: entry.source.open("rb"),
        )
    directories = empty | {
        str(parent)
        for name in [*entries, *generated, *empty]
        for parent in PurePosixPath(name).parents
        if str(parent) != "."
    }
    if directories & (entries.keys() | generated.keys()):
        raise ValueError("Linux payload file/directory collision")
    with _compressed_output(
        output, compression, compression_level, xz, zstd
    ) as compressed:
        with tarfile.open(
            fileobj=compressed,
            mode="w|",
            # dpkg's own unpacker rejects PAX extended headers, which Python
            # writes for paths over 100 bytes; dpkg-deb writes GNU long names.
            format=tarfile.GNU_FORMAT,
            bufsize=1024 * 1024,
        ) as archive:
            for name in sorted(directories | set(entries) | set(generated)):
                info = tarfile.TarInfo(name)
                info.uid = info.gid = info.mtime = 0
                info.uname = info.gname = "root"
                if name in directories:
                    info.type, info.mode = tarfile.DIRTYPE, 0o755
                    archive.addfile(info)
                elif name in generated:
                    data, info.mode = generated[name]
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
                else:
                    entry, open_entry = entries[name]
                    if entry.kind == "symlink":
                        info.type, info.linkname, info.mode = (
                            tarfile.SYMTYPE,
                            entry.target,
                            0o777,
                        )
                        archive.addfile(info)
                    else:
                        info.size = entry.size
                        info.mode = (
                            0o4755
                            if setuid_sandbox and name == prefix + "/chrome-sandbox"
                            else entry.mode
                        )
                        with open_entry(entry) as contents:
                            archive.addfile(info, contents)
    Path(version_output).write_text(deb_version + "\n", encoding="utf-8")


if __name__ == "__main__":
    create_payload(
        output=sys.argv[2],
        version_output=sys.argv[3],
        **json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")),
    )
