# 更新日志

本项目遵循[语义化版本](https://semver.org/lang/zh-CN/)。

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
