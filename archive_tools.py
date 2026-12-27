import hashlib
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path


SEVEN_ZIP_VERSION = "26.06"
RELEASE_URL = f"https://github.com/ip7z/7zip/releases/download/{SEVEN_ZIP_VERSION}"
DOWNLOADS = (
    ("7zr.exe", "e80db2dad715a6c5adabe292d31ed54e11f4e9b99ca349827b50573b175891bc"),
    ("7z2606-x64.exe", "9b697f65ecc2d9b0152f5ee96d72dde522a7827690349d9307935dacf40f42ec"),
)
DOWNLOAD_LIMIT = 16 * 1024 * 1024
PORTABLE_HASHES = {
    "7z.exe": "dc0493429fe28136fcb177a0e77c9875cbb3b0bff5f2f8eeba4df302e98cef76",
    "7z.dll": "500db9eb17f3c21b729ba41dd02ecfe1823da05028c7e4ba129084cc74cc364e",
}


def run_tool(arguments: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            arguments, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"Could not run the archive extractor: {exc}") from exc
    if result.returncode != 0:
        raise ValueError(f"Archive extractor failed: {(result.stderr or result.stdout)[-2000:]}")
    return result


def supports_rar(executable: Path) -> bool:
    output = run_tool([str(executable), "i"]).stdout
    return all(re.search(rf"\b{name}\s+rar\b", output) for name in ("Rar", "Rar5"))


def find_seven_zip() -> Path | None:
    candidates = []
    for name in ("7z", "7zz"):
        located = shutil.which(name)
        if located:
            candidates.append(Path(located))
    for variable in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
        if directory := os.environ.get(variable):
            candidate = Path(directory) / "7-Zip" / "7z.exe"
            if candidate.is_file():
                candidates.append(candidate)
    for candidate in dict.fromkeys(candidates):
        if supports_rar(candidate):
            return candidate
    return None


def download_verified(name: str, expected_hash: str, destination: Path) -> None:
    digest = hashlib.sha256()
    size = 0
    try:
        with urllib.request.urlopen(f"{RELEASE_URL}/{name}", timeout=30) as response:
            with destination.open("xb") as output:
                while chunk := response.read(64 * 1024):
                    size += len(chunk)
                    if size > DOWNLOAD_LIMIT:
                        raise ValueError("The portable extractor download exceeds its size limit.")
                    digest.update(chunk)
                    output.write(chunk)
    except (OSError, urllib.error.URLError) as exc:
        raise ValueError(f"Could not download portable 7-Zip. Check your connection and retry: {exc}") from exc
    if digest.hexdigest() != expected_hash:
        raise ValueError(f"Portable 7-Zip checksum verification failed for {name}; it was not run.")


def ensure_seven_zip(root: Path) -> Path:
    installed = find_seven_zip()
    if installed is not None:
        return installed
    target = root / "tools" / "7zip" / SEVEN_ZIP_VERSION
    executable = target / "7z.exe"
    if target.exists():
        verify_portable(target)
        if not supports_rar(executable):
            raise ValueError("The local portable 7-Zip copy has no RAR support. Remove it and retry setup.")
        return executable
    if sys.platform != "win32" or platform.machine().lower() not in {"amd64", "x86_64"}:
        raise ValueError("Automatic portable 7-Zip setup requires Windows x64. Install a RAR-capable 7-Zip manually.")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix="setup-") as directory:
        staging = Path(directory)
        for name, digest in DOWNLOADS:
            download_verified(name, digest, staging / name)
        portable = staging / "portable"
        # 7zr only bootstraps the full RAR-capable tools; the installer is never run.
        run_tool([
            str(staging / "7zr.exe"), "x", str(staging / "7z2606-x64.exe"),
            f"-o{portable}", "-y", "7z.exe", "7z.dll", "License.txt",
        ], timeout=120)
        if not all((portable / name).is_file() for name in ("7z.exe", "7z.dll", "License.txt")):
            raise ValueError("Portable 7-Zip setup did not produce the required files.")
        verify_portable(portable)
        if not supports_rar(portable / "7z.exe"):
            raise ValueError("The downloaded portable extractor does not support RAR/RAR5.")
        portable.rename(target)
    return executable


def verify_portable(directory: Path) -> None:
    if not (directory / "License.txt").is_file():
        raise ValueError("Portable 7-Zip is missing its license. Remove the local tool copy and retry.")
    for name, digest in PORTABLE_HASHES.items():
        path = directory / name
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError(f"Portable 7-Zip verification failed for {name}. Remove the local tool copy and retry.")
