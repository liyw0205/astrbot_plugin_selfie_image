# 内置随机提示词库

数据来自 [Sxuan-Coder/ImagePromptHub](https://github.com/Sxuan-Coder/ImagePromptHub) 的 `src/data/prompts.json`，固定版本为 `8e8dc9ed19af552956cb9d139ee1e3721f6b7000`。原库聚合多个社区来源，条目保留原作者；不把社区内容的权利归属改写为本插件所有。该版本上游根目录未提供 `LICENSE` 文件。

`index.json` 维护类别名称、别名、文件名、数量、上游版本和原始 JSON 的 SHA-256。每个类别独立一个 JSON，结构统一为 `version`、`category`、`items`；每条只包含 `author`、`prompt`、`title_en`、`id`、`title` 五个字段。类别由所在文件确定，不重复保存在条目中。

提示词正文保持原文，包括换行、JSON、占位符和原文链接。缺失作者或英文标题为空字符串。来源、参考图需求、备注、示例图和抓取时间等字段不保存；原生分类仅在导入时用于归类。`id` 用于内部识别和去重，不在聊天指令回复中显示。

原生分类明确时优先映射；泛分类条目按标题、随后按正文前段的关键词归入一个主类别，无法判断则归「其他」。分类用于筛选，不是参考图需求或生成效果保证。示例链接仅用于展示，不是生图输入。

重新生成分类数据：

```sh
python scripts/import_image_prompt_hub.py
# 或使用本地保存的同版本原始 JSON：
python scripts/import_image_prompt_hub.py --input /path/to/prompts.json
```

运行时不下载上游数据或示例图片。指令用法见 [聊天指令](../../docs/COMMANDS.md#随机生图与提示词)。
