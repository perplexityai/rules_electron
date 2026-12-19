"""Static PIE runtime without changing application compilation settings."""

load("@rules_cc//cc:cc_binary.bzl", "cc_binary")

def _runtime_platform(settings, attr):
    _ = settings
    return {
        "//command_line_option:force_pic": True,
        "//command_line_option:platforms": [str(attr.target_platform)],
    }

_runtime_transition = transition(
    implementation = _runtime_platform,
    inputs = [],
    outputs = ["//command_line_option:force_pic", "//command_line_option:platforms"],
)

def _runtime_impl(ctx):
    output = ctx.actions.declare_file(ctx.label.name)
    ctx.actions.symlink(output = output, target_file = ctx.executable.binary, is_executable = True)
    return [DefaultInfo(executable = output, runfiles = ctx.attr.binary[0][DefaultInfo].default_runfiles)]

_runtime = rule(
    implementation = _runtime_impl,
    executable = True,
    attrs = {
        "binary": attr.label(mandatory = True, executable = True, cfg = _runtime_transition),
        "target_platform": attr.label(mandatory = True),
        "_allowlist_function_transition": attr.label(default = Label("@bazel_tools//tools/allowlists/function_transition_allowlist")),
    },
)

def static_pie_runtime(
        name,
        musl_constraint = Label("@llvm//constraints/libc:musl"),
        linux_x86_64_platform = Label("@llvm//platforms:linux_x86_64_musl"),
        linux_aarch64_platform = Label("@llvm//platforms:linux_aarch64_musl"),
        **kwargs):
    """Build a static PIE Linux binary using a musl platform transition.

    Defaults to `@llvm`'s musl platforms and constraint, which require
    registering `@llvm//toolchain:all` in the root module. Callers using a
    different musl C++ toolchain can override `musl_constraint`,
    `linux_x86_64_platform`, and `linux_aarch64_platform`.
    """
    cc_binary(
        name = name + "_native",
        tags = ["manual"] + kwargs.pop("tags", []),
        target_compatible_with = kwargs.pop("target_compatible_with", []) + ([musl_constraint] if musl_constraint else []),
        **kwargs
    )
    _runtime(
        name = name,
        binary = ":" + name + "_native",
        target_platform = select({
            Label("@platforms//cpu:x86_64"): linux_x86_64_platform,
            Label("@platforms//cpu:aarch64"): linux_aarch64_platform,
        }),
        target_compatible_with = [Label("@platforms//os:linux")],
    )
