"""Independent adversarial tests for the member-map portfolio sidecar.

These tests use the real handler, source projector, and portfolio engine with
synthetic public artifacts only.  They intentionally do not exercise browser
transport or any member-state persistence path.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import pytest


ROOT = Path(__file__).resolve().parents[1]
API_DIR = ROOT / "vercel-api" / "api"
# Exercise the deployed package, not a broader local source-only checkout.
INTELLIGENCE_DIR = API_DIR / "portfolio_core"
def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("point", (*range(32), 127))
def test_public_text_control_boundary_keeps_strip_order(point):
    sources = _load("public_text_control_test", INTELLIGENCE_DIR / "portfolio_public_sources.py")
    char = chr(point)
    for validate in (sources._safe_text, sources.safe_public_text):
        assert validate('가' + char + '나', 160) is None
        assert validate(char + '가' + char, 160) == ('가' if char.isspace() else None)


def test_public_text_unicode_length_and_existing_sensitive_boundaries():
    sources = _load("public_text_unicode_test", INTELLIGENCE_DIR / "portfolio_public_sources.py")
    for validate in (sources._safe_text, sources.safe_public_text):
        for value in ('한글😀', '가\x80나', '가\u2028나', '가\u2029나', '가\ud800나'):
            assert validate('  ' + value + '  ', len(value)) == value
            assert validate(value, len(value) - 1) is None
        for value in (None, 1, b'plain', 'sample@example.invalid', 'Bearer synthetic',
                      'sk-proj-syntheticvalue', '/Users/synthetic/example', '<b>자료</b>'):
            assert validate(value, 160) is None
