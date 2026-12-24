"""The network client. Nothing leaves this machine: a connection is either a stand-in or a real `http.client` connection to a
server on 127.0.0.1 that the test starts."""
import http.client
import json
import socket
import ssl
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from hermes_agent import Agent, Stop
from hermes_chat_adapter import GEMINI, GROQ, ChatModel, ModelCallFailed, Profile
from hermes_chat_adapter.transport import MAX_RESPONSE_BYTES, HttpsClient
from secbase.core import events
from secbase.core.tools import Param, Tool, ToolRegistry, ToolRunner

from chat_helpers import MODELS, PROFILES, READER, SECRET, call, reply

REQUEST = {"model": "m", "messages": [{"role": "user", "content": "héllo ☃ \ud800"}]}


class Response:
    def __init__(self, status=200, body=None):
        self.status = status
        self.body = json.dumps(reply(text="ok")).encode() if body is None else body
        self.reads = 0

    def read(self, limit):
        self.reads += 1
        return self.body[:limit]


class Connections:
    """A stand-in for `http.client.HTTPSConnection` that records what it was given. `fail`: {step: exception}."""

    def __init__(self, *responses, fail=None):
        self.responses, self.fail = list(responses), fail or {}
        self.made: list = []

    def __call__(self, host, **options):
        self._step("connect")
        connection = _Connection(self, host, options)
        self.made.append(connection)
        return connection

    def _step(self, name):
        if name in self.fail:
            raise self.fail[name]


class _Connection:
    def __init__(self, owner, host, options):
        self.owner, self.host, self.options = owner, host, options
        self.sent, self.closed, self.debuglevel, self.response = None, False, None, None

    def set_debuglevel(self, level):
        self.debuglevel = level

    def request(self, method, path, body, headers):
        self.owner._step("request")
        self.sent = (method, path, body, headers)

    def getresponse(self):
        self.owner._step("getresponse")
        self.response = self.owner.responses.pop(0)
        return self.response

    def close(self):
        self.closed = True


def client(connections, profile=GROQ, key=SECRET, **options):
    return HttpsClient(profile, key, connect=connections, **options)


@pytest.mark.parametrize("profile, host, path", [
    (GROQ, "api.groq.com", "/openai/v1/chat/completions"),
    (GEMINI, "generativelanguage.googleapis.com", "/v1beta/openai/chat/completions")], ids=["groq", "gemini"])
def test_one_post_goes_to_the_providers_own_address(profile, host, path, monkeypatch):
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "GROQ_BASE_URL", "OPENAI_BASE_URL"):
        monkeypatch.setenv(name, "http://elsewhere.invalid:9")
    connections = Connections(Response())
    assert client(connections, profile, timeout_s=12).create(REQUEST) == reply(text="ok")
    (made,) = connections.made
    assert made.host == host and made.options["timeout"] == 12 and made.closed and made.debuglevel == 0
    method, sent_path, body, headers = made.sent
    assert (method, sent_path) == ("POST", path)
    assert headers == {"Authorization": "Bearer " + SECRET, "Content-Type": "application/json", "Accept": "application/json",
                       "User-Agent": "hermes-chat-adapter"}
    assert body.isascii() and json.loads(body) == REQUEST
    assert SECRET.encode() not in body


def test_certificates_and_host_names_are_checked_and_no_secrets_are_logged(monkeypatch, tmp_path):
    monkeypatch.setenv("SSLKEYLOGFILE", str(tmp_path / "keys.log"))
    connections = Connections(Response())
    client(connections).create(REQUEST)
    context = connections.made[0].options["context"]
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    assert context.keylog_filename is None and not (tmp_path / "keys.log").exists()


def test_the_real_connection_class_is_the_default():
    assert HttpsClient(GROQ, "k")._connect is http.client.HTTPSConnection


def test_the_key_is_not_in_the_repr():
    made = client(Connections())
    assert repr(made) == str(made) == "HttpsClient(groq)"


@pytest.mark.parametrize("key", ["", "a b", "a\r\nX-Other: 1", "a\n", "é", "k" * 513, None, b"k"])
def test_a_key_that_is_not_a_plain_token_is_refused_without_being_quoted(key):
    with pytest.raises(ValueError) as caught:
        HttpsClient(GROQ, key)
    assert str(caught.value) == "the key is not a plain token"


def test_a_made_up_profile_is_refused():
    other = Profile(name="groq", endpoint="https://elsewhere.invalid/v1", key_variable="GROQ_API_KEY",
                    allowed_keys=GROQ.allowed_keys, extra=GROQ.extra)
    for profile in (other, "groq", None):
        with pytest.raises(ValueError):
            HttpsClient(profile, "k")


@pytest.mark.parametrize("timeout", [0, -1, 601, float("nan"), float("inf"), True, "30", None])
def test_a_timeout_that_is_not_a_limit_is_refused(timeout):
    with pytest.raises(ValueError):
        HttpsClient(GROQ, "k", timeout_s=timeout)


def failed(made, request=REQUEST) -> ModelCallFailed:
    with pytest.raises(ModelCallFailed) as caught:
        made.create(request)
    error = caught.value
    assert error.__cause__ is None and error.__context__ is None
    text = "".join(traceback.format_exception(type(error), error, error.__traceback__))
    assert SECRET not in text and "quoted data" not in text
    return error


@pytest.mark.parametrize("status, kind", [(201, "unknown"), (301, "connection"), (302, "connection"), (400, "invalid_request"),
                                          (401, "auth"), (429, "rate_limited"), (500, "server"), (503, "overloaded")])
