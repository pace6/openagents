"""Public archive validation."""

import io
import json
import zipfile

import pytest

from app.infrastructure.postgres.public_shares import StoredPublicShareArchive


def _zip(*files, entrypoint="index.html", compression=zipfile.ZIP_STORED):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression) as archive:
        for path, data in files:
            archive.writestr(path, data)
        archive.writestr("__openagents_project__.json", json.dumps({"entrypoint": entrypoint}))
    return out.getvalue()


@pytest.mark.parametrize("case, entrypoint", [
    ("invalid_zip", None), ("oversized_expansion", None), ("missing_entry", None), ("valid_zip", "index.html"),
])
def test_public_archive_entrypoint_reads_only_a_valid_project_bundle(case, entrypoint):
    """PublicShareArchive.entrypoint validates the archive before exposing an entry page."""
    if case == "invalid_zip":
        archive = b"not a zip"
    elif case == "oversized_expansion":
        archive = _zip(("index.html", b"x" * (25 * 1024 * 1024 + 1)), compression=zipfile.ZIP_DEFLATED)
    elif case == "missing_entry":
        archive = _zip(("index.html", b"x"), entrypoint="other.html")
    else:
        archive = _zip(("index.html", b"<p>ok</p>"))
    assert StoredPublicShareArchive().entrypoint(archive) == entrypoint
