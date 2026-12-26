"""Offline acceptance gate for advisory model endpoint policy and AST guards."""

import ast
from pathlib import Path
import unittest

from agent_evolution_protocol.coordination.endpoint_policy import (
    DEFAULT_DENIED_PORTS,
    EXTERNAL_OWNED_ENDPOINTS,
    LOOPBACK_HOSTS,
    validate_model_endpoint,
)

SRC_DIR = Path(__file__).resolve().parents[1] / "src" / "agent_evolution_protocol"
GUARDED_MODULES = (
    SRC_DIR / "coordination" / "endpoint_policy.py",
    SRC_DIR / "coordination" / "advisory_shadow.py",
    SRC_DIR / "coordination" / "span_extractor.py",
)
FORBIDDEN_NETWORK_IMPORTS = {"socket", "urllib", "http", "ssl", "requests", "httpx", "aiohttp"}


class EndpointPolicyTests(unittest.TestCase):
    def test_default_loopback_lmstudio_allowed(self):
        res = validate_model_endpoint("http://127.0.0.1:1234")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["base_url"], "http://127.0.0.1:1234")
        self.assertEqual(res["policy_tag"], "LOOPBACK_ALLOWED")

    def test_other_loopback_hosts_allowed(self):
        for url in ("http://localhost:1234", "http://[::1]:1234", "https://127.0.0.1:8443"):
            with self.subTest(url=url):
                self.assertTrue(validate_model_endpoint(url)["ok"])

    def test_external_owned_52741_hard_denied(self):
        for url in (
            "http://127.0.0.1:52741",
            "http://localhost:52741",
            "http://localhost:52741/",
            "http://127.0.0.1:52741/v1",
            "https://127.0.0.1:52741",
        ):
            with self.subTest(url=url):
                res = validate_model_endpoint(url)
                self.assertFalse(res["ok"])
                self.assertEqual(res["reason"], "EXTERNAL_OWNED_DO_NOT_TOUCH")
                self.assertEqual(res["policy_tag"], "EXTERNAL_OWNED_DO_NOT_TOUCH")

    def test_52741_denied_even_with_non_loopback_override(self):
        res = validate_model_endpoint("http://10.0.0.5:52741", allow_non_loopback=True)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "EXTERNAL_OWNED_DO_NOT_TOUCH")
        self.assertIn(52741, DEFAULT_DENIED_PORTS)

    def test_non_loopback_requires_explicit_opt_in(self):
        url = "http://10.0.0.5:11434"
        denied = validate_model_endpoint(url)
        self.assertFalse(denied["ok"])
        allowed = validate_model_endpoint(url, allow_non_loopback=True)
        self.assertTrue(allowed["ok"])
        self.assertEqual(allowed["policy_tag"], "NON_LOOPBACK_EXPLICITLY_ALLOWED")

    def test_rejects_bad_schemes_empty_and_malformed_urls(self):
        for bad in (
            "",
            "   ",
            None,
            12345,
            "ftp://127.0.0.1:2121",
            "ws://127.0.0.1:1234",
            "file:///tmp/model.sock",
            "127.0.0.1:1234",
            "http://",
            "http://:1234",
            "http://127.0.0.1:notaport",
            "http://127.0.0.1:0",
            "http://127.0.0.1:70000",
            "http://user:secret@127.0.0.1:1234",
            "http://user@127.0.0.1:1234",
            "http://127.0.0.1:1234\n",
            "http://::1:1234",
        ):
            with self.subTest(url=bad):
                self.assertFalse(validate_model_endpoint(bad)["ok"])

    def test_lookalike_and_encoded_hosts_not_treated_as_loopback(self):
        for url in ("http://127.0.0.1.evil.example:1234", "http://2130706433:1234", "http://0x7f000001:1234"):
            with self.subTest(url=url):
                self.assertFalse(validate_model_endpoint(url)["ok"])

    def test_default_ports_normalized(self):
        self.assertEqual(validate_model_endpoint("http://localhost")["base_url"], "http://localhost:80")
        self.assertEqual(validate_model_endpoint("https://localhost")["base_url"], "https://localhost:443")

    def test_constants_shape(self):
        self.assertEqual(LOOPBACK_HOSTS, frozenset({"127.0.0.1", "localhost", "::1"}))
        self.assertEqual(set(EXTERNAL_OWNED_ENDPOINTS), {"http://127.0.0.1:52741", "http://localhost:52741"})


class AstSocketAndImportGuardTests(unittest.TestCase):
    def _tree(self, path: Path):
        return ast.parse(path.read_text(encoding="utf-8"))

    def test_guarded_modules_import_no_network_modules(self):
        for path in GUARDED_MODULES:
            with self.subTest(module=path.name):
                tree = self._tree(path)
                found = []
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        found.extend(alias.name for alias in node.names)
                    elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                        found.append(node.module)
                offences = sorted({name.split(".")[0] for name in found} & FORBIDDEN_NETWORK_IMPORTS)
                self.assertEqual([], offences, f"{path.name} must not import network modules")
                self.assertGreaterEqual(len(found), 1, "guard must inspect real imports")

    def test_endpoint_policy_has_no_port_scanning_or_socket_calls(self):
        tree = self._tree(SRC_DIR / "coordination" / "endpoint_policy.py")
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.assertNotIn("scan", node.name.lower())
                self.assertNotIn("enumerate", node.name.lower())
            if isinstance(node, ast.Call):
                func = node.func
                attr = func.attr if isinstance(func, ast.Attribute) else (func.id if isinstance(func, ast.Name) else "")
                self.assertNotIn(attr.lower(), {"create_connection", "connect_ex", "getaddrinfo", "scan_ports"})


if __name__ == "__main__":
    unittest.main()
