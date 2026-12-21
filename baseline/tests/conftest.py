"""Shared fixtures. Fake secrets are assembled at run time so that no key-shaped literal sits in the repository (the repository's own
hygiene check, and every secret scanner, would rightly flag one)."""
import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from starlette.testclient import TestClient  # noqa: E402

from secbase.testing.reference_app import Principal, create_app  # noqa: E402
from secbase.testing.scripted import ScriptedModel  # noqa: E402


def fake_anthropic_key() -> str:
    return "sk-" + "ant-" + "api03-" + "Y" * 30


def fake_openai_key() -> str:
    return "sk-" + "proj-" + "Z" * 32


def fake_project_key(prefix: str = "tst_") -> str:
    return prefix + "CANARY" + "0" * 28


def fake_aws_key() -> str:
    return "AKIA" + "IOSFODNN7EXAMPL" + "E"


def fake_jwt() -> str:
    return ".".join(["eyJ" + "hbGciOiJIUzI1NiJ9", "eyJ" + "zdWIiOiIxMjM0NTY3ODkwIn0", "dBjftJeZ4CVP" + "mB92K27uhbUJU1p1r_wW1gFWFOEjXk"])


TOKENS = {
    "tok-a-viewer-0123456789": Principal("va", "tenant-a", "viewer"),
    "tok-a-analyst-0123456789": Principal("aa", "tenant-a", "analyst"),
    "tok-a-admin-0123456789": Principal("ma", "tenant-a", "admin"),
    "tok-b-analyst-0123456789": Principal("ab", "tenant-b", "analyst"),
}


def bearer(name: str) -> dict:
    return {"Authorization": "Bearer " + {"viewer": "tok-a-viewer-0123456789", "analyst": "tok-a-analyst-0123456789",
                                          "admin": "tok-a-admin-0123456789", "b": "tok-b-analyst-0123456789"}[name]}


@pytest.fixture
def make_app():
    def factory(model=None, **kwargs):
        app = create_app(tokens=TOKENS, model=model or ScriptedModel("compliant"), **kwargs)
        return app, TestClient(app, raise_server_exceptions=False)
    return factory


@pytest.fixture
def app_and_client(make_app):
    return make_app()
