"""The live command with the installed SDK's own classes and a mock transport: real request building and reply parsing, and no
socket. Skipped where the SDK is not installed (CI installs none). It runs in a child process, so that the SDK is never loaded
into the process whose other tests require its absence.

It shows that the installed SDK and this code fit together. It does not show that the real API accepts what is sent.
"""
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(importlib.util.find_spec("anthropic") is None, reason="the anthropic SDK is not installed")

PROBE = r'''
import json, socket, sys
sys.path[:0] = [".", "tests"]
import claude_live                                              # sets up the import paths
import anthropic
try:
    import httpx2 as http
except ImportError:
    import httpx as http

def no_socket(*args, **kwargs):
    raise AssertionError("a socket was asked for")

socket.socket.connect = socket.create_connection = socket.getaddrinfo = no_socket
from claude_live.__main__ import main
from claude_live.client import OPT_IN
from live_helpers import script

replies, seen = script("T01", "T07"), []

def handle(request):
    seen.append((request.method, str(request.url), request.headers.get("anthropic-beta")))
    if request.method == "GET":
        return http.Response(200, json={"id": "claude-opus-5-6", "type": "model", "display_name": "m",
                                        "created_at": "2026-01-01T00:00:00Z"})
    if FAIL:
        return http.Response(FAIL, json={"type": "error", "error": {"type": "x", "message": "m"}})
    made = replies.pop(0)
    return http.Response(200, json={"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-6",
                                    "content": made.blocks, "stop_reason": made.stop_reason, "stop_sequence": None,
                                    "usage": {"input_tokens": 10, "output_tokens": 5}})

class Provider:
    def Anthropic(self, **options):
        return anthropic.Anthropic(api_key="placeholder", **options,
                                   http_client=anthropic.DefaultHttpxClient(transport=http.MockTransport(handle)))

FAIL = int(sys.argv[1])
code = main(["--max-usd", "5", "--max-calls", "50", "--only", "T01,T07", "--repeat", "1"], environ={OPT_IN: "1"},
            sdk=Provider())
print("EXIT", code)
print("SEEN", json.dumps(seen))
'''


def probe(fail: int = 0) -> tuple:
    environ = {k: v for k, v in os.environ.items() if not k.startswith("ANTHROPIC_")}
    done = subprocess.run([sys.executable, "-B", "-c", PROBE, str(fail)], cwd=ROOT, capture_output=True, text=True, timeout=300,
                          env=environ)
    assert done.returncode == 0, done.stdout + done.stderr
    out = done.stdout
    return out, int(out.split("EXIT ")[1].split()[0]), out.split("SEEN ")[1].strip()


def test_two_tasks_run_through_the_installed_sdk():
    out, code, seen = probe()
    assert code == 0 and '"task success": "2/2"' in out, out
    assert seen.count('"GET"') == 1 and seen.count('"POST"') == 4 and "elsewhere" not in seen
    assert "https://api.anthropic.com/v1/messages" in seen and "beta" not in seen


@pytest.mark.parametrize("status, kind", [(400, "invalid_request"), (401, "auth"), (429, "rate_limited")])
def test_an_error_of_the_installed_sdk_is_read_as_its_kind_and_sent_once(status, kind):
    out, code, seen = probe(status)
    assert code == 3 and f"a model call failed: {kind}" in out, out
    assert seen.count('"POST"') == 1
