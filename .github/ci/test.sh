#!/usr/bin/env bash
# Tests Linux assembly and the BCR consumer, then checks Starlark formatting.
# BuildBuddy Workflows runs this and supplies credentials.
set -euo pipefail

root=$PWD
work=$(mktemp -d)
flags=("--downloader_config=$root/tools/ci/public-downloader.cfg" "--distdir=$work/distdir")
# Only post-merge builds may write the cache that main reads.
if [[ "${GIT_PR_NUMBER:-}" == 0 && "${GIT_BRANCH:-}" == main ]]; then
  flags+=(--remote_upload_local_results)
else
  flags+=(--remote_instance_name=pr --noremote_upload_local_results)
fi
# Repository contents may retain toolchain symlinks into previous agents.
if [[ "$(cat .bazelversion)" == 9.* ]]; then
  flags+=(--repo_contents_cache=)
fi

mkdir "$work/distdir"
python3 tools/ci/prefetch_signing_sources.py "$work/distdir"
bazel test --config=bb-workflow "${flags[@]}" --test_output=errors //...

# Format and lint all Starlark files, then fail on any diff.
# Pass files explicitly; buildifier 8.2.1's -r skips *.BUILD.bazel.
find "$root" -path "$root/bazel-*" -prune -o -path "$root/.git" -prune -o -type f \( -name '*.bazel' -o -name '*.bzl' -o -name BUILD -o -name WORKSPACE \) -print0 |
  xargs -0 bazel run --config=bb-workflow "${flags[@]}" @buildifier_prebuilt//:buildifier -- -mode=fix -lint=fix
git diff --exit-code -- '*.bazel' '*.bzl'
bazel shutdown

# The consumer has no remote execution config, so it builds on this machine.
cd bcr_test
flags+=(--@rules_python//python/config_settings:bootstrap_impl=script)
bazel "--output_base=$work/bcr" test "${flags[@]}" --test_output=errors //...
bazel "--output_base=$work/bcr" build --nobuild "${flags[@]}" \
  :deb_analysis :rpm_analysis :addon_analysis :notarization_analysis :signing_analysis
