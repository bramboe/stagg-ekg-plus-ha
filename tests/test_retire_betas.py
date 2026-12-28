"""Which published pre-releases the retire-betas workflow turns into drafts."""

import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).parents[1] / ".github" / "scripts" / "retire_betas.py"
spec = importlib.util.spec_from_file_location("retire_betas", SCRIPT)
retire_betas = importlib.util.module_from_spec(spec)
spec.loader.exec_module(retire_betas)


def test_only_betas_older_than_main_are_retired():
    tags = ["v1.5.0b6", "v1.5.0b7", "v1.5.0b8", "v1.5.0b10", "not-a-version"]
    assert retire_betas.superseded(tags, "1.5.0b7") == ["v1.5.0b6"]


def test_stable_version_retires_its_betas():
    assert retire_betas.superseded(["v1.5.0b7", "v1.5.1b1"], "1.5.0") == ["v1.5.0b7"]
