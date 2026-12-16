from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest


@pytest.fixture
def sample_pdf(tmp_path):
    script = Path(__file__).parents[1] / "examples" / "generate_sample.py"
    spec = importlib.util.spec_from_file_location("sample_generator", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.generate_sample(tmp_path / "sample paper.pdf")
