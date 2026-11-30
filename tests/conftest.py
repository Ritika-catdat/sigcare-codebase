import pytest


@pytest.fixture(autouse=True)
def _no_textract_frontsheet_fallback(monkeypatch):
    """Tests never call AWS: the front-sheet Textract fallback is off unless a test turns it on."""
    monkeypatch.setenv("SIGCARE_FRONTSHEET_TEXTRACT_FALLBACK", "false")
