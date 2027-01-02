"""Build reproducible Linux ARM64 deployment archives from the checked-in lock."""

import hashlib
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT.parent / "infra" / "dist"
PRUNE = {
    "api": ("pymupdf", "pillow"),
    "worker": ("fastmcp", "mangum", "workos", "uvicorn"),
}


def build(kind: str, out: Path = OUT) -> None:
    out.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory() as temp:
        stage = Path(temp) / "package"
        requirements = Path(temp) / "requirements.txt"
        subprocess.run(
            [
                "uv",
                "export",
                "--locked",
                "--no-dev",
                "--no-emit-project",
                "--quiet",
                *[
                    arg
                    for dep in ("alembic", "uvloop", "httptools", "watchfiles", *PRUNE[kind])
                    for arg in ("--prune", dep)
                ],
                "--output-file",
                str(requirements),
            ],
            cwd=ROOT,
            check=True,
        )
        subprocess.run(
            [
                "uv",
                "pip",
                "install",
                "--target",
                str(stage),
                "--python-version",
                "3.12",
                "--python-platform",
                "aarch64-manylinux_2_34",
                "--only-binary",
                ":all:",
                "--no-deps",
                "--require-hashes",
                "--no-installer-metadata",
                "--quiet",
                "-r",
                str(requirements),
            ],
            cwd=ROOT,
            check=True,
        )
        files = {}
        for path in stage.rglob("*"):
            rel = path.relative_to(stage)
            if path.is_file() and rel.parts[0] != "bin" and "__pycache__" not in rel.parts:
                files[rel.as_posix()] = path
        # Only ship our Python source. Never copy .env, test fixtures or local credentials.
        for package in ("app",) if kind == "api" else ("app", "sync"):
            for path in (ROOT / package).rglob("*.py"):
                files[path.relative_to(ROOT).as_posix()] = path
        for name in ("lambda_config", "lambda_" + kind):
            files[name + ".py"] = ROOT / (name + ".py")
        size = sum(path.stat().st_size for path in files.values())
        if size >= 250 * 1024**2:
            raise ValueError(f"{kind}: unpacked size {size} exceeds Lambda limit")
        target = out / f"{kind}.zip"
        with ZipFile(target.with_suffix(".tmp"), "w") as archive:
            for name, path in sorted(files.items()):
                info = ZipInfo(name)
                info.create_system = 3
                info.external_attr = 0o100644 << 16
                archive.writestr(info, path.read_bytes(), compress_type=ZIP_DEFLATED)
        target.with_suffix(".tmp").replace(target)
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        print(
            f"{kind}: {target.stat().st_size / 1024**2:.1f} MiB zipped, "
            f"{size / 1024**2:.1f} MiB unpacked, SHA256 {digest}",
            flush=True,
        )


if __name__ == "__main__":
    for kind in PRUNE:
        build(kind)
