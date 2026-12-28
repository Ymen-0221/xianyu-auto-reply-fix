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
| 关于仅对超级管理员显示 | reply_server.py、templates/about.html、static/index.html、static/js/{app,user-permissions}.js、tests/test_user_permissions.py | 内置 admin 身份通过校验后才显示侧边栏、菜单管理和仪表盘赞助入口，按需读取页面。验证匿名、普通用户、后设管理员均无法获取内容，旧菜单排序和重置不能恢复入口。核对超级管理员仍可查看原始内容。 |
| 用户组下拉框布局 | static/css/admin.css、tests/test_user_permissions.py | 加载实际合并样式，检查注册默认组、用户组筛选及权限弹窗的箭头留白。窄屏长组名不超出容器。 |
| 注册验证码收件提醒 | static/register.html | 在桌面和手机上模拟发送注册验证码，确认输入框下方的垃圾邮件箱提示在发送前、倒计时中和允许重发后都可见。 |
| AI 会话记忆与多轮测试 | utils/ai_memory.py、chat_event_hub.py、ai_reply_engine.py、XianyuAutoAsync.py、db_manager.py、reply_server.py、utils/access_control.py、static/index.html、static/js/ai-memory.js、static/js/app.js、tests/test_ai_memory.py、tests/test_ai_reply_engine.py、tests/test_user_permissions.py | 用临时数据库与模拟模型验证连发、乱序与平台重发、自动回复回推、人工和规则回复、截断与摘要、商品隔离、清除、权限、过期请求、发送失败和补查降级。浏览器检查配置保存、连续测试、上下文预览。弹窗动画结束后方可清除，确认后立即移除旧文字，重开不显示旧记忆。 |
| 按商品和 SKU 严格发货 | utils/sku_delivery.py、utils/relist_store.py、utils/access_control.py、db_manager.py、XianyuAutoAsync.py、reply_server.py、static/index.html、static/js/app.js、static/js/sku-delivery.js、tests/test_sku_delivery.py、tests/test_auto_relist.py、tests/test_external_delivery_control.py、tests/test_product_publish_reliability.py | 在隔离库验证账号和商品隔离、订单详情冲突、单规格和双规格、延时修改、模拟无副作用、卡密预占和确认、预警去重、权限、同步和发布、续售、备份恢复。用模拟 WebSocket 验证月卡和年卡分别消费，未知规格无法发货。用 Chromium 检查桌面与手机配置界面，视口切换时等按钮过渡结束后再核对齐平。 |
| 同商品经验、试玩选答和人工跟进 | utils/ai_product.py、utils/relist_store.py、utils/access_control.py、ai_reply_engine.py、XianyuAutoAsync.py、db_manager.py、reply_server.py、static/index.html、static/js/{ai-product,ai-memory,app}.js、tests/test_ai_product.py、tests/test_ai_memory.py、tests/test_auto_relist.py | 隔离库验证不同账号和商品、权限、历史重置、人工草稿审核、主题阈值、补发与取消、发送失败、配置变更、备份和续售。Chromium 模拟核对手机与桌面保存、待办跳转和草稿隔离。 |
| AI 按 SKU 报价与试算 | utils/ai_pricing.py、utils/ai_product.py、utils/ai_item_context.py、utils/sku_delivery.py、XianyuAutoAsync.py、ai_reply_engine.py、db_manager.py、reply_server.py、static/index.html、static/js/ai-product.js、tests/test_ai_item_context.py、tests/test_ai_memory.py、tests/test_ai_product.py | 验证展示价隔离、元分转换、组合与简称、反问纠错、同会话追问、缺价、错误历史、过期拦截、权限、备份和浏览器试算。核对现有 SKU 发货规则不受影响。 |
| 上游新接口与后台发布对账的权限适配 | utils/access_control.py、reply_server.py、publish_reconcile_task.py、static/index.html、tests/test_user_permissions.py、tests/test_publish_reconcile.py、tests/test_verification_screenshot_freshness.py | 外部授权同时检查有效功能权限与 Token 范围。检查账号摘要与后台选择器、图片与文本客服权限、卡券联动建规则、撤权及账号移交后的对账、超时确认后的 SKU 独立报价。验证截图测试在独立库建用户，保留实际授权流程。 |
| 新版外部授权的测试适配 | tests/test_delivery_rule_item_binding.py、tests/test_item_sync_jobs.py、tests/test_external_delivery_control.py | 用临时会话验证发货规则增改，模拟商品任务时断言 products:read。后台专属接口和匿名请求返回 401，共用接口对缺少对应读取范围的订单授权返回 403。 |
| 订单收货信息 | utils/order_recipient.py、utils/order_shipping.py、utils/order_detail_fetcher.py、utils/order_history_sync.py、XianyuAutoAsync.py、db_manager.py、reply_server.py、static/index.html、static/js/{order-shipping,app}.js、tests/test_order_shipping.py、tests/test_api_card_manual_delivery.py | 核对发货前改址、失败重试、并发刷新、首件锁定、补确认、旧库升级与发货后状态回退。模拟卖家详情、历史列表、实时订单和刷新。核对错单与冲突、规格隔离、密文、权限、快照、补录、备份恢复。用 Chromium 在桌面和窄屏验证掩码、查看、编辑、刷新和清除。 |
| 账密登录进度与取消 | reply_server.py、utils/xianyu_slider_stealth.py、static/index.html、static/js/app.js、tests/test_password_login_feedback.py | 在隔离库与模拟 Chromium 页面核对桌面、窄屏、等待阶段、手动验证倒计时、取消后主动切换扫码、登录过期、网络中断、旧响应、保存与取消互斥、失败原因脱敏和弹窗。只显示既有人工验证等待时间，平台验证要求不变，不自动重交账密。无配置与数据库变更。 |
| 确认收货后发券 | utils/{receipt_delivery,external_delivery,sku_delivery,order_detail_fetcher}.py、XianyuAutoAsync.py、db_manager.py、order_status_handler.py、order_event_hub.py、reply_server.py、static/index.html、static/js/{app,sku-delivery}.js、tests/test_{receipt_delivery,sku_delivery,structured_order_status_hotfix}.py | 隔离库模拟普通、简化、补偿发货与多件付款，覆盖无需物流、订单归属、真实解析器、缓存与冲突、退款、撤销、规则修改、库存预留、接口调用、重启、超时和并发去重。用离线 Chromium 验证新增、编辑、SKU 模拟与保存、移动端以及手动发货拦截。 |
| 外部订单计数和异步聊天流 | utils/access_control.py、reply_server.py、tests/test_user_permissions.py、tests/test_order_list.py | 仅统计需订单与外部权限及 orders:read，无需授予发货。聊天流按渠道复核在线客服、外部授权、账号归属及 messages:stream，验证撤权、移交、吊销、队列积压和聊天字段隔离。核对补录排序与发券状态同屏。 |
| 网关探测测试适配 | tests/test_publish_queue_and_retry.py | 上游 d00bd1f 将 IPv6 探测改为线程池内同步调用。模拟同步探测函数，检查强制 IPv4、全部失败降级、首次成功保留双栈，完成后清空探测缓存。 |
| 上游 SKU 规则与权限适配 | utils/{access_control,receipt_delivery,relist_store}.py、tests/test_{user_permissions,receipt_delivery,delivery_rule_spec_binding}.py、tests/run_isolated.py | 验证模型发现需要 AI 权限，规格缓存与刷新同时要求商品和发货权限。普通规则可多选规格，收货后发券前重新校验商品和规格，规则不匹配暂停，恢复后仅发一次。严格 SKU 不回退。隔离测试采用随机临时管理员口令，初始化专测自行覆盖。 |

