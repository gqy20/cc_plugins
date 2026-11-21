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
import unittest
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


class HookE2ETest(unittest.TestCase):
    maxDiff = None

    def setUp(self) -> None:
        if not E2E_ENABLED or not CLAUDE:
            self.skipTest("需要 AGENT_POLICY_E2E=1 且 PATH 上有 claude CLI")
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


if __name__ == "__main__":
    unittest.main()
