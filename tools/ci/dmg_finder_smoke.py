"""Read BB-generated DMG settings through the matching native Finder."""

import base64
import json
import platform
import plistlib
import re
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

_RE_1 = re.compile(r"\((-?\d+)\)")
_RE_2 = re.compile(r"Finder smoke stage (\d+)")

SCRIPT = """
on run argv
    set targetFolder to (POSIX file (item 1 of argv)) as alias
    set expectedBackground to item 2 of argv
    set targetWindow to missing value
    set stage to 1
    tell application "Finder"
        try
            activate
            open targetFolder
            set targetWindow to container window of targetFolder
            delay 1
            set viewSettings to icon view options of targetWindow
            set stage to 2
            set pictureMatches to false
            set pictureError to 0
            if expectedBackground is not "" then
                try
                    set pictureFile to background picture of viewSettings
                    set stage to 3
                    set pictureAlias to pictureFile as alias
                    set stage to 4
                    set pictureMatches to (POSIX path of pictureAlias) is expectedBackground
                on error messageText number messageNumber
                    set pictureError to messageNumber
                end try
            end if
            set stage to 5
            set snapshot to {(current view of targetWindow is icon view), bounds of targetWindow, toolbar visible of targetWindow, statusbar visible of targetWindow, icon size of viewSettings, text size of viewSettings, position of item "Sample Desktop.app" of targetFolder, position of item "Applications" of targetFolder, pictureMatches, pictureError, bounds of window of desktop}
            set stage to 6
            do shell script "/usr/sbin/screencapture -x -o -l " & (id of targetWindow) & " " & quoted form of (item 3 of argv)
            close targetWindow
            return snapshot
        on error messageText number messageNumber
            if targetWindow is not missing value then close targetWindow
            error ("Finder smoke stage " & stage) number messageNumber
        end try
    end tell
end run
"""

ICON_SCRIPT = """
ObjC.import('AppKit');
function sample(path) {
    const image = $.NSWorkspace.sharedWorkspace.iconForFile($(path));
    const bitmap = $.NSBitmapImageRep.imageRepWithData(image.TIFFRepresentation);
    const width = Number(bitmap.pixelsWide), height = Number(bitmap.pixelsHigh);
    const samples = [];
    for (const x of [0.25, 0.5, 0.75]) {
        for (const y of [0.25, 0.5, 0.75]) {
            const color = bitmap.colorAtXY(Math.floor(width * x), Math.floor(height * y))
                .colorUsingColorSpace($.NSColorSpace.sRGBColorSpace);
            samples.push([color.redComponent, color.greenComponent, color.blueComponent, color.alphaComponent]
                .map(value => Math.round(Number(value) * 255)));
        }
    }
    return {width, height, samples};
}
function run(argv) {
    return JSON.stringify({volume: sample(argv[0]), application: sample(argv[1])});
}
"""


BACKGROUND_SCRIPT = """
ObjC.import('AppKit');
function sample(path) {
    const image = $.NSImage.alloc.initWithContentsOfFile($(path));
    const bitmap = $.NSBitmapImageRep.imageRepWithData(image.TIFFRepresentation);
    const width = Number(bitmap.pixelsWide), height = Number(bitmap.pixelsHigh);
    const samples = [];
    for (const y of [0.25, 0.5, 0.75]) {
        const color = bitmap.colorAtXY(Math.floor(width * 0.5), Math.floor(height * y))
            .colorUsingColorSpace($.NSColorSpace.sRGBColorSpace);
        samples.push([color.redComponent, color.greenComponent, color.blueComponent, color.alphaComponent]
            .map(value => Math.round(Number(value) * 255)));
    }
    return {width, height, samples};
}
function run(argv) {
    return JSON.stringify({screenshot: sample(argv[0]), reference: sample(argv[1])});
}
"""


NATIVE_ALIAS_SCRIPT = r"""
ObjC.import('Foundation');
function run(argv) {
    const path = argv[0].replace(/\\/g, '\\\\').replace(/"/g, '\\"');
    const script = $.NSAppleScript.alloc.initWithSource($('return (POSIX file "' + path + '") as alias'));
    const error = Ref();
    const descriptor = script.executeAndReturnError(error);
    if (!descriptor || descriptor.isNil()) return JSON.stringify({status: 0});
    const generatedData = $.NSData.alloc.initWithBase64EncodedStringOptions($(argv[1]), 0);
    const generated = $.NSAppleEventDescriptor.descriptorWithDescriptorTypeData(0x616c6973, generatedData);
    const expected = $.NSURL.fileURLWithPath($(argv[0])).URLByResolvingSymlinksInPath;
    function matches(value) {
        return !!value && !value.isNil()
            && ObjC.unwrap(value.URLByResolvingSymlinksInPath.path) === ObjC.unwrap(expected.path);
    }
    return JSON.stringify({status: 1, type: Number(descriptor.descriptorType),
        generated_resolved: matches(generated.fileURLValue), native_resolved: matches(descriptor.fileURLValue),
        data: ObjC.unwrap(descriptor.data.base64EncodedStringWithOptions(0))});
}
"""


