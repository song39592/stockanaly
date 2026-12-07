# 待办清单

> 新建于 2026-11-18。按「承接上下文 + 验收要点」记录。
> **做完一条直接删除**（完成记录、验收数据写进 `docs/changelog.md`，不在这里留痕）。

- [ ] **1. SCR 周榜意义不大，替换成 PEAKB 的排名**
  - 背景：`launcher/ChipRankPage.cs` + `features/chip/rank_service.py` 目前是 SCR90 **周级三档**（磨主峰 / 向下破位 / 启动型离榜）；用户判断周榜意义不大。上游刚合入 `formulas/peak.py` 与指标 `chip_htop.py`（筹码密集上沿 HTOP）。
  - 目标：把周榜换成 **PEAKB 排名**（口径待与用户确认：是否就是 `formulas/peak` 的 PEAKB、排名周期 / 升降序 / 分档是否保留）。
  - 验收：先确认 PEAKB 的权威口径与唯一实现位置（禁止在页面层再写一份公式）；页面列头与说明同步；若涉及筹码公式/指标计算改动，按约定跑 golden 并同步 `chipformulas/ARCHITECTURE.md` 或 `indicators/ARCHITECTURE.md`；`docs/requirement.md` / `changelog.md` 同步。
