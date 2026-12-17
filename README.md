# 每日免费配额守护助手 (Quota Guard)

> AstrBot 插件：当受监控模型触发**每日免费限额（429 RPD）**或遇到 **503 服务繁忙**后自动进入冷却，后续请求跳过重试、直切备用模型，节约通讯时间与额度。

## 为什么需要它

本插件面向**同时使用免费与付费接口**的 AstrBot 用户——典型搭配：把 Google AI Studio 的 Free Tier API 作为主模型，付费 API 站作为备用模型。

这种搭配下有两个痛点：

- **免费额度用完，主模型还是第一顺位**：当天免费额度耗尽后，AstrBot 下一轮请求依旧会先发给主模型，失败后才轮到备用模型，每次响应都白白多出一段无效等待。本插件识别出「每日免费限额耗尽（429 RPD）」后，冷却期内的后续请求**直接交给备用模型**，省掉这段等待时间；
- **高峰期 503，竹篮打水**：免费接口在高峰期限流时返回 503 UNAVAILABLE，请求没有拿到结果，却照样占用当天免费额度里的请求次数。本插件在首次遇到 503 后让该模型进入冷却，短期内不再反复撞同一堵墙。

冷却到期（Google AI Studio 免费档在太平洋时间 00:00，约北京时间 16:00 重置）后，主模型自动恢复轮转，继续优先吃免费额度——免费额度归零，才用付费兜底。

## 功能特性

- **429 RPD 熔断**：识别「每日限额耗尽」类 429 错误（`GenerateRequestsPerDay` / `per day limit exceeded` 等特征），首次触发即进入冷却；每分钟限额（RPM）不误判。
- **503 熔断**：受监控 Provider 遇到 1 次 503 UNAVAILABLE 即进入可配置时长的冷却（默认 300 分钟，可设 0 关闭），并短路 AstrBot 内部的重试循环。
- **冷却期直切备用模型**：冷却中的 Provider 收到新请求时，通过 `on_waiting_llm_request` 钩子直接路由到第一个健康的备用模型，不再向熔断中的模型发起任何调用。
- **跳过无意义重试**：冷却期内对熔断 Provider 的直接调用立即失败（0 次 SDK 请求），流式 / 非流式均覆盖。
- **恢复策略可配**：优先解析 Google 返回的 `retryDelay` / "Please retry in ..." 计算恢复时间；解析不到回退到太平洋时间 00:00；也可选固定北京时间当日 24:00 恢复。
- **状态持久化**：冷却状态落盘 `data/plugin_data/astrbot_plugin_quota_guard/state.json`，AstrBot 重启后冷却不丢失。
- **可观测**：`/quotaguard` 指令随时查看各 Provider 冷却状态；管理员可手动重置。
- **干净装卸**：插件卸载 / 重载时自动还原对 Provider 的所有包装与钩子，不留痕迹。

## 工作原理

插件加载后对 `watched_providers` 列表中的每个 Provider 做方法包装（`text_chat` / `text_chat_stream` / `_handle_api_error`），并挂钩 AstrBot 的重试判定函数：

1. **请求失败 → 判定**：错误被 429-每日限额或 503 特征命中时，写入冷却状态（含到期时间戳、触发原因）并持久化；
2. **冷却中的直接调用 → 快速失败**：不再发 SDK 请求，直接抛出「冷却中」异常；
3. **冷却中的新消息 → 直切备用**：`on_waiting_llm_request` 阶段读会话配置，把 `selected_provider` 直接改写为第一个健康备用模型；
4. **到期 → 自动恢复**：到期时间戳一过，Provider 自动回到正常轮转。

## 安装

### 方式一：手动安装

```bash
# 在 AstrBot 的 data/plugins 目录下
git clone https://github.com/AriasLemon/astrbot_plugin_quota_guard.git
```

然后重启 AstrBot，或在 WebUI「插件管理」中重载本插件。

### 方式二：插件市场

若已收录，直接在 AstrBot WebUI 插件市场搜索「Quota Guard / 每日免费配额守护助手」安装。

### 环境要求

- AstrBot `>= 4.24.0`
- 无额外 Python 依赖（仅使用标准库 + AstrBot 自带模块）

## 配置说明

安装后可在 AstrBot WebUI「插件配置」中修改（对应 `_conf_schema.json`）：

| 配置项 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `watched_providers` | list | `["google_gemini/gemini-4-hydrogen"]` | 启用熔断的 Provider ID 列表。列表内 Provider 报 429 每日限额或 503 时自动冷却 |
| `cooldown_503_minutes` | int | `300` | 503 触发的冷却时长（分钟）。设为 `0` 关闭 503 熔断 |
| `reset_strategy` | string | `retry_delay` | 冷却恢复策略：`retry_delay` = 按 Google 返回的 retryDelay / 太平洋时间 0 点（推荐）；`local_midnight` = 按北京时间当日 24:00 |
| `enable_command` | bool | `true` | 是否启用 `/quotaguard` 指令 |

> 提示：`watched_providers` 里的 Provider ID 需与 AstrBot 中实际配置的 ID 一致（形如 `google_gemini/gemini-4-hydrogen`）。

## 指令

| 指令 | 权限 | 说明 |
| --- | --- | --- |
| `/quotaguard` | 所有人 | 查看监控列表与各 Provider 冷却状态（冷却原因、预计恢复时间） |
| `/quotaguard reset` | 管理员 | 清除全部冷却记录，立即恢复 |
| `/quotaguard reset <provider_id>` | 管理员 | 只清除指定 Provider 的冷却记录 |

## 已知限制

- 通过包装 AstrBot 内部模块 `astrbot.core.provider.sources.request_retry` 的私有函数实现重试短路，AstrBot 大版本更新若调整该模块，插件需要跟进适配；
- 熔断只对 `watched_providers` 列表内的 Provider 生效；
- 429 判定依赖错误文本中的每日限额特征（`GenerateRequestsPerDay` 等）；不带这些特征的 429（如 RPM 每分钟限额）不会被误判为熔断；
- 冷却状态文件存于 AstrBot 数据目录 `data/plugin_data/astrbot_plugin_quota_guard/state.json`，删除该文件等价于重置全部冷却。

## 运行测试

本插件自带独立测试脚本（自带 astrbot stub，不依赖真实 AstrBot 环境）：

```bash
python test_quota_guard.py
# 输出 ALL QUOTA GUARD CHECKS PASSED 即通过
```

覆盖：429/503/无关错误判定、retryDelay 解析、熔断触发、冷却直切备用、直接调用快速失败、状态持久化与重载、503 冷却自定义与关闭、旧版 state.json 兼容、卸载还原。

## 版本

- 当前版本：`1.0.1`（见 `metadata.yaml`）

## 作者

[AriasLemon](https://github.com/AriasLemon)