def test_a_status_other_than_200_has_its_kind_and_its_body_is_not_read(status, kind):
    connections = Connections(Response(status, b"quoted data " + SECRET.encode()))
    assert failed(client(connections)).kind == kind
    assert connections.made[0].response.reads == 0 and connections.made[0].closed
    assert len(connections.made) == 1                        # a redirect is not followed and nothing is tried again


@pytest.mark.parametrize("step", ["connect", "request", "getresponse"])
@pytest.mark.parametrize("error, kind", [
    (TimeoutError("quoted data"), "timeout"), (socket.timeout("quoted data"), "timeout"),
    (ConnectionResetError("quoted data"), "connection"), (socket.gaierror("quoted data"), "connection"),
    (ssl.SSLCertVerificationError("quoted data"), "connection"), (http.client.RemoteDisconnected("quoted data"), "connection"),
    (http.client.IncompleteRead(b"quoted data"), "connection"), (ValueError("Invalid header value " + SECRET), "unknown")])
def test_a_failure_of_the_connection_is_a_fixed_word(step, error, kind):
    connections = Connections(Response(), fail={step: error})
    assert failed(client(connections)).kind == kind
    assert all(made.closed for made in connections.made)


@pytest.mark.parametrize("body", [b"", b"quoted data", b"[1]", b'"ok"', b'{"a": NaN}', b"\xff\xfe\x00", b"[" * 100_000,
                                  b'{"a":' + b"[" * 100_000 + b"]" * 100_000 + b"}"])
def test_a_reply_that_is_not_a_json_object(body):
    assert failed(client(Connections(Response(body=body)))).kind == "bad_response"


def _sized(size: int) -> bytes:
    return json.dumps({"a": "x" * (size - 9)}).encode()


def test_a_reply_at_the_size_limit_is_read_and_one_above_it_is_not():
    assert len(_sized(MAX_RESPONSE_BYTES)) == MAX_RESPONSE_BYTES
    assert client(Connections(Response(body=_sized(MAX_RESPONSE_BYTES)))).create(REQUEST)["a"].startswith("x")
    assert failed(client(Connections(Response(body=_sized(MAX_RESPONSE_BYTES + 1))))).kind == "bad_response"


@pytest.mark.parametrize("request_", [{"a": float("nan")}, {"a": object()}])
def test_a_request_that_is_not_json_opens_no_connection(request_):
    connections = Connections()
    assert failed(client(connections), request_).kind == "invalid_request"
    assert connections.made == []


@pytest.mark.parametrize("profile", PROFILES, ids=lambda p: p.name)
def test_a_whole_run_through_the_client(profile):
    calls = []
    replies = [reply(call("add", {"a": 1, "b": 2}, "c1", signature="sig"), usage={"total_tokens": 9}), reply(text="3")]
    connections = Connections(*[Response(body=json.dumps(item).encode()) for item in replies])
    registry = ToolRegistry()
    number = Param("int", minimum=0, maximum=9)
    registry.register(Tool("add", "read", {"a": number, "b": number}, lambda a, b: calls.append((a, b)) or str(a + b)))
    runner = ToolRunner(registry, authorize=lambda p, perm: True, log=events.SecurityLog(events.MemorySink()))
    model = ChatModel(client(connections, profile), profile=profile, model=MODELS[profile.name])
    result = Agent(model, runner).run(READER, "Add one and two.")
    assert result.stop == Stop.DONE and result.text == "3" and calls == [(1, 2)]
    second = json.loads(connections.made[1].sent[2])
    assert second["messages"][-1]["tool_call_id"] == "c1"
    assert ("extra_content" in second["messages"][-2]["tool_calls"][0]) is profile.signatures


# ------------------------------------------------------------------------------- a real http.client connection, on this machine
class Server:
    def __init__(self, status=200, body=b"{}", headers=(), stall=None):
        outer = self
        self.seen: list = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):                               # noqa: N802
                outer.seen.append((self.path, dict(self.headers), self.rfile.read(int(self.headers["Content-Length"]))))
                if stall is not None:
                    stall.wait(5)
                    return
                self.send_response(status)
                for name, value in headers:
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http.daemon_threads = True
        threading.Thread(target=self.http.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def connect(self, _host, *, timeout, context):
        return http.client.HTTPConnection("127.0.0.1", self.http.server_address[1], timeout=timeout)

    def close(self):
        self.http.shutdown()
        self.http.server_close()


@pytest.fixture
def serve():
    made: list = []

    def start(**options):
        made.append(Server(**options))
        return made[-1]

    yield start
    for server in made:
        server.close()


def test_a_real_connection_sends_the_request_and_reads_the_reply(serve):
    server = serve(body=json.dumps(reply(text="ok")).encode())
    assert client(server.connect).create(REQUEST) == reply(text="ok")
    ((path, headers, body),) = server.seen
    assert path == "/openai/v1/chat/completions" and json.loads(body) == REQUEST
    assert headers["Authorization"] == "Bearer " + SECRET and headers["User-Agent"] == "hermes-chat-adapter"


def test_a_real_redirect_is_not_followed(serve):
    elsewhere = serve(body=b'{"a": 1}')
    location = f"http://127.0.0.1:{elsewhere.http.server_address[1]}/stolen"
    server = serve(status=307, headers=(("Location", location),))
    assert failed(client(server.connect)).kind == "connection"
    assert len(server.seen) == 1 and elsewhere.seen == []


def test_a_real_server_that_does_not_answer_times_out(serve):
    stall = threading.Event()
    server = serve(stall=stall)
    try:
        assert failed(client(server.connect, timeout_s=0.2)).kind == "timeout"
    finally:
        stall.set()
