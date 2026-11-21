"""决策层单测：不依赖 Claude Code，也不依赖外网。"""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "agent_policy_decision", PLUGIN / "scripts" / "decision.py"
)
decision = importlib.util.module_from_spec(spec)
assert spec.loader is not None
# dataclass 在处理时需要能从 sys.modules 找到宿主模块
sys.modules[spec.name] = decision
spec.loader.exec_module(decision)


class _FakeModelHandler(BaseHTTPRequestHandler):
    """假模型服务：按类变量 VERDICT 返回一个 JSON 结论。"""

    verdict = '{"verdict":"ask","reason":"假的理由"}'
    status = 200
    calls: list[dict] = []

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        type(self).calls.append({"body": body, "headers": dict(self.headers)})
        # 按 Anthropic 风格包一层：模型结论在 content[].text 里
        payload = json.dumps({"content": [{"type": "text", "text": self.verdict}]}).encode()
        self.send_response(self.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt, *args) -> None:  # noqa: A002 - 覆盖基类签名
        pass


class DecisionTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        _FakeModelHandler.calls = []
        # 复位类属性：上一个用例改过的 status/verdict 不能漏到下一个
        _FakeModelHandler.status = 200
        _FakeModelHandler.verdict = '{"verdict":"ask","reason":"假的理由"}'

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ---------- 配置 ----------

    def test_config_reads_section_and_env(self) -> None:
        cfg, errors, warnings = decision.load_config(
            {
                "decision": {
                    "enabled": True,
                    "model": "m",
                    "base_url": "http://x",
                    "downgrade": True,
                }
            },
            self.root,
        )
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])
        self.assertTrue(cfg.enabled)
        self.assertEqual(cfg.model, "m")
        self.assertTrue(cfg.downgrade)

    def test_config_rejects_bad_api_and_timeout(self) -> None:
        _cfg, errors, _w = decision.load_config(
            {"decision": {"enabled": True, "model": "m", "api": "nope", "timeout": 99}},
            self.root,
        )
        self.assertTrue(any("api" in e for e in errors))
        self.assertTrue(any("timeout" in e for e in errors))

    def test_missing_credentials_is_warning_not_error(self) -> None:
        """凭据缺失是环境问题，不该让 CI 的 check 失败。"""
        import os

        saved = {k: os.environ.pop(k, None) for k in ("DECISION_API_KEY", "DECISION_BASE_URL")}
        try:
            _cfg, errors, warnings = decision.load_config(
                {"decision": {"enabled": True, "model": "m", "base_url": "http://x"}}, self.root
            )
        finally:
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v
        self.assertEqual(errors, [])
        self.assertTrue(warnings)

    def test_base_url_never_falls_back_to_anthropic_base_url(self) -> None:
        """不能把 Claude Code 自己的端点/凭据串到第三方决策服务上。"""
        import os

        saved = {
            k: os.environ.pop(k, None)
            for k in (
                "ANTHROPIC_BASE_URL",
                "ANTHROPIC_AUTH_TOKEN",
                "DECISION_BASE_URL",
                "DECISION_API_KEY",
            )
        }
        os.environ["ANTHROPIC_BASE_URL"] = "http://magpie.local"
        os.environ["ANTHROPIC_AUTH_TOKEN"] = "secret"
        try:
            cfg, _errors, _warnings = decision.load_config(
                {"decision": {"enabled": True, "model": "m"}}, self.root
            )
        finally:
            for k in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN"):
                os.environ.pop(k, None)
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v
        self.assertEqual(cfg.base_url, "")
        self.assertEqual(cfg.token, "")

    # ---------- 结论解析 ----------

    def test_parse_verdict_variants(self) -> None:
        self.assertEqual(decision._parse_verdict('{"verdict":"deny"}')[0], "deny")
        self.assertEqual(decision._parse_verdict('```json\n{"verdict":"skip"}\n```')[0], "skip")
        self.assertEqual(decision._parse_verdict('前缀 {"verdict":"ask"} 后缀')[0], "ask")
        self.assertEqual(decision._parse_verdict("完全不是 JSON")[0], "none")
        self.assertEqual(decision._parse_verdict('{"verdict":"whatever"}')[0], "none")

    # ---------- 模型调用 ----------

    def _serve(self) -> str:
        server = HTTPServer(("127.0.0.1", 0), _FakeModelHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def test_ask_model_returns_verdict(self) -> None:
        _FakeModelHandler.verdict = '{"verdict":"deny","reason":"更危险"}'
        cfg = decision.DecisionConfig(
            enabled=True, model="m", api="anthropic", base_url=self._serve(), token="t", timeout=5
        )
        v = decision.ask_model(cfg, "Bash", {"command": "rm -rf /"}, "规则理由", "清理磁盘")
        self.assertEqual(v.verdict, "deny")
        self.assertEqual(v.reason, "更危险")
        self.assertEqual(v.error, "")
        # 请求体要带上工具、输入、规则理由、当前请求
        sent = _FakeModelHandler.calls[0]["body"]
        text = json.dumps(sent, ensure_ascii=False)
        self.assertIn("rm -rf /", text)
        self.assertIn("规则理由", text)
        self.assertIn("清理磁盘", text)

    def test_ask_model_fails_open_on_http_error(self) -> None:
        _FakeModelHandler.status = 429
        cfg = decision.DecisionConfig(
            enabled=True, model="m", api="anthropic", base_url=self._serve(), token="t", timeout=5
        )
        v = decision.ask_model(cfg, "Bash", {}, "r", "q")
        self.assertEqual(v.verdict, decision.VERDICT_NONE)
        self.assertIn("429", v.error)

    def test_ask_model_fails_open_on_unreachable(self) -> None:
        cfg = decision.DecisionConfig(
            enabled=True,
            model="m",
            api="anthropic",
            base_url="http://127.0.0.1:1",
            token="t",
            timeout=1,
        )
        v = decision.ask_model(cfg, "Bash", {}, "r", "q")
        self.assertEqual(v.verdict, decision.VERDICT_NONE)
        self.assertTrue(v.error)

    def test_ask_model_fails_open_on_garbage(self) -> None:
        _FakeModelHandler.verdict = "模型今天不想回答"
        cfg = decision.DecisionConfig(
            enabled=True, model="m", api="anthropic", base_url=self._serve(), token="t", timeout=5
        )
        v = decision.ask_model(cfg, "Bash", {}, "r", "q")
        self.assertEqual(v.verdict, decision.VERDICT_NONE)

    # ---------- transcript ----------

    def test_last_user_request_from_transcript(self) -> None:
        path = self.root / "t.jsonl"
        path.write_text(
            "\n".join(
                [
                    json.dumps(
                        {"type": "user", "message": {"role": "user", "content": "旧的问题"}}
                    ),
                    json.dumps(
                        {"type": "assistant", "message": {"role": "assistant", "content": "…"}}
                    ),
                    json.dumps({"type": "last-prompt", "lastPrompt": "当前的问题"}),
                ]
            ),
            encoding="utf-8",
        )
        self.assertEqual(decision.last_user_request(str(path)), "当前的问题")

    def test_last_user_request_missing_file(self) -> None:
        self.assertEqual(decision.last_user_request(str(self.root / "nope.jsonl")), "")


if __name__ == "__main__":
    unittest.main()
