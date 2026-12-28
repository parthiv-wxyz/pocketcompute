"""Safe real-dataset ingestion, validation, preview, and partitioning for the dashboard.

Supports strictly bounded UTF-8 text datasets (``.txt``, ``.csv``, ``.log``, ``.md``)
up to ``MAX_TEXT_DATASET_BYTES`` (40 KiB) so tasks fit within the coordinator's
64 KiB HTTP security cap without weakening transport limits.

No fictional or generated datasets are ever created here.
"""

from __future__ import annotations

import atexit
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from services.execution import HandlerValidationError, TextWordCountHandler, count_text_lines, tokenize_ascii_lower
from shared.protocol.workloads import (
    MAX_TEXT_CHUNK_BYTES,
    MAX_TEXT_DATASET_BYTES,
    MIN_TEXT_CHUNK_BYTES,
    sha256_prefixed,
)

ALLOWED_EXTENSIONS: frozenset[str] = frozenset({".txt", ".csv", ".log", ".md"})
_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
_SAMPLE_DIR = (Path(__file__).resolve().parent / "datasets").resolve()

_SAMPLE_METADATA: dict[str, dict[str, str]] = {
    "sherlock_scandal_excerpt.txt": {
        "title": "The Adventures of Sherlock Holmes — Scandal in Bohemia (Opening Excerpt)",
        "source": "Project Gutenberg eBook #1661 (https://www.gutenberg.org/cache/epub/1661/pg1661.txt)",
        "license": "Public Domain (US)",
        "format": "text/plain (UTF-8)",
    },
    "iris.csv": {
        "title": "UCI Iris Flower Dataset (Anderson / Fisher, 1936)",
        "source": "UCI ML Repository (https://archive.ics.uci.edu/dataset/53/iris)",
        "license": "CC BY 4.0",
        "format": "text/csv (UTF-8)",
    },
}


class DatasetValidationError(ValueError):
    """Raised when a dataset fails security, format, encoding, or size validation."""


def sanitize_filename(name: str) -> str:
    raw = name.strip()
    if not raw or "/" in raw or "\\" in raw or ".." in raw:
        raise DatasetValidationError("Invalid dataset filename (path separators and '..' are forbidden)")
    if not _SAFE_FILENAME_RE.fullmatch(raw):
        raise DatasetValidationError("Dataset filename contains disallowed characters")
    ext = Path(raw).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        allowed_list = ", ".join(sorted(ALLOWED_EXTENSIONS))
        raise DatasetValidationError(f"Unsupported file extension {ext!r}; allowed: {allowed_list}")
    return raw


@dataclass(frozen=True)
class LoadedDataset:
    dataset_name: str
    origin: str  # "sample" | "uploaded"
    format_label: str
    source: str
    license_label: str
    size_bytes: int
    line_count: int
    token_count_preview: int
    sha256: str
    text: str
    preview_lines: list[str]

    def metadata(self) -> dict[str, Any]:
        return {
            "dataset_name": self.dataset_name,
            "origin": self.origin,
            "format": self.format_label,
            "source": self.source,
            "license": self.license_label,
            "size_bytes": self.size_bytes,
            "line_count": self.line_count,
            "token_count": self.token_count_preview,
            "sha256": self.sha256,
            "preview_lines": self.preview_lines,
        }


