"""Range header parsing for the Files download boundary."""

import pytest

from app.routers.files import _byte_span


@pytest.mark.parametrize(("header", "span"), [
    ("bytes=0-1", (0, 1)),
    ("bytes=16-4095", (16, 4095)),
    ("bytes=-7", (1048569, 1048575)),
    ("bytes=1048570-", (1048570, 1048575)),
    ("bytes=1048575-9999999", (1048575, 1048575)),
    ("bytes=8-2", None),
    ("bytes=abc", None),
    ("bytes= 0-1", None),
])
def test_file_range_parser_maps_valid_bounds_and_ignores_malformed_headers(header, span):
    assert _byte_span(header, 1048576) == span


@pytest.mark.parametrize("header", ["bytes=9999999-", "bytes=-0"])
def test_file_range_parser_refuses_unsatisfiable_spans(header):
    with pytest.raises(ValueError):
        _byte_span(header, 1048576)