def background_record(path):
    data = Path(path).read_bytes()
    marker = struct.pack(">I", 1) + ".".encode("utf-16be") + b"icvpblob"
    offset = data.find(marker)
    if len(data) > 1024**2 or offset < 0 or data.find(marker, offset + 1) >= 0:
        raise RuntimeError("DMG_FINDER_METADATA_INVALID")
    offset += len(marker)
    if offset + 4 > len(data):
        raise RuntimeError("DMG_FINDER_METADATA_INVALID")
    length = struct.unpack_from(">I", data, offset)[0]
    if not 0 < length <= len(data) - offset - 4:
        raise RuntimeError("DMG_FINDER_METADATA_INVALID")
    settings = plistlib.loads(data[offset + 4 : offset + 4 + length])
    alias = settings.get("backgroundImageAlias")
    if (
        settings.get("backgroundType") != 2
        or not isinstance(alias, bytes)
        or not 150 <= len(alias) <= 65535
    ):
        raise RuntimeError("DMG_FINDER_BACKGROUND_METADATA_INVALID")
    return alias


def report_native_alias(path, alias):
    result = subprocess.run(
        [
            "/usr/bin/osascript",
            "-l",
            "JavaScript",
            "-e",
            NATIVE_ALIAS_SCRIPT,
            str(path),
            base64.b64encode(alias).decode("ascii"),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode or len(result.stdout) > 1024**2:
        print("DMG_NATIVE_ALIAS_UNAVAILABLE", flush=True)
        return
    try:
        record = json.loads(result.stdout)
        data = base64.b64decode(record.get("data", ""), validate=True)
    except (ValueError, TypeError):
        print("DMG_NATIVE_ALIAS_RESPONSE_INVALID", flush=True)
        return
    observed = {"descriptor_type": record.get("type", 0), "bytes": len(data)}
    for field in ("generated_resolved", "native_resolved"):
        if type(record.get(field)) is bool:
            observed[field] = record[field]
    if (
        record.get("type") == 0x616C6973
        and len(data) >= 150
        and struct.unpack_from(">H", data, 6)[0] == 2
    ):
        observed.update(
            version=2,
            volume_date=struct.unpack_from(">I", data, 38)[0],
            filesystem_type=struct.unpack_from(">H", data, 42)[0],
            disk_type=struct.unpack_from(">H", data, 44)[0],
            folder_id=struct.unpack_from(">I", data, 46)[0],
            file_id=struct.unpack_from(">I", data, 114)[0],
            file_date=struct.unpack_from(">I", data, 118)[0],
            levels_from=struct.unpack_from(">h", data, 130)[0],
            levels_to=struct.unpack_from(">h", data, 132)[0],
            volume_flags=struct.unpack_from(">I", data, 134)[0],
            filesystem_id=struct.unpack_from(">H", data, 138)[0],
        )
        offset, tags = 150, []
        while offset + 4 <= len(data):
            tag, length = struct.unpack_from(">hH", data, offset)
            offset += 4
            if tag == -1 or offset + length > len(data):
                break
            tags.append([tag, length])
            if tag == 15 and length >= 2:
                observed["volume_name_matches"] = (
                    data[offset + 2 : offset + length].decode("utf-16be")
                    == "Sample Desktop"
                )
            if tag == 18:
                observed["relative_path_matches"] = (
                    data[offset : offset + length] == b"/.background.png"
                )
            offset += length + (length & 1)
        observed["tag_lengths"] = tags
    print(
        "DMG_NATIVE_ALIAS_OBSERVED " + json.dumps(observed, sort_keys=True), flush=True
    )
    return (
        record.get("generated_resolved") is True
        and record.get("native_resolved") is True
    )


def check_layout(mount):
    if platform.system() != "Darwin" or platform.machine().lower() != "arm64":
        raise ValueError("Finder smoke requires matching macOS ARM64 host")
    mount = Path(mount).resolve(strict=True)
    if not (mount / ".DS_Store").is_file():
        raise ValueError("Missing BB-generated Finder metadata")
    background = mount / ".background.png"
    if not background.is_file():
        raise ValueError("Missing BB-generated Finder background")
    if not report_native_alias(background, background_record(mount / ".DS_Store")):
        raise RuntimeError("DMG_BACKGROUND_ALIAS_UNRESOLVED")
    with tempfile.TemporaryDirectory(prefix="rules-electron-finder-") as temporary:
        screenshot = Path(temporary) / "finder.png"
        result = subprocess.run(
            [
                "/usr/bin/osascript",
                "-s",
                "s",
                "-e",
                SCRIPT,
                str(mount),
                str(background),
                str(screenshot),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        rendered = None
        if not result.returncode:
            rendered = subprocess.run(
                [
                    "/usr/bin/osascript",
                    "-l",
                    "JavaScript",
                    "-e",
                    BACKGROUND_SCRIPT,
                    str(screenshot),
                    str(background),
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
    if result.returncode:
        if "-1743" in result.stderr:
            raise RuntimeError("FINDER_AUTOMATION_DENIED")
        codes = _RE_1.findall(result.stderr)
        stages = _RE_2.findall(result.stderr)
        raise RuntimeError(
            "FINDER_LAYOUT_SCRIPT_FAILED "
            + ",".join(codes)
            + " stage="
            + ",".join(stages)
        )
    try:
        values = json.loads(result.stdout.replace("{", "[").replace("}", "]"))
    except ValueError:
        raise RuntimeError("FINDER_LAYOUT_RESPONSE_INVALID") from None
    expected = {
        "icon_view": True,
        "bounds": None,
        "toolbar": False,
        "statusbar": False,
        "icon_size": 112,
        "text_size": 12,
        "app_position": [140, 160],
        "applications_position": [460, 160],
    }
    columns = [*expected, "background_picture", "background_error"]
    if (
        not isinstance(values, list)
        or len(values) != len(columns) + 1
        or any(
            type(value) not in (int, float, bool)
            for item in values
            for value in (item if isinstance(item, list) else [item])
        )
    ):
        raise RuntimeError("FINDER_LAYOUT_RESPONSE_INVALID")
    display = values[-1]
    if not isinstance(display, list) or len(display) != 4 or display[3] <= display[1]:
        raise RuntimeError("FINDER_LAYOUT_DISPLAY_INVALID")
    # Finder stores Cocoa coordinates; AppleScript reports top-left bounds.
    expected["bounds"] = [120, display[3] - 140 - 360, 720, display[3] - 140]
    observed = dict(zip(columns, values[:-1]))
    observed["display_bounds"] = display
    print("DMG_FINDER_OBSERVED " + json.dumps(observed, sort_keys=True), flush=True)
    failures = [name for name, value in expected.items() if observed[name] != value]
    if failures:
        raise RuntimeError("FINDER_LAYOUT_FAILED " + ",".join(failures))
    print("DMG_FINDER_LAYOUT_OK", flush=True)
    assert rendered is not None
    if rendered.returncode:
        raise RuntimeError("DMG_BACKGROUND_RENDER_READ_FAILED")
    images = json.loads(rendered.stdout)
    if set(images) != {"screenshot", "reference"}:
        raise RuntimeError("DMG_BACKGROUND_RENDER_RESPONSE_INVALID")
    for image in images.values():
        if (
            set(image) != {"width", "height", "samples"}
            or any(
                type(image[key]) is not int or not 1 <= image[key] <= 4096
                for key in ("width", "height")
            )
            or not isinstance(image["samples"], list)
            or len(image["samples"]) != 3
            or any(
                not isinstance(row, list)
                or len(row) != 4
                or any(type(value) is not int or not 0 <= value <= 255 for value in row)
                for row in image["samples"]
            )
        ):
            raise RuntimeError("DMG_BACKGROUND_RENDER_RESPONSE_INVALID")
    print(
        "DMG_BACKGROUND_RENDER_OBSERVED " + json.dumps(images, sort_keys=True),
        flush=True,
    )
    if images["screenshot"]["samples"] != images["reference"]["samples"]:
        raise RuntimeError("DMG_BACKGROUND_RENDER_PIXELS_MISMATCH")
    print("DMG_FINDER_BACKGROUND_OK", flush=True)
    if not (mount / ".VolumeIcon.icns").is_file():
        raise ValueError("Missing BB-generated volume icon")
    bundle = mount / "Sample Desktop.app"
    info = plistlib.loads((bundle / "Contents/Info.plist").read_bytes())
    name = info["CFBundleIconFile"]
    if Path(name).name != name:
        raise ValueError("Unexpected fixture icon path")
    if not name.endswith(".icns"):
        name += ".icns"
    if (mount / ".VolumeIcon.icns").read_bytes() != (
        bundle / "Contents/Resources" / name
    ).read_bytes():
        raise ValueError("Volume/reference icon bytes differ")
    icon = subprocess.run(
        [
            "/usr/bin/osascript",
            "-l",
            "JavaScript",
            "-e",
            ICON_SCRIPT,
            str(mount),
            str(bundle),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if icon.returncode:
        raise RuntimeError("DMG_VOLUME_ICON_READ_FAILED")
    rendered = json.loads(icon.stdout)
    if set(rendered) != {"volume", "application"}:
        raise RuntimeError("DMG_VOLUME_ICON_RESPONSE_INVALID")
    for image in rendered.values():
        if (
            set(image) != {"width", "height", "samples"}
            or any(
                type(image[key]) is not int or not 1 <= image[key] <= 4096
                for key in ("width", "height")
            )
            or len(image["samples"]) != 9
            or any(
                not isinstance(row, list)
                or len(row) != 4
                or any(type(value) is not int or not 0 <= value <= 255 for value in row)
                for row in image["samples"]
            )
        ):
            raise RuntimeError("DMG_VOLUME_ICON_RESPONSE_INVALID")
    print(
        "DMG_VOLUME_ICON_OBSERVED " + json.dumps(rendered, sort_keys=True), flush=True
    )
    if rendered["volume"]["samples"] != rendered["application"]["samples"]:
        raise RuntimeError("DMG_VOLUME_ICON_PIXELS_MISMATCH")
    print("DMG_VOLUME_ICON_OK", flush=True)


if __name__ == "__main__":
    check_layout(sys.argv[1])