### 2026-12-28 同步上游主分支

从自有 da39194 合入上游 c537c25，发布前复核并追加上游 677f785 与 e19f615，共同基点 2f85e7c。纳入 v2.2.2 和其后的安全修复。保留只读检查、权限隔离、内置管理员专属关于入口、登录进度、AI 记忆与报价、发货前收货信息和发券队列等全部定制。

- 普通发货规则通过商品配置规格。启动时幂等新增 `delivery_rules.spec_rules_json` 和 `item_info.sku_specs_json`，旧卡券规格迁入普通规则，显式清空的配置不重复迁移。严格 SKU 绑定优先，续售时分别继承绑定。等待、提醒买家确认收货的状态不能作为发券证据。详情页保留原始状态文字。用 test_structured_order_status_hotfix.py 核对选区、通用文本、页面全文中的待收货提示，即使同时出现下一步交易成功也只认已发货。
- 发货日志按用户关联无关键词规则和卡券。商品详情缺少规格时，utils/ai_item_context.py、utils/ai_pricing.py 共用新规格缓存，保留原报价优先级，排除历史订单来源，缓存变更使旧回复失效。使用 test_ai_product.py、test_ai_item_context.py 和 test_receipt_delivery.py 验证错误价格纠正、手工覆盖、用户隔离及日志关联。
- 新增站点名称、图标与主题，品牌图片存放在 `data/branding/`，与数据一起备份。既有管理员密码不重置。无运行依赖和监听配置变更。
- 发布前停服备份并验证数据库、配置、上传与浏览器状态。回退前保留最新状态，暂停相关自动发货，核对新增规格、旧卡券对应关系和待发券订单。旧版无法读取规则上的新规格，须先隔离验证等效映射再恢复发货，禁止覆盖增量数据。

