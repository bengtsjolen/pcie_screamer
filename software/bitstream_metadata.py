"""Sidecar metadata for built bitstreams.

The firmware embeds ``BUILD_VERSION`` and serves it over FT601.  This module
writes the same version, plus the source date/commit and the bitstream digest,
next to the generated ``.bin``/``.bit`` so the app can show which bitstream it
ships with and whether a newer one is available.
"""

import hashlib
import json
import os
from datetime import datetime, timezone

SCHEMA = 1


def parse_build_version(version):
    """Return ``(date, commit, dirty)`` from a firmware BUILD_VERSION string."""
    text = (version or "").strip()
    dirty = text.endswith("*")
    if dirty:
        text = text[:-1]
    if len(text) >= 11 and text[4] == "-" and text[7] == "-" and text[10] == "-":
        return text[:10], text[11:], dirty
    return "", text, dirty


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_bitstream_metadata(bin_path, version, built_at=None, metadata_path=None):
    """Write the sidecar JSON next to ``bin_path`` and return its data."""
    bin_path = os.fspath(bin_path)
    version = (version or "").strip()
    date, commit, dirty = parse_build_version(version)
    if built_at is None:
        built_at = datetime.now(timezone.utc).replace(microsecond=0).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
    data = {
        "schema": SCHEMA,
        "version": version,
        "date": date,
        "commit": commit,
        "dirty": dirty,
        "sha256": _sha256(bin_path),
        "built_at": built_at,
    }
    if metadata_path is None:
        metadata_path = os.path.splitext(bin_path)[0] + ".json"
    with open(metadata_path, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)
        handle.write("\n")
    return data


def write_build_metadata(root, gateware_dir, build_name, version_path=None, built_at=None):
    """Write metadata for ``<gateware_dir>/<build_name>.bin``.

    ``version_path`` defaults to the firmware Makefile's ``bios.version`` file
    under ``<root>/software/bios/``.
    """
    if version_path is None:
        version_path = os.path.join(root, "software", "bios", "bios.version")
    with open(version_path, encoding="utf-8") as handle:
        version = handle.read().strip()
    bin_path = os.path.join(gateware_dir, build_name + ".bin")
    return write_bitstream_metadata(bin_path, version, built_at=built_at)
