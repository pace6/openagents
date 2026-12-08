"""Open and validate a saved web project archive.

The archive rules are Files' (business/file_publications). This module keeps the names and the
API public shares use, and forwards to Files; it is temporary until public shares read bundles
through Files' port (owner Sharing/Workspace).
"""

import re

from app.business.file_publications import (
    MANIFEST, MAX_BUNDLE_BYTES as MAX_BYTES, MAX_BUNDLE_FILES as MAX_FILES, open_bundle, valid_project_path,
)
from app.business.files import FileRejected

__all__ = ["MANIFEST", "MAX_BYTES", "MAX_FILES", "InvalidProjectArchive", "with_storage_shim", "valid_path",
           "open_archive"]


class InvalidProjectArchive(ValueError):
    pass


# The sandbox gives a page an opaque origin, where reading localStorage or
# sessionStorage throws and stops the page's script; generated pages use them
# for scores and progress. Give such pages an in-memory stand-in for the view.
STORAGE_SHIM = b'<script>(function(){function M(){var d=Object.create(null);return Object.create(Storage.prototype,{length:{get:function(){return Object.keys(d).length}},key:{value:function(i){var k=Object.keys(d);return i<k.length?k[i]:null}},getItem:{value:function(k){k=String(k);return k in d?d[k]:null}},setItem:{value:function(k,v){d[String(k)]=String(v)}},removeItem:{value:function(k){delete d[String(k)]}},clear:{value:function(){d=Object.create(null)}}})}["localStorage","sessionStorage"].forEach(function(n){try{window[n]}catch(e){try{Object.defineProperty(window,n,{value:M(),configurable:true})}catch(_){}}})})();</script>'


def with_storage_shim(html):
    """Insert STORAGE_SHIM before the page's own scripts, keeping any doctype first."""
    for pattern in (rb'<head\b[^>]*>', rb'<html\b[^>]*>', rb'<!doctype[^>]*>'):
        match = re.search(pattern, html, re.I)
        if match: return html[:match.end()] + STORAGE_SHIM + html[match.end():]
    return STORAGE_SHIM + html


def valid_path(path):
    return valid_project_path(path)


def open_archive(data):
    """(archive, manifest) for a bundle's bytes; raise when the bundle is invalid."""
    try:
        bundle = open_bundle(data)
    except FileRejected as exc:
        raise InvalidProjectArchive(exc.message) from exc
    return bundle.archive, {"entrypoint": bundle.entrypoint, "files": bundle.files}
