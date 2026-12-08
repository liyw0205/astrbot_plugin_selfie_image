# Selfie Image 生图自拍

AstrBot 的生图、图生图、AI 自拍、COS 与合影插件，提供多渠道模型路由和 Web 管理面板。

## About

将图片生成接入 AstrBot 聊天，既支持普通图片创作，也支持基于固定形象的自拍、换装和多人同框。形象、衣橱、预设、模型渠道与生成资产统一在管理面板维护。

- 插件名：`astrbot_plugin_selfie_image`
- 当前稳定版：`2.0.0`
- AstrBot：`>=4.13.0,<5`
- 作者：`liyw0205`
- 仓库：<https://github.com/liyw0205/astrbot_plugin_selfie_image>
- 支持平台见 [`metadata.yaml`](metadata.yaml)，指令示例以 QQ / 聊天消息为主。

## 功能概览

- 文生图、图生图、批量生成、AI 自拍、COS、合影与多人同框
- 内置提示词 4436 条（ImagePromptHub 精选 2436 条、水仙站整理 2000 条），支持按 15 个类别随机生图或抽取完整提示词
- 图片形象池、文字人设池、自定义衣橱、今日日程与提示词预设
- 多渠道、多模型、优先级、并发限制、失败回退与任务队列
- 生成记录、资产库、收藏 / 置顶 / 标签、提示词查询与无限画布
- AstrBot 内嵌 Dashboard、独立 Web 面板与备份恢复
- 可选提示词审核、出图审核、识图与提示词翻译

## 安装

将插件目录放入 AstrBot 的插件目录，目录名建议保持为 `astrbot_plugin_selfie_image`。在插件目录安装依赖：

```bash
pip install -r requirements.txt
```

重载或重启 AstrBot 后，插件会加载内置预设并创建插件数据目录。

## 快速开始

1. 打开 AstrBot WebUI → 插件 → `Selfie Image 生图自拍` → `dashboard`，内嵌页跟随 AstrBot 登录态。
2. 在「模型渠道」添加并启用图像渠道和模型，再按需设置权限、额度与出图参数。
3. 在聊天中发送 `/生图帮助` 查看速查图，或发送 `/生图help` 查看完整说明。

```text
/画 一只白猫坐在窗边 --ar 1:1
/图生图 把背景改成海边，并保留人物服装
/自拍 捧脸，看着镜头自然一点 --ar 3:4
/合影 和我一起在咖啡店拍一张
```

独立 Web 面板为可选入口，默认地址为 `http://127.0.0.1:14514`；通过插件启动配置中的 `web` 设置监听地址、端口和 Token。对外访问前请按[面板指南](docs/DASHBOARD.md)配置认证。除 `web` 外，业务配置统一由面板保存，不建议手工编辑。

## 文档导航

详细说明按主题拆分，完整索引见[文档目录](docs/README.md)。

| 文档 | 内容 |
| --- | --- |
| [聊天指令](docs/COMMANDS.md) | 生图、自拍、COS、合影、NAI、参数、引用图与提示词查询 |
| [形象与预设](docs/APPEARANCE.md) | 形象池、人设池、衣橱、日程与预设指令 |
| [面板与数据](docs/DASHBOARD.md) | 管理面板、备份恢复、资产库、记录、任务与缓存 |
| [模型与权限](docs/MODELS.md) | LLM 工具、模型渠道、两种并发、访问控制与审核 |
| [更新日志](CHANGELOG.md) | 当前版本与历史变化 |

## 反馈

请在仓库提交 [Issue](https://github.com/liyw0205/astrbot_plugin_selfie_image/issues) 或 Pull Request。建议附上 AstrBot 版本、插件版本、渠道类型、任务 ID、脱敏日志，以及是否能在面板「快速试画」中复现。
