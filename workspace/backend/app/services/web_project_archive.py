"""Open and validate a saved web project archive."""

import io
import json
import re
import zipfile


MANIFEST = '__openagents_project__.json'
MAX_BYTES = 25 * 1024 * 1024
MAX_FILES = 500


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
    if not isinstance(path, str): return False
    parts = path.split('/')
    return bool(path) and len(path) <= 512 and all(p and not p.startswith('.') and p not in ('node_modules', '__pycache__') for p in parts) and not any(c in path for c in '\\:%?#\x00') and not any(ord(c) < 32 for c in path) and path != MANIFEST


def open_archive(data):
    """(archive, manifest) for a bundle's bytes; raise when the bundle is invalid."""
    try:
        if len(data) > MAX_BYTES + 1024 * 1024: raise ValueError()
        archive = zipfile.ZipFile(io.BytesIO(data))
        infos = archive.infolist()
        if len(infos) > MAX_FILES + 1 or sum(i.file_size for i in infos if i.filename != MANIFEST) > MAX_BYTES: raise ValueError()
        names = [i.filename for i in infos]
        if len(set(names)) != len(names) or MANIFEST not in names: raise ValueError()
        if any(n != MANIFEST and not valid_path(n) for n in names): raise ValueError()
        if archive.getinfo(MANIFEST).file_size > 65536: raise ValueError()
        manifest = json.loads(archive.read(MANIFEST))
        entry = manifest['entrypoint']
        if not valid_path(entry) or not entry.lower().endswith(('.html', '.htm')) or entry not in names: raise ValueError()
        manifest['files'] = sorted(n for n in names if n != MANIFEST)
        return archive, manifest
    except (ValueError, KeyError, TypeError, zipfile.BadZipFile, RuntimeError, OSError):
        raise InvalidProjectArchive('Project bundle is unavailable or invalid.')
