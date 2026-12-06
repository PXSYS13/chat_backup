"""Helper script to build and smoke-test Чат БК standalone binaries with PyInstaller."""

from __future__ import annotations

import argparse
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
SPEC_FILE = ROOT / "ChatBK.spec"
URL_RE = re.compile(r"http://127\.0\.0\.1:\d+")
ARCH_LABEL_RE = re.compile(r"^[A-Za-z0-9._-]+$")

LINUX_DESKTOP_ENTRY = """[Desktop Entry]
Version=1.0
Type=Application
Name=Чат БК
GenericName=Локальный архив переписок
Comment=Локальный офлайн-архив переписок WhatsApp и Telegram
Exec=ChatBK
Terminal=true
Categories=Utility;Network;Chat;
Keywords=WhatsApp;Telegram;Backup;Archive;Чат;Архив;
"""

LINUX_README_TXT = (
    "Чат БК — 100% локальный офлайн-архив переписок WhatsApp и Telegram.\n"
    "Распакуйте архив и запустите ./ChatBK (при необходимости выполните: chmod +x ./ChatBK).\n"
)


def _ensure_utf8_stdio() -> None:
    """Reconfigure stdout/stderr to UTF-8 so Cyrillic output never crashes on cp1252 consoles."""
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _expected_binary() -> Path:
    if sys.platform == "darwin":
        return ROOT / "dist" / "ChatBK.app" / "Contents" / "MacOS" / "ChatBK"
    if os.name == "nt":
        return ROOT / "dist" / "ChatBK.exe"
    return ROOT / "dist" / "ChatBK"


def run_build(*, clean: bool) -> Path:
    if clean:
        for folder in (ROOT / "build", ROOT / "dist"):
            if folder.exists():
                shutil.rmtree(folder)

    cmd = [sys.executable, "-m", "PyInstaller", str(SPEC_FILE), "--noconfirm"]
    if clean:
        cmd.append("--clean")

    print(f"[build] Running: {' '.join(cmd)}", flush=True)
    result = subprocess.run(cmd, cwd=str(ROOT), check=False)
    if result.returncode != 0:
        raise SystemExit(f"PyInstaller failed with exit code {result.returncode}")

    binary = _expected_binary()
    if not binary.is_file():
        raise SystemExit(f"Expected built binary not found: {binary}")
    print(f"[build] Built binary: {binary} ({binary.stat().st_size:,} bytes)", flush=True)
    return binary


