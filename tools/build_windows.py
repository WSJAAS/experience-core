"""从同一份源码包生成 wheel、Windows x64 离线安装程序和 SHA-256 清单。"""

from __future__ import annotations

import argparse
import hashlib
import platform
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from email.parser import BytesParser
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]


def copy_runtime(runtime: Path) -> None:
    """复制标准 CPython 运行时，不携带构建机的 site-packages、缓存或开发工具。"""
    base = Path(sys.base_prefix)
    runtime.mkdir()
    for name in (
        "python.exe",
        "pythonw.exe",
        "python3.dll",
        "python312.dll",
        "vcruntime140.dll",
        "vcruntime140_1.dll",
        "LICENSE.txt",
    ):
        shutil.copyfile(base / name, runtime / name)
    ignore = shutil.ignore_patterns(
        "site-packages",
        "__pycache__",
        "*.pyc",
        "test",
        "tests",
        "idlelib",
        "turtledemo",
        "ensurepip",
        "venv",
        "demos",
        "_test*",
        "_ctypes_test*",
        "*.pdb",
    )
    for folder in ("Lib", "DLLs", "tcl/tcl8", "tcl/tcl8.6", "tcl/tk8.6"):
        shutil.copytree(base / folder, runtime / folder, ignore=ignore)


def stage_app(source: Path, wheel: Path, sdist: Path, payload: Path) -> None:
    """应用从 wheel 解包，MCP 运行文件与构建脚本直接取自对应源码包。"""
    packages = payload / "runtime/Lib/site-packages"
    with zipfile.ZipFile(wheel) as archive:
        (metadata,) = (n for n in archive.namelist() if n.endswith(".dist-info/METADATA"))
        if BytesParser().parsebytes(archive.read(metadata))["License-Expression"] != "GPL-3.0-only":
            raise ValueError("wheel 许可声明错误")
        archive.extractall(packages)
    (license_file,) = packages.glob("*.dist-info/licenses/LICENSE")
    if license_file.read_bytes() != (source / "LICENSE").read_bytes():
        raise ValueError("wheel 和源码包的许可证不一致")
    shutil.copyfile(source / "project_mcp.py", packages / "project_mcp.py")
    shutil.copytree(
        source / "tools", packages / "tools", ignore=shutil.ignore_patterns("build_windows.py")
    )
    for folder in ("docs", "config"):
        shutil.copytree(source / folder, payload / folder)
    shutil.copyfile(source / "LICENSE", payload / "LICENSE")
    shutil.copyfile(source / "installer/windows/THIRD_PARTY.txt", payload / "THIRD_PARTY.txt")
    shutil.copyfile(sdist, payload / sdist.name)


def compile_installer(work: Path, source: Path, version: str, compiler: Path) -> Path:
    scripts = source / "installer/windows"
    payload = work / "app"
    shutil.copyfile(compiler.parent / "COPYING", payload / "NSIS-COPYING.txt")
    for program, flags in (("experience-core", []), ("experience-core-mcp", ["-DMCP"])):
        exe = payload / f"{program}.exe"
        subprocess.run(
            [
                "gcc",
                "-municode",
                "-O2",
                "-s",
                "-Wall",
                "-Werror",
                *flags,
                scripts / "launcher.c",
                "-o",
                exe,
            ],
            check=True,
        )
        subprocess.run([exe, "--help"], cwd=work, stdout=subprocess.DEVNULL, check=True)

    # 安装时不创建业务数据。卸载只删除已知文件，新增文件所在目录会被保留。
    remove = work / "remove.nsh"
    with remove.open("w", encoding="utf-8-sig") as stream:
        folders = []
        for item in sorted(payload.rglob("*"), reverse=True):
            name = str(item.relative_to(payload)).replace("$", "$$")
            if item.is_dir():
                folders.append(name)
            elif item != payload / "runtime/python312.dll":
                stream.write(f'Delete "$INSTDIR\\{name}"\n')
        # 文件删除失败时保留卸载入口供重试。目录因含有用户文件而非空则正常保留。
        stream.write("IfErrors uninstall_locked\n")
        for folder in folders:
            stream.write(f'RMDir "$INSTDIR\\{folder}"\n')
    installer = work / f"ExperienceCore-{version}-windows-x64-setup.exe"
    subprocess.run(
        [
            compiler,
            "/V2",
            "/WX",
            "/INPUTCHARSET",
            "UTF8",
            f"/DVERSION={version}",
            f"/DPAYLOAD={payload}",
            f"/DOUTPUT={installer}",
            f"/DREMOVE_FILES={remove}",
            scripts / "setup.nsi",
        ],
        check=True,
    )
    return installer


def build(work: Path, output: Path, compiler: Path) -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    version = str(project["version"])
    base = f"experience_core-{version}"
    subprocess.run(["uv", "lock", "--check"], cwd=ROOT, check=True)
    subprocess.run(
        ["uv", "build", "--python", sys.executable, "--out-dir", work],
        cwd=ROOT,
        check=True,
    )
    sdist, wheel = work / f"{base}.tar.gz", work / f"{base}-py3-none-any.whl"
    with tarfile.open(sdist) as archive:
        archive.extractall(work, filter="data")
    source, payload = work / base, work / "app"
    payload.mkdir()
    copy_runtime(payload / "runtime")
    stage_app(source, wheel, sdist, payload)
    installer = compile_installer(work, source, version, compiler)
    output.mkdir(parents=True, exist_ok=False)
    with (output / "SHA256SUMS.txt").open("w", encoding="utf-8", newline="\n") as hashes:
        for item in (installer, wheel, sdist):
            path = output / item.name
            shutil.copyfile(item, path)
            with path.open("rb") as artifact:
                digest = hashlib.file_digest(artifact, "sha256").hexdigest()
            hashes.write(f"{digest}  {item.name}\n")
            print(path)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--makensis", required=True, type=Path, help="NSIS 根目录中的 makensis.exe")
    parser.add_argument("--output", required=True, type=Path, help="新的交付目录")
    args = parser.parse_args()
    if sys.platform != "win32" or sys.version_info[:2] != (3, 12) or platform.machine() != "AMD64":
        parser.error("需要 Windows x64 上带 Tcl/Tk 的 CPython 3.12 x64")
    if args.output.exists():
        parser.error("交付目录已存在，请指定新目录")
    with TemporaryDirectory(prefix="ec-build-") as temp:
        build(Path(temp), args.output.resolve(), args.makensis.resolve(strict=True))


if __name__ == "__main__":
    main()