class DatasetManager:
    """Manages verified sample datasets and isolated temporary uploaded datasets."""

    def __init__(self, sample_dir: Path | None = None) -> None:
        self._sample_dir = (sample_dir if sample_dir is not None else _SAMPLE_DIR).resolve()
        self._upload_dir = Path(tempfile.mkdtemp(prefix="pocketcompute-ds-")).resolve()
        self._active: LoadedDataset | None = None
        self._handler = TextWordCountHandler()
        atexit.register(self.cleanup)

    def cleanup(self) -> None:
        if self._upload_dir.exists():
            shutil.rmtree(self._upload_dir, ignore_errors=True)

    @property
    def active(self) -> LoadedDataset | None:
        return self._active

    def list_samples(self) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        if not self._sample_dir.is_dir():
            return results
        for path in sorted(self._sample_dir.iterdir()):
            if not path.is_file() or path.suffix.lower() not in ALLOWED_EXTENSIONS:
                continue
            try:
                resolved = path.resolve()
                resolved.relative_to(self._sample_dir)
                raw = resolved.read_bytes()
            except (OSError, ValueError):
                continue
            meta = _SAMPLE_METADATA.get(path.name, {})
            results.append(
                {
                    "dataset_name": path.name,
                    "title": meta.get("title", path.name),
                    "source": meta.get("source", f"Local sample file {path.name}"),
                    "license": meta.get("license", "See tools/dashboard/datasets/SOURCES.md"),
                    "format": meta.get("format", f"text/{path.suffix.lstrip('.').lower()} (UTF-8)"),
                    "size_bytes": len(raw),
                    "sha256": sha256_prefixed(raw),
                }
            )
        return results

    def _build_loaded(
        self,
        *,
        name: str,
        raw_bytes: bytes,
        origin: str,
        source: str,
        license_label: str,
        format_label: str | None = None,
    ) -> LoadedDataset:
        if not raw_bytes:
            raise DatasetValidationError("Dataset file is empty")
        if len(raw_bytes) > MAX_TEXT_DATASET_BYTES:
            raise DatasetValidationError(
                f"Dataset size ({len(raw_bytes)} bytes) exceeds safe limit of {MAX_TEXT_DATASET_BYTES} bytes"
            )
        if b"\x00" in raw_bytes:
            raise DatasetValidationError("Binary data detected (NUL byte); only UTF-8 text datasets are supported")
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise DatasetValidationError(f"Dataset is not valid UTF-8: {exc}") from exc
        if not text.strip():
            raise DatasetValidationError("Dataset contains only whitespace")

        ext = Path(name).suffix.lower()
        fmt = format_label or (
            "text/csv (UTF-8)" if ext == ".csv"
            else "text/markdown (UTF-8)" if ext == ".md"
            else "text/plain (UTF-8)"
        )
        preview = [ln.rstrip("\r\n") for ln in text.splitlines()[:15]]
        return LoadedDataset(
            dataset_name=name,
            origin=origin,
            format_label=fmt,
            source=source,
            license_label=license_label,
            size_bytes=len(raw_bytes),
            line_count=count_text_lines(text),
            token_count_preview=len(tokenize_ascii_lower(text)),
            sha256=sha256_prefixed(raw_bytes),
            text=text,
            preview_lines=preview,
        )

    def select_sample(self, filename: str) -> LoadedDataset:
        safe_name = sanitize_filename(filename)
        if safe_name not in {s["dataset_name"] for s in self.list_samples()}:
            raise DatasetValidationError(f"Unknown sample dataset: {safe_name}")
        target = (self._sample_dir / safe_name).resolve()
        try:
            target.relative_to(self._sample_dir)
        except ValueError as exc:
            raise DatasetValidationError("Path traversal rejected") from exc
        raw = target.read_bytes()
        meta = _SAMPLE_METADATA.get(safe_name, {})
        loaded = self._build_loaded(
            name=safe_name,
            raw_bytes=raw,
            origin="sample",
            source=meta.get("source", f"Sample dataset {safe_name}"),
            license_label=meta.get("license", "See SOURCES.md"),
            format_label=meta.get("format"),
        )
        self._active = loaded
        return loaded

    def stage_upload(self, filename: str, raw_bytes: bytes) -> LoadedDataset:
        safe_name = sanitize_filename(filename)
        loaded = self._build_loaded(
            name=safe_name,
            raw_bytes=raw_bytes,
            origin="uploaded",
            source="User-uploaded local file",
            license_label="User-provided",
        )
        # Clear any previous uploaded file and persist inside isolated temp dir.
        if self._upload_dir.exists():
            for existing in self._upload_dir.iterdir():
                if existing.is_file():
                    existing.unlink(missing_ok=True)
        dest = (self._upload_dir / safe_name).resolve()
        try:
            dest.relative_to(self._upload_dir)
        except ValueError as exc:
            raise DatasetValidationError("Upload path traversal rejected") from exc
        dest.write_bytes(raw_bytes)
        self._active = loaded
        return loaded

    def preview_partition(self, chunk_max_bytes: int) -> dict[str, Any]:
        if self._active is None:
            raise DatasetValidationError("No dataset is currently loaded")
        if not isinstance(chunk_max_bytes, int) or isinstance(chunk_max_bytes, bool):
            raise DatasetValidationError("chunk_max_bytes must be an integer")
        if not (MIN_TEXT_CHUNK_BYTES <= chunk_max_bytes <= MAX_TEXT_CHUNK_BYTES):
            raise DatasetValidationError(
                f"chunk_max_bytes must be between {MIN_TEXT_CHUNK_BYTES} and {MAX_TEXT_CHUNK_BYTES}"
            )
        params = {
            "dataset_name": self._active.dataset_name,
            "dataset_sha256": self._active.sha256,
            "text": self._active.text,
            "chunk_max_bytes": chunk_max_bytes,
        }
        try:
            units = self._handler.partition(params)
        except HandlerValidationError as exc:
            raise DatasetValidationError(str(exc)) from exc

        reconstructed = "".join(str(u.payload["text"]) for u in units).encode("utf-8")
        reconstructed_sha = sha256_prefixed(reconstructed)
        has_overlap = False
        has_gap = False
        prev_byte_end = 0
        prev_line_end = 0
        partitions = []
        for u in units:
            p = u.payload
            b_start = int(p["byte_offset"])
            b_len = int(p["byte_length"])
            l_start = int(p["line_start"])
            l_end = int(p["line_end"])
            if b_start < prev_byte_end or l_start < prev_line_end:
                has_overlap = True
            if b_start > prev_byte_end or l_start > prev_line_end:
                has_gap = True
            prev_byte_end = b_start + b_len
            prev_line_end = l_end
            partitions.append(
                {
                    "chunk_index": int(p["chunk_index"]),
                    "line_start": l_start,
                    "line_end": l_end,
                    "byte_offset": b_start,
                    "byte_length": b_len,
                    "chunk_sha256": u.input_sha256,
                    "preview": str(p["text"]).splitlines()[0][:100] if str(p["text"]).splitlines() else "",
                }
            )
        if prev_byte_end != self._active.size_bytes:
            has_gap = True

        return {
            "dataset_name": self._active.dataset_name,
            "dataset_size_bytes": self._active.size_bytes,
            "dataset_sha256": self._active.sha256,
            "total_lines": self._active.line_count,
            "partition_method": "utf8_line_boundary",
            "chunk_max_bytes": chunk_max_bytes,
            "total_units": len(units),
            "reconstructed_sha256": reconstructed_sha,
            "integrity_ok": (
                not has_overlap
                and not has_gap
                and reconstructed_sha == self._active.sha256
            ),
            "has_overlap": has_overlap,
            "has_gap": has_gap,
            "partitions": partitions,
        }
