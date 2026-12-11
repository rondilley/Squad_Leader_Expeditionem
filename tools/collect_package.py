"""Build the collector on an OpenBSD build host and make a binary package for a host that does not build.

    python tools/collect_package.py --build-host USER@HOST [--ssh-key FILE] [--out dist]

The build host gets a tar of `collector/` and the service files (the same tar as
`tools/collect_deploy.py`) in a temporary directory. It builds `slcollect` and its test program,
runs the tests, and makes the package; then it removes the directory. The package comes back
to the workstation over the same ssh connection:

    dist/slcollect-VERSION-openbsd-RELEASE-MACHINE.tgz
    dist/slcollect-VERSION-openbsd-RELEASE-MACHINE.tgz.sha256
    dist/collect_install.sh              the installer: copy the three files to the host, then
                                         doas sh collect_install.sh

The package holds:

    bin/slcollect, bin/test_slcollect    the program and its tests, built on the build host
    tools/collect_service.sh             the install script, and tools/collect_service/ (rc.d, login.conf, pf)
    docs/COLLECTOR.md                    the runbook
    BUILD_INFO                           the release, machine, compiler, LibreSSL, and the time of the build
    SHA256                               the checksums of the two programs (sha256(1) format)
    INSTALL.txt                          the steps on the target host

The program links to the shared libc and libcrypto of the build host, so the target host must
have the same OpenBSD release and machine. The install script refuses a package of another
release, checks the checksums, and runs the tests of the package on the target host before it
installs the program. A static program is no solution: OpenBSD does not keep its system
interface the same from one release to the next. Nothing on the target host needs a compiler. No key goes in the package:
the install makes the key pair on the target host.

The build host comes from --build-host or the environment variable SL_COLLECT_BUILD_HOST, and
the ssh key from --ssh-key or SL_COLLECT_BUILD_SSH_KEY.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import os
import re
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import collect_deploy  # noqa: E402 - the same source tar as the deploy

TIMEOUT_SECONDS = 900
# The name of the package; the build host fills in the release and the machine.
NAME = re.compile(r"slcollect-[0-9A-Za-z.]+-openbsd-[0-9.]+-[0-9a-z_]+\.tgz")
INSTALL_TEXT = """The collector of Squad Leader Expeditionem, a binary package (docs/COLLECTOR.md).

This package is for OpenBSD RELEASE on MACHINE only. It needs no compiler and no package.

1. Copy the .tgz file to the host, and unpack it:

     tar -xzf PACKAGE.tgz

2. The first time:

     doas rcctl enable smtpd && doas rcctl start smtpd
     doas sh PACKAGE/tools/collect_service.sh install

   For a new version on a host where it is installed:

     doas sh PACKAGE/tools/collect_service.sh update

3. The install writes the public key of the collector. Put it in the game
   (DEFAULT_COLLECTOR_PUBLIC_KEY in src/slcollect/settings.py), with the address of this host.

