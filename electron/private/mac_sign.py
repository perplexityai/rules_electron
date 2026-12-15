"""Ad hoc bundle signing on the execution platform; no release credentials."""

import os
import plistlib
import posixpath
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path, PurePosixPath
from typing import Literal
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from electron.private.runtime import normalize


def signing_arguments(
    source,
    entitlements="",
    entitlements_inherit="",
    hardened_runtime=False,
):
    source = Path(source)
    for filename in [entitlements, entitlements_inherit]:
        if filename and not isinstance(
            plistlib.loads(Path(filename).read_bytes(), fmt=plistlib.FMT_XML), dict
        ):
            raise ValueError("Entitlements must be an XML plist dictionary")
    if not (entitlements or entitlements_inherit or hardened_runtime):
        return []
    info = plistlib.loads((source / "Contents/Info.plist").read_bytes())
    main = source / "Contents/MacOS" / info["CFBundleExecutable"]
    main = main.resolve().relative_to(source.resolve()).as_posix()
    arguments = []
    if entitlements:
        arguments += [
            "--entitlements-xml-file",
            "@main:" + str(Path(entitlements).resolve()),
        ]
    if hardened_runtime:
        arguments += ["--code-signature-flags", "@main:runtime"]
    for path in sorted(source.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        with path.open("rb") as stream:
            header = stream.read(32)
        magic = header[:4]
        if magic in (
            b"\xfe\xed\xfa\xce",
            b"\xfe\xed\xfa\xcf",
            b"\xce\xfa\xed\xfe",
            b"\xcf\xfa\xed\xfe",
        ):
            endian: Literal["little", "big"] = (
                "little" if magic[0] in (0xCE, 0xCF) else "big"
            )
            signable = len(header) >= 28 and int.from_bytes(header[12:16], endian) in (
                2,
                6,
                8,
                9,
            )
        elif magic in (
            b"\xca\xfe\xba\xbe",
            b"\xca\xfe\xba\xbf",
            b"\xbe\xba\xfe\xca",
            b"\xbf\xba\xfe\xca",
        ):
            endian = "big" if magic[0] == 0xCA else "little"
            signable = 0 < int.from_bytes(header[4:8], endian) <= 16
        else:
            signable = False
        if not signable:
            continue
        scope = path.relative_to(source).as_posix()
        settings = entitlements if scope == main else entitlements_inherit
        if settings:
            arguments += [
                "--entitlements-xml-file",
                scope + ":" + str(Path(settings).resolve()),
            ]
        if hardened_runtime:
            arguments += ["--code-signature-flags", scope + ":runtime"]
    return arguments


def sign_bundle(
    signer,
    source,
    output,
    entitlements="",
    entitlements_inherit="",
    hardened_runtime=False,
):
    source = Path(source)
    output = Path(output)
    arguments = signing_arguments(
        source, entitlements, entitlements_inherit, hardened_runtime
    )
    # Fresh-output signing copies files only; sign our complete copy in place.
    if source.resolve() != output.resolve():
        shutil.copytree(source, output, symlinks=True)
    with tempfile.TemporaryDirectory() as config_dir:
        config = Path(config_dir) / "rcodesign.toml"
        config.write_text("")
        subprocess.run(
            [
                signer,
                "sign",
                "--config-file",
                str(config),
                "--timestamp-url",
                "none",
                *arguments,
                str(output),
                str(output),
            ],
            check=True,
            env={
                "LC_ALL": "C.UTF-8",
                "TZ": "UTC",
                "SOURCE_DATE_EPOCH": "0",
                "HOME": config_dir,
            },
        )
    # rcodesign 0.29 verify requires CMS; ad hoc signatures have none.
    # Native smoke checks the full bundle with Apple's codesign instead.
    normalize(output)


def archive_bundle(bundle, output, name):
    with ZipFile(output, "w", compression=ZIP_STORED) as archive:
        for path in sorted(bundle.rglob("*")):
            directory = path.is_dir() and not path.is_symlink()
            if directory and any(path.iterdir()):
                continue
            info = ZipInfo(
                name
                + "/"
                + path.relative_to(bundle).as_posix()
                + ("/" if directory else ""),
                date_time=(1980, 1, 1, 0, 0, 0),
            )
            info.create_system = 3
            mode = path.lstat().st_mode
            info.external_attr = mode << 16
            if directory:
                archive.writestr(info, b"")
            elif stat.S_ISLNK(mode):
                archive.writestr(info, path.readlink().as_posix().encode())
            else:
                with path.open("rb") as source, archive.open(info, "w") as destination:
                    shutil.copyfileobj(source, destination)


def _validate_archive_path(raw):
    rel = PurePosixPath(raw)
    if (
        not rel.parts
        or rel.is_absolute()
        or ".." in rel.parts
        or "\\" in raw
        or "\0" in raw
    ):
        raise ValueError(f"Invalid archive member path: {raw!r}")
    return rel


def _validate_symlink_target(rel, target):
    if (
        not target
        or "\\" in target
        or "\0" in target
        or PurePosixPath(target).is_absolute()
    ):
        raise ValueError(
            f"Bundle symlink escapes output root: {rel.as_posix()!r} -> {target!r}"
        )
    parent = "" if rel.parent == PurePosixPath(".") else rel.parent.as_posix()
    normalized = posixpath.normpath(
        posixpath.join(parent, target) if parent else target
    )
    if normalized == ".." or normalized.startswith("../") or normalized.startswith("/"):
        raise ValueError(
            f"Bundle symlink escapes output root: {rel.as_posix()!r} -> {target!r}"
        )


def unpack_bundle(archive_path, output_dir):
    archive_path = Path(archive_path)
    output_dir = Path(output_dir)
    with ZipFile(archive_path, "r") as archive:
        seen = set()
        dirs = []
        files = []
        symlinks = []
        symlink_paths = set()
        for info in archive.infolist():
            raw = info.filename[:-1] if info.is_dir() else info.filename
            rel = _validate_archive_path(raw)
            if rel in seen:
                raise ValueError(f"Duplicate archive member path: {rel.as_posix()!r}")
            seen.add(rel)
            mode = info.external_attr >> 16
            if info.is_dir():
                dirs.append(rel)
            elif stat.S_ISLNK(mode):
                target = archive.read(info).decode("utf-8")
                _validate_symlink_target(rel, target)
                symlinks.append((rel, target))
                symlink_paths.add(rel)
            else:
                files.append((info, rel, mode))

        for rel in seen:
            for parent in rel.parents:
                if parent in symlink_paths:
                    raise ValueError(
                        f"Archive member beneath symlink: {rel.as_posix()!r}"
                    )

        output_dir.mkdir(parents=True, exist_ok=True)
        for rel in dirs:
            output_dir.joinpath(*rel.parts).mkdir(parents=True, exist_ok=True)
        for info, rel, mode in files:
            destination = output_dir.joinpath(*rel.parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            with (
                archive.open(info, "r") as source,
                destination.open("wb") as target_file,
            ):
                shutil.copyfileobj(source, target_file, 1024 * 1024)
            perm = stat.S_IMODE(mode)
            if perm:
                destination.chmod(perm)

        created_links = []
        for rel, target in symlinks:
            destination = output_dir.joinpath(*rel.parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(target, destination)
            created_links.append(destination)

    output_root = output_dir.resolve()
    for link in created_links:
        try:
            resolved = link.resolve(strict=True)
        except (OSError, RuntimeError) as error:
            raise ValueError(f"Invalid bundle symlink: {link}") from error
        if not resolved.is_relative_to(output_root):
            raise ValueError(f"Bundle symlink escapes output root: {link}")
    normalize(output_dir)
