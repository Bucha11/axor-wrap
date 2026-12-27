from __future__ import annotations

import shutil
import unittest
from pathlib import Path

from axor_wrap.detect import DetectedTool, scan_project

from tests import fixtures


class DetectTest(unittest.TestCase):
    root: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls.root = fixtures.write_project(fixtures.ALL_FIXTURES)
        cls.tools = scan_project(cls.root)
        cls.by_id = {t.id: t for t in cls.tools}

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.root, ignore_errors=True)

    def tool(self, tool_id: str) -> DetectedTool:
        self.assertIn(tool_id, self.by_id, f"{tool_id} not detected; got {sorted(self.by_id)}")
        return self.by_id[tool_id]

    # ── langchain ────────────────────────────────────────────────────────────

    def test_langchain_tool_decorator(self) -> None:
        tool = self.tool("search_web")
        self.assertEqual(tool.framework, "langchain")
        self.assertIn("langchain:@tool", tool.source)
        self.assertEqual(tool.description, "Search the web for a query.")
        props = tool.args_schema["properties"]
        self.assertEqual(props["query"], {"type": "string"})
        self.assertEqual(props["max_results"], {"type": "integer"})
        self.assertEqual(tool.args_schema["required"], ["query"])  # default → optional
        self.assertEqual(tool.schema_confidence, "high")

    def test_langchain_tool_decorator_with_name_override(self) -> None:
        tool = self.tool("send_email")
        self.assertEqual(tool.framework, "langchain")
        props = tool.args_schema["properties"]
        self.assertEqual(set(props), {"to", "subject", "body"})
        self.assertEqual(tool.args_schema["required"], ["to", "subject", "body"])

    def test_structured_tool_from_function(self) -> None:
        tool = self.tool("update_record")
        self.assertIn("StructuredTool.from_function", tool.source)
        self.assertEqual(tool.description, "Update a CRM record.")
        props = tool.args_schema["properties"]
        self.assertEqual(props["record_id"], {"type": "integer"})
        self.assertEqual(props["payload"], {"type": "object"})

    def test_tool_constructor_with_unresolvable_func_is_honest(self) -> None:
        tool = self.tool("mystery_gizmo")
        self.assertIn("langchain:Tool()", tool.source)
        # lambda cannot be introspected → bare object schema + low confidence
        self.assertEqual(tool.args_schema, {"type": "object"})
        self.assertEqual(tool.schema_confidence, "low")
        self.assertEqual(tool.description, "Does something unspecified")

    # ── mcp ──────────────────────────────────────────────────────────────────

    def test_mcp_tool_decorator(self) -> None:
        tool = self.tool("read_file")
        self.assertEqual(tool.framework, "mcp")
        self.assertIn("mcp:@app.tool", tool.source)
        self.assertEqual(tool.args_schema["properties"]["path"], {"type": "string"})

    def test_mcp_tool_decorator_name_kwarg(self) -> None:
        tool = self.tool("post_slack_message")
        self.assertEqual(tool.framework, "mcp")
        self.assertEqual(set(tool.args_schema["properties"]), {"channel", "text"})

    # ── anthropic registry ───────────────────────────────────────────────────

    def test_anthropic_registry_literal_schema(self) -> None:
        tool = self.tool("fetch_url")
        self.assertEqual(tool.framework, "anthropic")
        self.assertIn("anthropic:registry", tool.source)
        self.assertEqual(tool.description, "Fetch a web page over HTTP")
        self.assertEqual(tool.args_schema["properties"], {"url": {"type": "string"}})
        self.assertEqual(tool.schema_confidence, "high")

    def test_anthropic_registry_dynamic_schema_is_low_confidence(self) -> None:
        tool = self.tool("frobnicate")
        self.assertEqual(tool.args_schema, {"type": "object"})
        self.assertEqual(tool.schema_confidence, "low")

    # ── implicit subprocess ──────────────────────────────────────────────────

    def test_implicit_shell_candidate(self) -> None:
        tool = self.tool("shell")
        self.assertEqual(tool.framework, "implicit")
        self.assertIn("implicit:subprocess.run", tool.source)
        self.assertEqual(tool.schema_confidence, "low")

    # ── general behavior ─────────────────────────────────────────────────────

    def test_plain_module_yields_nothing(self) -> None:
        sources = " ".join(t.source for t in self.tools)
        self.assertNotIn("plain.py", sources)

    def test_source_carries_file_and_line(self) -> None:
        tool = self.tool("search_web")
        self.assertRegex(tool.source, r"^agent_langchain\.py:\d+ ")

    def test_scan_single_file(self) -> None:
        tools = scan_project(self.root / "mcp_server.py")
        self.assertEqual({t.id for t in tools}, {"read_file", "post_slack_message"})

    def test_syntax_error_file_is_skipped(self) -> None:
        root = fixtures.write_project({"broken.py": "def broken(:\n", "ok.py": fixtures.MCP_SERVER})
        try:
            tools = scan_project(root)
            self.assertEqual({t.id for t in tools}, {"read_file", "post_slack_message"})
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_plain_python_tool_dict(self) -> None:
        src = (
            "from axor_wrap.runtime import WrappedToolset, wrap_callables\n"
            "def read_ticket(path: str, ticket_id: str) -> dict:\n"
            "    \"\"\"Read a support ticket.\"\"\"\n"
            "    return {}\n"
            "def send_email(to: str, body: str) -> dict:\n"
            "    return {}\n"
            "TOOLS = {\"read_ticket\": read_ticket, \"send_email\": send_email}\n"
            "ts = WrappedToolset(TOOLS, [])\n"
            "again = WrappedToolset(TOOLS, [])\n"
            "inline = wrap_callables({\"lookup\": lambda **a: a}, [])\n"
        )
        root = fixtures.write_project({"agent.py": src})
        try:
            tools = {t.id: t for t in scan_project(root)}
        finally:
            shutil.rmtree(root, ignore_errors=True)
        self.assertEqual(sorted(tools), ["lookup", "read_ticket", "send_email"])
        self.assertEqual(tools["read_ticket"].framework, "python")
        self.assertEqual(tools["read_ticket"].description, "Read a support ticket.")
        self.assertEqual(tools["send_email"].args_schema["required"], ["to", "body"])
        self.assertEqual(tools["lookup"].schema_confidence, "low")

    def test_a_tool_registry_before_the_wrap(self) -> None:
        """Connect asks for the agent's files before it is wrapped: its tools
        then sit in its own registry, not yet in WrappedToolset(...)."""
        src = (
            "def fetch_page(url: str) -> dict:\n"
            "    \"\"\"Fetch a web page's text.\"\"\"\n"
            "    return {}\n"
            "def send_report(to: str, body: str) -> dict:\n"
            "    return {}\n"
            "TOOLS = {\"fetch_page\": fetch_page, \"send_report\": send_report}\n"
            "HEADERS = {\"accept\": \"json\"}\n"
            "handlers = {\"a\": fetch_page}\n"
            "tool_aliases = {\"x\": \"fetch_page\"}\n"
        )
        root = fixtures.write_project({"agent.py": src})
        try:
            tools = {t.id: t for t in scan_project(root)}
        finally:
            shutil.rmtree(root, ignore_errors=True)
        # a dict named for tools, every value a function: the registry; not
        # any dict (handlers), nor one whose values are not functions
        self.assertEqual(sorted(tools), ["fetch_page", "send_report"])
        self.assertEqual(tools["fetch_page"].description, "Fetch a web page's text.")
        self.assertEqual(tools["send_report"].framework, "python")

    def test_tool_definitions_made_by_a_helper(self) -> None:
        """The usual way to write many tools for the Claude API: a helper that
        returns the definition from its parameters, called once per tool."""
        src = (
            "_REPO = {\"type\": \"string\", \"description\": \"owner/name\"}\n"
            "def _tool(name, description, properties, required):\n"
            "    return {\"name\": name, \"description\": description, \"strict\": True,\n"
            "            \"input_schema\": {\"type\": \"object\", \"properties\": properties,\n"
            "                             \"required\": required}}\n"
            "TOOLS = sorted([\n"
            "    _tool(\"get_job_log\", \"The last lines \"\n"
            "          \"of a failed job's log.\", {\"repo\": _REPO, \"run_id\": {\"type\": \"integer\"}},\n"
            "          [\"repo\", \"run_id\"]),\n"
            "    _tool(name=\"post_summary\", description=\"Post the summary to the webhook.\",\n"
            "          properties={\"text\": {\"type\": \"string\"}}, required=[\"text\"]),\n"
            "    _tool(\"opaque\", \"Built elsewhere.\", make_props(), []),\n"
            "    _tool(some_name, \"No literal name.\", {}, []),\n"
            "], key=lambda t: t[\"name\"])\n"
        )
        root = fixtures.write_project({"tools.py": src})
        try:
            tools = {t.id: t for t in scan_project(root)}
        finally:
            shutil.rmtree(root, ignore_errors=True)
        self.assertEqual(sorted(tools), ["get_job_log", "opaque", "post_summary"])
        log = tools["get_job_log"]
        self.assertEqual(log.framework, "anthropic")
        self.assertRegex(log.source, r"^tools\.py:7 anthropic:_tool\(\)$")
        self.assertEqual(log.description, "The last lines of a failed job's log.")
        self.assertEqual(log.args_schema["properties"]["repo"]["description"], "owner/name")
        self.assertEqual(log.args_schema["required"], ["repo", "run_id"])
        self.assertEqual(log.schema_confidence, "high")
        self.assertEqual(tools["post_summary"].args_schema["required"], ["text"])
        # a schema it cannot read is said, not invented
        self.assertEqual(tools["opaque"].args_schema, {"type": "object"})
        self.assertEqual(tools["opaque"].schema_confidence, "low")


if __name__ == "__main__":
    unittest.main()
