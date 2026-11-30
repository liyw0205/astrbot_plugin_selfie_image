# 插件市场与仓库审查（2026-11-30）

审查基线：`c339eb4`，版本 `1.8.28`。来源为用户提供的插件市场长截图及当前仓库代码；未对生产服务器执行漏洞探测。下文区分静态命中与可复现的运行缺陷，修复验证在文末记录。

## 运行缺陷及修复状态

| 严重性 | 位置 | 触发条件与影响 | 修复及状态 |
| --- | --- | --- | --- |
| 中 | `generation/generation_store.py::_cache_absolute_path` | 缓存内部存在指向外部文件或目录的符号链接时，仅用 abspath 和字符串前缀不能阻止读取缓存外文件；缓存 API、记录图片读取复用此函数。需要已有本地链接或另一个写入入口，未发现聊天用户可直接创建该链接。 | 已修复并回归：同时校验规范路径和解析符号链接后的真实路径，拒绝越界。 |
| 中 | `core/utils.py::safe_delete_relative_files` | 缓存下的目录链接指向外部目录时，记录删除/清理可以沿链接删除外部文件。 | 已修复并回归：删除前验证真实目标仍位于真实缓存目录。 |
| 中 | `features/config_manager.py::_extract_native_key_config`、`_try_persist_native_web_token` | 默认 Token 的自动生成日志会明文输出凭证；进一步复核发现写回对象或文件失败时，原异常正文及 traceback 也可能含凭证。 | 已修复并回归：生成日志只记录结果及配置查看位置，两个写回异常分支仅记录错误类型，不输出异常正文或堆栈。继续生成和持久化 Token。 |

## 市场静态发现复核

截图的 static 汇总显示 13 条发现，结构化列表可辨识 12 个独立的规则/位置，逐项列在下表；汇总与可见明细相差 1 条，不能据此补造第 13 个位置。基础校验、恶意文件扫描、运行安装/烟测和依赖公告策略均通过；页面显示人工已批准、CDN 已发布。高风险标签表示需要人工复核，并不等于已证明远程代码执行。

| 规则与位置（截图行号） | 代码用途与输入边界 | 结论及处置 |
| --- | --- | --- |
| REQ001 `requirements-dev.txt:1` | `-r requirements.txt` 只包含本仓库运行依赖，不切换索引或引入远程 requirements。 | 对运行供应链的判断过宽，但不满足市场对依赖文件的形式约束；开发依赖改为独立声明，CI 显式分别安装两个文件。 |
| PY002 `scripts/benchmark_archive_transfer.py:96` | 用当前 Python 执行同一个基准脚本，参数由本地操作员指定，未使用 shell。 | 不是插件聊天入口的命令注入；开发工具不应随运行归档分发。 |
| PY002 `scripts/benchmark_backups.py:27` | `git show` 读取本地操作员选择的历史版本，用于备份基准比较。 | 非运行入口；保留开发用途并排除运行归档。 |
| PY001 `scripts/benchmark_backups.py:32` | 执行所选本地 Git 版本的 Python，功能本身确实会执行代码，并非安全沙箱。 | 不能当作任意外部输入执行漏洞，也不能声称 exec 完全无风险；仅应由开发者对可信历史执行，排除运行归档并明确文档边界。 |
| PY002 `scripts/benchmark_reference_cache.py:67` | `git show` 读取本地操作员指定的历史实现。 | 同上，开发基准用途。 |
| PY001 `scripts/benchmark_reference_cache.py:75` | 从历史源码 AST 提取固定方法后执行，用作性能对照。 | 存在执行所选源码的真实能力，受本地开发操作信任边界限制，不暴露为插件接口。 |
| PY002 `scripts/build_release.py:40` | 当前 Python 调用仓库固定的 verify_release.py，使用 argv 与固定 cwd。 | 发布检查正常子进程，非用户字符串 shell 执行；排除运行归档。 |
| PY002 `scripts/check_dashboard_javascript.py:33` | 调用 Node 检查仓库 JS。 | 开发静态检查工具，排除运行归档。 |
| PY002 `scripts/host_rehearsal.py:376` | 根据本地操作员提供的演练契约启动隔离 AstrBot，argv 数组、无 shell。仓库另有同脚本第二个 Popen。 | 这是有意的进程管理能力，需信任操作员契约；不是聊天输入可达的执行入口，排除运行归档。 |
| PY002 `scripts/release_checks.py:93` | 固定 `git ls-files -z` 获取打包清单。 | 发布工具正常用途，排除运行归档。 |
| PY002 `scripts/verify_release.py:83` | 固定发布检查编排，运行测试、Node 等工具。 | 开发/CI 用途，排除运行归档。 |
| PY003 `scripts/check_dashboard_fallback.py:21` | 原实现动态加载固定路径的本仓库回退页面模块，只为读取 INDEX_HTML 来校验页面同步。 | 已消除动态加载：改用 AST 读取唯一字符串常量，拒绝表达式、重复赋值及额外代码；开发工具仍排除运行归档。 |

源码仍保留完整开发工具供审阅，不通过改名、反射或混淆隐藏危险函数。运行 ZIP 已有严格白名单；补充 `.gitattributes export-ignore` 让 Git 源码归档也排除 scripts、tests、docs、CI 和开发依赖。市场若扫描完整 Git checkout，仍可能命中这些开发脚本，需要按上表人工复核；不承诺静态告警清零。

