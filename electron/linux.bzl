"""Linux packages from assembled Electron apps."""

load("@rules_pkg//pkg:deb.bzl", "pkg_deb")
load(":defs.bzl", "ElectronAppInfo")

def _xz_resources(_os, _inputs):
    return {"cpu": 8, "memory": 2048}

def _xz_large_resources(_os, _inputs):
    return {"cpu": 8, "memory": 8192}

def _zstd_resources(_os, _inputs):
    return {"cpu": 4, "memory": 2048}

def _payload_impl(ctx):
    app = ctx.attr.app[ElectronAppInfo]
    if app.platform != "linux":
        fail("electron_deb requires an assembled Linux app")
    if ctx.attr.compression == "xz" and not ctx.executable.xz:
        fail("XZ payloads require a declared execution tool")
    if ctx.attr.compression == "zstd" and not ctx.executable.zstd:
        fail("ZSTD payloads require a declared execution tool")
    architecture = None
    for name in ["amd64", "arm64"]:
        if ctx.target_platform_has_constraint(getattr(ctx.attr, "_" + name)[platform_common.ConstraintValueInfo]):
            architecture = name
    if not architecture:
        fail("Unsupported DEB target architecture")
    extra_inputs = []
    payload_files = []
    for target, path in ctx.attr.payload_files.items():
        files = target[DefaultInfo].files.to_list()
        if len(files) != 1:
            fail("Each icon mapping requires exactly one file")
        extra_inputs.append(files[0])
        payload_files.append({"source": files[0].path, "path": path})
    icons = []
    for target, size in ctx.attr.icons.items():
        files = target[DefaultInfo].files.to_list()
        if len(files) != 1:
            fail("Each icon mapping requires exactly one file")
        extra_inputs.append(files[0])
        icons.append({"source": files[0].path, "size": size})
    file_association_icons = []
    for target, mime in ctx.attr.file_association_icons.items():
        files = target[DefaultInfo].files.to_list()
        if len(files) != 1:
            fail("Each icon mapping requires exactly one file")
        extra_inputs.append(files[0])
        file_association_icons.append({"source": files[0].path, "mime_type": mime})
    manifest = ctx.actions.declare_file(ctx.label.name + ".json")
    directories = getattr(app, "directory_manifest", None)
    ctx.actions.write(manifest, json.encode({
        "app": app.artifact.path,
        "app_is_tree": app.artifact.is_directory,
        "compression": ctx.attr.compression,
        "compression_level": ctx.attr.compression_level,
        "xz": ctx.executable.xz.path if ctx.executable.xz else "",
        "zstd": ctx.executable.zstd.path if ctx.executable.zstd else "",
        "directory_manifest": directories.path if directories else "",
        "setuid_sandbox": ctx.attr.setuid_sandbox,
        "package_type": ctx.attr.package_type,
        "package_json": app.package_json.path,
        "app_id": app.app_id,
        "install_directory": ctx.attr.install_directory,
        "desktop_id": ctx.attr.desktop_id,
        "startup_wm_class": ctx.attr.startup_wm_class,
        "payload_files": payload_files,
        "product_name": app.product_name,
        "executable_name": app.executable_name,
        "architecture": architecture,
        "revision": (ctx.attr.revision or getattr(app, "build_number", "") or "1") if ctx.attr.include_revision else "",
        "bin_wrapper": ctx.attr.bin_wrapper,
        "description": ctx.attr.description,
        "categories": ctx.attr.categories,
        "protocols": ctx.attr.protocols,
        "file_associations": ctx.attr.file_associations,
        "icons": icons,
        "file_association_icons": file_association_icons,
    }))
    tools = []
    if ctx.attr.xz:
        tools.append(ctx.attr.xz[DefaultInfo].files_to_run)
    if ctx.attr.zstd:
        tools.append(ctx.attr.zstd[DefaultInfo].files_to_run)
    resource_set = None
    if ctx.attr.compression == "xz":
        resource_set = _xz_resources if ctx.attr.compression_level <= 6 else _xz_large_resources
    elif ctx.attr.compression == "zstd":
        resource_set = _zstd_resources
    ctx.actions.run(
        executable = ctx.executable._payload,
        arguments = [manifest.path, ctx.outputs.tar.path, ctx.outputs.version.path],
        inputs = [manifest, app.artifact, app.package_json] + ([directories] if directories else []) + extra_inputs,
        outputs = [ctx.outputs.tar, ctx.outputs.version],
        tools = tools,
        resource_set = resource_set,
        mnemonic = "ElectronLinuxPayload",
        progress_message = "Packaging Electron Linux payload %{label}",
    )