### 2026-12-24 同步上游主分支

从自有 4634d51 合入上游 2f85e7c，双方基点 778fbe9。同步 v2.2.1 及后续三个提交，包括网关建连重试、IPv6 不可用时回退 IPv4、订单排序与会话兜底。检查更新仍跟踪上游正式版。

- 保留消息换行、店铺广播分流、自动消息去重和 AI 入库关联。保留订单详情关闭超时、发货前收货信息快照、确认收货证据与发券进度。保留原自动发货及收货后发券两种规则。
- 新外部订单统计只读，原有发货相关接口权限不变。聊天流在转发前及心跳时重新检查有效权限，外部仅发送聊天展示字段。测试使用临时库和模拟事件，不接触线上账号。
- 运行依赖、表结构和部署配置不变。切换前停服备份并核验数据库。回退时保存最新状态，暂停使用新增授权范围的集成后切回上一个已验证版本，保留增量数据。

### 确认收货后发券升级与回滚

- 在「自动发货 → 发货规则 → 添加规则或编辑 → 触发模式」选择「确认收货后发券」。严格匹配商品在「配置 SKU 发货」逐项设置「触发方式」。已有规则和默认付款触发行为保持不变。上线不迁移历史订单，不主动开启新模式。仅用于平台允许且买家已事先了解交付时间的商品，账号须在线并开启自动确认发货，用户须有发货权限。
- 核实卖家端订单已付款待发货、商品、买家、权限、绑定与库存后，只调用无需物流发货，保留发货前收货记录。该阶段发货流程不向买家发送文字、图片或卡券，不调用卡券服务商。批量库存按剩余件数预留，开启多数量发货时按订单数量处理。需要询问充值账号的亦凡卡券不支持。手动、外部授权和变更规则均不能绕过队列。
- 在线账号每轮检查最多 4 个到期任务，轮间等待 8 秒。收到交易完成状态后提前核实，漏通知先约 5 分钟、再约每 15 分钟补查。只采信强制刷新的对应订单详情接口成功返回的当前状态组件，忽略缓存、提醒、时间线、聊天和按钮。平台自动确认后返回相同完成状态时也会发券。卡券延时从核实交易完成起算，发送前再次核对。已有发货逻辑逐件消费及计数，无需重复标记发货。
- 退款或售后中暂停，交易关闭停止。订单管理、详情及发货日志可核对进度。原规则、卡券或权限不可用时先检查配置并恢复原绑定。若发券中断、发送结果不明或多次无法确认标记结果，人工对照平台订单、聊天、发货日志和服务商记录核查，避免盲目重发。未发券前勿删除订单或移交账号。
- 启动时幂等新增 receipt_deliveries 表、receipt_due 和 receipt_stock 索引、状态唤醒及订单删除、账号删除和转移清理触发器。队列按订单保存用户、账号、商品、买家、规则和卡券 ID、规格、件数、延时、进度与核实时间，不存卡密。普通 JSON 配置备份不含队列。迁移须使用完整数据库与配套密钥、上传及浏览器状态。无新增依赖或环境变量。
- 旧版本可能将未知的 after_receipt 当成即时发货或无法读取 SKU 配置。回滚前暂停对应账号与订单入口，备份最新状态，逐单核对并妥善处理未完成任务及预留库存，停用涉及的新规则并清理普通和 SKU 配置中的新触发值。隔离验证后才能切回旧版本。保留新订单增量，禁止用旧快照直接覆盖或在旧版自动补发。

### 订单收货信息升级与回滚

