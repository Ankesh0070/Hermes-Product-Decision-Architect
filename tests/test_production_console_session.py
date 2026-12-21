"""Console sessions end by themselves, and production has no development shortcuts.

The console is driven as a browser session would drive it (Streamlit AppTest, real API in-process); only the clock is
replaced, so "30 minutes later" takes no time.
"""
import pytest

from ui_support import ConsoleEnv, has_button, texts

from hermes_console import auth


class FakeClock:
    def __init__(self, monkeypatch, start=10_000.0):
        self.now = start
        monkeypatch.setattr(auth, "clock", lambda: self.now)

    def advance(self, minutes: float):
        self.now += minutes * 60


@pytest.fixture
def env(tmp_path, monkeypatch):
    for name in ("HERMES_UI_SESSION_IDLE_MINUTES", "HERMES_UI_SESSION_MAX_HOURS"):
        monkeypatch.delenv(name, raising=False)
    e = ConsoleEnv(tmp_path, monkeypatch)
    yield e
    e.close()


def signed_in(at) -> bool:
    return "hc_identity" in at.session_state and "hc_client" in at.session_state


def signed_out_screen(at) -> bool:
    return any(w.key == "hcw_signin_key" for w in at.text_input)


# --------------------------------------------------------------------------------------------- the limits themselves
@pytest.mark.parametrize("idle, longest", [(None, None), ("", ""), ("0", "0"), ("-5", "-1"), ("abc", "xyz"), ("99999", "99999"),
                                           ("1441", "169"), ("3.5", "2.5")])
