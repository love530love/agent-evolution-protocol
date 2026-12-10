"""The probe must be able to say "no" to a real process, and prove it said no.

Every test that matters here spawns an actual child process that speaks (or
refuses to speak) ACP over its own stdin/stdout.  A probe validated against a
mock of itself would only prove the mock works.
"""
import json
import os
from pathlib import Path
import sys
import tempfile
import textwrap
import unittest

from agent_evolution_protocol.coordination import acp_probe as acp

#: A minimal but real ACP agent.  Behaviour is selected by the first argument so
#: one script can play every failure mode the probe has to distinguish.
AGENT = textwrap.dedent('''
    import json, sys, time

    mode = sys.argv[1] if len(sys.argv) > 1 else "happy"
    seen = []
    out = sys.stdout
    err = sys.stderr

    def send(message):
        out.write(json.dumps(message) + "\\n")
        out.flush()

    if mode == "banner":
        out.write("starting fake agent v0.1\\n")
        out.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        seen.append(message.get("method"))
        method = message.get("method")
        ident = message.get("id")
        if method == "initialize":
            if mode == "mismatch":
                send({"jsonrpc": "2.0", "id": ident,
                      "result": {"protocolVersion": 99, "agentCapabilities": {}}})
            elif mode == "error":
                send({"jsonrpc": "2.0", "id": ident,
                      "error": {"code": -32000, "message": "nope"}})
            elif mode == "silent":
                pass
            elif mode == "askfirst":
                # An agent that asks the client for permission before answering.
                send({"jsonrpc": "2.0", "id": 900,
                      "method": "session/request_permission",
                      "params": {"sessionId": "s", "toolCall": {}, "options": []}})
                for answer in sys.stdin:
                    reply = json.loads(answer)
                    if reply.get("id") == 900:
                        break
                send({"jsonrpc": "2.0", "id": ident,
                      "result": {"protocolVersion": 1, "agentCapabilities": {},
                                 "agentInfo": {"name": "fake", "version": "0.1"}}})
            else:
                send({"jsonrpc": "2.0", "id": ident,
                      "result": {"protocolVersion": 1,
                                 "agentCapabilities": {"loadSession": False},
                                 "agentInfo": {"name": "fake", "version": "0.1"},
                                 "authMethods": []}})
                # A notification between messages must not confuse the client.
                send({"jsonrpc": "2.0", "method": "session/update",
                      "params": {"sessionId": "none"}})
        elif method == "session/new":
            if mode == "nosession":
                send({"jsonrpc": "2.0", "id": ident, "result": {}})
            else:
                send({"jsonrpc": "2.0", "id": ident,
                      "result": {"sessionId": "sess_test_1"}})
        elif method == "shutdown":
            send({"jsonrpc": "2.0", "id": ident, "result": {}})
            break
    err.write(json.dumps({"seen": seen}) + "\\n")
    err.flush()
''')


