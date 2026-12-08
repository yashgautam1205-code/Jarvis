"""Assemble the tested Windows Python environment into a relocatable runtime."""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import os
import platform
import shutil
import struct
import subprocess
import sys
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
DEV_PACKAGES = {
    "pip",
    "playwright",
    "pytest",
    "pytest-asyncio",
    "pytest-httpx",
}
DEV_MODULE_DIRS = {"_pytest", "playwright", "pytest", "pytest_asyncio", "pytest_httpx", "pip"}
SECRET_SUFFIXES = ("_API_KEY", "_SECRET", "_TOKEN", "_CLIENT_ID")
PLACEHOLDER_MARKERS = ("your_", "replace_", "example", "changeme", "change_me")
RUNTIME_IMPORTS = (
    "fastapi",
    "uvicorn",
    "sqlalchemy",
    "pydantic_settings",
    "google.genai",
    "openai",
    "faster_whisper",
    "piper",
    "openwakeword",
    "sounddevice",
    "winrt.windows.media.control",
    "cryptography",
    "argon2",
    "pypdf",
    "aiosqlite",
    "multipart",
    "sse_starlette",
)


def _distribution_name(name: str) -> str:
    normalized = name.lower().replace("_", "-").replace(".", "-")
    if normalized.startswith("pytest-"):
        return "pytest"
    return normalized


def _is_dev_distribution(name: str) -> bool:
    return _distribution_name(name) in DEV_PACKAGES


def _validate_template() -> None:
    template = ROOT / ".env.example"
    for line in template.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        name, value = stripped.split("=", 1)
        if not name.endswith(SECRET_SUFFIXES):
            continue
        normalized_value = value.strip().strip("\"'").lower()
        if normalized_value and not any(marker in normalized_value for marker in PLACEHOLDER_MARKERS):
            raise RuntimeError(
                f"Refusing to package .env.example because {name} has a non-placeholder value."
            )


def _ignore_site_packages(_directory: str, names: list[str]) -> set[str]:
    ignored: set[str] = set()
    for name in names:
        lowered = name.lower()
        normalized = lowered.replace("_", "-").replace(".", "-")
        if (
            name == "__pycache__"
            or name.endswith((".pyc", ".pyo"))
            or lowered in DEV_MODULE_DIRS
            or any(
                normalized == package or normalized.startswith(package + "-")
                for package in DEV_PACKAGES
            )
        ):
            ignored.add(name)
    return ignored


def _copy_standard_library(source: Path, destination: Path) -> None:
    site_packages = source / "site-packages"
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for current, directories, files in os.walk(source):
            current_path = Path(current)
            relative = current_path.relative_to(source)
            directories[:] = [
                name for name in directories
                if name != "__pycache__"
                and not (relative == Path(".") and name.lower() == "site-packages")
            ]
            for name in files:
                if name.endswith((".pyc", ".pyo")):
                    continue
                path = current_path / name
                if site_packages in path.parents:
                    continue
                archive.write(path, path.relative_to(source).as_posix())


def _copy_file(source: Path, destination: Path) -> None:
    if not source.is_file():
        raise RuntimeError(f"Required Python runtime file is missing: {source}")
    shutil.copy2(source, destination)