def run_smoke_test(binary: Path) -> None:
    _ensure_utf8_stdio()
    print(f"[smoke] Checking --help on {binary}", flush=True)
    help_res = subprocess.run(
        [str(binary), "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    if help_res.returncode != 0:
        raise SystemExit(
            f"--help failed (code {help_res.returncode}):\nSTDOUT:\n{help_res.stdout}\nSTDERR:\n{help_res.stderr}"
        )
    if "--no-browser" not in help_res.stdout:
        raise SystemExit(f"--help output missing expected options:\n{help_res.stdout}")

    ver_res = subprocess.run(
        [str(binary), "--version"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    if ver_res.returncode != 0:
        raise SystemExit(f"--version failed (code {ver_res.returncode}): {ver_res.stderr}")
    print(f"[smoke] Version output: {ver_res.stdout.strip()}", flush=True)

    with tempfile.TemporaryDirectory(prefix="chatbk_smoke_") as tmpdir:
        proc = subprocess.Popen(
            [str(binary), "--no-browser", "--port", "0", "--data-dir", tmpdir],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        url: str | None = None
        collected_lines: list[str] = []
        try:
            deadline = time.monotonic() + 25.0
            assert proc.stdout is not None
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    rest = proc.stdout.read()
                    if rest:
                        collected_lines.append(rest)
                    raise SystemExit(
                        f"Binary exited prematurely with code {proc.returncode}:\n" + "".join(collected_lines)
                    )
                line = proc.stdout.readline()
                if not line:
                    time.sleep(0.05)
                    continue
                collected_lines.append(line)
                match = URL_RE.search(line)
                if match:
                    url = match.group(0)
                    break

            if not url:
                raise SystemExit("Timed out waiting for local server URL:\n" + "".join(collected_lines))

            print(f"[smoke] Server started at {url}", flush=True)

            with urllib.request.urlopen(f"{url}/", timeout=10) as resp:
                html = resp.read().decode("utf-8", errors="replace")
                csp = resp.headers.get("Content-Security-Policy", "")
                if resp.status != 200 or "Чат БК" not in html:
                    raise SystemExit(f"Unexpected GET / response: status={resp.status}")
                if "default-src 'self'" not in csp:
                    raise SystemExit(f"Missing strict CSP header on GET /: {csp!r}")

            with urllib.request.urlopen(f"{url}/static/app.css", timeout=10) as resp:
                if resp.status != 200 or not resp.read():
                    raise SystemExit(f"Unexpected GET /static/app.css response: status={resp.status}")

            with urllib.request.urlopen(f"{url}/static/app.js", timeout=10) as resp:
                if resp.status != 200 or not resp.read():
                    raise SystemExit(f"Unexpected GET /static/app.js response: status={resp.status}")

            with urllib.request.urlopen(f"{url}/api/status", timeout=10) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
                if resp.status != 200 or payload.get("offline") is not True:
                    raise SystemExit(f"Unexpected GET /api/status response: {payload!r}")

            with urllib.request.urlopen(f"{url}/api/phone/status", timeout=10) as resp:
                phone_payload = json.loads(resp.read().decode("utf-8"))
                if resp.status != 200 or phone_payload.get("active") is not False:
                    raise SystemExit(f"Unexpected GET /api/phone/status response: {phone_payload!r}")

            print(
                "[smoke] GET / (200 + CSP), /static/app.{css,js} (200), "
                "/api/status (200 + offline=True), /api/phone/status (200 + active=False) OK",
                flush=True,
            )
        finally:
            if os.name == "nt":
                # PyInstaller --onefile spawns a bootloader parent + unpacked Python child;
                # terminate the full process tree so archive.db is released cleanly.
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
            else:
                proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            # Brief grace period for Windows file-handle release before tempdir cleanup.
            if os.name == "nt":
                time.sleep(0.25)


def _normalize_arch_label(arch_label: str | None) -> str | None:
    if arch_label is None:
        return None
    cleaned = arch_label.strip()
    if not cleaned:
        return None
    if not ARCH_LABEL_RE.match(cleaned):
        raise SystemExit(f"Invalid --arch-label value: {arch_label!r}")
    return cleaned


def package_macos_zip(arch_label: str | None = None) -> Path | None:
    if sys.platform != "darwin":
        return None
    app_bundle = ROOT / "dist" / "ChatBK.app"
    if not app_bundle.is_dir():
        raise SystemExit(f"macOS app bundle not found: {app_bundle}")
    label = _normalize_arch_label(arch_label)
    zip_name = f"ChatBK-macos-{label}.zip" if label else "ChatBK-macos.zip"
    zip_out = ROOT / "dist" / zip_name
    if zip_out.exists():
        zip_out.unlink()
    subprocess.run(
        ["ditto", "-c", "-k", "--sequesterRsrc", "--keepParent", str(app_bundle), str(zip_out)],
        check=True,
    )
    print(f"[package] Created {zip_out} ({zip_out.stat().st_size:,} bytes)", flush=True)
    return zip_out


def create_linux_tarball(binary: Path, output_path: Path) -> Path:
    """Packs a Linux binary, FreeDesktop .desktop launcher, and README-linux.txt into a .tar.gz."""
    if not binary.is_file():
        raise SystemExit(f"Linux binary not found: {binary}")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.exists():
        output_path.unlink()

    mtime = int(time.time())
    with tarfile.open(output_path, "w:gz") as tf:
        bin_info = tf.gettarinfo(str(binary), arcname="ChatBK")
        bin_info.mode = 0o755
        bin_info.uid = 0
        bin_info.gid = 0
        bin_info.uname = ""
        bin_info.gname = ""
        with binary.open("rb") as fh:
            tf.addfile(bin_info, fh)

        for name, content in (
            ("chatbk.desktop", LINUX_DESKTOP_ENTRY.encode("utf-8")),
            ("README-linux.txt", LINUX_README_TXT.encode("utf-8")),
        ):
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            info.mode = 0o644
            info.mtime = mtime
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            tf.addfile(info, io.BytesIO(content))

    return output_path


def package_linux_tarball(arch_label: str | None = None) -> Path | None:
    if not sys.platform.startswith("linux"):
        return None
    binary = ROOT / "dist" / "ChatBK"
    label = _normalize_arch_label(arch_label) or "x86_64"
    tar_out = ROOT / "dist" / f"ChatBK-linux-{label}.tar.gz"
    create_linux_tarball(binary, tar_out)
    print(f"[package] Created {tar_out} ({tar_out.stat().st_size:,} bytes)", flush=True)
    return tar_out


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Build and smoke-test Чат БК binary via PyInstaller.")
    parser.add_argument("--clean", action="store_true", help="Clean build/ and dist/ before building.")
    parser.add_argument("--smoke-test", action="store_true", help="Run CLI + HTTP smoke test on built binary.")
    parser.add_argument(
        "--zip-macos",
        action="store_true",
        help="Create dist/ChatBK-macos[-<arch>].zip on macOS.",
    )
    parser.add_argument(
        "--package-linux",
        action="store_true",
        help="Create dist/ChatBK-linux-<arch>.tar.gz (default x86_64) on Linux.",
    )
    parser.add_argument(
        "--arch-label",
        type=str,
        default=None,
        help="Optional architecture label for release archives (e.g. arm64, x64, x86_64).",
    )
    args = parser.parse_args(argv)

    binary = run_build(clean=args.clean)
    if args.smoke_test:
        run_smoke_test(binary)
    if args.zip_macos:
        package_macos_zip(arch_label=args.arch_label)
    if args.package_linux:
        package_linux_tarball(arch_label=args.arch_label)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