class _FakeAgent(unittest.TestCase):
    """Writes the agent script once per test class and runs it with sys.executable."""

    @classmethod
    def setUpClass(cls):
        cls._folder = tempfile.TemporaryDirectory()
        cls.script = Path(cls._folder.name) / "fake_agent.py"
        cls.script.write_text(AGENT, encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls._folder.cleanup()

    def command(self, mode="happy"):
        return [sys.executable, "-I", str(self.script), mode]

    def setUp(self):
        self._work = tempfile.TemporaryDirectory()
        self.cwd = Path(self._work.name)

    def tearDown(self):
        self._work.cleanup()


# --------------------------------------------------------------------------- #
# codec
# --------------------------------------------------------------------------- #
class CodecTests(unittest.TestCase):
    def test_a_message_is_one_line_of_utf8(self):
        payload = acp.encode({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.assertTrue(payload.endswith(b"\n"))
        self.assertEqual(payload.count(b"\n"), 1)
        self.assertEqual(json.loads(payload.decode("utf-8"))["method"], "initialize")

    def test_a_payload_containing_a_newline_still_encodes_as_one_line(self):
        # ``json.dumps`` escapes control characters, so the delimiter can never
        # appear inside a message.  This is the invariant the transport depends
        # on, and it is worth pinning: a future hand-rolled serialiser would
        # break it silently.
        payload = acp.encode({"jsonrpc": "2.0", "id": 1, "result": {"text": "a\nb"}})
        self.assertEqual(payload.count(b"\n"), 1)
        self.assertEqual(json.loads(payload.decode("utf-8"))["result"]["text"], "a\nb")

    def test_a_unicode_line_separator_does_not_split_the_message(self):
        # U+2028 survives ``ensure_ascii=False`` and is a line break to
        # ``str.splitlines`` but not to a ``for line in stream`` reader; a
        # payload containing one must still arrive as a single message.
        payload = acp.encode({"jsonrpc": "2.0", "id": 1, "result": {"text": "a\u2028b"}})
        self.assertEqual(payload.count(b"\n"), 1)
        self.assertEqual(json.loads(payload.decode("utf-8"))["result"]["text"], "a\u2028b")

    def test_a_non_object_is_refused(self):
        for bad in ([], "text", 3, None):
            with self.assertRaises(ValueError):
                acp.encode(bad)

    def test_junk_decodes_to_none_rather_than_raising(self):
        self.assertIsNone(acp.decode(""))
        self.assertIsNone(acp.decode("   "))
        self.assertIsNone(acp.decode("not json"))
        self.assertIsNone(acp.decode("[1,2,3]"))
        self.assertIsNone(acp.decode(None))

    def test_a_jsonrpc_object_decodes(self):
        self.assertEqual(acp.decode('{"jsonrpc":"2.0","id":1}'), {"jsonrpc": "2.0", "id": 1})

    def test_the_initialize_request_declares_no_dangerous_capabilities(self):
        params = acp.initialize_params()
        self.assertEqual(params["protocolVersion"], 1)
        # A probe that offers file-system and terminal access is inviting a
        # stranger to drive the machine.
        self.assertFalse(params["clientCapabilities"]["fs"]["readTextFile"])
        self.assertFalse(params["clientCapabilities"]["fs"]["writeTextFile"])
        self.assertFalse(params["clientCapabilities"]["terminal"])

    def test_session_new_carries_an_absolute_cwd_and_an_empty_server_list(self):
        params = acp.session_new_params(Path("."))
        self.assertTrue(os.path.isabs(params["cwd"]))
        self.assertEqual(params["mcpServers"], [])

    def test_session_new_accepts_explicit_servers(self):
        servers = [{"name": "fs", "command": "/x", "args": [], "env": []}]
        self.assertEqual(acp.session_new_params(Path("."), mcp_servers=servers)["mcpServers"],
                         servers)


# --------------------------------------------------------------------------- #
# handshake against a real child
# --------------------------------------------------------------------------- #
class HandshakeTests(_FakeAgent):
    def test_a_conforming_agent_is_reported_ready(self):
        result = acp.handshake(self.command(), cwd=self.cwd, timeout=15)
        self.assertEqual(result["status"], acp.READY, result.get("reason"))
        self.assertEqual(result["protocol_version_answered"], 1)
        self.assertEqual(result["agent_info"], {"name": "fake", "version": "0.1"})
        self.assertTrue(result["session_id_present"])

    def test_a_handshake_is_never_reported_as_a_delivery(self):
        result = acp.handshake(self.command(), cwd=self.cwd, timeout=15)
        self.assertFalse(result["delivery"])
        self.assertIn("not a delivery", result["note"])

    def test_the_probe_never_sends_a_prompt(self):
        # If it did, "can this program speak ACP" would quietly become "send
        # this agent a message", which is a different decision with a different
        # authorisation.
        result = acp.handshake(self.command(), cwd=self.cwd, timeout=15)
        self.assertEqual(result["status"], acp.READY)
        self.assertNotIn("session/prompt", result["notifications_seen"])

    def test_a_wrong_protocol_version_is_a_mismatch_not_a_success(self):
        result = acp.handshake(self.command("mismatch"), cwd=self.cwd, timeout=15)
        self.assertEqual(result["status"], acp.PROTOCOL_MISMATCH)
        self.assertEqual(result["protocol_version_answered"], 99)

    def test_a_jsonrpc_error_is_refused(self):
        result = acp.handshake(self.command("error"), cwd=self.cwd, timeout=15)
        self.assertEqual(result["status"], acp.REFUSED)
        self.assertIn("-32000", result["reason"])

    def test_a_silent_agent_times_out_instead_of_hanging(self):
        result = acp.handshake(self.command("silent"), cwd=self.cwd, timeout=1.0)
        self.assertEqual(result["status"], acp.TIMEOUT)
        self.assertLess(result["elapsed_seconds"], 10)

    def test_a_banner_on_stdout_does_not_break_the_handshake(self):
        result = acp.handshake(self.command("banner"), cwd=self.cwd, timeout=15)
        self.assertEqual(result["status"], acp.READY, result.get("reason"))
        self.assertGreaterEqual(result["non_acp_lines"], 1)

    def test_a_session_without_an_id_is_not_a_handshake(self):
        result = acp.handshake(self.command("nosession"), cwd=self.cwd, timeout=15)
        self.assertEqual(result["status"], acp.NO_HANDSHAKE)
        self.assertIn("sessionId", result["reason"])

    def test_a_permission_request_is_refused_and_the_probe_still_finishes(self):
        # Ignoring the request would look, from the agent's side, exactly like a
        # hung client; answering "cancelled" is true and unblocks both sides.
        result = acp.handshake(self.command("askfirst"), cwd=self.cwd, timeout=15)
        self.assertEqual(result["status"], acp.READY, result.get("reason"))
        self.assertIn("session/request_permission", result["client_requests_refused"])

    def test_initialize_only_stops_before_allocating_a_session(self):
        result = acp.handshake(self.command(), cwd=self.cwd, timeout=15,
                               open_session=False)
        self.assertEqual(result["status"], acp.READY)
        self.assertFalse(result["session_opened"])

    def test_a_missing_executable_is_unavailable_without_spawning(self):
        result = acp.handshake([str(self.cwd / "nope" / "agent.exe")], timeout=5)
        self.assertEqual(result["status"], acp.UNAVAILABLE)
        self.assertIn("executable not found", result["reason"])

    def test_the_child_is_confirmed_stopped(self):
        result = acp.handshake(self.command(), cwd=self.cwd, timeout=15)
        self.assertTrue(result["child_stopped"])

    def test_an_empty_command_is_refused_rather_than_spawned(self):
        self.assertEqual(acp.handshake([])["status"], acp.UNAVAILABLE)

    def test_a_non_positive_timeout_is_refused(self):
        with self.assertRaises(ValueError):
            acp.Client(self.command(), timeout=0)


class ClientTests(_FakeAgent):
    def test_a_client_can_be_used_more_than_once(self):
        with acp.Client(self.command(), cwd=self.cwd, timeout=15) as client:
            first = client.request("initialize", acp.initialize_params())
            second = client.request("session/new", acp.session_new_params(self.cwd))
        self.assertEqual(first["protocolVersion"], 1)
        self.assertEqual(second["sessionId"], "sess_test_1")

    def test_request_ids_advance_so_responses_cannot_be_confused(self):
        with acp.Client(self.command(), cwd=self.cwd, timeout=15) as client:
            client.request("initialize", acp.initialize_params())
            before = client._next_id
            client.request("session/new", acp.session_new_params(self.cwd))
        self.assertEqual(client._next_id, before + 1)

    def test_a_closed_child_raises_a_transport_error_not_a_hang(self):
        client = acp.Client(self.command(), cwd=self.cwd, timeout=5)
        client.__enter__()
        client.close()
        with self.assertRaises(acp.AcpTransportError):
            client.request("initialize", acp.initialize_params())


# --------------------------------------------------------------------------- #
# argv hint
# --------------------------------------------------------------------------- #
class ArgvHintTests(unittest.TestCase):
    def test_an_advertised_acp_mode_is_recognised(self):
        self.assertTrue(acp.looks_like_acp_argv(["qoder", "--acp"]))
        self.assertTrue(acp.looks_like_acp_argv(["agent", "acp"]))

    def test_a_plain_command_is_not_mistaken_for_acp(self):
        self.assertFalse(acp.looks_like_acp_argv(["python", "-m", "pytest"]))
        self.assertFalse(acp.looks_like_acp_argv(["agent"]))