def _smoke_runtime(python: Path, runtime_root: Path) -> None:
    windows_dir = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    env = {
        "PATH": os.pathsep.join((str(windows_dir / "System32"), str(python.parent), str(python.parent / "DLLs"))),
        "SYSTEMROOT": str(windows_dir),
        "WINDIR": str(windows_dir),
        "TEMP": os.environ.get("TEMP", str(windows_dir / "Temp")),
        "TMP": os.environ.get("TMP", str(windows_dir / "Temp")),
        "USERPROFILE": os.environ.get("USERPROFILE", str(windows_dir)),
    }
    code = (
        "import importlib, sys; "
        f"modules = {RUNTIME_IMPORTS!r}; "
        "[importlib.import_module(name) for name in modules]; "
        "print('portable Python', sys.version.split()[0], 'imports', len(modules), 'backend dependencies')"
    )
    subprocess.run([str(python), "-c", code], cwd=runtime_root, env=env, check=True)
    subprocess.run([str(python), "-m", "uvicorn", "--version"], cwd=runtime_root, env=env, check=True)
    subprocess.run([str(python), "-m", "piper", "--help"], cwd=runtime_root, env=env,
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def build_runtime(output: Path) -> None:
    if os.name != "nt":
        raise RuntimeError("The portable runtime builder must run on Windows.")
    if sys.version_info[:2] != (3, 13) or struct.calcsize("P") != 8:
        raise RuntimeError("Build the Windows installer with the 64-bit Python 3.13 backend virtual environment.")
    if Path(sys.prefix).resolve() == Path(sys.base_prefix).resolve():
        raise RuntimeError("Run this builder with backend/.venv/Scripts/python.exe, not system Python.")
    if platform.machine().lower() not in {"amd64", "x86_64"}:
        raise RuntimeError(f"Unsupported Windows Python architecture: {platform.machine()}")

    _validate_template()
    output = output.resolve()
    marker = output / ".jarvis-backend-runtime-build"
    if output.exists():
        if not marker.is_file():
            raise RuntimeError(f"Refusing to replace unowned build output: {output}")
        shutil.rmtree(output)

    python_home = Path(sys.base_prefix).resolve()
    python_lib = python_home / "Lib"
    site_packages = Path(sys.prefix).resolve() / "Lib" / "site-packages"
    if not python_lib.is_dir() or not site_packages.is_dir():
        raise RuntimeError("Python standard library or backend virtual-environment packages were not found.")

    python_dir = output / "python"
    dll_dir = python_dir / "DLLs"
    site_dir = python_dir / "Lib" / "site-packages"
    dll_dir.parent.mkdir(parents=True, exist_ok=True)
    site_dir.parent.mkdir(parents=True, exist_ok=True)
    (output / ".jarvis-backend-runtime-build").write_text("generated by package_backend_runtime.py\n", encoding="ascii")

    for filename in (
        "python.exe",
        "pythonw.exe",
        "python3.dll",
        f"python{sys.version_info.major}{sys.version_info.minor}.dll",
        "vcruntime140.dll",
        "vcruntime140_1.dll",
        "LICENSE.txt",
    ):
        _copy_file(python_home / filename, python_dir / filename)

    print(f"Copying CPython {platform.python_version()} standard library and native DLLs...", flush=True)
    shutil.copytree(python_home / "DLLs", dll_dir, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"))
    _copy_standard_library(python_lib, python_dir / f"python{sys.version_info.major}{sys.version_info.minor}.zip")
    print("Copying installed backend runtime dependencies...", flush=True)
    shutil.copytree(site_packages, site_dir, ignore=_ignore_site_packages)

    pth = python_dir / f"python{sys.version_info.major}{sys.version_info.minor}._pth"
    pth.write_text(
        f"python{sys.version_info.major}{sys.version_info.minor}.zip\n"
        "DLLs\n"
        "Lib\\site-packages\n"
        "..\\..\n"
        "import site\n",
        encoding="ascii",
    )

    distributions = sorted(
        {
            f"{distribution.metadata['Name']}=={distribution.version}"
            for distribution in importlib.metadata.distributions(path=[str(site_packages)])
            if distribution.metadata.get("Name")
            and not _is_dev_distribution(distribution.metadata["Name"])
        }
    )
    manifest = {
        "python": platform.python_version(),
        "architecture": "x64",
        "runtime": "relocatable CPython + backend virtual-environment site-packages",
        "development_packages_excluded": sorted(DEV_PACKAGES),
        "distributions": distributions,
    }
    (output / "runtime-manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n",
        encoding="utf-8",
    )

    print("Checking the relocated runtime with system Python paths removed...", flush=True)
    _smoke_runtime(python_dir / "python.exe", output)
    total_bytes = sum(path.stat().st_size for path in output.rglob("*") if path.is_file())
    print(f"Prepared portable backend runtime at {output} ({total_bytes / (1024**2):.1f} MiB).")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "build" / "backend-runtime")
    args = parser.parse_args()
    build_runtime(args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
