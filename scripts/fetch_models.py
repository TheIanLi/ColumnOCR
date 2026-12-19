#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Download the public ONNX models used by ColumnOCR and verify their SHA-256."""
from __future__ import annotations

import argparse
import errno
import hashlib
import os
import shutil
import tempfile
import urllib.request
from pathlib import Path

DEFAULT_DIR = Path(__file__).resolve().parent.parent / "models"
MODELS: dict[str, tuple[str, str]] = {
    "PP-OCRv6_det_small.onnx": (
        "https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.10.0/onnx/PP-OCRv6/det/PP-OCRv6_det_small.onnx",
        "090f04abcd9d9a7498bc4ebf677e4cb9bdce1fe4197ddb7e529f1ef44e1ff94f",
    ),
    "PP-OCRv6_rec_small.onnx": (
        "https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.10.0/onnx/PP-OCRv6/rec/PP-OCRv6_rec_small.onnx",
        "6f327246b50388f3c176ae304bd95767ea6dc0c9ae92153ef8cbe210b3c14884",
    ),
    "layout_table.onnx": (
        "https://www.modelscope.cn/models/RapidAI/RapidLayout/resolve/v1.2.0/onnx/pp_layout/layout_table.onnx",
        "5b07ba6df1d1889bed2877c9d7501235c6fb6e2212aca8f2f56f4b1b8d0e37b5",
    ),
    "slanet-plus.onnx": (
        "https://www.modelscope.cn/models/RapidAI/RapidTable/resolve/v2.0.0/slanet-plus.onnx",
        "d57a942af6a2f57d6a4a0372573c696a2379bf5857c45e2ac69993f3b334514b",
    ),
}


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _publish_exclusive(tmp_path: Path, out: Path) -> None:
    """Publish a closed temp file to out without overwriting any existing path."""
    try:
        if os.name == "nt":
            # Windows os.rename does not replace existing targets and raises FileExistsError.
            os.rename(tmp_path, out)
            return
        os.link(tmp_path, out)
        return
    except FileExistsError:
        raise FileExistsError(f"Refusing to overwrite existing file: {out}") from None
    except OSError as exc:
        if os.name == "nt" or exc.errno not in {errno.EPERM, errno.EACCES, errno.EOPNOTSUPP, errno.EXDEV}:
            raise

    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    try:
        fd = os.open(str(out), flags, 0o644)
    except FileExistsError:
        raise FileExistsError(f"Refusing to overwrite existing file: {out}") from None
    try:
        with os.fdopen(fd, "wb") as dst, tmp_path.open("rb") as src:
            shutil.copyfileobj(src, dst, length=1024 * 1024)
            dst.flush()
            os.fsync(dst.fileno())
    except Exception:
        out.unlink(missing_ok=True)
        raise


def download(name: str, directory: Path) -> Path:
    if name not in MODELS:
        raise KeyError(f"Unknown model: {name}")
    url, expected = MODELS[name]
    out = Path(directory) / name
    if out.exists() or out.is_symlink():
        if not out.is_file():
            raise FileExistsError(f"Refusing to overwrite non-file path: {out}")
        if _sha256_file(out) == expected:
            return out
        raise ValueError(f"Existing file failed SHA-256 check: {out}")

    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{name}.", suffix=".part", dir=out.parent)
    tmp_path = Path(tmp_name)
    try:
        digest = hashlib.sha256()
        with os.fdopen(fd, "wb") as tmp_file:
            with urllib.request.urlopen(url, timeout=90) as response:
                while chunk := response.read(1024 * 1024):
                    tmp_file.write(chunk)
                    digest.update(chunk)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        if digest.hexdigest() != expected:
            raise ValueError(f"SHA-256 mismatch for {name}; downloaded file discarded")
        _publish_exclusive(tmp_path, out)
    finally:
        tmp_path.unlink(missing_ok=True)
    return out


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Download public ONNX models for ColumnOCR with SHA-256 verification."
    )
    ap.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_DIR,
        help="Directory to save model files (default: <repo>/models)",
    )
    ap.add_argument(
        "models",
        nargs="*",
        metavar="MODEL",
        help="Model filename(s) to download; downloads all when omitted. "
        f"Available: {', '.join(MODELS)}",
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    unknown = [name for name in args.models if name not in MODELS]
    if unknown:
        ap.error(
            f"invalid model name(s): {', '.join(unknown)} "
            f"(choose from: {', '.join(MODELS)})"
        )
    selected = list(dict.fromkeys(args.models)) if args.models else list(MODELS)
    for name in selected:
        print(download(name, args.output_dir))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
