# PlatformIO pre-script: inject the firmware version at build time.
#
# One source, in priority order:
#   1. $MINIPAR_RELEASE_VERSION  set by CI from the semantic-release version
#   2. git describe              dev builds ("v1.7.0-3-gabc123-dirty")
#   3. "0.0.0-dev"               no git or no tags
#
# The value is what `hello`, INFO and the measurement frame report.
Import("env")

import os
import subprocess


def _git_describe():
    try:
        return (
            subprocess.check_output(
                ["git", "describe", "--tags", "--match", "v[0-9]*", "--always", "--dirty"],
                cwd=env["PROJECT_DIR"],
                stderr=subprocess.DEVNULL,
            )
            .decode()
            .strip()
        )
    except Exception:
        return ""


version = os.environ.get("MINIPAR_RELEASE_VERSION", "").strip() or _git_describe() or "0.0.0-dev"
version = version.lstrip("vV")

env.Append(CPPDEFINES=[("MINIPAR_FW_VERSION", env.StringifyMacro(version))])
print("minipar fw version: %s" % version)