def test_a_missing_or_nonsense_limit_means_the_default_never_no_limit(monkeypatch, idle, longest):
    for name, value in (("HERMES_UI_SESSION_IDLE_MINUTES", idle), ("HERMES_UI_SESSION_MAX_HOURS", longest)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    assert auth.session_limits() == (30 * 60, 8 * 3600)


def test_limits_can_be_set_within_range(monkeypatch):
    monkeypatch.setenv("HERMES_UI_SESSION_IDLE_MINUTES", "5")
    monkeypatch.setenv("HERMES_UI_SESSION_MAX_HOURS", "2")
    assert auth.session_limits() == (300, 7200)
    monkeypatch.setenv("HERMES_UI_SESSION_IDLE_MINUTES", "1440")
    monkeypatch.setenv("HERMES_UI_SESSION_MAX_HOURS", "168")
    assert auth.session_limits() == (86400, 604800)


# ---------------------------------------------------------------------------------------------------- idle timeout
def test_an_idle_session_is_signed_out_and_its_key_is_dropped(env, monkeypatch):
    clock = FakeClock(monkeypatch)
    at = env.sign_in("approver")
    assert signed_in(at) and "Signs out after 30 min idle or 8 h" in texts(at)
    clock.advance(29)
    at.run()
    assert signed_in(at) and not at.exception
    clock.advance(31)                                              # 31 minutes since the last click
    at.run()
    assert not at.exception and not signed_in(at) and signed_out_screen(at)
    assert "30 minutes without activity" in texts(at)
    assert "hc_client" not in at.session_state and "hc_identity" not in at.session_state     # the API key is gone, not hidden


def test_activity_keeps_a_session_alive_past_the_idle_limit(env, monkeypatch):
    clock = FakeClock(monkeypatch)
    at = env.sign_in("viewer")
    for _ in range(6):                                             # six clicks, 20 minutes apart: two hours, never idle 30
        clock.advance(20)
        at.run()
        assert signed_in(at)


def test_the_idle_limit_follows_the_setting(env, monkeypatch):
    monkeypatch.setenv("HERMES_UI_SESSION_IDLE_MINUTES", "5")
    clock = FakeClock(monkeypatch)
    at = env.sign_in("viewer")
    clock.advance(4)
    at.run()
    assert signed_in(at)
    clock.advance(6)
    at.run()
    assert not signed_in(at) and "5 minutes without activity" in texts(at)


# ------------------------------------------------------------------------------------------------ absolute lifetime
def test_a_session_ends_after_its_maximum_length_however_active_the_person_is(env, monkeypatch):
    monkeypatch.setenv("HERMES_UI_SESSION_MAX_HOURS", "1")
    clock = FakeClock(monkeypatch)
    at = env.sign_in("approver")
    clock.advance(25)
    at.run()
    clock.advance(25)
    at.run()
    assert signed_in(at)                                           # 50 minutes, busy
    clock.advance(25)                                              # 75 minutes: still clicking every 25, never idle
    at.run()
    assert not signed_in(at) and signed_out_screen(at) and "maximum length of 1 hours" in texts(at)


def test_signing_in_again_starts_a_fresh_session(env, monkeypatch):
    clock = FakeClock(monkeypatch)
    at = env.sign_in("viewer")
    clock.advance(45)
    at.run()
    assert not signed_in(at)
    at.text_input(key="hcw_signin_key").set_value(env.keys["viewer"])
    at.button[0].click().run()
    assert signed_in(at) and not at.exception
    clock.advance(20)
    at.run()
    assert signed_in(at)


# ---------------------------------------------------------------------------------------------------- fail closed
def test_a_session_without_a_readable_clock_is_ended_not_trusted(env, monkeypatch):
    FakeClock(monkeypatch)
    at = env.sign_in("viewer")
    del at.session_state["hc_session_started"]
    at.run()
    assert not signed_in(at) and "could not be verified" in texts(at)


def test_a_clock_that_goes_backwards_ends_the_session(env, monkeypatch):
    clock = FakeClock(monkeypatch)
    at = env.sign_in("viewer")
    clock.advance(-5)
    at.run()
    assert not signed_in(at) and "could not be verified" in texts(at)


def test_an_expired_session_sends_nothing_to_the_api(env, monkeypatch):
    clock = FakeClock(monkeypatch)
    at = env.sign_in("approver")
    clock.advance(60)
    before = len(env.calls)
    at.run()
    assert not signed_in(at)
    assert len(env.calls) == before, env.calls[before:]            # not one request is made with the dead session's key


def test_sign_out_still_clears_the_session_clock_too(env, monkeypatch):
    FakeClock(monkeypatch)
    at = env.sign_in("viewer")
    at.sidebar.button(key="hcw_signout").click().run()
    assert not signed_in(at) and "hc_session_started" not in at.session_state and "hc_session_active" not in at.session_state


# ------------------------------------------------------------------------- production has no development shortcuts
def test_production_does_not_offer_to_continue_without_a_key(env, monkeypatch):
    monkeypatch.setenv("HERMES_ENV", "production")
    at = env.new_app().run()
    assert signed_out_screen(at) and not has_button(at, "hcw_nokey")
    assert "Continue without a key" not in texts(at)


def test_development_still_offers_it(env, monkeypatch):
    monkeypatch.setenv("HERMES_ENV", "development")
    at = env.new_app().run()
    assert has_button(at, "hcw_nokey")


def test_production_never_signs_in_with_the_environment_key_even_when_asked_to(env, monkeypatch):
    monkeypatch.setenv("HERMES_ENV", "production")
    monkeypatch.setenv("HERMES_API_KEY", env.keys["admin"])
    monkeypatch.setenv("HERMES_UI_ALLOW_ENV_KEY", "true")
    at = env.new_app().run()
    assert not signed_in(at) and signed_out_screen(at)
    assert env.calls == []                                         # it did not even try
    assert "never used in production" in texts(at)
    assert env.keys["admin"] not in texts(at)


def test_outside_production_the_opt_in_environment_key_still_works(env, monkeypatch):
    monkeypatch.setenv("HERMES_ENV", "development")
    monkeypatch.setenv("HERMES_API_KEY", env.keys["viewer"])
    monkeypatch.setenv("HERMES_UI_ALLOW_ENV_KEY", "true")
    assert signed_in(env.new_app().run())


def test_production_refuses_the_no_key_path_even_if_the_button_were_forged(env, monkeypatch):
    monkeypatch.setenv("HERMES_ENV", "production")
    assert auth._try_without_key() is None and env.calls == []


def test_the_unset_environment_is_production(monkeypatch):
    monkeypatch.delenv("HERMES_ENV", raising=False)
    assert auth.production_mode() is True and auth.env_key_allowed() is False
    monkeypatch.setenv("HERMES_ENV", "test")
    assert auth.production_mode() is False
