"""Stable native releases have a dedicated namespace and a matching wheel."""
from pathlib import Path
import runpy

import pytest

native_tag = runpy.run_path(str(Path(__file__).resolve().parents[1] / "publish_host_tools.py"))["native_tag"]


def test_native_host_tags_are_distinct_from_guest_and_server():
    assert native_tag("1.0.2") == "host-tools-v1.0.2"
    for version in ("1.0.0b26", "1.0.2-beta.2", "main", "1.0", "v1.0.2", "1.0.2/other"):
        with pytest.raises(ValueError):
            native_tag(version)