- 入口为「订单管理 → 订单详情 → 收货信息」。卖家订单详情或近期订单巡检返回可识别的收货信息时，按用户、账号和订单保存。仅有账号归属且具备订单权限的后台用户可读写。默认隐藏姓名和地址，联系电话至多显示末四位。外部授权、订单列表、事件、AI 和常规 JSON 备份均不传递该记录。
- 只接受可核对订单号的卖家详情和明确的收货字段。常规同步保留订单缓存。首次发送前的补取规则见下文。旧订单或缓存命中时可在运行中的账号点「刷新订单」，或在「历史同步」勾选「同步订单详情」。关闭勾选后历史任务只写基础字段。普通刷新不会调用补偿发货接口。
- 保留首次及最新有效的平台记录，内容未变化时不重复写入。时间为本系统获取时间，首次获取可能晚于下单。原有完整字段不会被同一内容的掩码版本简单覆盖。平台可能已改址、仅返回掩码或未提供地址，不推断缺失内容。手动补录独立保存，不回写平台。可以单独删除补录或清除本订单记录，后续同步可能重新获取。删除订单、解绑或移交账号会清理对应记录。
- 「发货前收货信息」独立保留平台明确返回待发货或待付款时的最后一份可识别信息。只读缓存、未知状态、手动补录和发货后补取都不作为发货前证明。首次发货成功后锁定，界面显示获取时间。平台仅返回掩码时无法复原。没有可核实的旧记录不推断原址。主动清除全部记录后，已锁定的发货前信息无法通过同步恢复。
- 自动、批量、手动、外部授权、补偿及亦凡确认发货在首批消息发出前检查。复用同一账号、用户和订单在 10 秒内新读取的待发货详情，否则尝试强刷一次，只更新收货记录，不改订单规格、金额和确认状态。设 12 秒等待超时，失败保留上次有效记录并继续原流程。发送过程中阻止并发改写，发送失败可重试。发出首份、部分发货或待补确认后不再改写。若在其他客户端发货，只能保留本站在发货前已实际获取的内容。
- 升级新增 orders.shipping_closed 标志和四个订单状态、发货进度触发器。已有发货、完成及发货进度的订单只标记为已锁定，不从旧数据伪造快照。回滚至 93b06e7 可保留新增标志、触发器和密文中的 pre_ship 记录。该旧版不显示发货前记录，清除全部收货信息会连同它一起删除。
- 无新增依赖。启动时创建 order_shipping 表、账号索引和清理触发器。使用原有 Fernet 密钥加密保存收货内容和归属，解密失败不得覆盖。个人或全站 JSON 导入仅保留原库相同归属的记录。发布前备份数据库、原密钥、配置、附件及浏览器状态。回滚时先另存最新状态，切回原版本，保留新表、触发器和原密钥。旧版本不显示收货信息，不覆盖新增订单或替换整个数据库。

### 2026-12-21 同步上游主分支

本次从自有 e487752 与上游的共同基点 dcc3600 核对，合入上游 778fbe9（v2.2.0 后第 9 个提交）。新增商品查重、发布中断对账、外部授权范围、图片发送、验证截图状态提示及按完成时间筛选小红花。正式版更新检查沿用原策略。

- 两侧重叠文件为 db_manager.py、reply_server.py、static/index.html、static/js/app.js 与 tests/test_publish_manage_and_external_scopes.py。保留表内已有定制与全部历史改动。上游对账只确认发布结果，不自动重发。重启对账在同步前和回填前核对发布权限、账号启用状态与归属，提交超时补查前复核发布授权。
- 外部账号摘要和系统公开设置需账号管理权限，客服图文需在线客服权限。创建卡券时联动生成规则另需发货权限。保留后台共用账号选择器及 SMTP 隔离。
- 本次没有新增表列、依赖或部署配置。回滚前另存状态，切回上次已验证版本。旧版本不支持本次新增接口及授权范围，回退前暂停使用新增范围的外部集成。保留最新业务数据，不恢复旧库覆盖增量。

### AI 规格报价升级与回滚

- 在「商品管理 → 商品经验 → SKU 报价」查看同步规格，填写公开元价和可选简称，最多 100 条手填配置。手填价优先，清空后回到同步价。手填配置不会跟随平台改价，调价、改名或续售后需核对。仅供 AI 选答，不修改平台商品或发货绑定。试算使用当前表单和该商品的同步数据，单轮、无模型、无保存、无消息发送。指定商品、关键词和默认回复的优先级保持不变。
- 平台结构化 priceInCent 按分转换，发布配置 price 按元读取。仅按同账号同商品的具体规格匹配。来源数值不明、同一组合价格冲突或缺价时不拿展示价兜底。旧缓存只有规格名，可重新同步或手动补全。历史订单的实付金额不参与报价。进入 AI 后，询价、报价反问和可识别的追问按规格表直接回复，模型和旧公开问答里的金额另做检查。短语匹配有局限，复杂问法应试算并复核。
- 无新依赖。启动增量增加 sku_catalog.prices 列，存储与规格顺序对应的价格列表。商品经验的 prices 字段跟随既有备份、账号清理与续售策略。回滚先暂停相关 AI，备份最新状态并另存手填价格。旧版商品经验禁止未知字段，切回前在隔离副本验证移除 ai_product_knowledge.config 的 prices 字段并保留其余内容，确认后应用到需回退的配置。可保留新增表列。不要用旧库覆盖新消息和订单。

