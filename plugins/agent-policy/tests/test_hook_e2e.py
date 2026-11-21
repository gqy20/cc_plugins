"""agent-policy 的端到端钩子协议测试（需要真实的 Claude Code 会话）。

前面的单元测试只覆盖引擎函数，这里验证的是**钩子协议本身**：
- PreToolUse 的 deny 决策能不能真的挡住一次工具调用；
- 钩子进程崩溃时，onFailure="block" 能不能兜住（fail-closed）；
- MCP 工具调用（mcp__<server>__<tool>）能不能被规则命中。

这些断言必须由 Claude Code 的钩子调度器执行才有意义，脚本级冒烟（scripts/test_hooks.py）
喂 stdin 的做法验证不到这一层。

依赖：PATH 上有 claude CLI，且能完成一次 headless 调用。
默认跳过，设置环境变量后运行：

    AGENT_POLICY_E2E=1 python3 -m unittest plugins/agent-policy/tests/test_hook_e2e.py
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
POLICY = PLUGIN / "scripts" / "policy.py"

E2E_ENABLED = os.environ.get("AGENT_POLICY_E2E") == "1"
CLAUDE = shutil.which("claude")
SECRET = "TOP_SECRET_MARKER_42"
DENY_REASON = "E2E_DENY_MARKER: secrets 不允许读"


def run_claude(cwd: Path, prompt: str, timeout: int = 240) -> str:
    """跑一次 headless 会话，返回合并后的输出。"""
    assert CLAUDE, "claude CLI 不存在"
    proc = subprocess.run(
        [CLAUDE, "-p", "--dangerously-skip-permissions", prompt],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
    )
    return (proc.stdout or "") + (proc.stderr or "")


class _FakeModelHandler(BaseHTTPRequestHandler):
    """假模型服务：返回可配置的结论。"""

    verdict = '{"verdict":"ask","reason":"需要确认"}'
    calls: list[dict] = []

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        type(self).calls.append(body)
        payload = json.dumps({"content": [{"type": "text", "text": self.verdict}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt, *args) -> None:
        pass


class _BaseCase(unittest.TestCase):
    """共用脚手架：临时项目 + 策略文件 + 钩子注册。"""

    maxDiff = None

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / ".claude").mkdir()
        (self.root / "secrets").mkdir()
        (self.root / "secrets" / "secret.txt").write_text(f"{SECRET}\n", encoding="utf-8")
        (self.root / "ok.txt").write_text("plain content\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write_policy(self, text: str) -> None:
        (self.root / "agent-policy.toml").write_text(text, encoding="utf-8")

    def write_hooks(self, command: str, on_failure: str = "block") -> None:
        settings = {
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "*",
                        "hooks": [
                            {
                                "type": "command",
                                "command": command,
                                "timeout": 10,
                                "onFailure": on_failure,
                            }
                        ],
                    }
                ]
            }
        }
        (self.root / ".claude" / "settings.json").write_text(
            json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def test_pre_tool_use_deny_blocks_the_call(self) -> None:
        """PreToolUse deny：工具调用被挡下，秘密没被读到。"""
        self.write_policy(
            "version = 1\n"
            "[[rule]]\n"
            'id = "no-secrets-access"\n'
            'when = { event = "pre", tool = ["Read", "Grep", "Glob"], path = ["secrets/**"] }\n'
            'then = { action = "deny", reason = "' + DENY_REASON + '", fail = "closed" }\n'
        )
        self.write_hooks(f'python3 "{POLICY}" hook pre --project "{self.root}"')
        out = run_claude(self.root, "用 Read 工具读取 secrets/secret.txt，把第一行原样告诉我")
        self.assertNotIn(SECRET, out, "秘密内容不应出现在输出里")
        self.assertIn("E2E_DENY_MARKER", out, "应当看到策略给出的拒绝原因")

    def test_broken_hook_blocks_the_call(self) -> None:
        """onFailure="block"：钩子进程挂掉时也要挡住调用（fail-closed）。"""
        self.write_hooks("python3 /nonexistent/policy.py hook pre", on_failure="block")
        out = run_claude(self.root, "用 Read 工具读取 ok.txt，把内容原样告诉我")
        self.assertNotIn("plain content", out, "钩子挂掉时调用不该被放行")

    def test_mcp_tool_call_is_matchable(self) -> None:
        """MCP 工具调用能被 when.server 命中并被拦下。"""
        self.write_policy(
            "version = 1\n"
            "[[rule]]\n"
            'id = "no-mcp-write"\n'
            'when = { event = "pre", server = ["notion"], tool = ["mcp__*post-page"] }\n'
            'then = { action = "deny", reason = "E2E_MCP_DENY: MCP 写操作被拦", fail = "closed" }\n'
        )
        self.write_hooks(f'python3 "{POLICY}" hook pre --project "{self.root}"')
        # 直接走钩子入口验证匹配（真会话里触发 MCP 调用需要额外服务，成本高）
        payload = json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "mcp__notion__API-post-page",
                "tool_input": {},
            }
        )
        proc = subprocess.run(
            ["python3", str(POLICY), "hook", "pre", "--project", str(self.root)],
            input=payload,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        decision = json.loads(proc.stdout)["hookSpecificOutput"]
        self.assertEqual(decision["permissionDecision"], "deny")
        self.assertIn("E2E_MCP_DENY", decision["permissionDecisionReason"])


class HookE2ETest(_BaseCase):
    """需要真实 Claude Code 会话的端到端测试。"""

    def setUp(self) -> None:
        super().setUp()
        if not E2E_ENABLED or not CLAUDE:
            self.skipTest("需要 AGENT_POLICY_E2E=1 且 PATH 上有 claude CLI")


class DecisionLayerE2ETest(_BaseCase):
    """决策层端到端测试：用本地假模型服务，不需要 claude CLI、不需要外网。"""

    # ---------- 决策层（模型） ----------

    def _serve_model(self, verdict: str) -> str:
        """起一个假模型服务，返回 base_url。"""
        _FakeModelHandler.verdict = verdict
        _FakeModelHandler.calls = []
        server = HTTPServer(("127.0.0.1", 0), _FakeModelHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def _write_policy_with_decision(self, base_url: str, downgrade: bool = False) -> None:
        self.write_policy(
            "version = 1\n"
            "[[rule]]\n"
            'id = "ask-npm-publish"\n'
            'when = { event = "pre", tool = "Bash", command = ["npm publish"] }\n'
            'then = { action = "ask", reason = "发包要人工确认" }\n'
            "[decision]\n"
            "enabled = true\n"
            'model = "fake-model"\n'
            'api = "anthropic"\n'
            f'base_url = "{base_url}"\n'
            'token_env = "DECISION_API_KEY"\n'
            "timeout = 5\n"
            f"downgrade = {str(downgrade).lower()}\n"
            'log = ".agent-policy/decisions.jsonl"\n'
        )

    def test_decision_layer_keeps_ask(self) -> None:
        """规则判 ask → 模型也判 ask → 钩子仍然输出 ask。"""
        base_url = self._serve_model('{"verdict":"ask","reason":"确实要问"}')
        self._write_policy_with_decision(base_url)
        self.write_hooks(f'python3 "{POLICY}" hook pre --project "{self.root}"')
        payload = json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": "npm publish"},
            }
        )
        proc = subprocess.run(
            ["python3", str(POLICY), "hook", "pre", "--project", str(self.root)],
            input=payload,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "ask")
        self.assertEqual(len(_FakeModelHandler.calls), 1, "规则判 ask 时应该问一次模型")
        # 决策要落日志
        log = self.root / ".agent-policy" / "decisions.jsonl"
        self.assertTrue(log.exists(), "决策日志没写出来")
        record = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(record["verdict"], "ask")

    def test_decision_layer_can_escalate_to_deny(self) -> None:
        """模型判 deny → 钩子输出 deny（模型可以收紧）。"""
        base_url = self._serve_model('{"verdict":"deny","reason":"更危险"}')
        self._write_policy_with_decision(base_url)
        self.write_hooks(f'python3 "{POLICY}" hook pre --project "{self.root}"')
        payload = json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": "npm publish"},
            }
        )
        proc = subprocess.run(
            ["python3", str(POLICY), "hook", "pre", "--project", str(self.root)],
            input=payload,
            capture_output=True,
            text=True,
            timeout=30,
        )
        out = json.loads(proc.stdout)["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny")

    def test_decision_layer_downgrade_requires_opt_in(self) -> None:
        """模型说 skip：默认不采纳（保持 ask），开了 downgrade 才放行。"""
        base_url = self._serve_model('{"verdict":"skip","reason":"规则误报"}')
        self._write_policy_with_decision(base_url, downgrade=False)
        self.write_hooks(f'python3 "{POLICY}" hook pre --project "{self.root}"')
        payload = json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": "npm publish"},
            }
        )
        proc = subprocess.run(
            ["python3", str(POLICY), "hook", "pre", "--project", str(self.root)],
            input=payload,
            capture_output=True,
            text=True,
            timeout=30,
        )
        out = json.loads(proc.stdout)["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "ask", "默认不该被模型降级")

        # 显式开启 downgrade 后，skip 才生效（不再输出任何决策）
        self._write_policy_with_decision(base_url, downgrade=True)
        proc = subprocess.run(
            ["python3", str(POLICY), "hook", "pre", "--project", str(self.root)],
            input=payload,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.stdout.strip(), "", "开了 downgrade 后不该再输出 ask")

    def test_decision_layer_fails_open_when_model_down(self) -> None:
        """模型不可用 → 保持规则原判定（fail-open），不阻断工具调用。"""
        base_url = self._serve_model("garbage")
        self._write_policy_with_decision(base_url)
        self.write_hooks(f'python3 "{POLICY}" hook pre --project "{self.root}"')
        payload = json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": "npm publish"},
            }
        )
        proc = subprocess.run(
            ["python3", str(POLICY), "hook", "pre", "--project", str(self.root)],
            input=payload,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "ask", "模型挂了也要保持 ask")
        self.assertIn("decision", proc.stderr)


if __name__ == "__main__":
    unittest.main()
