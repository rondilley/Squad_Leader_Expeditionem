"""The packager (`tools/package.py`) and the deploy tool of the collector
(`tools/collect_deploy.py`), without a build and without a host.

The package must leave out the training libraries and each key file. The tar of the deploy
holds the C sources and the service files and no key, and the service script must parse in sh.
"""

from __future__ import annotations

import io
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

from tools import collect_deploy, collect_package, package

ROOT = Path(__file__).resolve().parents[2]


def test_the_package_leaves_out_the_training_libraries_and_has_the_data():
    args = package.pyinstaller_args(Path("dist"), Path("build"))
    assert args[0].endswith("frozen_main.py")
    pairs = list(zip(args, args[1:]))
    for module in ("torch", "numpy", "gymnasium"):
        assert ("--exclude-module", module) in pairs
    for data in ("sldata", "slwindow3d", "slhost"):
        assert ("--collect-data", data) in pairs
    assert ("--collect-all", "panda3d") in pairs and "--windowed" in args


def test_collector_json_has_the_address_and_the_public_key_of_the_collector(tmp_path, monkeypatch):
    import json

    from slcollect import settings as player_settings

    package.write_extras(tmp_path, "collect.example.invalid:5170", "cd" * 32)
    data = json.loads((tmp_path / "collector.json").read_text(encoding="utf-8"))
    assert data == {"url": "collect.example.invalid:5170", "public_key": "cd" * 32}
    monkeypatch.delenv("SL_COLLECTOR_KEY", raising=False)
    monkeypatch.setattr(player_settings, "app_dir", lambda: tmp_path)
    assert player_settings.collector_public_key() == bytes.fromhex("cd" * 32), "the game reads the key of collector.json"
    package.write_extras(tmp_path, "http://x.invalid:1")
    assert "public_key" not in json.loads((tmp_path / "collector.json").read_text(encoding="utf-8"))


def test_the_package_names_the_collector_of_the_project_with_its_public_key():
    from slcollect import settings as player_settings
    from slcollect.keys import parse_public_key

    assert player_settings.DEFAULT_COLLECTOR == "collect.slexpeditionem.com:5170"
    assert len(parse_public_key(player_settings.DEFAULT_COLLECTOR_PUBLIC_KEY)) == 32
    assert package.DEFAULT_COLLECTOR == player_settings.DEFAULT_COLLECTOR, "one source of the address"
    assert package.DEFAULT_COLLECTOR_PUBLIC_KEY == player_settings.DEFAULT_COLLECTOR_PUBLIC_KEY, "one source of the key"


def test_another_collector_with_no_public_key_stops_the_build(capsys):
    assert package.main(["--collector", "collect.example.invalid:5170"]) == 2
    assert "needs --collector-key" in capsys.readouterr().err


def test_a_key_file_in_the_package_stops_the_build(tmp_path):
    (tmp_path / "_internal").mkdir()
    package.check_no_keys(tmp_path)
    (tmp_path / "_internal" / "farm.key.txt").write_text("k", encoding="utf-8")
    with pytest.raises(RuntimeError, match="key file"):
        package.check_no_keys(tmp_path)


def test_the_build_removes_the_unused_third_party_files(tmp_path):
    internal = tmp_path / "_internal"
    for rel in ("pygame/examples/data/a.png", "pygame/tests/t.py", "pygame/docs/d.html", "panda3d/fmodex64.dll",
                "panda3d/libp3fmod_audio.dll", "panda3d/libpandadx9.dll", "panda3d/d3dx9_43.dll",
                "libX11.so.6", "libXau.so.6", "libXdmcp.so.6", "libstdc++.so.6", "libgcc_s.so.1"):
        (internal / rel).parent.mkdir(parents=True, exist_ok=True)
        (internal / rel).write_bytes(b"x")
    kept = ("pygame/freesansbold.ttf", "panda3d/libpandagl.dll", "panda3d/libp3openal_audio.dll", "panda3d/cg.dll",
            "libpython3.12.so.1.0", "libX11-xcb.so.1")
    for rel in kept:
        (internal / rel).write_bytes(b"x")
    package.prune(tmp_path)
    left = sorted(p.relative_to(internal).as_posix() for p in internal.rglob("*") if p.is_file())
    assert left == sorted(kept)