### 同商品经验与试玩跟进升级及回滚

- 「商品管理 → 商品经验」和在线客服当前商品均可进入，需要商品与 AI 权限。按用户、闲鱼账号和商品 ID 保存一个固定公开 HTTPS 试玩地址和最多 30 组公开问答。商品专属说明中单独一行标明“试玩链接”的唯一地址可作为候选，核对并保存后生效。相同问题忽略常见标点和空白后直接选答，其余问题将已确认的问答供模型参考。地址不从其他买家私聊提取。续售只继承已确认配置，保留目标已有配置。
- 对话记忆、要点提取和在线客服权限均开启时，在本机统计该商品最近 500 条可见咨询中的固定主题。至少两个其他会话出现的主题才进入本次模型输入，最多 5 项，不共享买家原文。开启人工记忆后，从同账号最近 3000 条可用记录的相邻买家提问与人工答复中筛选问答草稿，按出现次数推荐。自动过滤有局限，核对隐私、语境和价格后再公开。关闭摘要或清除会话不会删除已单独保存的公开问答，需在商品经验中移除。
- 保留指定商品、关键词和默认回复的优先级。进入 AI 流程后，明确索取试玩时优先直接发已配置的地址。没有地址且没有匹配的公开问答时明确说明缺少链接。模型提示和回复检查限制无执行能力的承诺及编造的试玩地址。直接选答同样执行暂停、过滤和过期校验。在线客服的 AI 上下文显示选答来源和主题，测试窗口不读取实际商品经验。
- 「商品管理 → 试玩待跟进」另需在线客服权限和对话记忆。按账号近 3000 条记录中已发出的缺链接说明及历史试玩承诺推断，每次最多 100 条。对同商品同会话的多次请求合并，识别取消、实际发链或手动标记完成。历史记录截断、商品缺失、关闭人工或规则记忆可能导致遗漏或误判。配置链接后不主动联系历史买家，点“去补发”核对会话和商品后手动发送。
- 无新依赖。启动时增量创建 ai_product_knowledge、ai_product_reviewed、索引 idx_ai_product_recent 和 idx_ai_product_account、账号删除和转移清理触发器 ai_product_delete 与 ai_product_transfer。系统备份包含两表，个人备份禁止导入这两表，恢复时保留本库同用户同账号已有设置。回滚前暂停受影响账号 AI、另存当前状态。旧版忽略新表，不再执行即时发链和承诺检查。保留表和新增聊天，确认后再启用。

### SKU 发货升级与回滚

- 入口为「自动发货 → 配置 SKU 发货」和商品列表的「SKU 发货」。需要商品、卡券和自动发货权限。新功能按商品启用，默认保持原发货流程。限制在当前用户和闲鱼账号，按商品 ID 与一组或两组完整的规格名称、值精确匹配。去掉首尾空白，区分大小写，双规格顺序可交换。订单接口无法稳定提供数字 SKU ID，改规格名、值或商品 ID 后请核对映射。
- 商品列表与详情同步、成功发布时缓存可确认的结构化规格，打开配置时合并商品资料和有权限读取的发布素材、历史订单。规格可能缺漏或过期，需人工核对，支持手动补录。只保存选过卡券的行，批量保存校验配置版本。开启时自动打开商品多规格。关闭时保留绑定和商品多规格开关，恢复原发货规则。
- 严格匹配优先于商品 ID 和关键词普通规则。规格缺失、未命中、冲突、卡券失效或库存不足时停止领卡。沿用原触发模式、订单保护、预占与确认流程。可在保存前模拟付款或自定义订单，仅检查匹配、触发来源和可用库存，不调用发卡接口、发送消息、扣卡或写订单。续售前检查全部绑定卡券，新商品继承绑定和预警线，不创建普通兜底规则。遇到已有冲突配置，保留目标并等待人工核对。
- 在售商品的批量数据库存每分钟检查，默认余量不高于 3 份提醒，设为 0 时用尽提醒。相同卡券共享库存。补足后再次跌破预警线或低库存降到 0 时再次提醒。后台显示库存问题和近期拦截，拦截记录保留 7 天。启用账号通知渠道且具备通知权限时可推送，发送失败延迟重试。账号转移和删除清除相应配置、缓存和提醒。
- 无新增依赖。启动时增量建立 sku_delivery、sku_catalog、sku_alerts、idx_sku_delivery_item 和 sku_cookie_delete、sku_cookie_transfer。服务器状态快照及系统级备份包含新表。个人备份不导出卡券和 SKU 绑定，不接受导入绑定。恢复个人备份时保留服务器内同用户同账号现有配置。切回旧版前先暂停受影响账号的自动发货、外部触发和续售，旧版会忽略严格映射并可能命中普通规则。保留新增表和最新订单库存，不直接回灌旧数据。

