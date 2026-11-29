# -*- coding: utf-8 -*-
"""量化插件固化验证：注册清单 + 约定单测 + 黄金基准存在性。

用法（任意 cwd）：
    python .codebuddy/skills/quant-plugin/scripts/verify_plugins.py

退出码：0 = 全通过；非 0 = 有失败项，按输出修复。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent        # .codebuddy/skills/quant-plugin
PROJECT_ROOT = SKILL_DIR.parent.parent.parent             # 仓库根（skills -> .codebuddy -> root）
BACKEND = PROJECT_ROOT / "backend_fastapi"


def _setup_path() -> None:
    if str(BACKEND) not in sys.path:
        sys.path.insert(0, str(BACKEND))


def check_registry() -> bool:
    """列出三包已注册插件，确认可被加载。"""
    print("=== 注册清单 ===")
    ok = True
    try:
        import indicators
        print("  indicators :", indicators.list_indicators())
    except Exception as exc:  # noqa: BLE001
        ok = False
        print(f"  indicators : 加载失败 - {exc}")
    try:
        import strategies
        names = getattr(strategies, "list_strategies", None)
        print("  strategies :", names() if names else "（无 list_strategies，见 registry）")
    except Exception as exc:  # noqa: BLE001
        ok = False
        print(f"  strategies : 加载失败 - {exc}")
    try:
        import chipformulas
        print("  chipformulas:", chipformulas.list_formulas())
        report = chipformulas.validation_report()
        if report:
            print("  校验报告   :", report)
    except Exception as exc:  # noqa: BLE001
        ok = False
        print(f"  chipformulas: 加载失败 - {exc}")
    return ok


def check_golden() -> bool:
    """黄金基准文件存在且非空。"""
    print("\n=== 黄金基准 ===")
    golden = BACKEND / "indicators" / "_golden.json"
    if not golden.is_file():
        print(f"  缺失: {golden}")
        print("  修复: cd backend_fastapi && python -m indicators.golden --update")
        return False
    size = golden.stat().st_size
    print(f"  {golden.name}: {size} bytes")
    return size > 0


def check_conventions() -> bool:
    """跑 test_conventions（分层 / 阈值唯一 / 注册判据）。"""
    print("\n=== 约定单测 ===")
    py = BACKEND / "venv" / "Scripts" / "python.exe"
    exe = str(py) if py.is_file() else sys.executable
    proc = subprocess.run(
        [exe, "-m", "unittest", "test_conventions"],
        cwd=str(BACKEND), capture_output=True, text=True,
    )
    tail = (proc.stderr or proc.stdout).strip().splitlines()[-6:]
    for line in tail:
        print("  " + line)
    return proc.returncode == 0


def main() -> int:
    _setup_path()
    results = [check_registry(), check_golden(), check_conventions()]
    print("\n=== 结论 ===")
    if all(results):
        print("  全部通过。若新增插件未出现在清单里，检查 ARCHITECTURE.md 的 id 判据。")
        return 0
    print("  有失败项：① 新插件是否按权威 id 判据注册；")
    print("            ② 改过指标计算逻辑是否跑了 golden --update；")
    print("            ③ 约定单测失败项按报错修复。")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
