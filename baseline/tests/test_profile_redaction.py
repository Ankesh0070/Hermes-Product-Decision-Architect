import pytest

from conftest import fake_anthropic_key, fake_aws_key, fake_jwt, fake_openai_key, fake_project_key
from secbase.core import redaction
from secbase.profile import DEFAULT, Profile

PROJECT = Profile(name="acme", key_prefixes=("acme_",), internal_env_prefixes=("ACME_",), internal_module_prefixes=("acmeapp",))


class TestProfile:
    def test_default_is_hashable_and_frozen(self):
        assert hash(DEFAULT) == hash(Profile())
        with pytest.raises(Exception):
            DEFAULT.name = "x"                                  # type: ignore[misc]

    @pytest.mark.parametrize("bad", [dict(key_prefixes=("a",)), dict(key_prefixes=("bad prefix_",)), dict(default_field_limit=0),
                                     dict(marker_prefix="no spaces"), dict(internal_env_prefixes=("x",))])
    def test_bad_profiles_are_refused(self, bad):
        with pytest.raises(ValueError):
            Profile(**bad)

    def test_limits_fall_back_to_the_default(self):
        p = Profile(field_limits=(("title", 80),), list_limits=(("facts", 5, 100),))
        assert p.field_limit("title") == 80 and p.field_limit("other") == p.default_field_limit
        assert p.list_limit("facts") == (5, 100)


class TestRedaction:
    @pytest.mark.parametrize("make", [fake_anthropic_key, fake_openai_key, fake_aws_key, fake_jwt])
    def test_common_credentials_are_redacted(self, make):
        secret = make()
        out = redaction.redact_secrets(f"please use {secret} for the call")
        assert secret not in out and "[REDACTED" in out
        assert redaction.contains_secret(f"x {secret} y")

    def test_project_key_shape_needs_the_profile(self):
        secret = fake_project_key("acme_")
        assert secret in redaction.redact_secrets(f"key {secret}")          # the default profile does not know this shape
        assert secret not in redaction.redact_secrets(f"key {secret}", profile=PROJECT)

    def test_assignments_and_bearer_headers(self):
        # the loose rules (`key = value`) can mangle prose, so they run only in strict mode, never over text a person wrote
        for text in ("api_key = abcd1234efgh5678", '{"password": "abcdefgh12345678"}'):
            assert redaction.contains_secret(text, business_text=False), text
            assert "abcd1234efgh5678" not in redaction.redact_secrets(text) and "abcdefgh12345678" not in redaction.redact_secrets(text)
        for text in ("Authorization: Bearer " + "abcdefghijklmnop1234", "postgres" + "://user:" + "pa55word" + "@db.internal:5432/app"):
            assert redaction.contains_secret(text), text
            assert "pa55word" not in redaction.redact_secrets(text) and "abcdefghijklmnop1234" not in redaction.redact_secrets(text)

    def test_private_key_block(self):
        block = "-----BEGIN " + "PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n-----END " + "PRIVATE KEY-----"
        assert block not in redaction.redact_secrets(block) and "MIIEvQ" not in redaction.redact_secrets(block)

    @pytest.mark.parametrize("text", ["Order 4471 shipped on 2026-03-02", "The api key rotation reduced failures by 12%", "token budget: 4000",
                                      "password reset volume dropped 7%", "commit 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"])
    def test_ordinary_business_text_is_left_alone(self, text):
        assert redaction.redact_secrets(text, business_text=True) == text
        assert not redaction.contains_secret(text)

    def test_internal_details_are_removed_on_request(self):
        text = ("Traceback (most recent call last):\n  File \"/srv/acmeapp/db.py\", line 3, in connect\nValueError: boom at C:\\Users\\bob\\app\\x.py "
                "using ACME_DB_URL from http://10.0.0.5:8080/admin and acmeapp.billing.charge")
        out = redaction.redact_internal(text, profile=PROJECT)
        for leak in ("/srv/acmeapp/db.py", "C:\\Users\\bob", "ACME_DB_URL", "10.0.0.5", "acmeapp.billing"):
            assert leak not in out, leak

    def test_redact_obj_walks_containers_and_bounds_depth(self):
        secret = fake_anthropic_key()
        out = redaction.redact_obj({"a": [secret, {"b": secret}], "c": 1})
        assert secret not in repr(out) and out["c"] == 1
        deep: object = secret
        for _ in range(60):
            deep = [deep]
        assert isinstance(redaction.redact_obj(deep), list)                # no RecursionError

    def test_find_secrets_in_obj_names_the_path_not_the_value(self):
        secret = fake_anthropic_key()
        found = redaction.find_secrets_in_obj({"note": {"text": f"k {secret}"}, "ok": "fine"})
        assert found and all(secret not in repr(f) for f in found)

    def test_non_strings_pass_through(self):
        assert redaction.redact_secrets(None) is None or redaction.redact_secrets(None) == ""        # documented: never raises
