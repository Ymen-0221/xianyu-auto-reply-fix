# 闲鱼自动回复定制版更新指南

## 更新来源

| 远程名 | GitHub 仓库 | 用途 |
| --- | --- | --- |
| fork | Ymen-0221/xianyu-auto-reply-fix | 以 main 为更新基线，验证后推回该分支 |
| origin | GuDong2003/xianyu-auto-reply-fix | 只读获取上游提交、发布标签和说明 |

首次部署时两个 main 都指向 `dcc360066907d2dac9d2d1b90dfc03ea28fc08bf`。对应版本为 v2.2.0 加三个提交，涉及发货规则数据库补列、多选搜索和续售后的商品关联。后续更新重新核对远程，避免把这次基线当成固定目标。

## 每次升级

1. 核对 `pwd -P`、`git rev-parse --show-toplevel`、`git status -sb`、`git branch -vv` 和 `git remote -v`。保留未提交改动。执行 `git fetch fork main` 和 `git fetch origin --tags`。检查本地 main 是否有待推送提交，先将它们纳入核对。浅克隆缺少共同历史时先补全。
2. 阅读目标版本发布说明，确定标签或完整提交。记录目标 `target`、自有仓库头和共同基点 `base=$(git merge-base fork/main "$target")`。检查 `git log --left-right --cherry-mark --oneline "fork/main...$target"`、`git diff "$base" fork/main` 和 `git diff "$base" "$target"`，检查全部差异，补齐下表。
3. 从最新自有仓库创建分支，如 `git switch -c update/<版本> --no-track fork/main`，执行 `git merge "$target"`，逐项解决冲突。再核对 `git diff "$target" HEAD` 和 `git diff fork/main HEAD`。检查非冲突文件、重命名、删除、依赖、数据库迁移、默认配置、测试与部署行为。
4. 按下表验证。确认上游已经等效实现某项后，记录上游提交和验证结果再移出清单。复查所有新增定制的登记和清单以外的改动，保留本指南和根目录维护规则。
5. 重新获取 fork/main。如有新提交，合入更新分支重新比对、验证。确认本地 main 可以安全快进到验证过的更新分支后合回，执行 `git push fork main:main`。用 `git ls-remote fork refs/heads/main` 对照本地 main 完整提交。仅同步代码到此结束。
6. 部署时先记录实际在运行的版本和依赖，备份数据和配置。使用通过验证的自有仓库提交构建，复测健康状态和清单中的运行行为。上游更新提示只作参考。

## 持续维护的定制清单

每次新增定制时在同一批提交登记主要文件、预期行为和验证方法。以下项目是核对起点，保留范围涵盖全部自有改动。

| 定制 | 位置 | 回归方法 |
| --- | --- | --- |
| 更新与回滚规则 | AGENTS.md、docs/overview/fork-updates.md | 核对仓库、基线、更新分支、全量差异、回归和部署边界。确认指南仍被 Git 跟踪。 |
| 子路由回归检查 | tests/test_captcha_and_admin_bootstrap_security.py | 兼容 FastAPI 延迟加载子路由，结合实际路由和 OpenAPI 路径核对原有断言，保留对非文档路由的检查。 |
| 图片上传测试隔离 | tests/test_publish_manage_and_external_scopes.py | 每个临时工作目录单独准备上传目录。单独执行和全量回归都应通过，生产上传目录保持不变。 |
| 只读检查上游正式版 | auto_updater.py、reply_server.py、static/js/app.js、tests/test_advisory_security_fixes.py | 生产设置 `UPDATE_CHECK_UPSTREAM=GuDong2003/xianyu-auto-reply-fix`。检查同版、更高版、网络失败和无发布记录。检查时不写入版本目录，不把自有定制识别为待覆盖文件，禁止页面直接安装或重启。 |
| SMTP 配置保存与重新登录 | static/js/app.js、reply_server.py、db_manager.py、tests/test_settings_logs_cookie_security.py | 仅管理员可一次保存七项配置，失败回滚。登录失效后在新标签页登录，回原表单手动重试。用临时数据库、Chromium 和模拟 SMTP 检查授权码不回显、留空保留、465 SSL 和中文发件人地址。保留旧单项接口。 |
| 用户组、个人权限与注册默认组 | utils/access_control.py、db_manager.py、reply_server.py、XianyuAutoAsync.py、auto_*_task.py、utils/notification_dispatcher.py、static/index.html、static/js/app.js、static/js/user-permissions.js、tests/test_user_permissions.py | 验证默认组注册、既有用户迁移、组增删改、换组与个人例外、管理权限隔离、旧会话与外部授权、自动任务及浏览器。新增路由或后台任务时同步核对权限映射。 |
| 用户组下拉框布局 | static/css/admin.css、tests/test_user_permissions.py | 加载实际合并样式，检查注册默认组、用户组筛选及权限弹窗的箭头留白。窄屏长组名不超出容器。 |
| 注册验证码收件提醒 | static/register.html | 在桌面和手机上模拟发送注册验证码，确认输入框下方的垃圾邮件箱提示在发送前、倒计时中和允许重发后都可见。 |
| AI 会话记忆与多轮测试 | utils/ai_memory.py、chat_event_hub.py、ai_reply_engine.py、XianyuAutoAsync.py、db_manager.py、reply_server.py、utils/access_control.py、static/index.html、static/js/ai-memory.js、static/js/app.js、tests/test_ai_memory.py、tests/test_ai_reply_engine.py、tests/test_user_permissions.py | 用临时数据库与模拟模型验证连发、乱序与平台重发、自动回复回推、人工和规则回复、截断与摘要、商品隔离、清除、权限、过期请求、发送失败和补查降级。浏览器检查配置保存、连续测试、上下文预览。弹窗动画结束后方可清除，确认后立即移除旧文字，重开不显示旧记忆。 |

