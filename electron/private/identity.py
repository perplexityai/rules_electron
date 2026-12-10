"""Explicit app and build versions; never discover identity from the environment."""

import json
import re
import sys
from pathlib import Path

from electron.private.update import _version


def build_identity(version, build_version="", build_number="", platform=""):
    version = _version(version)
    number = r"(?:0|[1-9][0-9]*)"
    if (
        not isinstance(build_number, str)
        or build_number
        and not re.fullmatch(number, build_number)
    ):
        raise ValueError("build_number must be a nonnegative decimal integer")
    if (
        not isinstance(build_version, str)
        or build_version
        and not re.fullmatch(number + r"(?:\." + number + r"){0,3}", build_version)
    ):
        raise ValueError("build_version must contain one to four decimal components")
    core = version.split("-", 1)[0].split("+", 1)[0]
    result = build_version or (core + "." + build_number if build_number else version)
    numeric = result.split("-", 1)[0].split("+", 1)[0].split(".")
    if platform == "windows" and any(int(part) > 65535 for part in numeric):
        raise ValueError("Windows build version components must fit 0..65535")
    return result


def _merge(package, overlay):
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(package.get(key), dict):
            _merge(package[key], value)
        else:
            package[key] = value


def package_json(
    source,
    output,
    version="",
    remove_scripts=False,
    extra_metadata=None,
    remove_fields=(),
    dependency_manifests=(),
):
    package = json.loads(Path(source).read_text(encoding="utf-8"))
    if not isinstance(package, dict):
        raise ValueError("App package manifest must be a JSON object")
    if extra_metadata:
        overlay = json.loads(Path(extra_metadata).read_text(encoding="utf-8"))
        if not isinstance(overlay, dict):
            raise ValueError("extra_metadata must be a JSON object")
        _merge(package, overlay)
    seen = set()
    for manifest in dependency_manifests:
        dependency = json.loads(Path(manifest).read_text(encoding="utf-8"))
        if (
            not isinstance(dependency, dict)
            or not isinstance(dependency.get("name"), str)
            or not dependency["name"]
        ):
            raise ValueError("Dependency manifest requires a package name")
        name = dependency["name"]
        if name in seen:
            raise ValueError("Duplicate dependency manifest: " + name)
        seen.add(name)
        dependency_version = _version(dependency.get("version"))
        matched = False
        for section in ("dependencies", "optionalDependencies"):
            if section in package and not isinstance(package[section], dict):
                raise ValueError(section + " must be a JSON object")
            if name in package.get(section, {}):
                package[section][name] = dependency_version
                matched = True
        if not matched:
            raise ValueError(
                "Dependency manifest is not a declared production dependency: " + name
            )
    if not isinstance(remove_fields, (list, tuple)) or not all(
        isinstance(field, str) and field for field in remove_fields
    ):
        raise ValueError("remove_fields must contain nonempty top-level field names")
    for field in remove_fields:
        package.pop(field, None)
    package["version"] = _version(version or package.get("version"))
    if remove_scripts:
        package.pop("scripts", None)
    Path(output).write_text(
        json.dumps(package, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    package_json(
        sys.argv[1],
        sys.argv[2],
        sys.argv[3],
        sys.argv[4] == "1",
        sys.argv[5],
        json.loads(sys.argv[6]),
        json.loads(sys.argv[7]),
    )
