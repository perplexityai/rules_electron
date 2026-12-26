# CI

[BuildBuddy Workflows](../../buildbuddy.yaml) runs the Linux tests with remote execution.
BuildBuddy supplies its own credentials, so this repository needs no BuildBuddy key.
Pull requests use a separate remote cache from `main`.
Local users can supply credentials in ignored `.bazelrc.user`.

[GitHub Actions](../../.github/workflows/ci.yml) cross-builds the apps without a BuildBuddy key and stores four archives as artifacts.
Native smoke jobs consume artifacts from that same workflow run; Linux x64, macOS ARM64 and Windows x64/ARM64 hosts execute them without Bazel.
Linux ARM64 remains cross-build only.
Use "Re-run jobs" to repeat native smokes.

The `CI` check requires the BuildBuddy tests, cross-builds and all four native smoke jobs to succeed.
Electron comes from the example's integrity-pinned official prebuilts; no source-overlay checkout or source-runtime build is part of this pipeline.
Packaging tools and native addons still use declared Bazel toolchains.
Releases must not use the public CI action cache as a trusted release cache.
