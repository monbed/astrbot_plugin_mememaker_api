# AstrBot 表情包制作 & 图片工具插件 (Meme Maker API)

![Python](https://img.shields.io/badge/python-3.12+-blue.svg)
![AstrBot](https://img.shields.io/badge/AstrBot-v4.16+-green.svg)
![Version](https://img.shields.io/badge/plugin--version-2.2.3-blue)
![License](https://img.shields.io/badge/license-AGPL--3.0-orange)

这是一款为 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 设计的功能强大、高度模块化的表情包制作与图片处理插件，基于 [meme-generator-rs](https://github.com/MemeCrafters/meme-generator-rs)（Rust 版）。**默认支持本地内置本体一键自动安装（无需单独部署 Docker/服务端）**，同时完整保留远程 HTTP API 模式，并内置**第三方表情包仓库自动下载与更新管理**。

> 本插件基于 [jmt059/astrbot_plugin_mememaker_api](https://github.com/jmt059/astrbot_plugin_mememaker_api) 二次开发，由 [monbed](https://github.com/monbed) 维护。已全面兼容 AstrBot 最新版（v4.30.x）与 QQ 官方机器人（`qq_official` / `qq_official_webhook`），变更明细见 [CHANGELOG.md](CHANGELOG.md)。

## ✨ 功能特性

- **零门槛安装与双模式后端**：
  - **本地内置模式（默认，参考 [Zhalstar/astrbot_plugin_memelite](https://github.com/Zhalstar/astrbot_plugin_memelite)）**：通过 `requirements.txt` 自动安装 PyPI Rust 版 `meme-generator~=0.2.0` 轮子（无 Pillow 冲突），首次启动自动补全内置表情素材与字体，开箱即用。
  - **远程 HTTP API 模式**：保留完整 `meme-generator-rs` 独立服务对接能力，老用户或分布式部署可自由切换。

- **第三方表情包库全自动托管**：
  - **填地址即装**：在 WebUI 的 `external_packs.repos` 中填入第三方 Rust 表情库 GitHub 仓库地址（如 `https://github.com/anyliew/jj-emoji`），或直接发送 `-添加表情库 anyliew/jj-emoji`，自动识别宿主机系统/架构下载对应 `.so` / `.dll` / `.dylib` 动态库与 `resources/` 素材。
  - **自动写配置**：自动在 `$MEME_HOME/config.toml` 中开启 `[meme] load_external_memes = true`（保留原文件其他配置与注释）。
  - **启动自动检测更新**：每次插件启动时自动比对上游最新版本，有更新时自动在 Rust 本体加载前替换动态库与素材，即刻生效无需二次重启。
  - **限流与网络容错**：支持可选 `github_proxy` 加速代理与 `github_token`，无 Token 且遇到 GitHub API 限流时自动回退至 Web 解析；也支持仅在 GitHub Actions 发布动态库的仓库（如 `MemeCrafters/meme-generator-contrib-rs`）。

- **强大的表情制作**：
  - **关键词触发**：通过发送 `-关键词 + 图片/文字/@某人` 即可生成表情。
  - **快捷指令**：支持 meme-generator 定义的正则快捷指令。
  - **默认文本**：对于"为所欲为"等需要大量文字的表情，不提供文字时会自动使用经典台词(如果有)。
  - **智能交互**：当所需参数不足时，会自动进入等待模式，提示用户补充，并可通过 `-取消` 随时终止。
  - **选项参数**：支持 `-摸 @QQ -c` 这样的参数选项，对生成的图片进行微调。

- **丰富的图片工具**：
  - 内置多达 13 种图片处理工具，包括水平/竖直翻转、旋转、缩放、裁剪、灰度、反色、横向/纵向拼接，以及 GIF 分解、合成、倒放、变速。

- **完善的信息查询**：
  - **表情列表**：通过 `-表情列表` 获取图文并茂的可用表情总览（带"新"/"热门"/"已禁用"标签）。
  - **表情详情**：通过 `-表情详情 <关键词>` 查看指定表情的详细用法和预览图。
  - **表情搜索**：通过 `-表情搜索 <关键词>` 查找表情，支持交互式翻页。

- **多级权限系统**：
  - **多级权限**：集成了"超管 > 群主 > 群管理员 > 插件管理员 > 普通成员"的多级权限体系。
  - **跨平台**：OneBot（aiocqhttp）平台直接查询群成员身份；其他平台通过 AstrBot 统一的群信息接口判定群主/管理员。
  - **后台可配**：可在后台为每条管理指令单独配置所需的权限等级。
  - **手动授权**：超管可通过 `-群管理员` 指令，将插件管理权限授予普通成员，而无需给予其真正的群管理员身份。

- **良好的用户体验**：
  - **消息自动撤回**：可配置的"阅后即焚"功能，交互流程中的提示消息（如"参数不足..."）会在流程结束后自动撤回（仅 OneBot 平台）。
  - **可配置的多图发送策略**：可自定义图片数量阈值，实现"直接发送"、"合并转发"、"打包为 .zip 文件"三种发送方式。

- **详细的数据统计**：
  - 支持通过自然语言查询，如 `-我的本周表情统计`，生成统计图表。

## 📦 环境要求

| 项目 | 要求 |
| :--- | :--- |
| AstrBot | **v4.16.0 及以上**（已针对最新正式版 **v4.30.x** 完整适配并向下兼容） |
| Python | 3.12+（随 AstrBot 本体） |
| 后端本体 | **默认自动安装** PyPI `meme-generator~=0.2.0`（Rust 预编译轮子，支持 Linux x86_64/arm64、Windows x64、macOS）；也可切换为远程 [meme-generator-rs](https://github.com/MemeCrafters/meme-generator-rs) HTTP 服务 |
| 支持平台 | **OneBot v11（`aiocqhttp`）**、**QQ 官方机器人（`qq_official` / `qq_official_webhook`）**；其他平台同样可用基础制作与图片工具功能 |

## 🚀 安装

### 方式一：插件市场（推荐）

在 AstrBot WebUI 的"插件市场"中搜索 `astrbot_plugin_mememaker_api`，一键安装，然后进入"插件管理"进行配置。

### 方式二：手动部署

1. 将本仓库克隆或解压到 AstrBot 的 `data/plugins/astrbot_plugin_mememaker_api/` 目录下。
2. AstrBot 会在加载插件时自动安装 `requirements.txt` 中的依赖（`filetype`、`python-dateutil`、`meme-generator~=0.2.0`）。如需手动安装：

   ```
   pip install filetype python-dateutil "meme-generator~=0.2.0"
   ```

3. 在 WebUI 中重载插件。

## 🌏 本体运行模式与第三方表情库

### 方式 A：本地内置模式（默认，推荐，无需额外部署）

1. 安装插件后 AstrBot 会自动安装 `meme-generator~=0.2.0`（Rust 版）。
2. **无需手动安装字体**：首次启动插件时，后台会自动下载内置表情所需的图片与**字体资源**到插件数据目录 `data/plugin_data/astrbot_plugin_mememaker_api/meme_home/resources/`（首次可能需要几分钟，期间不阻塞 AstrBot 启动，Docker 挂载 `data/` 后重启/升级不丢失）；第三方表情库自带的 `resources/fonts/` 也会自动同步。
3. **Linux / Docker 精简镜像提示**：若运行时提示缺少图形库，或出现字体回退异常/中文方块（常见于无 `fontconfig` 或非英文 locale 环境），可执行：
   - Docker 精简镜像：`apt-get update && apt-get install -y libgl1 libglib2.0-0 fontconfig`
   - 常规 Debian/Ubuntu：`sudo apt install -y libegl1-mesa libgles2-mesa libgl1`
   - 若 Linux 下中文字体渲染异常，启动环境添加 `export LANG=en_US.UTF-8`

### 方式 B：远程 HTTP API 模式（兼容已有部署）

如果您已通过 Docker 或独立服务器运行了 [meme-generator-rs](https://github.com/MemeCrafters/meme-generator-rs/wiki/Docker-%E9%83%A8%E7%BD%B2) Web 服务，只需在插件配置中将 `backend_mode` 切换为 `api`，并填写 `meme_generator_base_url` 即可。

### 🧩 第三方表情包库（自动下载 `.so`/`.dll`/`.dylib` + 素材 + 自动配置）

- **WebUI 配置方式**：在插件配置 → `第三方表情包库管理 (external_packs)` → `repos` 中填入基于 `meme-generator-rs` 的 GitHub 仓库地址（例如 `https://github.com/anyliew/jj-emoji`、`https://github.com/anyliew/meme-emoji`、`https://github.com/anyliew/crazy-emoji` 等），保存并重载即可。
- **聊天指令方式（超管）**：直接发送 `-添加表情库 anyliew/jj-emoji`，会自动写入插件配置、下载对应架构的动态库与素材，并在 `$MEME_HOME/config.toml` 中开启 `load_external_memes = true`。
- **Rust ABI 自动匹配与防崩溃保护**：Rust 动态库无跨编译器版本的稳定 ABI（例如 PyPI `meme-generator 0.2.3` 由 `rustc 1.93.1` 编译，加载 `rustc 1.99.0` 的 `stable` 产物会导致段错误崩溃）。插件默认启用 `preferred_rust_tag = "auto"` 与 `verify_rustc_abi = true`，会在不提前加载本体的情况下自动探测本体 `rustc` 版本，优先下载精确匹配版本的动态库，并在加载前隔离不兼容的 `.so`/`.dylib` 到 `$MEME_HOME/libraries_incompatible/`。
- **启动更新检测**：默认开启 `external_packs.auto_check_update_on_startup`，每次启动 AstrBot 时会在 Rust 本体加载前自动检测并更新第三方表情库；运行时也可随时发送 `-更新表情库`。
- **Actions-only 仓库提示**：如 `MemeCrafters/meme-generator-contrib-rs` 目前仅在 GitHub Actions 产出动态库，建议在 `external_packs.github_token` 中填写只读 GitHub Token（未填写时插件会尝试通过 `nightly.link` 下载）。
- **生效时机说明**：Rust 动态库通过 `LazyLock` 在进程首次加载表情时一次性 `dlopen`；启动时自动下载/更新的库**当次即刻生效**，运行中新增或更新的库需要**重启 AstrBot**（远程 API 模式则重启服务端后发送 `-刷新表情`）。

## 📖 使用说明

**基础用法**: `-<指令名> [参数]`（前缀可在配置中修改）

> 本插件监听全部消息并自行匹配前缀，因此**不受** AstrBot 全局 `wake_prefix`（默认 `/`）的限制，群聊中无需 @ 机器人。
>
> **QQ 官方机器人（`qq_official` / `qq_official_webhook`）使用提示**：
> - 支持群聊、C2C 私聊、QQ 频道与频道私信；群聊未开启“获取群内全部消息”时，发送 `@机器人 -关键词 ...` 即可触发，唤醒 `@机器人` 会自动忽略，不会被误当作头像素材。
> - 如希望与 QQ 官方斜杠指令菜单配合使用，可将配置项 `command_prefix` 改为 `/`（交互取消指令同步变为 `/取消`）。
> - 全部后台制作与交互回复均走被动回复（`event.send()`），不消耗每月主动消息推送额度，并自动刷新最新消息的 `msg_id`。
> - 自动支持读取 QQ 官方发送者头像与 `@用户` 头像（按 `sender_avatar` → 原始事件 `avatar` → C2C `get_user_info` → 官方 OpenID 头像接口顺序获取）。
> - 群聊与私聊支持通过 `Comp.File` 发送多图 ZIP 压缩包（完全遵循配置的 `send_as_zip_enabled` 与 `zip_threshold`；因 QQ 官方单条消息最多允许 5 次被动回复，建议按需调低 `zip_threshold`）；频道图片自动以本地临时文件发送并及时清理。
> - QQ 官方群接口不返回原生群主/管理员身份，超管可使用 `-群管理员 添加 @某人` 或 `-群管理员 添加 <member_openid>` 授权群内插件管理员（频道场景自动识别频道主）。
> - 消息自动撤回（`recall`）与合并转发（`Nodes`）因 QQ 官方平台能力限制自动降级，不影响其他功能。

**图片来源**：
当指令需要图片时，您可以通过以下几种方式提供：
- 直接在消息中**发送图片**。
- **@一位用户**来使用其头像。
- **回复一条包含图片**的消息。
- 如果插件配置中开启了 `use_sender_when_no_image`，在不提供任何图片时，会自动使用**您自己**的头像。

---
### 🖼️ 表情制作

#### **按关键词制作**
通过表情的关键词来触发制作。
- **语法**: `-<关键词> [文字1] [文字2]... [@用户/图片] [--选项]`
- **示例**:
  > `-摸 @小助手 -圆`
  > (制作一张圆形的"摸"@小助手头像的表情)

  > (引用一张图片)
  > `-拍`
  > (将回复的图片作为素材制作"拍"表情)

  > `-举牌 你是谁来着？`
  > (制作需要一段文字的"举牌"表情)

#### **使用默认台词**
对于需要大量文字的表情（如"为所欲为"），如果不提供任何文字，插件会自动使用内置的经典台词。
- **示例**:
  > `-为所欲为`

#### **交互式制作 & 取消**
当您提供的文字或图片数量不足时，插件会自动进入等待模式。
- **示例**:
  > **你**: `-为所欲为 1 2`
  > **Bot**: `参数不足，请继续发送7段文字。60秒内无操作将自动取消...`
  > **你**: `3 4 5 6 7 8 9`
  > **Bot**: `参数已集齐，开始制作...` (随后发送图片)
- 在等待过程中，可以随时发送 `-取消` 来终止制作。

#### **随机表情**
随机选择一个符合您提供参数的表情进行制作。
- **示例**:
  > `-随机表情` (随机找一个只需一段文字的表情，并用默认文字制作)
  > `-随机表情 我要白嫖` (随机找一个需要一段文字的表情)
  > (发送一张图片) `-随机表情` (随机找一个需要一张图片的表情)

---
### ℹ️ 信息查询

- **获取表情列表**:
  - `-表情列表`
- **查看表情详情**:
  - `-表情详情 <关键词>`（别名 `-表情详细`）
  - > *示例*: `-表情详情 摸`
- **搜索表情**:
  - `-表情搜索 <关键词>`
  - > *示例*: `-表情搜索 猫`
  - (当结果多于一页时，可根据提示发送 `<`、`>` 或页码进行翻页)
- **帮助**:
  - `-表情帮助`

---
### 🛠️ 图片工具

所有图片工具都需要您在消息中提供图片（通过发送、@或回复）。

| 功能 | 指令 | 参数说明 | 示例 |
| :--- | :--- | :--- | :--- |
| 水平翻转 | `-水平翻转` | 无 | `-水平翻转` |
| 竖直翻转 | `-竖直翻转` | 无 | `-竖直翻转` |
| 旋转 | `-旋转` | 角度 (可选, 默认90) | `-旋转 90` |
| 缩放 | `-缩放` | 尺寸 (宽x高) | `-缩放 200x300` |
| 裁剪 | `-裁剪` | 坐标或尺寸 | `-裁剪 100,100,200,200` |
| 灰度图 | `-灰度` | 无 | `-灰度` |
| 反相/反色 | `-反色` | 无 | `-反色` |
| 横向拼接 | `-水平拼接` | 需要2张图片 | (发送2张图)`-水平拼接` |
| 纵向拼接 | `-纵向拼接`, `-竖直拼接` | 需要2张图片 | (发送2张图)`-纵向拼接` |
| GIF分解 | `-gif分解` | 需要1张GIF图 | (发送GIF)`-gif分解` |
| GIF合成 | `-gif合成` | 帧间隔(秒,可选,默认0.1)| (发送多张图)`-gif合成 0.2`|
| GIF倒放 | `-gif倒放` | 需要1张GIF图 | (发送GIF)`-gif倒放` |
| GIF变速 | `-gif变速` | 速度/帧率/时长 | `-gif变速 2x` |

---
### 📊 数据统计

指令由多个部分自由组合而成，`[]`中的为可选项。
- **语法**: `-[我的/全局][时间段]表情统计 [关键词]`
- **[时间段] 可选值**: `日`, `本日`, `今日`, `24小时`, `周`, `本周`, `7天`, `月`, `本月`, `30天`, `年`, `本年`, `一年`
- **示例**:
  > `-表情统计` (查询本群24小时内的统计)
  > `-我的表情统计`
  > `-全局本周表情统计`
  > `-我的表情统计 摸`

---
### ⚙️ 管理指令 (需要权限)

各指令所需权限可在配置项 `perms` 中调整，下表为默认值。

#### **群主 / 群管理员 / 插件管理员 可用**
- `-禁用表情 <关键词>`: 在当前群禁用指定表情。
- `-启用表情 <关键词>`: 在当前群重新启用表情。

#### **超管 可用**
- `-刷新表情`: 强制从 API 重新加载表情列表。
- `-管理列表`: 查看当前群的表情管理规则（禁用/启用列表）。
- `-群管理员 <添加/删除/查看> <@用户/用户ID> [群ID]`: 管理插件管理员（支持数字 QQ 号与 QQ 官方 OpenID）。
- `-全局禁用表情 <关键词>`: 将表情设为全局白名单模式（默认禁用，需分群启用）。
- `-全局启用表情 <关键词>`: 将表情恢复为全局黑名单模式（默认启用）。
- `-表情库列表`: 查看运行模式、`$MEME_HOME` 与已配置的第三方表情库状态。
- `-添加表情库 <仓库地址>`: 自动写入配置并下载第三方表情库动态库与素材。
- `-更新表情库`: 立即检测并更新所有已配置的第三方表情库。
- `-删除表情库 <仓库地址>`: 移除第三方表情库配置及其托管动态库文件。

> **超管**指 AstrBot 全局配置 `admins_id` 中的管理员。

## ⚙️ 配置项说明

所有配置项均可在 AstrBot 后台 WebUI 中进行图形化配置。

| 配置项 | 类型 | 说明 | 默认值 |
| :--- | :--- | :--- | :--- |
| `backend_mode` | 下拉 | 运行模式：`local`（本地内置自动安装）/ `api`（远程 HTTP 服务） | `local` |
| `local_settings.check_resources_on_startup` | 开关 | 本地模式下启动时自动检查并下载内置素材与字体 | `True` (开启) |
| `local_settings.meme_home` | 文本 | 自定义 `$MEME_HOME` 根目录（留空时 `local` 默认用 `plugin_data/meme_home`，`api` 默认用 `~/.meme_generator`） | `""` |
| `external_packs.repos` | 列表 | 第三方 Rust 表情包 GitHub 仓库地址列表 | `[]` |
| `external_packs.auto_check_update_on_startup` | 开关 | 启动时自动检测并更新第三方表情库 | `True` (开启) |
| `external_packs.auto_update_config` | 开关 | 自动在 `$MEME_HOME/config.toml` 开启 `load_external_memes = true` | `True` (开启) |
| `external_packs.github_proxy` | 文本 | 可选 GitHub 文件下载加速代理前缀（如 `https://ghfast.top/`） | `""` |
| `external_packs.github_token` | 密钥 | 可选 GitHub Token（防限流 / 下载 Actions 产物） | `""` |
| `external_packs.preferred_rust_tag` | 文本 | 动态库优先匹配的 Rust 工具链标识（`auto` 自动匹配本体 `rustc` 版本） | `auto` |
| `external_packs.verify_rustc_abi` | 开关 | 加载前校验动态库 Rust ABI 版本并隔离不兼容库（防段错误） | `True` (开启) |
| `meme_generator_base_url` | 文本 | 远程 meme-generator-rs API 地址（仅 `api` 模式生效） | `http://127.0.0.1:2233/` |
| `timeout` | 数字 | 网络请求超时（秒） | `20` |
| `command_prefix` | 文本 | 插件指令专属前缀 | `-` |
| `bot_display_name` | 文本 | 合并转发中显示的机器人昵称 | `Meme Bot` |
| `interactive_settings.enabled` | 开关 | 启用交互式等待 | `True` (开启) |
| `interactive_settings.timeout` | 数字 | 等待用户补充参数的超时时间（秒） | `60` |
| `interactive_settings.recall.enabled` | 开关 | 启用提示消息自动撤回（仅 OneBot） | `False` (关闭) |
| `interactive_settings.smart_reprompt.enabled` | 开关 | 智能重提示 | `False` (关闭) |
| `interactive_settings.smart_reprompt.threshold` | 数字 | 触发重提示的无效输入次数 | `2` |
| `multi_image_options.direct_send_threshold` | 数字 | 直接发送图片数量阈值 | `3` |
| `multi_image_options.send_forward_msg` | 开关 | 超过阈值时启用合并转发 | `True` (开启) |
| `multi_image_options.send_as_zip_enabled` | 开关 | 超过阈值时启用 ZIP 打包（支持 OneBot 群聊、QQ 官方群聊/私聊） | `True` (开启) |
| `multi_image_options.zip_threshold` | 数字 | 触发 zip 打包的图片数量阈值 | `20` |
| `multi_image_options.zip_use_base64` | 开关 | 使用 Base64 方式发送 zip 包 | `False` (关闭) |
| `use_sender_when_no_image` | 开关 | 无图时自动使用发送者头像 | `True` (开启) |
| `fuzzy_match` | 开关 | 启用表情关键词模糊匹配 | `True` (开启) |
| `label_settings.label_new_days` | 数字 | "新"表情标签显示天数 | `7` |
| `label_settings.label_hot_days` | 数字 | "热门"表情统计周期（天） | `30` |
| `label_settings.label_hot_threshold` | 数字 | "热门"表情使用次数阈值 | `20` |
| `perms.handle_refresh_memes` | 下拉 | 刷新表情 指令权限 | `超管` |
| `perms.handle_disable_meme` | 下拉 | 禁用表情 指令权限 | `管理员` |
| `perms.handle_enable_meme` | 下拉 | 启用表情 指令权限 | `管理员` |
| `perms.handle_manager_list` | 下拉 | 管理列表 指令权限 | `超管` |
| `perms.handle_group_admin_manager` | 下拉 | 群管理员 指令权限 | `超管` |
| `perms.handle_global_disable_meme` | 下拉 | 全局禁用表情 指令权限 | `超管` |
| `perms.handle_global_enable_meme` | 下拉 | 全局启用表情 指令权限 | `超管` |
| `perms.handle_pack_manager` | 下拉 | 第三方表情库管理 指令权限 | `超管` |

> 更多详细说明请参考插件目录下的 `_conf_schema.json` 文件。

## 🗂️ 数据存储

- 数据库（调用记录、插件管理员、表情启停规则）位于 `data/plugin_data/astrbot_plugin_mememaker_api/usage_stats.db`。
- 第三方表情库版本与托管记录位于 `data/plugin_data/astrbot_plugin_mememaker_api/external_packs_state.json`。
- 表情本体素材、动态库与配置文件（`config.toml`、`libraries/`、`resources/`）：
  - `local` 模式默认位于 `data/plugin_data/astrbot_plugin_mememaker_api/meme_home/`（若设置了 `local_settings.meme_home` 或系统环境变量 `MEME_HOME` 则优先使用之）。
  - `api` 模式默认位于系统 `$MEME_HOME` 或 `~/.meme_generator`。
- 从旧版（作者 jmt059 时期）升级时，原 `data/plugin_data/meme_maker_api/usage_stats.db` 会在首次启动时自动迁移到新目录。
- 在 WebUI 中卸载插件并勾选"删除数据"会一并清理该目录。

## 常见问题（FAQ）

- **Q: 插件无法连接 meme-generator 服务怎么办？**
  - 请检查 meme-generator-rs 服务是否已启动，并确保 `meme_generator_base_url` 配置正确可访问。可发送 `-刷新表情`（超管）重试加载。
- **Q: 升级 AstrBot 到 4.26 以后，发图片/引用图片都提示图片数量不足？**
  - 这是旧版插件（v1.x）的已知问题：AstrBot 4.26.0 起会把入站图片转存到本地并改写 `Image.url`，旧代码拿 url 直接下载会失败。请升级到本插件 v2.0.0 及以上。
- **Q: 图片生成失败，提示"参数不足"？**
  - 请根据提示补充所需的图片或文字参数，或使用 `-取消` 终止当前操作。
- **Q: 在 Telegram / Discord 等非 QQ 平台能用吗？**
  - 可以制作表情和使用图片工具；头像补图与 ZIP 打包目前支持 OneBot（`aiocqhttp`）和 QQ 官方（`qq_official` / `qq_official_webhook`），消息撤回仅支持 OneBot，合并转发在不支持的平台会自动降级。
- **Q: 如何查看详细日志？**
  - 在 AstrBot WebUI 的插件配置弹窗中可单独调整本插件的日志等级；控制台中查找 `astrbot_plugin_mememaker_api` 标签的日志输出。

## 致谢

* 本插件基于 [jmt059/astrbot_plugin_mememaker_api](https://github.com/jmt059/astrbot_plugin_mememaker_api) 二次开发，感谢原作者 jmt059 的工作。
* 本插件基于强大且易用的 [AstrBot](https://docs.astrbot.app/) 框架开发，感谢 AstrBot 团队为开源社区带来的高效机器人平台。
* 本插件的功能设计，深度参考了优秀的 [nonebot-plugin-memes-api](https://github.com/MemeCrafters/nonebot-plugin-memes-api) 项目。
* 权限系统的设计，学习并改造了 [astrbot_plugin_QQAdmin](https://github.com/Zhalslar/astrbot_plugin_QQAdmin) 的实现。
* 本地内置 `meme-generator` Rust 轮子一键安装与资源自动补全思路参考了 [Zhalstar/astrbot_plugin_memelite](https://github.com/Zhalstar/astrbot_plugin_memelite)。
* 核心依赖于 [meme-generator-rs](https://github.com/MemeCrafters/meme-generator-rs) 服务。

向以上所有优秀的开源项目致敬！

## 许可证

本项目基于 [AGPL-3.0](LICENSE) 协议开源，与上游保持一致。
