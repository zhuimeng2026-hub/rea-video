"""D1–D3: handoff schema version negotiation and consumer self-introspection."""
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rea_video.integrations.capsule_cinema import (  # noqa: E402
    HANDOFF_SCHEMA, HANDOFF_SCHEMA_COMPAT, write_handoff,
)


def test_schema_strings_are_known_versions():
    assert HANDOFF_SCHEMA == "rea_video.remake_handoff.v1"
    assert HANDOFF_SCHEMA in HANDOFF_SCHEMA_COMPAT


def test_write_handoff_records_schema_compat():
    b = {
        "source": {"width": 1080, "height": 1920, "fps": 30, "duration": 6.0, "has_audio": True, "filename": "x.mp4"},
        "shots": [{"index": 1, "start": 0, "end": 6, "duration": 6.0, "base": {"label": "live_action"},
                   "assets": {}, "replication": {}}],
        "packaging": {"text_cues": []},
        "production_plan": {"model": "seedance", "spec": {}},
    }
    with tempfile.TemporaryDirectory() as d:
        p = write_handoff(b, Path(d), [])
        data = json.loads(p.read_text(encoding="utf-8"))
        assert data["schema"] == HANDOFF_SCHEMA
        assert data["schema_compat"] == list(HANDOFF_SCHEMA_COMPAT)
        # studio-side string accepted: writer's schema must be inside its compat set
        studio_supported = set(data["schema_compat"])
        assert data["schema"] in studio_supported, "version drift: writer schema not in declared compat set"