4. Add the pf anchor lines to /etc/pf.conf if the install gives a warning, and let TCP port 5170 in.
"""
# Runs on the build host with sh. It reads the source tar on its input and writes the package
# to its output; each message goes to stderr.
REMOTE = r"""
set -eu
[ "$(uname -s)" = OpenBSD ] || { echo "the build host is $(uname -s), not OpenBSD" >&2; exit 1; }
work=$(mktemp -d /tmp/slcollect-package.XXXXXXXX)
trap 'rm -rf "$work"' EXIT
mkdir "$work/src"
tar -xzf - -C "$work/src"
cd "$work/src/collector"
make -s slcollect test_slcollect >&2
./test_slcollect test >&2
version=$(./slcollect version | sed 's/^slcollect //')
name="slcollect-$version-openbsd-$(uname -r)-$(uname -m)"
pkg="$work/$name"
mkdir -p "$pkg/bin" "$pkg/docs"
install -m 555 slcollect test_slcollect "$pkg/bin/"
cp -R "$work/src/tools" "$pkg/"
cp "$work/src/docs/COLLECTOR.md" "$pkg/docs/"
{
  echo "name=$name"
  echo "version=$version"
  echo "release=$(uname -r)"
  echo "machine=$(uname -m)"
  echo "kernel=$(uname -v)"
  echo "compiler=$(cc --version | head -n 1)"
  echo "libressl=$(openssl version)"
  echo "built=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "libraries:"
  ldd "$pkg/bin/slcollect" | awk 'NR > 3 && $NF ~ /\.so/ {print "  " $NF}'
} > "$pkg/BUILD_INFO"
(cd "$pkg" && sha256 bin/slcollect bin/test_slcollect > SHA256)
printf '%s' "$INSTALL_TEXT" | sed -e "s/RELEASE/$(uname -r)/" -e "s/MACHINE/$(uname -m)/" -e "s/PACKAGE/$name/g" > "$pkg/INSTALL.txt"
echo "$name" >&2
cd "$work" && tar -czf - "$name"
"""


def ssh_command(host: str, ssh_key: str | None) -> list[str]:
    command = ["ssh", "-o", "BatchMode=yes"]
    if ssh_key:
        command += ["-i", os.path.expanduser(ssh_key)]
    return command + [host, "INSTALL_TEXT=" + _quote(INSTALL_TEXT) + " sh -c " + _quote(REMOTE)]


def _quote(text: str) -> str:
    return "'" + text.replace("'", "'\"'\"'") + "'"


def check_package(data: bytes) -> str:
    """The name of the package; an error when its parts are not all there or a key is in it."""
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        names = tar.getnames()
    tops = {n.split("/", 1)[0] for n in names}
    if len(tops) != 1:
        raise RuntimeError(f"the package has more than one top directory: {sorted(tops)}")
    top = tops.pop()
    if not NAME.fullmatch(top + ".tgz"):
        raise RuntimeError(f"the package name is not valid: {top}")
    for part in ("bin/slcollect", "bin/test_slcollect", "tools/collect_service.sh", "BUILD_INFO", "SHA256", "INSTALL.txt",
                 "docs/COLLECTOR.md", *(f for f in collect_deploy.FILES if f.startswith("tools/collect_service/"))):
        if f"{top}/{part}" not in names:
            raise RuntimeError(f"the package has no {part}")
    keys = [n for n in names if ".key." in n]
    if keys:
        raise RuntimeError(f"a key file in the package: {keys}")
    return top


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--build-host", default=os.environ.get("SL_COLLECT_BUILD_HOST"), help="USER@HOST of an OpenBSD host with cc and make")
    parser.add_argument("--ssh-key", default=os.environ.get("SL_COLLECT_BUILD_SSH_KEY"), help="the ssh key for the build host")
    parser.add_argument("--out", default=str(ROOT / "dist"), help="the directory of the package (default dist/)")
    args = parser.parse_args(argv)
    if not args.build_host:
        parser.error("give --build-host USER@HOST or set SL_COLLECT_BUILD_HOST")
    try:
        done = subprocess.run(ssh_command(args.build_host, args.ssh_key), input=collect_deploy.archive(), capture_output=True, timeout=TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"ERROR {args.build_host}: {exc}", file=sys.stderr)
        return 1
    sys.stderr.write(done.stderr.decode("utf-8", "replace"))
    if done.returncode != 0:
        print(f"ERROR the build on {args.build_host} failed: exit {done.returncode}", file=sys.stderr)
        return 1
    try:
        name = check_package(done.stdout)
    except (RuntimeError, tarfile.TarError) as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 1
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    target = out / f"{name}.tgz"
    target.write_bytes(done.stdout)
    digest = hashlib.sha256(done.stdout).hexdigest()
    (out / f"{name}.tgz.sha256").write_text(f"SHA256 ({target.name}) = {digest}\n", encoding="ascii")
    (out / "collect_install.sh").write_bytes((ROOT / "tools" / "collect_install.sh").read_bytes().replace(b"\r\n", b"\n"))
    print(f"{target}\nsha256 {digest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