### AI 对话记忆升级与回滚

- 每个闲鱼账号在「账号管理 → AI → 对话记忆」独立设置。默认保留近期 40 条文本，总计约 12000 字符，长消息截短。更早的内容按说话人和主题提取近期原句，不额外调用模型。合并同一轮连续提问，保留末句原有的规则匹配优先级。自定义等待秒数作用于该账号启用 AI 时的自动回复等待阶段。按平台消息 ID 过滤重复推送，自动回复发出后 10 秒内按账号、会话、发送者和文本匹配一次回推，避免误触人工暂停。
- 原文历史仅使用本账号当前会话，默认按商品分开。商品经验的额外归纳和公开问答见上节。启用后人工、规则与已发送 AI 消息中的文本可能发送给账号配置的模型。常见联系方式和凭据按规则遮盖，无法保证识别全部隐私。模型请求按时间和条数限制保留在内存中，只预览对话部分，不展示密钥和系统提示词。预览和清除需要账号归属、AI 和在线客服权限。清除仅设置会话边界，不删除聊天原文，已清除会话不再向前补查。
- 本地不足时可选择补查一页更早的闲鱼文本，默认关闭。只接受时间、商品和参与者可核实的消息。补查受在线客服权限、人工与规则回复开关限制，3 秒超时回退。测试弹窗仅使用本次测试传入的对话，不写入正式历史。
- 首次启动自动新增 ai_reply_settings.memory_json、chat_messages.ai_visible 和 platform_id、会话和平台消息索引、ai_memory_reset 表以及账号解绑和转移时的记忆隔离触发器。仅增加字段和表，不从旧 AI 草稿回填。发布前记录版本、备份并检查 SQLite。回滚可保留新字段和表，旧版本会忽略记忆清除边界和隔离策略，需先暂停受影响账号的 AI 回复，确认后再启用。不要覆盖新增聊天数据。


### 权限升级与回滚

- 首次启动在原 SQLite 库增加 permission_groups、user_permissions、唯一默认组索引及用户增删触发器。旧用户加入初始普通用户组并保留原有业务权限，管理员单独管理。注册默认组仅作用于新用户。仅允许删除无普通成员的非默认组。
- 每人归属一个组。个人允许或禁止优先于组，恢复继承时移除对应例外。保存后新请求、自动回复和后续任务读取当前权限，已启动的外部操作不强行中断。前台页面每 15 秒和重新可见时核对权限。已撤销权限后仍保留原业务配置。
- 回滚时保留新增表和触发器并检查数据库完整性。旧版本不执行组和个人限制，已有受限用户时先暂停对外业务访问，复核权限后恢复。不要用旧备份覆盖新增数据。

## 验证与回滚

使用独立的可写源码副本，安装项目要求的 Python、Node.js 和 Playwright Chromium。在无生产配置的临时工作目录中运行 `python tests/run_isolated.py` 和 `python -m pip check`。记录失败、跳过及未覆盖项，验证登录页面、验证码显示、健康接口、注册策略和数据持久化。使用模拟依赖，避免向真实买家发送消息或触发订单。

对照新旧 global_config.yml 合并服务器配置，保留本地监听和密钥。备份 SQLite、加密密钥、上传、浏览器状态、应用配置、运行依赖清单和服务定义。回滚前保留当前数据。数据库兼容时恢复上一个已验证版本及其运行环境，若迁移不兼容，先在隔离目录验证配套备份，评估增量数据后恢复。每次切换后复测服务和数据完整性。