def test_the_package_has_the_licence_of_each_third_party_part(tmp_path):
    package.write_licences(tmp_path)
    licences = tmp_path / "licenses"
    assert (licences / "Python-LICENSE.txt").stat().st_size > 1000
    assert "LESSER GENERAL PUBLIC LICENSE" in (licences / "LGPL-2.1.txt").read_text(encoding="utf-8")
    from importlib import metadata

    for name in package.LICENSED:
        try:
            metadata.distribution(name)
        except metadata.PackageNotFoundError:
            assert name in package.OPTIONAL_LICENSED, name
            assert not (licences / name).exists(), name
            continue
        assert any((licences / name).iterdir()), name
    notice = (tmp_path / "THIRD_PARTY.txt").read_text(encoding="utf-8")
    for name in ("licenses/Python-LICENSE.txt", "licenses/LGPL-2.1.txt", *(f"licenses/{n}/" for n in package.LICENSED)):
        assert name in notice, name


def _tree(tmp_path: Path) -> Path:
    for rel in ("collector/Makefile", "collector/serve.c", "collector/slcollect.h", "collector/test/test_slcollect.c",
                "collector/test/make_cases.py", "collector/slcollect", *collect_deploy.FILES):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(b"line\r\n")
    return tmp_path


def test_the_deploy_tar_holds_the_c_sources_and_no_key(tmp_path):
    root = _tree(tmp_path)
    with tarfile.open(fileobj=io.BytesIO(collect_deploy.archive(root)), mode="r:gz") as tar:
        names = set(tar.getnames())
        script = tar.extractfile("tools/collect_service.sh").read()
    assert names == {"collector/Makefile", "collector/serve.c", "collector/slcollect.h", "collector/test/test_slcollect.c", *collect_deploy.FILES}
    assert script == b"line\n", "the script goes with LF line ends"
    (root / "collector" / "server.key.c").write_bytes(b"k")
    with pytest.raises(RuntimeError, match="key file"):
        collect_deploy.archive(root)


def test_the_real_deploy_tar_has_each_source_of_the_makefile():
    with tarfile.open(fileobj=io.BytesIO(collect_deploy.archive()), mode="r:gz") as tar:
        names = set(tar.getnames())
    makefile = (ROOT / "collector" / "Makefile").read_text(encoding="utf-8")
    for name in (ROOT / "collector").glob("*.c"):
        built = f"{name.stem}.o" in makefile or f"-o {name.stem} {name.name}" in makefile
        assert f"collector/{name.name}" in names and built, name.name
    assert not any(".key." in n for n in names)


@pytest.mark.parametrize("script", ["collect_service.sh", "collect_install.sh", "collect_root_test.sh", "collect_mail_relay.sh", "collect_site_setup.sh", "site_downloads.sh"])
def test_the_service_scripts_are_valid_sh(script):
    shell = shutil.which("sh") or shutil.which("bash")
    if shell is None:
        pytest.fail("sh is necessary for this test; Git for Windows has it")
    done = subprocess.run([shell, "-n", str(ROOT / "tools" / script)], capture_output=True, timeout=30)
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")
    assert b"\r" not in (ROOT / "tools" / script).read_bytes(), "the script goes with LF line ends"


def _package(names: dict[str, bytes]) -> bytes:
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as tar:
        for name, data in names.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return stream.getvalue()


def test_the_binary_package_check_needs_each_part_and_refuses_a_key():
    top = "slcollect-1.0-openbsd-7.2-amd64"
    parts = ["bin/slcollect", "bin/test_slcollect", "tools/collect_service.sh", "BUILD_INFO", "SHA256", "INSTALL.txt", "docs/COLLECTOR.md",
             *(f for f in collect_deploy.FILES if f.startswith("tools/collect_service/"))]
    good = {f"{top}/{p}": b"x" for p in parts}
    assert collect_package.check_package(_package(good)) == top
    for part in parts:
        with pytest.raises(RuntimeError, match="has no"):
            collect_package.check_package(_package({k: v for k, v in good.items() if k != f"{top}/{part}"}))
    with pytest.raises(RuntimeError, match="key file"):
        collect_package.check_package(_package({**good, f"{top}/collector_server.key.txt": b"k"}))
    with pytest.raises(RuntimeError, match="more than one top"):
        collect_package.check_package(_package({**good, "other/x": b"x"}))
    with pytest.raises(RuntimeError, match="not valid"):
        collect_package.check_package(_package({k.replace(top, "slcollect-1.0-linux"): v for k, v in good.items()}))


def test_the_package_tool_needs_a_build_host(monkeypatch, capsys):
    monkeypatch.delenv("SL_COLLECT_BUILD_HOST", raising=False)
    with pytest.raises(SystemExit):
        collect_package.main([])
    assert "--build-host" in capsys.readouterr().err
