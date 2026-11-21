#!/usr/bin/env python3
"""决策层：把"这次要不要打断用户"交给模型判断。

设计约束（与 jev-guard 同源的三条）：

1. **只收紧不放宽**：默认模型只能保持规则给出的 ask，或升级成 deny；
   把 ask 降级成"不用问"必须显式开 `downgrade`（默认关）。
2. **永远 fail-open**：没凭据、超时、429、5xx、非法 JSON 一律"无意见"，
   但每次失败都写 stderr —— 失败要看得见，不能把工具调用锁死。
3. **只在规则判 ask 时才问**：日常调用零开销、零延迟。

只用标准库。凭据与端点从环境变量取，不落盘、不进版本库。
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path

VERDICT_ASK = "ask"  # 保留规则判定：需要打断用户
VERDICT_DENY = "deny"  # 比规则更危险，直接拒绝
VERDICT_SKIP = "skip"  # 规则误报，本次不用打扰（需显式开启 downgrade）
VERDICT_NONE = "none"  # 无意见（失败或模型没给结论）

USER_AGENT = "article-policy/0.2 (+https://github.com/gqy20/article-mcp)"

SYSTEM_PROMPT = (
    "你是一个「要不要打断用户」的判定器。\n"
    "工具层规则已经判定这次操作需要向用户确认，请判断这次是不是真的需要打断用户。\n"
    '只输出一个 JSON 对象：{"verdict":"ask|skip|deny","reason":"不超过30字"}。\n'
    "- ask：确实需要用户确认\n"
    "- skip：规则误报，本次无需打扰用户（用户当前请求已经明确交代过）\n"
    "- deny：比规则更危险，应当直接拒绝\n"
    "只输出 JSON。"
)


@dataclass(frozen=True)
class DecisionConfig:
    """决策层配置。来源是 agent-policy.toml 的 [decision] 段 + 环境变量。"""

    enabled: bool = False
    model: str = ""
    api: str = "anthropic"  # anthropic | openai
    base_url: str = ""
    token: str = ""
    timeout: float = 4.0
    max_tokens: int = 200
    downgrade: bool = False
    log_path: Path | None = None


@dataclass
class Verdict:
    """模型（或失败）给出的判定结果。"""

    verdict: str = VERDICT_NONE
    reason: str = ""
    latency_ms: int = 0
    error: str = ""
    model: str = ""


def load_config(raw: dict, root: Path) -> tuple[DecisionConfig, list[str], list[str]]:
    """从 [decision] 段 + 环境变量组装配置。返回 (配置, 错误, 警告)。

    错误 = 配置本身写错了（模型名、api、timeout）；警告 = 环境缺东西（凭据/端点），
    缺凭据时决策层会 fail-open，不该让 CI 校验失败。
    """
    errors: list[str] = []
    warnings: list[str] = []
    sec = raw.get("decision") or {}
    if not isinstance(sec, dict):
        return DecisionConfig(), ["[decision] 必须是表"], warnings

    enabled = bool(sec.get("enabled", False))
    model = str(sec.get("model", "") or "")
    api = str(sec.get("api", "anthropic") or "anthropic").lower()
    if api not in ("anthropic", "openai"):
        errors.append(f"[decision].api 只能是 anthropic/openai，收到 {api}")

    # 端点与凭据都只从决策层自己的变量取，
    # 不回退 ANTHROPIC_BASE_URL / ANTHROPIC_AUTH_TOKEN ——
    # 那是 Claude Code 自己会话的端点和凭据，串到第三方决策服务上等于把 key 发出去。
    base_url = str(sec.get("base_url", "") or "")
    base_url = base_url or os.environ.get("DECISION_BASE_URL", "")
    base_url = base_url.rstrip("/")

    token_env = str(sec.get("token_env", "DECISION_API_KEY") or "DECISION_API_KEY")
    token = os.environ.get(token_env, "") or os.environ.get("DECISION_API_KEY", "")

    try:
        timeout = float(sec.get("timeout", 4))
    except (TypeError, ValueError):
        errors.append("[decision].timeout 必须是数字")
        timeout = 4.0
    if timeout <= 0 or timeout > 30:
        errors.append("[decision].timeout 应在 (0, 30] 秒之间")
        timeout = 4.0

    log_rel = str(sec.get("log", ".agent-policy/decisions.jsonl") or "")
    log_path = (root / log_rel) if log_rel else None

    if enabled:
        if not model:
            errors.append("[decision].model 不能为空")
        if not base_url:
            warnings.append("[decision].base_url 为空，且环境里没有 DECISION_BASE_URL")
        if not token:
            warnings.append(
                f"[decision] 找不到凭据：环境变量 {token_env} / DECISION_API_KEY 都没设（决策层会 fail-open）"
            )

    cfg = DecisionConfig(
        enabled=enabled,
        model=model,
        api=api,
        base_url=base_url,
        token=token,
        timeout=timeout,
        max_tokens=int(sec.get("max_tokens", 200) or 200),
        downgrade=bool(sec.get("downgrade", False)),
        log_path=log_path,
    )
    return cfg, errors, warnings


def last_user_request(transcript_path: str, max_chars: int = 1200) -> str:
    """从会话 transcript 里取最近一次用户请求。

    钩子 payload 里没有当前 prompt，只有 transcript_path；
    transcript 末尾有一条 {"type":"last-prompt","lastPrompt":"..."}，
    找不到就退回扫描 user 角色的消息。
    """
    if not transcript_path:
        return ""
    try:
        text = Path(transcript_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    for line in reversed(lines[-40:]):
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if entry.get("type") == "last-prompt":
            prompt = entry.get("lastPrompt")
            if isinstance(prompt, str) and prompt.strip():
                return prompt.strip()[:max_chars]
    for line in reversed(lines[-40:]):
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        message = entry.get("message") or {}
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, list):
            content = " ".join(
                part.get("text", "")
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            )
        if isinstance(content, str) and content.strip() and "<system-reminder>" not in content:
            return content.strip()[:max_chars]
    return ""


def _post(cfg: DecisionConfig, payload: dict) -> dict:
    """按 api 风格发请求，返回解析后的 JSON。"""
    if cfg.api == "openai":
        url = f"{cfg.base_url}/chat/completions"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {cfg.token}",
            "User-Agent": USER_AGENT,
        }
        body = dict(payload)
        body["temperature"] = 0
    else:
        url = f"{cfg.base_url}/v1/messages"
        headers = {
            "content-type": "application/json",
            "x-api-key": cfg.token,
            "anthropic-version": "2023-06-01",
            "User-Agent": USER_AGENT,
            # OpenCode Go 之类的网关要求带会话头，缺了会报 MissingSessionID
            "x-opencode-session": str(uuid.uuid4()),
        }
        body = dict(payload)
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers)
    with urllib.request.urlopen(req, timeout=cfg.timeout) as resp:
        return json.loads(resp.read())


def _extract_text(cfg: DecisionConfig, data: dict) -> str:
    if cfg.api == "openai":
        choices = data.get("choices") or []
        if not choices:
            return ""
        return choices[0].get("message", {}).get("content") or ""
    parts = [b.get("text", "") for b in data.get("content", []) if b.get("type") == "text"]
    return "".join(parts)


def ask_model(
    cfg: DecisionConfig,
    tool: str,
    tool_input: dict,
    rule_reason: str,
    request: str,
) -> Verdict:
    """问模型一次。**任何失败都返回"无意见"**（fail-open），错误写进 Verdict.error。"""
    started = time.monotonic()
    if cfg.api == "openai":
        payload = {
            "model": cfg.model,
            "max_tokens": cfg.max_tokens,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": _build_user(tool, tool_input, rule_reason, request)},
            ],
        }
    else:
        payload = {
            "model": cfg.model,
            "max_tokens": cfg.max_tokens,
            "system": SYSTEM_PROMPT,
            "messages": [
                {"role": "user", "content": _build_user(tool, tool_input, rule_reason, request)}
            ],
            "thinking": {"type": "disabled"},
        }

    try:
        data = _post(cfg, payload)
    except urllib.error.HTTPError as e:
        return Verdict(
            verdict=VERDICT_NONE,
            error=f"HTTP {e.code}",
            latency_ms=int((time.monotonic() - started) * 1000),
            model=cfg.model,
        )
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return Verdict(
            verdict=VERDICT_NONE,
            error=f"{type(e).__name__}: {e}",
            latency_ms=int((time.monotonic() - started) * 1000),
            model=cfg.model,
        )
    except json.JSONDecodeError as e:
        return Verdict(
            verdict=VERDICT_NONE,
            error=f"响应不是 JSON: {e}",
            latency_ms=int((time.monotonic() - started) * 1000),
            model=cfg.model,
        )

    text = _extract_text(cfg, data)
    verdict, reason = _parse_verdict(text)
    if verdict == VERDICT_NONE and not reason:
        reason = f"模型没有给出可解析的结论：{text[:120]}"
    return Verdict(
        verdict=verdict,
        reason=reason,
        latency_ms=int((time.monotonic() - started) * 1000),
        model=cfg.model,
    )


def _build_user(tool: str, tool_input: dict, rule_reason: str, request: str) -> str:
    raw = json.dumps(tool_input, ensure_ascii=False)
    if len(raw) > 1000:
        raw = raw[:1000] + "…（已截断）"
    return (
        f"工具: {tool}\n"
        f"输入: {raw}\n"
        f"规则判定的理由: {rule_reason or '（无）'}\n"
        f"当前用户请求: {request or '（拿不到）'}"
    )


def _parse_verdict(text: str) -> tuple[str, str]:
    s = (text or "").strip()
    if s.startswith("```"):
        s = s.strip("`")
        s = s.split("\n", 1)[1] if "\n" in s else s
        s = s.rsplit("```", 1)[0]
    try:
        data = json.loads(s)
    except json.JSONDecodeError:
        i, j = s.find("{"), s.rfind("}")
        if i < 0 or j <= i:
            return VERDICT_NONE, ""
        try:
            data = json.loads(s[i : j + 1])
        except json.JSONDecodeError:
            return VERDICT_NONE, ""
    verdict = str(data.get("verdict", "")).lower()
    reason = str(data.get("reason", ""))[:120]
    if verdict not in (VERDICT_ASK, VERDICT_DENY, VERDICT_SKIP):
        return VERDICT_NONE, reason
    return verdict, reason


def append_log(cfg: DecisionConfig, record: dict) -> None:
    """把决策落成 jsonl，便于事后复查（验证层用）。写失败不影响主流程。"""
    if not cfg.log_path:
        return
    try:
        cfg.log_path.parent.mkdir(parents=True, exist_ok=True)
        with cfg.log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass
