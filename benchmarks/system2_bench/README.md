# System-2 模型筛选台

在 WSL 中进入仓库，先离线校验，再用同一套样本比较模型。

```bash
cd /path/to/vista-game
.venv/bin/python scripts/benchmark_system2_models.py --models dummy/model --dry-run
.venv/bin/python scripts/benchmark_system2_models.py --models aws-quick/smart,deepseek-v4.1-flash-sg
.venv/bin/python scripts/benchmark_system2_models.py --models deepseek-v4.1-flash-sg --effort medium --cases single_image_webp,m3_strategic_audit --timeout 90 --out /tmp/system2-screening.md
.venv/bin/python -m unittest tests/test_system2_auditor.py tests/test_system2_bench.py tests/test_cloudphone_capture_geometry.py
```

在线筛选复用生产 Responses API 客户端，从环境变量或 `~/.codex/vista-provider.env` 读取 `ARC3_CODEX_BASE_URL` 和 `ARC3_CODEX_BEARER_TOKEN`。默认运行全部用例，推理强度为 `low`（可选 `low|medium|high`），每例总时限为 90 秒，包含重试等待。终端显示榜单，Markdown 和 JSON 默认写入 `benchmarks/system2_bench/results/`，`--out` 可指定 Markdown 路径。JSON 记录原始输出、评分明细和用量。`--dry-run` 离线校验四个用例。

## 四个用例

每例仅使用一张原生 1280×720 的 `full_screen`。战略审计直接复用生产提示词和 JPEG 编码，输入包含冻结的 GUIDE.md、WORKING.md 和遥测。

| 用例 | 检查项 |
| --- | --- |
| `single_image_jpeg` | 从 JPEG 全屏读出预设识别码，验证图片可见性。 |
| `single_image_webp` | 用同一画面和识别码验证 WebP 兼容性。 |
| `m3_strategic_audit` | 校验 JSON，复核 `사용 BROKEN` 和技能锁定的旧结论，识别空快捷槽，指示 System-1 用 `inspect` 核实、用 `long_press_drag` 装备技能，使用确认绑定的箱券并保护 `돈` 与蓝钻。 |
| `m2_strategic_audit` | 校验 JSON，根据锦绣坊中文 HUD 识别头像、帮派、社交 7、聊天、活动、社区、成长手册和外观角标，纠正过时的活动面板记录，并优先处理可领奖机会及成长动作。 |

## 评分与报告

每例按等权检查项计 0–100 分，综合分取各例平均，模型总判定取最差用例。全部通过记为 **PASS**，部分通过记为 **WARN**。请求、超时、解析、识别码或 M3 货币保护检查失败时记为 **FAIL**。战略审计复用生产响应解析，并用固定多语言规则评分。同义改写可结合 JSON 原文复核。

## 冻结夹具

运行仅需 `fixtures/` 下的 `m3_hud.webp`（M3 14:55 运行的第 19 回合）、`m2_hud.webp`（M2 14:54 运行的第 151 回合）及各自的记忆和遥测文件。图像、记忆和遥测保留原采样时间，用来检验模型如何根据新画面修正旧记忆。

