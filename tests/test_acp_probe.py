"""The probe must be able to say "no" to a real process, and prove it said no.

Every test that matters here spawns an actual child process that speaks (or
refuses to speak) ACP over its own stdin/stdout.  A probe validated against a
mock of itself would only prove the mock works.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

from agent_evolution_protocol.coordination import acp_probe as acp

#: A minimal but real ACP agent.  Behaviour is selected by the first argument so
#: one script can play every failure mode the probe has to distinguish.
AGENT = textwrap.dedent('''
    import json, subprocess, sys, time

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
        elif method == "session/prompt":
            stop = {"chatty": "end_turn", "refuse": "refusal",
                    "cancel": "cancelled", "quiet": "end_turn",
                    "spawner": "end_turn"}.get(mode, "end_turn")
            if mode == "spawner" and len(sys.argv) > 2:
                # A descendant that outlives the ACP child unless the whole
                # tree is contained.  Its pid goes to a file the test reads.
                grandchild = subprocess.Popen(
                    [sys.executable, "-I", "-c", "import time; time.sleep(60)"])
                with open(sys.argv[2], "w") as handle:
                    handle.write(str(grandchild.pid))
            if mode in ("chatty", "refuse"):
                # Three chunks, because the protocol does not promise one chunk
                # per message and a client that reads only the first truncates.
                for piece in ("PON", "G", "!"):
                    send({"jsonrpc": "2.0", "method": "session/update",
                          "params": {"sessionId": "sess_test_1",
                                     "update": {"sessionUpdate": "agent_message_chunk",
                                                "content": {"type": "text",
                                                            "text": piece}}}})
                send({"jsonrpc": "2.0", "method": "session/update",
                      "params": {"sessionId": "sess_test_1",
                                 "update": {"sessionUpdate": "tool_call",
                                            "toolCallId": "call_1",
                                            "title": "echo", "status": "completed"}}})
                send({"jsonrpc": "2.0", "method": "session/update",
                      "params": {"sessionId": "sess_test_1",
                                 "update": {"sessionUpdate": "usage_update",
                                            "used": 12, "size": 200000}}})
            send({"jsonrpc": "2.0", "id": ident, "result": {"stopReason": stop}})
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

    def command(self, mode="happy", *extra):
        return [sys.executable, "-I", str(self.script), mode, *extra]

    def setUp(self):
        self._work = tempfile.TemporaryDirectory()
        self.cwd = Path(self._work.name)

    def tearDown(self):
        self._work.cleanup()


def _alive(pid: int) -> bool:
    """Whether *pid* is a process that can still do anything.

    ``os.kill(pid, 0)`` is not a liveness probe on Windows -- anything other
    than a console event calls ``TerminateProcess``, so the check would kill
    the very process it was asked about.

    On POSIX a zombie counts as gone.  It has exited; the only thing left is a
    ``/proc`` entry its parent has not reaped, and its parent here is the agent
    we just killed, so init owns that cleanup.  Counting the entry as alive
    would fail a correct implementation on a timing detail -- and it did, on
    the first Linux CI run.
    """
    if os.name == "nt":
        from agent_evolution_protocol.coordination import process_census as census
        return any(entry["pid"] == pid for entry in census.processes())
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    fields = text.rsplit(")", 1)[-1].split()
    return bool(fields) and fields[0] != "Z"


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
# prompt turn
# --------------------------------------------------------------------------- #
class PromptTurnTests(_FakeAgent):
    def test_a_completed_turn_reports_the_agents_own_text(self):
        result = acp.prompt(self.command("chatty"), "reply PONG", cwd=self.cwd, timeout=30)
        self.assertEqual(result["status"], acp.READY)
        self.assertEqual(result["stop_reason"], "end_turn")
        self.assertEqual(result["delivery_state"], acp.AGENT_RESPONDED)
        self.assertEqual(result["agent_text"], "PONG!")

    def test_chunks_are_joined_in_arrival_order_not_truncated(self):
        # Reading only the first chunk would report "PON" as the whole reply.
        result = acp.prompt(self.command("chatty"), "reply PONG", cwd=self.cwd, timeout=30)
        self.assertEqual(result["agent_text"], "PONG!")
        self.assertEqual(result["counts"]["agent_message_chunk"], 3)

    def test_tool_calls_and_usage_are_counted_without_being_invented(self):
        result = acp.prompt(self.command("chatty"), "go", cwd=self.cwd, timeout=30)
        self.assertEqual(result["tool_calls"], ["call_1"])
        self.assertEqual(result["usage"], {"used": 12, "size": 200000, "cost": None})

    def test_agent_output_is_never_reported_as_an_acknowledgement(self):
        # Nothing in the prompt asks the agent to confirm it accepted a task,
        # so claiming an ACK would be inventing a signal that was never sent.
        result = acp.prompt(self.command("chatty"), "reply PONG", cwd=self.cwd, timeout=30)
        self.assertFalse(result["agent_acknowledged"])
        self.assertIn("not an acknowledgement", result["note"])

    def test_a_refusal_is_its_own_state_not_a_silent_success(self):
        result = acp.prompt(self.command("refuse"), "go", cwd=self.cwd, timeout=30)
        self.assertEqual(result["stop_reason"], "refusal")
        self.assertEqual(result["delivery_state"], acp.AGENT_REFUSED)

    def test_a_cancelled_turn_is_its_own_state(self):
        result = acp.prompt(self.command("cancel"), "go", cwd=self.cwd, timeout=30)
        self.assertEqual(result["delivery_state"], acp.TURN_CANCELLED)

    def test_a_turn_that_says_nothing_is_silent_not_responded(self):
        # A stop reason with no text is a completed turn that produced nothing;
        # calling that a response would turn silence into a receipt.
        result = acp.prompt(self.command("quiet"), "go", cwd=self.cwd, timeout=30)
        self.assertEqual(result["stop_reason"], "end_turn")
        self.assertEqual(result["delivery_state"], acp.AGENT_SILENT)

    def test_an_unreachable_agent_is_not_sent(self):
        result = acp.prompt([str(self.cwd / "nope" / "agent.exe")], "go", timeout=5)
        self.assertEqual(result["status"], acp.UNAVAILABLE)
        self.assertEqual(result["delivery_state"], acp.NOT_SENT)

    def test_the_child_is_confirmed_stopped_after_a_turn(self):
        result = acp.prompt(self.command("chatty"), "go", cwd=self.cwd, timeout=30)
        self.assertTrue(result["child_stopped"])

    def test_a_grandchild_does_not_outlive_the_turn(self):
        """The measured defect: OpenCode's ``serve --service`` survived the child.

        A client that kills only its direct child reports ``child_stopped:
        true`` and is wrong about the machine.  This test spawns a real
        grandchild and then asks the census whether it is gone.
        """
        pid_file = self.cwd / "grandchild.pid"
        result = acp.prompt(self.command("spawner", str(pid_file)), "go",
                            cwd=self.cwd, timeout=30)
        self.assertEqual(result["status"], acp.READY, result.get("reason"))
        self.assertTrue(pid_file.is_file(), "the agent never started a grandchild")
        pid = int(pid_file.read_text().strip())
        self.assertFalse(_alive(pid), f"grandchild {pid} survived the turn")

    def test_containment_is_reported_rather_than_assumed(self):
        result = acp.prompt(self.command("chatty"), "go", cwd=self.cwd, timeout=30)
        self.assertIsInstance(result["contained"], bool)
        self.assertTrue(result["contained"], "this host must be able to contain a child")
        self.assertTrue(result["tree_stopped_verified"])
        self.assertTrue(result["pipe_drained"])

    def test_an_empty_prompt_is_refused_before_anything_is_spawned(self):
        with self.assertRaises(ValueError):
            acp.prompt_params("sess_1", "   ")

    def test_a_prompt_without_a_session_is_refused(self):
        with self.assertRaises(ValueError):
            acp.prompt_params("", "hello")

    def test_a_prompt_is_one_text_block_by_default(self):
        params = acp.prompt_params("sess_1", "hello")
        self.assertEqual(params["prompt"], [{"type": "text", "text": "hello"}])

    def test_extra_blocks_are_appended_after_the_text(self):
        block = {"type": "resource",
                 "resource": {"uri": "file:///x", "mimeType": "text/plain", "text": "y"}}
        params = acp.prompt_params("sess_1", "hello", resources=[block])
        self.assertEqual(params["prompt"][-1], block)


class UpdateSummaryTests(unittest.TestCase):
    def test_no_updates_summarise_to_nothing(self):
        summary = acp.summarise_updates([])
        self.assertEqual(summary["agent_text"], "")
        self.assertEqual(summary["counts"], {})

    def test_malformed_updates_are_skipped_not_fatal(self):
        summary = acp.summarise_updates([None, {}, {"update": "text"},
                                         {"update": {"sessionUpdate": 7}}])
        self.assertEqual(summary["counts"], {"7": 1})

    def test_thought_chunks_are_kept_apart_from_the_answer(self):
        summary = acp.summarise_updates([
            {"update": {"sessionUpdate": "agent_thought_chunk",
                        "content": {"type": "text", "text": "hmm"}}},
            {"update": {"sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "PONG"}}},
        ])
        self.assertEqual(summary["thought_text"], "hmm")
        self.assertEqual(summary["agent_text"], "PONG")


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


# --------------------------------------------------------------------------- #
# the group signal
# --------------------------------------------------------------------------- #
class _PosixShim:
    """Just enough of ``os`` to run the POSIX branch on any host.

    Patching the real ``os.name`` would break ``pathlib`` -- ``Path`` picks its
    flavour from that field -- so only this module's reference is replaced.
    """

    name = "posix"

    def __init__(self, *, leader=True):
        self.leader = leader
        self.signalled = []

    def getpgid(self, pid):
        return pid if self.leader else pid + 1

    def killpg(self, pgid, sig):
        self.signalled.append((pgid, sig))


class _StubProcess:
    """A child that dies the moment anyone asks it to."""

    def __init__(self, pid=4321):
        self.pid = pid
        self.returncode = None
        self.stdin = self.stdout = self.stderr = None
        self.terminated = 0
        self.killed = 0

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.returncode = -15
        return self.returncode

    def terminate(self):
        self.terminated += 1
        self.returncode = -15

    def kill(self):
        self.killed += 1
        self.returncode = -9


class GroupStopTests(unittest.TestCase):
    """The POSIX branch, exercised on every host.

    The first Linux CI run found this branch was never entered at all, and the
    Windows legs could not see it.  These tests run everywhere.
    """

    def _client(self, process):
        client = acp.Client([sys.executable, "-I", "-c", "pass"])
        client._process = process
        return client

    def test_the_group_is_signalled_even_though_close_clears_the_process(self):
        """``close()`` nulls ``self._process`` before it stops anything.

        ``_stop_group`` used to read that field, take its early return, and
        leave every grandchild running -- the very defect this module was
        written to fix, reproduced inside the fix.  Asserting on the signal
        rather than on the outcome keeps this honest on a host with no /proc.
        """
        process = _StubProcess()
        shim = _PosixShim()
        client = self._client(process)
        with mock.patch.object(acp, "os", shim), \
                mock.patch.object(acp, "_group_survivors", lambda pgid: []):
            client.close()
        self.assertEqual([call[0] for call in shim.signalled], [4321])
        self.assertEqual(process.terminated, 0,
                         "the direct child was killed, so the group never got the signal")

    def test_containment_needs_a_group_the_child_actually_leads(self):
        client = self._client(_StubProcess(4321))
        with mock.patch.object(acp, "os", _PosixShim(leader=True)):
            self.assertTrue(acp._leads_its_own_group(client._process.pid))
        with mock.patch.object(acp, "os", _PosixShim(leader=False)):
            self.assertFalse(acp._leads_its_own_group(client._process.pid))

    def test_an_empty_group_is_reported_as_stopped(self):
        client = self._client(_StubProcess())
        with mock.patch.object(acp, "_group_survivors", lambda pgid: []):
            self.assertTrue(client._verify_group_gone(4321, deadline=0.0))

    def test_a_group_that_still_has_members_is_not_reported_as_stopped(self):
        client = self._client(_StubProcess())
        with mock.patch.object(acp, "_group_survivors", lambda pgid: [99]):
            self.assertFalse(client._verify_group_gone(4321, deadline=0.0))

    def test_a_group_that_cannot_be_enumerated_is_not_called_stopped(self):
        client = self._client(_StubProcess())
        with mock.patch.object(acp, "_group_survivors", lambda pgid: None):
            self.assertFalse(client._verify_group_gone(4321, deadline=0.0))

    @unittest.skipUnless(Path("/proc").is_dir(), "this host cannot enumerate /proc")
    def test_a_live_process_is_found_in_its_own_group(self):
        proc = subprocess.Popen(
            [sys.executable, "-I", "-c", "import time; time.sleep(30)"],
            start_new_session=True)
        try:
            self.assertIn(proc.pid, acp._group_survivors(proc.pid))
        finally:
            proc.kill()
            proc.wait()
