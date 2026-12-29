"""Upstream's files are used as they came, so taking a new version is a copy."""

import vendor


def test_vendored_files_are_unmodified() -> None:
    record = vendor.json.loads(vendor.SOURCE.read_text())
    changed = [
        name
        for name, digest in record["sha256"].items()
        if vendor.digest(vendor.ROOT / name) != digest
    ]
    assert not changed
    assert set(record["sha256"]) == set(vendor.FILES.values())