### AI 对话记忆升级与回滚

- 每个闲鱼账号在「账号管理 → AI → 对话记忆」独立设置。默认保留近期 40 条文本，总计约 12000 字符，长消息截短。更早的内容按说话人和主题提取近期原句，不额外调用模型。合并同一轮连续提问，保留末句原有的规则匹配优先级。自定义等待秒数作用于该账号启用 AI 时的自动回复等待阶段。按平台消息 ID 过滤重复推送，自动回复发出后 10 秒内按账号、会话、发送者和文本匹配一次回推，避免误触人工暂停。
- 仅使用本账号当前会话的聊天记录，默认按商品分开。启用后人工、规则与已发送 AI 消息中的文本可能发送给账号配置的模型。常见联系方式和凭据按规则遮盖，无法保证识别全部隐私。模型请求按时间和条数限制保留在内存中，只预览对话部分，不展示密钥和系统提示词。预览和清除需要账号归属、AI 和在线客服权限。清除仅设置会话边界，不删除聊天原文，已清除会话不再向前补查。
- 本地不足时可选择补查一页更早的闲鱼文本，默认关闭。只接受时间、商品和参与者可核实的消息。补查受在线客服权限、人工与规则回复开关限制，3 秒超时回退。测试弹窗仅使用本次测试传入的对话，不写入正式历史。
- 首次启动自动新增 ai_reply_settings.memory_json、chat_messages.ai_visible 和 platform_id、会话和平台消息索引、ai_memory_reset 表以及账号解绑和转移时的记忆隔离触发器。仅增加字段和表，不从旧 AI 草稿回填。发布前记录版本、备份并检查 SQLite。回滚可保留新字段和表，旧版本会忽略记忆清除边界和隔离策略，需先暂停受影响账号的 AI 回复，确认后再启用。不要覆盖新增聊天数据。


### 权限升级与回滚

- 首次启动在原 SQLite 库增加 permission_groups、user_permissions、唯一默认组索引及用户增删触发器。旧用户加入初始普通用户组并保留原有业务权限，管理员单独管理。注册默认组仅作用于新用户。仅允许删除无普通成员的非默认组。
- 每人归属一个组。个人允许或禁止优先于组，恢复继承时移除对应例外。保存后新请求、自动回复和后续任务读取当前权限，已启动的外部操作不强行中断。前台页面每 15 秒和重新可见时核对权限。已撤销权限后仍保留原业务配置。
- 回滚时保留新增表和触发器并检查数据库完整性。旧版本不执行组和个人限制，已有受限用户时先暂停对外业务访问，复核权限后恢复。不要用旧备份覆盖新增数据。

## 验证与回滚

使用独立的可写源码副本，安装项目要求的 Python、Node.js 和 Playwright Chromium。在无生产配置的临时工作目录中运行 `python tests/run_isolated.py` 和 `python -m pip check`。记录失败、跳过及未覆盖项，验证登录页面、验证码显示、健康接口、注册策略和数据持久化。使用模拟依赖，避免向真实买家发送消息或触发订单。

对照新旧 global_config.yml 合并服务器配置，保留本地监听和密钥。备份 SQLite、加密密钥、上传、浏览器状态、应用配置、运行依赖清单和服务定义。回滚前保留当前数据。数据库兼容时恢复上一个已验证版本及其运行环境，若迁移不兼容，先在隔离目录验证配套备份，评估增量数据后恢复。每次切换后复测服务和数据完整性。
