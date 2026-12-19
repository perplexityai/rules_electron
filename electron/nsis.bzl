"""Windows installers from declared apps and execution tools."""

load(":defs.bzl", "ElectronAppInfo")

ElectronNsisToolInfo = provider(
    doc = "Execution makensis and its declared NSISDIR tree.",
    fields = {"compiler": "Compiler executable.", "runner": "Compiler runfiles.", "data": "NSISDIR tree."},
)

def _tool_impl(ctx):
    files = ctx.attr.data[DefaultInfo].files.to_list()
    if len(files) != 1 or not files[0].is_directory:
        fail("data must provide one NSISDIR tree")
    runner = ctx.attr.compiler[DefaultInfo].files_to_run
    return [
        ElectronNsisToolInfo(
            compiler = ctx.executable.compiler,
            runner = runner if runner.executable else ctx.executable.compiler,
            data = files[0],
        ),
        DefaultInfo(files = depset([files[0]], transitive = [ctx.attr.compiler[DefaultInfo].files])),
    ]

electron_nsis_tool = rule(
    implementation = _tool_impl,
    attrs = {
        "compiler": attr.label(mandatory = True, executable = True, allow_single_file = True, cfg = "exec"),
        "data": attr.label(mandatory = True, cfg = "exec", doc = "Tree containing Include, Stubs, Plugins and Contrib, including the Unicode WinShell plugin for shortcut identity."),
    },
)

def _installer_impl(ctx):
    app = ctx.attr.app[ElectronAppInfo]
    if app.platform != "windows" or not app.artifact.is_directory:
        fail("electron_nsis requires a Windows electron_app directory")
    architecture = None
    for name in ["x64", "arm64"]:
        if ctx.target_platform_has_constraint(getattr(ctx.attr, "_" + name)[platform_common.ConstraintValueInfo]):
            architecture = name
    if not architecture:
        fail("Unsupported NSIS payload architecture")
    tool = ctx.attr.tool[ElectronNsisToolInfo]
    if ctx.file.license and ctx.attr.licenses:
        fail("license and licenses are mutually exclusive")
    licenses = []
    license_inputs = []
    for target, locale in ctx.attr.licenses.items():
        files = target[DefaultInfo].files.to_list()
        if len(files) != 1 or files[0].is_directory:
            fail("Each license must provide one text or RTF file")
        licenses.append({"source": files[0].path, "locale": locale})
        license_inputs.append(files[0])
    manifest = ctx.actions.declare_file(ctx.label.name + ".json")
    output = ctx.actions.declare_file(ctx.label.name + ".exe")
    script = ctx.actions.declare_file(ctx.label.name + ".nsi")
    directories = getattr(app, "directory_manifest", None)
    ctx.actions.write(manifest, json.encode({
        "app": app.artifact.path,
        "directory_manifest": directories.path if directories else "",
        "package_json": app.package_json.path,
        "build_version": getattr(app, "build_version", ""),
        "build_number": getattr(app, "build_number", ""),
        "app_id": app.app_id,
        "product_name": app.product_name,
        "executable_name": app.executable_name,
        "compiler": tool.compiler.path,
        "data": tool.data.path,
        "protocols": ctx.attr.protocols,
        "file_associations": ctx.attr.file_associations,
        "file_association_icons": ctx.attr.file_association_icons,
        "file_association_verbs": ctx.attr.file_association_verbs,
        "file_association_verb_labels": ctx.attr.file_association_verb_labels,
        "app_user_model_id": ctx.attr.app_user_model_id,
        "installer_icon": ctx.file.installer_icon.path if ctx.file.installer_icon else "",
        "uninstaller_icon": ctx.file.uninstaller_icon.path if ctx.file.uninstaller_icon else "",
        "license": ctx.file.license.path if ctx.file.license else "",
        "licenses": licenses,
        "license_default_language": ctx.attr.license_default_language,
        "desktop_shortcut": ctx.attr.desktop_shortcut,
        "verify_reproducible": ctx.attr.verify_reproducible,
        "compression": ctx.attr.compression,
        "updater_cache_name": ctx.attr.updater_cache_name,
        "architecture": architecture,
        "installation_scope": ctx.attr.installation_scope,
    }))
    ctx.actions.run(
        executable = ctx.executable._packager,
        arguments = [manifest.path, output.path, script.path],
        inputs = [manifest, app.artifact, app.package_json, tool.data] + ([directories] if directories else []) + ([ctx.file.installer_icon] if ctx.file.installer_icon else []) + ([ctx.file.uninstaller_icon] if ctx.file.uninstaller_icon else []) + ([ctx.file.license] if ctx.file.license else []) + license_inputs,
        tools = [tool.runner],
        outputs = [output, script],
        mnemonic = "ElectronNsis",
        progress_message = "Building Windows installer %{label}",
    )
    return [DefaultInfo(files = depset([output])), OutputGroupInfo(script = depset([script]))]

