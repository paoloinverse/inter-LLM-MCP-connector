"""Fixture corpus for SP-03 file-pipeline tests (tiny, deterministic, offline).

Everything is generated in memory - no binary files in the repo. Verified
against the installed ``filetype`` 1.2.0 / ``mimetypes`` before use:

* ``TINY_PNG``      -> magic ``image/png``
* ``TINY_PDF``      -> magic ``application/pdf`` (%PDF header)
* ``BIN_BYTES``     -> magic ``None`` (generic binary)
* ``text/markdown`` etc. resolve through ``mimetypes`` by extension.
"""

from __future__ import annotations

import base64
from pathlib import Path

#: 1x1 PNG, base64-encoded (kernel ``Attachment`` base64 source + magic tests).
TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
TINY_PNG = base64.b64decode(TINY_PNG_B64)

#: Minimal PDF (valid %PDF magic; xref is deliberately terse - magic detection
#: and routing tests never need a fully conformant document).
TINY_PDF = (
    b"%PDF-1.4\n"
    b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]>>endobj\n"
    b"trailer<</Root 1 0 R>>\n%%EOF\n"
)

#: Generic binary: filetype magic returns None for these bytes.
BIN_BYTES = b"\x00\x01\x02\x03\xfe\xff\x7f"

TEXT_FILES = {
    "notes.txt": b"hello world\n",
    "notes.md": b"# Title\n\nSome **markdown**.\n",
    "data.json": b'{"key": "value", "n": 42}\n',
    "script.py": b"def main():\n    return 0\n",
}


def write_corpus(directory: Path, names: list[str] | None = None) -> dict[str, Path]:
    """Write text fixtures (and optionally media) into *directory*; returns paths."""
    directory.mkdir(parents=True, exist_ok=True)
    wanted = names or list(TEXT_FILES)
    paths: dict[str, Path] = {}
    for name in wanted:
        if name in TEXT_FILES:
            payload = TEXT_FILES[name]
        elif name.endswith(".png"):
            payload = TINY_PNG
        elif name.endswith(".pdf"):
            payload = TINY_PDF
        elif name.endswith(".bin"):
            payload = BIN_BYTES
        else:
            payload = name.encode("utf-8")
        path = directory / name
        path.write_bytes(payload)
        paths[name] = path
    return paths
