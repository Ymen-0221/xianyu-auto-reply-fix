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

## 验证与回滚

使用独立的可写源码副本，安装项目要求的 Python、Node.js 和 Playwright Chromium。在无生产配置的临时工作目录中运行 `python tests/run_isolated.py` 和 `python -m pip check`。记录失败、跳过及未覆盖项，验证登录页面、验证码显示、健康接口、注册策略和数据持久化。使用模拟依赖，避免向真实买家发送消息或触发订单。

对照新旧 global_config.yml 合并服务器配置，保留本地监听和密钥。备份 SQLite、加密密钥、上传、浏览器状态、应用配置、运行依赖清单和服务定义。回滚前保留当前数据。数据库兼容时恢复上一个已验证版本及其运行环境，若迁移不兼容，先在隔离目录验证配套备份，评估增量数据后恢复。每次切换后复测服务和数据完整性。