_linux_payload = rule(
    implementation = _payload_impl,
    attrs = {
        "app": attr.label(mandatory = True, providers = [ElectronAppInfo]),
        "compression": attr.string(default = "gzip", values = ["gzip", "xz", "zstd"]),
        "compression_level": attr.int(default = 9),
        "extension": attr.string(default = "gz"),
        "xz": attr.label(executable = True, cfg = "exec", allow_single_file = True),
        "zstd": attr.label(executable = True, cfg = "exec", allow_single_file = True),
        "revision": attr.string(),
        "include_revision": attr.bool(default = True),
        "bin_wrapper": attr.bool(default = True),
        "install_directory": attr.string(),
        "desktop_id": attr.string(),
        "startup_wm_class": attr.string(),
        "payload_files": attr.label_keyed_string_dict(allow_files = True),
        "setuid_sandbox": attr.bool(default = False),
        "package_type": attr.string(default = "deb", values = ["deb", "rpm"]),
        "description": attr.string(mandatory = True),
        "categories": attr.string_list(default = ["Utility"]),
        "protocols": attr.string_list(),
        "file_associations": attr.string_list_dict(doc = "MIME types mapped to filename globs, e.g. application/x-example: [*.example]."),
        "icons": attr.label_keyed_string_dict(allow_files = True, doc = "PNG labels mapped to pixel sizes, or SVG to scalable."),
        "file_association_icons": attr.label_keyed_string_dict(allow_files = True, doc = "Declared PNG/SVG icons mapped to registered MIME types. PNG dimensions choose the hicolor size; SVG is scalable."),
        "_amd64": attr.label(default = Label("@platforms//cpu:x86_64")),
        "_arm64": attr.label(default = Label("@platforms//cpu:aarch64")),
        "_payload": attr.label(default = Label("//electron/private:linux_payload"), executable = True, cfg = "exec"),
    },
    outputs = {"tar": "%{name}.tar.%{extension}", "version": "%{name}.version"},
)

def electron_deb(name, app, package_name, maintainer, description, depends, revision = None, icons = {}, protocols = [], file_associations = {}, categories = ["Utility"], preinst = None, postinst = None, prerm = None, postrm = None, setuid_sandbox = False, file_association_icons = {}, install_directory = "", payload_files = {}, desktop_id = "", startup_wm_class = "", bin_wrapper = True, compression = "gzip", compression_level = 9, xz = None, zstd = None, **kwargs):
    """Build a DEB with desktop integration; scripts are declared inputs, never run during packaging.

    Args:
        name: Target name.
        app: electron_app target.
        package_name: Debian package identifier.
        maintainer: Maintainer identity.
        description: Package description and desktop comment.
        depends: Explicit Debian runtime dependencies.
        revision: Debian revision; defaults to app build_number, then 1. Pass "" to omit the revision suffix.
        icons: PNG sizes or scalable SVG mappings.
        protocols: URI schemes registered by the desktop entry.
        file_associations: MIME types and filename globs.
        categories: Desktop categories.
        preinst: Optional declared maintainer script.
        postinst: Optional declared maintainer script.
        prerm: Optional declared maintainer script.
        postrm: Optional declared maintainer script.
        setuid_sandbox: Install a matching chrome-sandbox ELF helper as root:root 4755.
        file_association_icons: PNG/SVG labels mapped to registered MIME types.
        install_directory: Package-root-relative app directory; defaults to opt/<app_id>.
        payload_files: Declared files mapped to package-root-relative destinations, such as service units.
        desktop_id: Desktop entry and icon identifier; defaults to app_id.
        startup_wm_class: Window class matched by the desktop shell; defaults to package name.
        bin_wrapper: Emit a /usr/bin/<executable_name> launcher wrapper script; set False when managed by maintainer scripts.
        compression: gzip, xz, or zstd payload compression.
        compression_level: Compressor level (0 through 9 for gzip/xz; 1 through 19 for zstd).
        xz: Optional execution tool override; xz compression defaults to the native Bazel XZ CLI.
        zstd: Optional execution tool override; zstd compression defaults to the native Bazel ZSTD CLI.
        **kwargs: Standard target attributes, including visibility.
    """
    compatible = [Label("@platforms//os:linux")] + kwargs.pop("target_compatible_with", [])
    extension = {"gzip": "gz", "xz": "xz", "zstd": "zst"}.get(compression)
    if not extension:
        fail("Unsupported compression: " + compression)
    _linux_payload(
        name = name + "_payload",
        app = app,
        compression = compression,
        compression_level = compression_level,
        extension = extension,
        xz = (xz or Label("@xz//:xz")) if compression == "xz" else None,
        zstd = (zstd or Label("@zstd//:zstd_cli")) if compression == "zstd" else None,
        revision = revision or "",
        include_revision = revision != "",
        bin_wrapper = bin_wrapper,
        description = description,
        icons = icons,
        file_association_icons = file_association_icons,
        protocols = protocols,
        file_associations = file_associations,
        categories = categories,
        setuid_sandbox = setuid_sandbox,
        install_directory = install_directory,
        payload_files = payload_files,
        desktop_id = desktop_id,
        startup_wm_class = startup_wm_class,
        tags = kwargs.get("tags"),
        target_compatible_with = compatible,
    )
    pkg_deb(
        name = name,
        out = "_" + name + ".deb",
        package_file_name = name + ".deb",
        data = ":" + name + "_payload.tar." + extension,
        version_file = ":" + name + "_payload.version",
        architecture = select({
            Label("@platforms//cpu:x86_64"): "amd64",
            Label("@platforms//cpu:aarch64"): "arm64",
        }),
        package = package_name,
        maintainer = maintainer,
        description = description,
        depends = depends,
        preinst = preinst,
        postinst = postinst or Label("//electron/private:linux-maintainer.sh"),
        prerm = prerm,
        postrm = postrm or Label("//electron/private:linux-maintainer.sh"),
        section = "utils",
        priority = "optional",
        target_compatible_with = compatible,
        **kwargs
    )

def _rpm_impl(ctx):
    app = ctx.attr.app[ElectronAppInfo]
    architecture = None
    for name in ["x86_64", "aarch64"]:
        if ctx.target_platform_has_constraint(getattr(ctx.attr, "_" + name)[platform_common.ConstraintValueInfo]):
            architecture = name
    if not architecture or app.platform != "linux":
        fail("electron_rpm requires a Linux x86_64/aarch64 app")
    manifest = ctx.actions.declare_file(ctx.label.name + ".json")
    output = ctx.actions.declare_file(ctx.label.name + ".rpm")
    scripts = {name: getattr(ctx.file, name) for name in ["prein", "postin", "preun", "postun"]}
    ctx.actions.write(manifest, json.encode(dict({
        "payload": ctx.file.payload.path,
        "app_id": app.app_id,
        "package_json": app.package_json.path,
        "package_name": ctx.attr.package_name,
        "architecture": architecture,
        "release": ctx.attr.release or getattr(app, "build_number", "") or "1",
        "summary": ctx.attr.summary,
        "description": ctx.attr.description,
        "license": ctx.attr.license,
        "requires": ctx.attr.requires,
        "maintainer": ctx.attr.maintainer,
    }, **{name: file.path if file else "" for name, file in scripts.items()})))
    ctx.actions.run(
        executable = ctx.executable._packager,
        arguments = [manifest.path, output.path],
        inputs = [manifest, ctx.file.payload, app.package_json] + [file for file in scripts.values() if file],
        outputs = [output],
        mnemonic = "ElectronRpm",
        progress_message = "Building RPM %{label}",
    )
    return [DefaultInfo(files = depset([output]))]

