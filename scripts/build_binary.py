"""Helper script to build and smoke-test Чат БК standalone binaries with PyInstaller."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
SPEC_FILE = ROOT / "ChatBK.spec"
URL_RE = re.compile(r"http://127\.0\.0\.1:\d+")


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

            print(
                "[smoke] GET / (200 + CSP), /static/app.{css,js} (200), /api/status (200 + offline=True) OK",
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
            # Brief grace period for Windows file-handle release before tempdir cleanup.
            if os.name == "nt":
                time.sleep(0.25)


def package_macos_zip() -> Path | None:
    if sys.platform != "darwin":
        return None
    app_bundle = ROOT / "dist" / "ChatBK.app"
    if not app_bundle.is_dir():
        raise SystemExit(f"macOS app bundle not found: {app_bundle}")
    zip_out = ROOT / "dist" / "ChatBK-macos.zip"
    if zip_out.exists():
        zip_out.unlink()
    subprocess.run(
        ["ditto", "-c", "-k", "--sequesterRsrc", "--keepParent", str(app_bundle), str(zip_out)],
        check=True,
    )
    print(f"[package] Created {zip_out} ({zip_out.stat().st_size:,} bytes)", flush=True)
    return zip_out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build and smoke-test Чат БК binary via PyInstaller.")
    parser.add_argument("--clean", action="store_true", help="Clean build/ and dist/ before building.")
    parser.add_argument("--smoke-test", action="store_true", help="Run CLI + HTTP smoke test on built binary.")
    parser.add_argument("--zip-macos", action="store_true", help="Create dist/ChatBK-macos.zip on macOS.")
    args = parser.parse_args(argv)

    binary = run_build(clean=args.clean)
    if args.smoke_test:
        run_smoke_test(binary)
    if args.zip_macos:
        package_macos_zip()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
