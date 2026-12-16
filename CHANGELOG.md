# 更新日志

本项目遵循[语义化版本](https://semver.org/lang/zh-CN/)。

## [2.2.3] - 2026-12-16

### 修复与改进

- 修复快捷指令与 `-随机表情` 传入的参数文本开头命中其他表情关键词（如单字关键词 `猪`）时，在 `build_meme_payload` 中被二次剥离导致丢字或正文变空的问题：统一由触发分发阶段剥离触发词，不再对纯参数正文重复匹配全局关键词表。
- 优化快捷指令分发逻辑：优先全局 `fullmatch`，其次匹配最长前缀，并先做正则匹配再查询禁用状态以减少无效数据库查询。

## [2.2.2] - 2026-12-15

### 修复与改进

- 移除 QQ 官方多图发送中写死的 4 张自动打包阈值，完全遵循用户配置项 `multi_image_options.send_as_zip_enabled` 与 `zip_threshold`。
- 修复不支持合并转发的平台回退为逐条发送时，QQ 官方频道分支未通过 `_build_image_component` 构造本地图片路径的问题。

## [2.2.1] - 2026-12-15

修复第三方 Rust 动态库跨 `rustc` 版本加载引发段错误崩溃的问题，并将本地模式数据目录默认切换至 AstrBot 插件数据目录。

### 修复与改进

- **Rust ABI 自动匹配与防段错误保护**：在不提前触发 `LazyLock` 的前提下自动探测本地 `meme-generator` 本体二进制的 `rustc` 版本（如 PyPI `0.2.3` 为 `1.93.1`），默认 `external_packs.preferred_rust_tag` 改为 `auto`（并兼容旧配置的 `stable` 自动纠偏），优先下载精确匹配版本产物；新增 `external_packs.verify_rustc_abi`（默认 `true`），下载时及启动加载前自动校验 `.so`/`.dylib` 的 `rustc` 版本，拦截并隔离不兼容产物至 `$MEME_HOME/libraries_incompatible/`。
- **本地模式默认数据目录改为 `plugin_data`**：`local` 模式下 `$MEME_HOME` 默认存入 `data/plugin_data/astrbot_plugin_mememaker_api/meme_home/`（优先级：`local_settings.meme_home` > 系统环境变量 `MEME_HOME` > `plugin_data/meme_home`），便于 Docker 持久化与卸载清理；`api` 模式默认保持 `~/.meme_generator`。
- `-表情库列表` 新增显示本地本体与各扩展库的 `rustc` 版本信息。

## [2.2.0] - 2026-12-14

参考 [Zhalstar/astrbot_plugin_memelite](https://github.com/Zhalstar/astrbot_plugin_memelite)，新增**本地内置本体一键自动安装**（默认开箱即用，同时完整保留远程 API 模式）以及**第三方表情包仓库全自动下载、配置与启动更新检测**。

### 新增

- **本地内置 Rust 本体（`local_client.py`）**：
  - `requirements.txt` 加入 `meme-generator~=0.2.0`（Rust PyO3 预编译轮子，无 Pillow 冲突），插件安装/重载时由 AstrBot 自动安装，无需用户再手动部署 Docker 或独立 `meme-generator-server`。
  - 新增 `backend_mode` 配置项（`local` 默认 / `api` 远程），`LocalMemeClient` 完整实现表情制作、预览、列表图、统计图、搜索与全部 13 种图片/GIF 工具，所有 Rust 计算与内置素材补全（`check_resources`）均在 `asyncio.to_thread` 中异步执行。
- **第三方表情包库自动托管（`external_packs.py`）**：
  - 支持在 WebUI 配置 `external_packs.repos` 或发送 `-添加表情库 <仓库地址>` 自动写入插件配置并持久化。
  - 自动检测当前宿主机操作系统与架构（Linux / Windows / macOS / Android，`x86_64` / `aarch64`），从 GitHub Release（含无 Token API 限流时的 Web 页面降级解析）或 GitHub Actions（支持 `github_token` 与 `nightly.link` 备选）自动下载对应 `.so` / `.dll` / `.dylib` 动态库至 `$MEME_HOME/libraries/`，并提取仓库 `resources/` 下的图片与字体至 `$MEME_HOME/resources/`（防 Zip Slip 校验）。
  - 自动增量更新 `$MEME_HOME/config.toml` 开启 `[meme] load_external_memes = true`（保留原配置注释与其他段，`tomllib` 校验后原子落盘）。
  - **启动时自动检测更新**：在 `meme_generator` 首次初始化 `LazyLock` **之前**完成第三方库版本比对、下载更新与 `config.toml` 配置，首次安装与启动更新当次即刻生效；Windows 运行时 DLL 占用场景自动暂存 `.pending` 并在下次启动加载前落位。
  - 新增超管管理指令：`-表情库列表`（别名 `-扩展表情列表`）、`-添加表情库`、`-更新表情库`、`-删除表情库`，权限由 `perms.handle_pack_manager` 控制。
  - 新增可选配置 `external_packs.github_proxy`、`external_packs.github_token`（`secret: true`）、`external_packs.preferred_rust_tag` 与 `local_settings.meme_home`。

## [2.1.0] - 2026-12-14

全面适配 AstrBot 最新版（v4.30.0 ～ v4.30.4），并正式兼容 QQ 官方机器人（`qq_official` 与 `qq_official_webhook`）。向下保持兼容 AstrBot `>=4.16`。

### 新增

- **QQ 官方机器人全面兼容（`qq_official` / `qq_official_webhook`）**：
  - `metadata.yaml` 的 `support_platforms` 正式新增 `qq_official`、`qq_official_webhook`。
  - **被动回复发送**：后台表情制作与交互式补参统一改用 `event.send()`，并在交互过程中始终跟踪用户最新一条消息事件刷新 `msg_id`，不再走 `context.send_message()` 消耗每月主动推送额度或在无主动消息权限时失败。
  - **QQ 官方头像获取**：按 `sender_avatar` extra → 原始消息 `author.avatar` / `mentions[].avatar` → C2C `event.get_user_info()` → 官方 OpenID 头像地址（`q.qlogo.cn/qqapp/{appid}/{openid}/640`）顺序获取，并校验返回内容确为合法图片；图片工具补图同样生效。
  - **唤醒 `@机器人` 与占位 ID 过滤**：新增 `core/utils.py` 平台辅助工具，自动忽略 QQ 官方的唤醒 `@机器人`、私聊注入的 `At(qq="qq_official")`、`At(qq="all")` 等非目标提及，并清理残留的 `<qqbot-at-user .../>` / `<@!...>` 标记。
  - **QQ 官方频道图片发送**：针对 AstrBot QQ 官方适配器频道（文字子频道 / 频道私信）仅读取 `file_image` 本地路径的机制，频道场景自动落盘临时图片并通过 `Image.fromFileSystem()` 发送，发送完成后立即清理。
  - **QQ 官方 ZIP 压缩包发送与多图策略**：支持通过框架 `Comp.File` 向 QQ 官方群聊与 C2C 私聊发送多图压缩包；超过 4 张图且启用压缩包发送时自动打包，规避单条消息最多 5 次被动回复上限；文案去除 `.zip` 避免触发 QQ 官方非白名单域名拦截。
  - **非数字 ID 支持**：`-群管理员` 管理指令支持 QQ 官方 OpenID（`member_openid` / `group_openid`）等非纯数字用户 ID 与群 ID。

### 适配（AstrBot v4.30.x）

- **过滤非用户消息事件（AstrBot ≥ 4.30.0）**：`universal_handler` 入口通过 `getattr(event, "event_kind", "message") != "message"` 排除定时任务、后台工具结果与子代理结果（`AgentWakeupEvent`），同时排除便携按钮回调（`is_button_interaction`）与视图交互回调（`get_ui_interaction`），避免误拦截系统回合或劫持交互会话。
- **`SessionFilter` 公开导出优先**：优先从 `astrbot.api.util` 导入 `SessionFilter`（AstrBot ≥ 4.30.0 新增），旧版本自动回退至 `astrbot.core.utils.session_waiter`。
- **多适配器会话隔离**：`UserInGroupSessionFilter` 与消息去重键均引入平台实例 ID，防止同时启用多个适配器（如 `aiocqhttp` + `qq_official`）时串会话。
- **搜索翻页会话隔离**：`-表情搜索` 的 `session_waiter` 绑定 `UserInGroupSessionFilter()`，群聊翻页不再被其他群成员消息打断。
- **插件重载配置刷新**：`PermissionManager` 支持重载时刷新 `superusers`、`perms` 与数据库连接引用，避免重载后残留旧配置或已关闭的 `StatsRecorder`；`terminate()` 同步清理撤回与去重缓存；`__init__` 规范调用 `super().__init__(context)`。

### 修复

- 修复 Python 3.12+ 下 `statistics.py` 向 SQLite 直接传递 `datetime` 对象触发的弃用警告，以及 `recorder.py` 使用 `isoformat()`（`T` 分隔符）与 SQLite `CURRENT_TIMESTAMP`（空格分隔符）比较可能偏差的问题。
- 修复部分指令帮助与错误提示中硬编码 `-` 前缀的问题，统一使用配置的 `command_prefix`（方便 QQ 官方用户改为 `/`）。
- 修复交互取消与重提示在 `command_prefix` 与全局 `wake_prefix`（如 `/`）相同时因 `message_str` 已剥离前缀导致取消指令失效的问题。
- 修复 `help.py` 在 `date_created` 无时区信息时触发 `TypeError` 的边界情况。

## [v2.0.0] - 2026-09-22

基于 [jmt059/astrbot_plugin_mememaker_api](https://github.com/jmt059/astrbot_plugin_mememaker_api) 二次开发的首个版本，全面适配 AstrBot 4.26+ 的入站图片本地化机制。**最低要求 AstrBot v4.16。**

### 新增

- `metadata.yaml` 补充 `display_name`、`short_desc`、`astrbot_version`（`>=4.16`）、`support_platforms`、`tags` 字段，插件市场与 WebUI 可正确展示并在框架版本不满足时拒绝加载。
- 插件 `initialize()` 生命周期钩子：数据库建表与表情列表刷新移入其中，模块导入与构造函数不再产生 IO 副作用。
- 后台任务统一登记，`terminate()` 时取消并等待全部后台任务（交互会话、撤回、表情刷新），插件禁用/重载不再残留悬挂协程。
- 权限系统支持非 OneBot 平台：通过框架 `event.get_group()` 返回的 `group_owner` / `group_admins` 判定群主与管理员；AstrBot 全局管理员（`event.is_admin()`）视同超管。
- 旧版数据目录 `data/plugin_data/meme_maker_api` 中的数据库在首次启动时自动迁移到新目录。
- 图片工具新增 `-纵向拼接` 别名（与 README 保持一致）。

### 修复

- **图片获取失败（AstrBot ≥ 4.26.0）**：框架自 4.26.0 起会把入站图片下载到本地并把 `Image.url` 改写为本地路径，插件原先直接拿 `url` 走 HTTP 下载必然失败。现统一通过框架 `Image.convert_to_base64()` 读取（兼容本地路径、`file://`、http(s)、`base64://`、`data:` 等所有形式，旧版本同样适用）。
- **后台任务读图撞上临时文件清理（AstrBot 4.26.0～4.28.0）**：框架会在事件结束时删除本地化后的临时图片，而表情制作跑在后台任务中。现在所有图片在消息管道内预先提取为字节后再派发后台任务，交互式补图同样先预取。
- 表情列表"新/热门"标签的三个阈值原先从配置顶层读取，与 `_conf_schema.json` 中的 `label_settings` 对象不一致，导致始终使用默认值；已修正为从 `label_settings` 读取。
- 智能重提示开关默认值与 schema 不一致（代码默认开、schema 默认关），统一为关闭。
- `meme_generator_base_url` 为空字符串时回退到默认地址（框架不会为空串回填默认值）。
- `_prepare_send_results` 的 zip 临时文件清理路径缺少 `os` 导入，可能在打包发送后抛出 `NameError`。
- `meme_generate_handler` 的可变默认参数会在多次调用间串扰选项，改为每次构造新字典/列表。
- 快捷指令的图片名称改为显式参数传递，不再借用事件 extra 并在结束时 `clear_extra()` 清空框架写入的附加信息。
- 后台派发表情制作后立即 `stop_event()`，私聊中的 `-关键词` 不会再额外触发默认 LLM 回复。
- 数据库连接关闭后重置初始化标志，重载插件后可正常重新建表。
- QQ 头像地址改用 HTTPS。

### 变更

- 移除已废弃的 `@register` 装饰器（v3.5.19 起框架自动识别 `Star` 子类，现版本会触发 `DeprecationWarning`），插件元数据以 `metadata.yaml` 为准。
- 多图合并转发改用框架 `Node` / `Nodes` 消息组件发送，不再手写 OneBot 原生调用；私聊也支持合并转发，Satori 平台同样可用。
- 所有框架导入改走 `astrbot.api` 稳定路径（`EventMessageType`、`session_waiter`、`SessionController` 等）；仅 `SessionFilter` 因尚未从 `astrbot.api.util` 导出而保留 core 路径。
- 数据目录改由框架按插件名自动解析（`data/plugin_data/astrbot_plugin_mememaker_api`），与 WebUI「卸载并删除数据」的清理路径一致。
- `pydantic` 解析改用 v2 API `model_validate`。
- `requirements.txt` 补充 `python-dateutil`（统计功能依赖，AstrBot 本体未直接依赖）。
- CI 的 Python 版本提升到 3.12（AstrBot 本体要求 `>=3.12`）。
- 更新 `metadata.yaml` 中的作者与仓库地址，README 同步更新。

### 移除

- 移除 `permission.py` 对 aiocqhttp 事件类型的硬依赖（`AiocqhttpMessageEvent`）与未使用的 `get_ats` 导入。
- 移除各 handler 中未使用的导入。
