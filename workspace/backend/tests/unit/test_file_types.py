"""File kind and grouping cases without Workspace setup."""

import pytest

from app.business.file_types import group_for, kind_for


class TestClassification:

    @pytest.mark.parametrize("filename,content_type,kind,group", [
        ("a.pdf", "application/pdf", "pdf", "documents"),
        ("REPORT.DOCX", "application/octet-stream", "doc", "documents"),
        ("data.csv", "text/csv", "sheet", "sheets"),
        ("deck.pptx", "", "slides", "slides"),
        ("notes.md", "", "markdown", "documents"),
        ("main.py", "application/octet-stream", "code", "code"),
        ("shot.PNG", "", "image", "images"),
        ("song.mp3", "", "audio", "audio"),
        ("clip.mov", "", "video", "video"),
        ("page.html", "text/html", "web", "web"),
        ("https://example.com", "", "web", "web"),
        ("bundle.tar.gz", "", "archive", "archives"),
        ("mystery", "application/octet-stream", "unknown", "other"),
        ("noext", "image/png", "image", "images"),
    ])
    def test_kind_and_group(self, filename, content_type, kind, group):
        assert kind_for(filename, content_type) == kind
        assert group_for(filename, content_type) == group

    def test_extension_beats_content_type(self):
        """Uploads routinely arrive as octet-stream; the name is what shows."""
        assert kind_for("report.pdf", "application/octet-stream") == "pdf"