仓库额外查到 `scripts/host_rehearsal.py:527` 的第二个 Popen，属于同一操作员演练流程，按相同边界处理；截图没有展示这个位置，不将它冒充为缺失的第 13 条市场发现。

## 处理结果

- 三项运行缺陷均已修复，Token 异常路径的遗漏已在本次复核中补齐；没有尚未落实的报告内运行修复项。
- 可见 12 项市场明细中，REQ001 的嵌套依赖声明已移除，PY003 的动态模块加载已移除；其余 10 项涉及必要的开发子进程和历史版本基准，已完成输入来源复核、开发工具文档及运行归档排除，保留人工复核说明。
- 历史基准会执行操作员选择的 Git 源码，仍须信任该版本；将其伪装成解析器或隐藏执行调用不能消除这个边界。市场完整 checkout 的规则复核、缺失的第 13 条明细和真实适配器投递验证仍需要外部结果，不作为已通过项目。

## 仓库额外审查范围

- 检查插件 Python 入口及本地导入链、系统命令/动态执行位置、两套 Web API 鉴权、缓存读写删除、备份清单/校验和/路径限制、记录查询权限、SQL 查询构造及前端 HTML 输出点。
- 运行模块未发现 exec/eval 或子进程调用；相关命中集中在开发脚本。Flask API 使用配置 Token，Dashboard API 依赖框架登录权限；显式空 Token 仍沿用原有关闭认证语义，本轮不改变配置行为。
- 备份导入已有路径白名单、链接拒绝、解压体积与文件数上限、校验和及暂存恢复，未因扫描命中就替换这些机制。
- 模型与参考图网络读取支持操作员本地服务、平台返回的本地图片文件和 HTTP URL；本轮检查下载超时、字节及尺寸上限，未将所有内网访问一概视为漏洞，也未收紧这类既有集成。
- 此次是源代码和离线复现审查，不代替真实框架、代理配置及生产文件权限的完整渗透测试；未发现问题的范围不等于所有运行状态均已证明安全。

## 验证记录

- 修复前运行 `python3 -m pytest -q tests/test_market_review_regressions.py --tb=short`，得到 5 failed、1 passed，复现文件/目录链接越界读取、目录链接越界删除，以及 Token 在持久化成功/失败时的日志泄漏。
- 修复后运行安全、配置、存储专项（上述测试及 `test_config_initialization.py`、`test_storage_safety.py`、`test_storage.py`），85 passed；内部链接和普通缓存文件继续可用。
- `/最近生图记录` 专项 20 项，覆盖 15 张上限、时间排序、等高比例铺满、1px 分隔、空位、记录权限、审核拦截、发送失败图、缺失/损坏/超限/越界图片、透明图、EXIF、GIF/APNG 帧及截断动画、线程卸载、并发及取消/异常清理；原图与记录/置顶保持不变。
- 最终运行 `python3 -m pytest -q tests/test_recent_image_records.py tests/test_release_gates.py tests/test_market_review_regressions.py tests/test_help_poster.py --tb=short`，86 passed（10.49 秒）。归档测试在临时 Git 仓库生成真实 tar，确认开发文件被排除、全部运行文件保留、本地运行导入完整；开发依赖可以独立按 PEP 508 解析，CI 显式安装两套依赖。
- `python3 scripts/verify_release.py --skip-tests --require-node` 全部通过，版本保持 1.8.28；检查 Python、词库、Dashboard 产物及 JavaScript、85 个 JSON 与 191 个运行归档文件。
- 用先前远程预览保留的 15 张本地原图验证新实现，输出 JPG 3074×7465、8,463,569 字节；布局与已确认预览尺寸一致，人工检查无外边距、编号栏或多余留白。未重新调用生图服务或更改远程数据。
- `python3 -m pytest -q --tb=short`：5961 passed、1593 subtests passed，耗时 386.90 秒。此后仅新增两种截断 APNG 测试，没有更改实现；这两项独立通过，并包含在最终 86 项专项回归中。

### 根据报告补充修复后的验证

- 新增异常凭证日志、静态常量读取、非法回退代码和无副作用用例。在前轮实现运行 `python3 -m pytest -q tests/test_market_review_regressions.py --tb=short`：12 failed、7 passed，证明写回异常仍泄漏 Token，旧回退检查会执行模块副作用。
- 修复后运行同文件及配置初始化、存储安全、存储、最近记录、发布归档测试：166 passed（3.87 秒）；测试确认两个写回异常分支无 Token 正文或 traceback，正常配置功能保留，回退中的额外代码未执行。
- `test_optimization_regressions.py` 的真实回退生成来源和构建/哈希检查：2 passed、99 deselected；实际回退 HTML 与页面 SHA-256 继续一致。
- 再次运行 `python3 scripts/verify_release.py --skip-tests --require-node`，全部通过；版本 1.8.28、85 个 JSON、191 个运行文件。本次新增修改按影响范围执行上述回归，未将前轮全量结果冒充本次全量验证。

边界校验用于拒绝已有越界符号链接，不是对敌意本地进程并发替换链接的完整隔离。取消请求不会停止已启动的 Python 工作线程；临时目录由命令统一移除，线程结束后也不会留下拼图或修改原图。本轮未在真实 QQ 适配器中执行指令投递，也未重新提交市场审核；原有市场通过记录不能代替本次修改的线上验证。
