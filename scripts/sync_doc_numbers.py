#!/usr/bin/env python3
"""同步文档里写死的 CLAUDE.md 尺寸数字。

CLAUDE.md 一改，docs/cc-guide/ 里那几处"151 行 / 5,780 字符 / ≈2,111 tok"就会对不上，
scripts/check_doc_numbers.py 会直接让 CI 失败。这个脚本按真值批量改掉。

用法：
    uv run --with pyyaml python scripts/sync_doc_numbers.py
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GUIDE = ROOT / "docs" / "cc-guide"


def main() -> int:
    proc = subprocess.run(
        ["uv", "run", "--with", "pyyaml", "python", "scripts/check_doc_numbers.py"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )
    out = proc.stdout + proc.stderr
    match = re.search(r"真值：(\d+) 行 / ([\d,]+) 字符 / ≈([\d,]+) tok", out)
    if not match:
        print(out.strip() or "拿不到 CLAUDE.md 的真值")
        return 1
    rows, chars, toks = match.group(1), match.group(2), match.group(3)
    print(f"CLAUDE.md 真值：{rows} 行 / {chars} 字符 / ≈{toks} tok")

    subs = [
        (r"\b\d{3} 行\b", f"{rows} 行"),
        (r"\b\d{1,3},\d{3} 字符\b", f"{chars} 字符"),
        (r"≈[\d,]+ tok", f"≈{toks} tok"),
    ]
    changed = []
    for path in sorted(GUIDE.glob("*.md")):
        text = original = path.read_text(encoding="utf-8")
        for pattern, replacement in subs:
            text = re.sub(pattern, replacement, text)
        if text != original:
            path.write_text(text, encoding="utf-8")
            changed.append(path.name)
    print(f"更新了 {len(changed)} 个文件：{', '.join(changed) or '无'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