electron_nsis = rule(
    implementation = _installer_impl,
    attrs = {
        "app": attr.label(mandatory = True, providers = [ElectronAppInfo]),
        "tool": attr.label(mandatory = True, providers = [ElectronNsisToolInfo], cfg = "exec"),
        "installation_scope": attr.string(default = "user", values = ["user", "machine"], doc = "Machine scope requires elevation, uses Program Files and HKLM; user scope uses LocalAppData and HKCU."),
        "protocols": attr.string_list(doc = "URI schemes in the selected installation scope; existing foreign registrations cause installation to fail."),
        "file_associations": attr.string_dict(doc = "Lowercase extensions (including dot) mapped to descriptions. Registers Open With and Default Apps handlers in the selected scope; preserves user defaults."),
        "file_association_icons": attr.string_dict(doc = "Registered extensions mapped to app-relative ICO files already included in the app payload."),
        "file_association_verbs": attr.string_list_dict(doc = "Registered extensions mapped to extra lowercase shell verbs. Launches the app with --file-association-verb=NAME and the document path; open remains the default."),
        "file_association_verb_labels": attr.string_dict(doc = "Optional display labels for declared extra verbs, keyed by verb name."),
        "desktop_shortcut": attr.bool(default = False),
        "app_user_model_id": attr.string(doc = "Shortcut AppUserModelID; defaults to the app ID. Match app.setAppUserModelId at runtime."),
        "installer_icon": attr.label(allow_single_file = [".ico"], doc = "Declared installer ICO; empty uses the NSIS default."),
        "uninstaller_icon": attr.label(allow_single_file = [".ico"], doc = "Declared uninstaller ICO; empty uses the NSIS default."),
        "license": attr.label(allow_single_file = [".txt", ".rtf"], doc = "Declared UTF-8 text or RTF agreement. Interactive installation requires explicit acceptance; silent installs and updates skip pages."),
        "licenses": attr.label_keyed_string_dict(allow_files = [".txt", ".rtf"], doc = "Declared license files mapped to locales. Mutually exclusive with license. Multiple locales show a language selector during interactive installation."),
        "license_default_language": attr.string(default = "en_US", doc = "Fallback locale for licenses; must be declared. Windows UI language selects the initial locale when available."),
        "compression": attr.string(default = "lzma", values = ["lzma", "zlib", "bzip2", "off"]),
        "updater_cache_name": attr.string(doc = "Stable app-update.yml cache name; seed current installer for differential updates."),
        "verify_reproducible": attr.bool(default = False, doc = "Compile twice in different directories and require identical installer bytes."),
        "_packager": attr.label(default = Label("//electron/private:nsis_packager"), executable = True, cfg = "exec"),
        "_x64": attr.label(default = Label("@platforms//cpu:x86_64")),
        "_arm64": attr.label(default = Label("@platforms//cpu:aarch64")),
    },
    doc = "Build an unsigned NSIS installer/uninstaller. Release signing follows packaging.",
)