_rpm = rule(
    implementation = _rpm_impl,
    attrs = {
        "app": attr.label(mandatory = True, providers = [ElectronAppInfo]),
        "payload": attr.label(mandatory = True, allow_single_file = [".tar.gz"]),
        "package_name": attr.string(mandatory = True),
        "summary": attr.string(mandatory = True),
        "description": attr.string(mandatory = True),
        "license": attr.string(mandatory = True),
        "requires": attr.string_list(),
        "maintainer": attr.string(),
        "release": attr.string(),
        "prein": attr.label(allow_single_file = True),
        "postin": attr.label(allow_single_file = True),
        "preun": attr.label(allow_single_file = True),
        "postun": attr.label(allow_single_file = True),
        "_packager": attr.label(default = Label("//electron/private:rpm_packager"), executable = True, cfg = "exec"),
        "_x86_64": attr.label(default = Label("@platforms//cpu:x86_64")),
        "_aarch64": attr.label(default = Label("@platforms//cpu:aarch64")),
    },
)

def electron_rpm(name, app, package_name, summary, description, license, requires = [], maintainer = "", release = "", icons = {}, protocols = [], file_associations = {}, file_association_icons = {}, categories = ["Utility"], setuid_sandbox = False, prein = None, postin = None, preun = None, postun = None, **kwargs):
    """Build an unsigned RPM v4; dependencies and install-time scripts are explicit.

    Args:
        name: Target name.
        app: Assembled Linux app.
        package_name: RPM package name.
        summary: Short package summary.
        description: Package and desktop description.
        license: SPDX license expression for the packaged app.
        requires: RPM capabilities, optionally followed by a comparison and version.
        maintainer: Package maintainer identity.
        release: RPM release; defaults to app build_number, then 1.
        icons: PNG size/SVG scalable application icons.
        protocols: URI schemes.
        file_associations: MIME types mapped to filename globs.
        file_association_icons: PNG/SVG labels mapped to registered MIME types.
        categories: Desktop categories.
        setuid_sandbox: Install matching chrome-sandbox as root:root 4755.
        prein: Declared pre-install shell script.
        postin: Declared post-install script; default refreshes desktop/MIME/icon caches.
        preun: Declared pre-uninstall shell script.
        postun: Declared post-uninstall script; default refreshes desktop/MIME/icon caches.
        **kwargs: Standard target attributes.
    """
    compatible = [Label("@platforms//os:linux")] + kwargs.pop("target_compatible_with", [])
    _linux_payload(
        name = name + "_payload",
        app = app,
        revision = release,
        package_type = "rpm",
        description = description,
        icons = icons,
        file_association_icons = file_association_icons,
        protocols = protocols,
        file_associations = file_associations,
        categories = categories,
        setuid_sandbox = setuid_sandbox,
        tags = kwargs.get("tags"),
        target_compatible_with = compatible,
    )
    _rpm(
        name = name,
        app = app,
        payload = ":" + name + "_payload.tar.gz",
        package_name = package_name,
        summary = summary,
        description = description,
        license = license,
        requires = requires,
        maintainer = maintainer,
        release = release,
        prein = prein,
        postin = postin or Label("//electron/private:rpm-maintainer.sh"),
        preun = preun,
        postun = postun or Label("//electron/private:rpm-maintainer.sh"),
        target_compatible_with = compatible,
        **kwargs
    )
