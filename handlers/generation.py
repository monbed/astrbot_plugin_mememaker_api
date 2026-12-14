import re
import io
import os
import time
import shlex
import base64
import random
import asyncio
import binascii
import zipfile
import filetype
import tempfile
from typing import Dict, List, Optional, Tuple, Union, AsyncGenerator
from datetime import datetime

from argparse import ArgumentError
import astrbot.api.message_components as Comp
from astrbot.api.event import AstrMessageEvent, MessageChain, MessageEventResult
from astrbot.api import logger
try:
    # AstrBot >= 4.30.0 已从公开路径导出 SessionFilter
    from astrbot.api.util import SessionFilter
except ImportError:
    # AstrBot < 4.30.0 兼容路径
    from astrbot.core.utils.session_waiter import SessionFilter

from ..core.utils import (
    extract_plain_text,
    is_ignored_at,
    is_qq_official,
    is_qq_official_guild,
)
from ..models import MemeInfo, MemeParams
from ..exceptions import ArgParseError, APIError, NoExitArgumentParser

# 管道内预先提取的图片会挂在事件的 extra 上，供后台会话工人直接使用（见 main.py universal_handler）
PREFETCHED_IMAGES_EXTRA_KEY = "mememaker_prefetched_images"

# 框架已实现 Node/Nodes（合并转发）组件发送的平台适配器（源码核实：aiocqhttp、satori）
FORWARD_CAPABLE_PLATFORMS = {"aiocqhttp", "satori"}

# QQ 官方单条消息最多允许 5 次被动回复；超过 4 张图且开启压缩包发送时自动打包，避免触发被动回复次数上限
QQ_OFFICIAL_MAX_DIRECT_IMAGES = 4

# --- 【核心新增】定义用户隔离的会话过滤器 ---
class UserInGroupSessionFilter(SessionFilter):
    """
    一个自定义的会话过滤器，用于在群聊中隔离不同用户的交互会话。
    同时带上平台实例 ID，避免同时挂载多个平台适配器（如 aiocqhttp + qq_official）时发生会话冲突。
    - 在群聊中，使用 "平台ID:群ID-用户ID" 作为唯一标识。
    - 在私聊中，使用 "平台ID:用户ID" 作为唯一标识。
    """
    def filter(self, event: AstrMessageEvent) -> str:
        platform_id = event.get_platform_id() or event.get_platform_name() or ""
        if group_id := event.get_group_id():
            return f"{platform_id}:{group_id}-{event.get_sender_id()}"
        return f"{platform_id}:{event.get_sender_id()}"


class GenerationHandlers:
    """一个 Mixin 类，包含所有表情包生成的核心逻辑"""

    @staticmethod
    def _cleanup_temp_files(temp_files: List[str]) -> None:
        """清理本次发送流程创建的临时本地文件。"""
        for path in temp_files:
            try:
                if path and os.path.exists(path):
                    os.remove(path)
            except OSError as e:
                logger.debug(f"清理临时文件失败 {path}: {e}")

    def _build_image_component(
        self,
        event: AstrMessageEvent,
        img_bytes: bytes,
        temp_files: Optional[List[str]] = None,
    ) -> Comp.Image:
        """根据平台适配器构造 Image 组件。

        QQ 官方频道（文字子频道 / 频道私信）在 AstrBot 4.30 中仅支持本地路径的 file_image，
        base64:// 图片会被跳过；因此针对频道场景写入临时文件并用 fromFileSystem 构造，
        其余场景（含 QQ 官方群聊、C2C 私聊、OneBot）直接使用 fromBytes 零落盘发送。
        """
        if is_qq_official_guild(event):
            ext = filetype.guess_extension(img_bytes) or "png"
            with tempfile.NamedTemporaryFile(suffix=f".{ext}", delete=False) as tmp:
                tmp.write(img_bytes)
                tmp_path = tmp.name
            if temp_files is not None:
                temp_files.append(tmp_path)
            elif hasattr(event, "track_temporary_local_file"):
                event.track_temporary_local_file(tmp_path)
            return Comp.Image.fromFileSystem(tmp_path)
        return Comp.Image.fromBytes(img_bytes)

    async def _send_zip_archive(
        self,
        event: AstrMessageEvent,
        image_list: List[bytes],
        caption: str,
        temp_files: List[str],
    ) -> AsyncGenerator[MessageEventResult, None]:
        """将多张图片打包为 ZIP 并按平台能力发送。"""
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
            for i, img_bytes in enumerate(image_list):
                ext = filetype.guess_extension(img_bytes) or "png"
                zf.writestr(f"image_{i+1}.{ext}", img_bytes)
        zip_bytes = zip_buffer.getvalue()
        filename = f"meme_images_{int(time.time())}.zip"

        if event.get_platform_name() == "aiocqhttp" and hasattr(event, "bot") and event.get_group_id():
            yield event.plain_result(caption)
            try:
                if self.zip_use_base64:
                    base64_str = base64.b64encode(zip_bytes).decode()
                    file_payload = f"base64://{base64_str}"
                    await event.bot.upload_group_file(
                        group_id=int(event.get_group_id()),
                        file=file_payload,
                        name=filename,
                    )
                else:
                    with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
                        tmp.write(zip_bytes)
                        tmp_path = tmp.name
                    try:
                        await event.bot.upload_group_file(
                            group_id=int(event.get_group_id()),
                            file=tmp_path,
                            name=filename,
                        )
                    finally:
                        self._cleanup_temp_files([tmp_path])
            except Exception as e:
                logger.error(f"发送zip文件失败: {e}", exc_info=True)
                yield event.plain_result("发送压缩包文件失败，请检查后台日志。")
            return

        if is_qq_official(event) and not is_qq_official_guild(event):
            # QQ 官方群聊与 C2C 私聊均通过框架 Comp.File 支持文件上传（大文件自动分片）
            try:
                with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
                    tmp.write(zip_bytes)
                    tmp_path = tmp.name
                temp_files.append(tmp_path)
                yield event.chain_result([
                    Comp.Plain(caption),
                    Comp.File(name=filename, file=tmp_path),
                ])
            except Exception as e:
                logger.error(f"QQ 官方平台发送压缩包失败: {e}", exc_info=True)
                yield event.plain_result("发送压缩包文件失败，请检查后台日志。")
            return

        yield event.plain_result("当前平台或场景不支持发送压缩包文件。")

    # --- 【核心重构】新的、统一的发送逻辑准备函数 ---
    async def _prepare_send_results(self, event: AstrMessageEvent, result_obj: Union[bytes, List[bytes]]) -> AsyncGenerator[MessageEventResult, None]:
        """
        一个私有的异步生成器，用于准备所有要发送的消息结果。
        它包含了所有复杂的发送策略判断，但只 yield 结果，不关心最终如何发送。
        """
        if not result_obj:
            yield event.plain_result("图片处理失败，未收到结果。")
            return
        
        image_list = [result_obj] if isinstance(result_obj, bytes) else result_obj
        if not image_list:
            yield event.plain_result("图片处理失败，未收到结果。")
            return

        temp_files: List[str] = []
        try:
            if len(image_list) <= self.direct_send_threshold:
                yield event.chain_result([
                    self._build_image_component(event, img_bytes, temp_files)
                    for img_bytes in image_list
                ])
                return

            if self.send_as_zip_enabled and len(image_list) > self.zip_threshold:
                caption = f"图片过多（{len(image_list)}张），已打包为压缩包（ZIP）发送："
                async for res in self._send_zip_archive(event, image_list, caption, temp_files):
                    yield res
                return

            if is_qq_official(event):
                # QQ 官方不支持合并转发，且单条消息最多允许 5 次被动回复：
                # 群聊/C2C 超过 4 张且启用了压缩包发送时直接打包，省回复配额且体验最好；
                # 其余情况将说明附在首张图里逐张发送，避免额外消耗一条纯文本回复。
                if (
                    not is_qq_official_guild(event)
                    and self.send_as_zip_enabled
                    and len(image_list) > QQ_OFFICIAL_MAX_DIRECT_IMAGES
                ):
                    caption = f"处理完成，共生成 {len(image_list)} 张图片，已打包为压缩包（ZIP）发送："
                    async for res in self._send_zip_archive(event, image_list, caption, temp_files):
                        yield res
                    return

                first_img = self._build_image_component(event, image_list[0], temp_files)
                yield event.chain_result([
                    Comp.Plain(f"处理完成，共生成 {len(image_list)} 张图片："),
                    first_img,
                ])
                for img_bytes in image_list[1:]:
                    await asyncio.sleep(0.5)
                    yield event.chain_result([
                        self._build_image_component(event, img_bytes, temp_files)
                    ])
                return

            if self.send_forward_msg:
                if event.get_platform_name() in FORWARD_CAPABLE_PLATFORMS:
                    yield event.plain_result(f"处理完成，生成 {len(image_list)} 张图片，将以合并转发形式发送：")
                    # 交给框架的 Node/Nodes 组件：aiocqhttp 上会自动走 send_group_forward_msg /
                    # send_private_forward_msg（私聊也能合并转发），不再手写 OneBot 原生调用。
                    nodes = [
                        Comp.Node(
                            content=[Comp.Image.fromBytes(img_bytes)],
                            uin=str(event.get_self_id()),
                            name=self.bot_name,
                        )
                        for img_bytes in image_list
                    ]
                    yield event.chain_result([Comp.Nodes(nodes)])
                else:
                    yield event.plain_result(f"处理完成，共生成 {len(image_list)} 张图片（当前平台不支持合并转发，将逐条发送）：")
                    for img_bytes in image_list:
                        yield event.chain_result([Comp.Image.fromBytes(img_bytes)])
                        await asyncio.sleep(0.5)
                return

            yield event.plain_result(f"处理完成，共生成 {len(image_list)} 张图片：")
            for img_bytes in image_list:
                yield event.chain_result([
                    self._build_image_component(event, img_bytes, temp_files)
                ])
                await asyncio.sleep(0.5)
        finally:
            self._cleanup_temp_files(temp_files)


    async def _send_and_record(self, event: AstrMessageEvent, text: str):
        """发送文本提示，并根据配置决定是否记录其ID（撤回功能依赖 OneBot 原生 API 返回的 message_id）。

        非撤回路径优先使用 event.send() 进行被动回复：
        在 QQ 官方平台（qq_official / qq_official_webhook）上会携带原消息 msg_id 走被动回复，
        不消耗每月主动推送额度，也不会在未开通主动消息权限时报错；其余平台同样原生支持。
        """
        session_id = UserInGroupSessionFilter().filter(event)
        try:
            if self.recall_enabled and event.get_platform_name() == "aiocqhttp" and hasattr(event, "bot"):
                sent_msg = None
                if group_id := event.get_group_id():
                    sent_msg = await event.bot.send_group_msg(group_id=int(group_id), message=text)
                else:
                    sent_msg = await event.bot.send_private_msg(user_id=int(event.get_sender_id()), message=text)
                
                if sent_msg and sent_msg.get("message_id"):
                    if session_id not in self.recall_message_ids:
                        self.recall_message_ids[session_id] = []
                    self.recall_message_ids[session_id].append(str(sent_msg["message_id"]))
                    logger.info(f"成功记录待撤回消息ID: {sent_msg['message_id']} for session: {session_id}")
            else:
                await event.send(MessageChain([Comp.Plain(text)]))
        except Exception as e:
            logger.error(f"_send_and_record 失败: {e}", exc_info=True)

    async def _cleanup_prompts(self, event: AstrMessageEvent):
        """辅助函数2：清理当前会话中已记录的所有提示消息"""
        if not self.recall_enabled:
            return
        
        # 【核心修正】使用与 _send_and_record 完全相同的过滤器来生成 session_id
        session_id = UserInGroupSessionFilter().filter(event)
        
        if session_id in self.recall_message_ids:
            ids_to_recall = self.recall_message_ids.pop(session_id, [])
            if not ids_to_recall: return

            logger.info(f"检测到会话结束，准备撤回 {len(ids_to_recall)} 条消息...")
            for msg_id in ids_to_recall:
                self._create_background_task(self._recall_single_msg(event, msg_id))

    async def _recall_single_msg(self, event: AstrMessageEvent, msg_id: str):
        """辅助函数3：具体执行单条消息的撤回操作"""
        if not (event.get_platform_name() == "aiocqhttp" and hasattr(event, "bot")):
            return
        await asyncio.sleep(0.5)
        try:
            await event.bot.delete_msg(message_id=int(msg_id))
            logger.info(f"成功发送撤回指令 for msg_id {msg_id}")
        except Exception as e:
            logger.warning(f"撤回消息 {msg_id} 失败: {e}")

    async def _send_results_actively(self, event: AstrMessageEvent, result_obj: Union[bytes, List[bytes]]):
        """后台发送器，用于后台工人（不在 handler 生成器上下文中，无法 yield）。

        通过 event.send() 发送，确保 QQ 官方平台走被动回复而非主动推送。
        """
        async for res in self._prepare_send_results(event, result_obj):
            await event.send(MessageChain(res.chain))

    async def _session_worker(self, event: AstrMessageEvent, session_id: str, meme_info: MemeInfo):
        """ 
        独立的后台会话工人。
        它被创建后，会接管所有长时间运行的任务，包括：
        1. 判断是否需要交互
        2. 在需要时，循环等待用户输入
        3. 参数集齐后，调用API制作表情
        4. 发送最终结果
        5. 在任务结束时（成功、失败或超时），清理会话状态和提示消息
        """
        # 始终使用用户最新一条消息事件进行回复，在 QQ 官方平台上可刷新被动回复的 msg_id 与 5 次配额
        current_event = event
        try:
            # 从“状态中心”获取自己的专属状态
            session_state = self.active_sessions.get(session_id)
            if not session_state: 
                logger.warning(f"后台工人启动，但未找到会话 {session_id} 的状态。")
                return
            
            p = session_state["params"]

            # 这是一个嵌套函数，只负责最后的“制作-发送”步骤
            async def _final_generate_and_send():
                try:
                    # 再次获取最新状态，以防万一
                    state = self.active_sessions.get(session_id, {})
                    final_texts, final_images, image_names = state.get("texts", []), state.get("images", []), state.get("image_names", [])
                    final_texts = final_texts[:p.max_texts]
                    final_images = final_images[:p.max_images]

                    tasks = [self.api_client.upload_image(b) for b in final_images]
                    image_ids = await asyncio.gather(*tasks)
                    image_payload = [{"id": img_id, "name": image_names[i] if i < len(image_names) else f"img{i}"} for i, img_id in enumerate(image_ids)]
                    final_payload = {"texts": final_texts, "images": image_payload, "options": state.get("options", {})}
                    
                    # 更新状态为“正在制作中”，实现状态锁
                    self.active_sessions[session_id]["status"] = "generating"
                    
                    image_data = await self.api_client.generate_meme(meme_info.key, final_payload)
                    await self.recorder.record_usage(meme_info.key, current_event.get_sender_id(), current_event.get_group_id())
                    await self._send_results_actively(current_event, image_data)
                except Exception as e:
                    logger.error(f"最终生成步骤出错: {e}", exc_info=True)
                    await self._send_and_record(current_event, "制作表情的最后一步失败了，呜呜...")

            # --- 交互式等待的主循环 ---
            if not (len(session_state["texts"]) >= p.min_texts and len(session_state["images"]) >= p.min_images):
                
                # 如果交互功能被禁用，则直接报错并退出
                if not self.interactive_enabled:
                    prompts = []
                    if len(session_state["texts"]) < p.min_texts: prompts.append(f"需要 {p.min_texts - len(session_state['texts'])} 段文字")
                    if len(session_state["images"]) < p.min_images: prompts.append(f"需要 {p.min_images - len(session_state['images'])} 张图片")
                    await self._send_and_record(event, f"参数不足：{'、'.join(prompts)}。（提示：可在后台配置中开启交互功能）")
                    return

                # 发送初始提示
                prompts = []
                if len(session_state["texts"]) < p.min_texts: prompts.append(f"需要 {p.min_texts - len(session_state['texts'])} 段文字")
                if len(session_state["images"]) < p.min_images: prompts.append(f"需要 {p.min_images - len(session_state['images'])} 张图片")
                prompt_text = f"参数不足，请继续发送{'、'.join(prompts)}。{self.session_timeout}秒内无操作将自动取消。"
                cancel_hint = f"\n（可发送“{self.prefix}取消”来随时终止）"
                await self._send_and_record(event, prompt_text + cancel_hint)

                # 进入循环等待状态
                while not (len(session_state["texts"]) >= p.min_texts and len(session_state["images"]) >= p.min_images):
                    future = asyncio.Future()
                    self.active_sessions[session_id]["future"] = future
                    try:
                        next_event = await asyncio.wait_for(future, timeout=self.session_timeout)
                    except asyncio.TimeoutError:
                        await current_event.send(MessageChain([Comp.Plain("输入超时或交互时间过长，制作已取消")]))
                        return

                    current_event = next_event
                    provided_text = extract_plain_text(next_event)
                    if provided_text == f"{self.prefix}取消" or next_event.get_message_str().strip() == f"{self.prefix}取消":
                        await next_event.send(MessageChain([Comp.Plain("操作已取消。")]))
                        return

                    # 智能重提示和数据收集逻辑
                    needs_text = len(session_state["texts"]) < p.min_texts
                    needs_image = len(session_state["images"]) < p.min_images
                    # main.py 已在管道内预取图片（AstrBot 4.26.0~4.28.0 会在事件结束时删除
                    # 本地化后的临时图片文件，后台任务此时再去读文件会撞上清理），
                    # _get_images_from_message 会优先返回预取结果。
                    provided_data = await self._get_images_from_message(next_event)
                    provided_images = [item[0] for item in provided_data]
                    provided_names = [item[1] for item in provided_data]
                    is_valid_and_needed_input = (needs_text and provided_text) or (needs_image and provided_images)

                    if is_valid_and_needed_input:
                        session_state["invalid_input_count"] = 0
                        if needs_text and provided_text: session_state["texts"].extend(provided_text.split())
                        if needs_image and provided_images:
                            session_state["images"].extend(provided_images)
                            session_state.setdefault("image_names", []).extend(provided_names)
                        if len(session_state["texts"]) >= p.min_texts and len(session_state["images"]) >= p.min_images:
                            await self._send_and_record(next_event, "参数已集齐，开始制作...")
                            break
                        else:
                            prompts = []
                            if len(session_state["texts"]) < p.min_texts: prompts.append(f"还差 {p.min_texts - len(session_state['texts'])} 段文字")
                            if len(session_state["images"]) < p.min_images: prompts.append(f"还差 {p.min_images - len(session_state['images'])} 张图片")
                            await self._send_and_record(next_event, f"{'、'.join(prompts)}。")
                    else:
                        session_state["invalid_input_count"] += 1
                        if self.reprompt_enabled and session_state["invalid_input_count"] >= self.reprompt_threshold:
                            smart_prompt = ""
                            if not needs_text and provided_text: smart_prompt = "文字已经够啦，请发送我需要的图片哦~"
                            elif not needs_image and provided_images: smart_prompt = "图片已经够啦，我现在需要的是文字~"
                            if smart_prompt:
                                await self._send_and_record(next_event, smart_prompt)
                                session_state["invalid_input_count"] = 0
            
            # 当循环结束 (或一开始就满足条件时)，执行最终制作
            await _final_generate_and_send()
        
        except Exception as e:
            logger.error(f"会话工人任务 '{meme_info.key}' 失败: {e}", exc_info=True)
            await self._send_and_record(current_event, "表情制作失败了，呜呜...")
        finally:
            # 任务结束，无论成功失败，都清理会话和提示
            await self._cleanup_prompts(current_event)
            self.active_sessions.pop(session_id, None)
            logger.debug(f"后台工人任务结束，会话 {session_id} 已清理。")

    async def handle_shortcut(self, event: AstrMessageEvent, meme: MemeInfo, shortcut: Dict, match: re.Match, trailing_text: str = ""):
        try:
            logger.debug(f"快捷指令匹配成功: {meme.key}"); match_dict = match.groupdict()
            texts = [t.format(**match_dict) for t in shortcut.get("texts", [])]
            options = {k: v.format(**match_dict) if isinstance(v, str) else v for k, v in shortcut.get("options", {}).items()}
            names = [n.format(**match_dict) for n in shortcut.get("names", [])]

            # 图片名称直接作为参数传递，不再借道 event extra（也不再 clear_extra()：那会连框架写入的附加信息一起清掉）
            await self.meme_generate_handler(
                event, meme, trailing_text,
                initial_options=options, initial_texts=texts, shortcut_names=names,
            )

        except Exception as e:
            logger.error(f"处理快捷指令失败: {e}", exc_info=True)

    async def meme_generate_handler(
        self,
        event: AstrMessageEvent,
        meme_info: MemeInfo,
        text: str,
        initial_options: Optional[Dict] = None,
        initial_texts: Optional[List[str]] = None,
        shortcut_names: Optional[List[str]] = None,
    ):
        """
        快速响应的“启动器”：检查状态锁 -> 在管道内提取图片并构建会话状态 -> 启动后台工人 -> 返回。
        图片提取必须在这里（消息管道内）完成，不能推到后台工人里，见 _read_image_bytes 的说明。
        """
        session_id = UserInGroupSessionFilter().filter(event)

        if session_id in self.active_sessions:
            # 状态锁检查
            await self._send_and_record(event, "您上一个表情正在制作中，请稍等片刻~")
            return

        try:
            # 初始化会话状态（注意：不能用可变默认参数，否则 options 会在多次调用间串扰）
            shortcut_texts = list(initial_texts or [])
            final_options = dict(initial_options or {})
            parsed_texts, initial_images, image_names, parsed_options = await self.build_meme_payload(
                event, meme_info, text, shortcut_names=shortcut_names or []
            )
            final_texts = shortcut_texts + parsed_texts
            final_options.update(parsed_options)
            p = meme_info.params
            if len(final_texts) == 0 and p.default_texts:
                final_texts = list(p.default_texts)

            session_state = {
                "texts": final_texts, "images": initial_images, "image_names": image_names, "options": final_options,
                "params": p, "invalid_input_count": 0, "status": "waiting_for_input"
            }
            self.active_sessions[session_id] = session_state

            # 创建并启动独立的后台工人任务（由插件统一登记，terminate 时会取消），然后本函数就结束了
            self._create_background_task(self._session_worker(event, session_id, meme_info))

        except Exception as e:
            logger.error(f"启动会话 '{meme_info.key}' 失败: {e}", exc_info=True)
            # 如果启动失败，也需要清理可能已创建的会话
            self.active_sessions.pop(session_id, None)
            await self._send_and_record(event, "开启表情制作任务失败了...")

    # --- 以下是其他辅助函数 ---

    @staticmethod
    def _describe_image_ref(seg: Comp.Image) -> str:
        """日志用：给出图片引用的简短描述（base64 只截前几十个字符）。"""
        ref = getattr(seg, "url", "") or getattr(seg, "file", "") or getattr(seg, "path", "") or ""
        ref = str(ref)
        return ref if len(ref) <= 80 else ref[:77] + "..."

    async def _read_image_bytes(self, seg: Comp.Image) -> Optional[bytes]:
        """通过框架统一入口读取一个 Image 消息段的原始字节。

        AstrBot ≥ 4.26.0 会在 PreProcess 阶段把入站图片（包括引用消息 Reply.chain 里的图片）
        下载到本地，并把 url / file / path 一并改写成本地路径——`Image.url` 不再是平台直链，
        自己拿 url 去 HTTP 下载必然失败。`convert_to_base64()` 底层走 MediaResolver，
        对本地路径 / file:// / http(s) / base64:// / data: 统一处理，旧版本（url 仍是直链）同样适用。
        返回的是不带前缀的裸 base64，这里解码成 bytes。
        """
        try:
            b64 = await seg.convert_to_base64()
        except Exception as e:
            logger.warning(f"框架读取图片失败（{self._describe_image_ref(seg)}）: {e}")
            b64 = None

        if b64:
            try:
                return base64.b64decode(b64)
            except (binascii.Error, ValueError) as e:
                logger.warning(f"图片 base64 解码失败（{self._describe_image_ref(seg)}）: {e}")

        # 兜底：极旧版本 url 仍为公网直链时，用插件自己的下载器再试一次
        url = getattr(seg, "url", "") or getattr(seg, "file", "") or ""
        if isinstance(url, str) and url.startswith(("http://", "https://")):
            return await self.api_client._download_image(url)
        return None

    async def _get_images_from_message(self, event: AstrMessageEvent) -> List[Tuple[bytes, str]]:
        """从消息中提取图片数据和对应的用户名。返回 List[(bytes, str)] 的元组列表。

        来源顺序：引用消息里的图片 -> 正文中的图片 -> @用户的头像。
        若 main.py 已在管道内预取过（见 PREFETCHED_IMAGES_EXTRA_KEY），直接返回预取结果的副本。
        """
        prefetched = event.get_extra(PREFETCHED_IMAGES_EXTRA_KEY)
        if prefetched is not None:
            return list(prefetched)

        image_list: List[Tuple[bytes, str]] = []
        try:
            sender_name = event.get_sender_name() or str(event.get_sender_id())
        except Exception:
            sender_name = str(event.get_sender_id())

        async def _process(seg):
            if isinstance(seg, Comp.Image):
                if img_bytes := await self._read_image_bytes(seg):
                    image_list.append((img_bytes, sender_name))
            elif isinstance(seg, Comp.At) and not is_ignored_at(event, seg):
                at_name = getattr(seg, 'name', None) or str(seg.qq)
                if b := await self._get_avatar(str(seg.qq), event=event):
                    image_list.append((b, at_name))

        msgs = event.get_messages()
        if reply := next((s for s in msgs if isinstance(s, Comp.Reply)), None):
            if getattr(reply, 'chain', None):
                for s in reply.chain: await _process(s)
        for s in msgs: await _process(s)
        return image_list

    async def build_meme_payload(
        self, event: AstrMessageEvent, meme_info: MemeInfo, text: str, shortcut_names: Optional[List[str]] = None
    ) -> Tuple[List[str], List[bytes], List[str], Dict]:
        image_bytes_list: List[bytes] = []
        image_names_list: List[str] = []
        shortcut_names = shortcut_names or []

        initial_images = await self._get_images_from_message(event)
        for img_bytes, img_name in initial_images:
            image_bytes_list.append(img_bytes)
            image_names_list.append(img_name)
        
        for name in shortcut_names:
            if name.isdigit():
                if b := await self._get_avatar(name, event=event):
                    image_bytes_list.append(b)
                    image_names_list.append(name)
        
        if self.use_sender_when_no_image and len(image_bytes_list) < meme_info.params.min_images:
            if b := await self._get_avatar(event.get_sender_id(), event=event):
                image_bytes_list.insert(0, b)
                try:
                    sender_name = event.get_sender_name() or str(event.get_sender_id())
                except Exception:
                    sender_name = str(event.get_sender_id())
                image_names_list.insert(0, sender_name)
        
        text_to_parse = text.strip()
        
        keyword_in_text = self.meme_manager.find_keyword_in_text(text_to_parse, self.fuzzy_match)
        if keyword_in_text:
            text_to_parse = text_to_parse.replace(keyword_in_text, "", 1).strip()
        
        try:
            args = shlex.split(text_to_parse)
        except ValueError:
            args = text_to_parse.split()
        
        parser = NoExitArgumentParser(prog=f"{self.prefix}{meme_info.key}", add_help=False)
        type_mapping = {"integer": int, "float": float, "string": str}
        for opt in meme_info.params.options:
            flags, pf = [], opt.parser_flags
            if pf.get("long", True):
                flags.append(f"--{opt.name}")
            if pf.get("short", False) and opt.name:
                flags.append(f"-{opt.name[0]}")
            for alias in pf.get("long_aliases", []):
                flags.append(f"--{alias}")
            for alias in pf.get("short_aliases", []):
                flags.append(f"--{alias}")
                if len(alias) == 1:
                    flags.append(f"-{alias}")
            if not (unique_flags := list(dict.fromkeys(flags))):
                continue
            if opt.type == "boolean":
                parser.add_argument(*unique_flags, action="store_true", default=opt.default)
            else:
                parser.add_argument(*unique_flags, type=type_mapping.get(opt.type, str), default=opt.default)
        try:
            parsed_args, unknown_args = parser.parse_known_args(args)
            options_payload = {k: v for k, v in vars(parsed_args).items() if v is not None}
            texts = unknown_args
        except (ArgumentError, ValueError, ArgParseError) as e:
            raise ArgParseError(f"参数解析或类型转换错误: {e}")
        
        return texts, image_bytes_list, image_names_list, options_payload
    
    def _get_qq_official_appid(self, event: AstrMessageEvent) -> Optional[str]:
        """从当前 QQ 官方平台适配器实例读取 appid（用于拼接 OpenID 头像地址）。"""
        try:
            platform_inst = self.context.get_platform_inst(event.get_platform_id())
        except Exception:
            return None
        if platform_inst is None:
            return None
        appid = getattr(platform_inst, "appid", None)
        if not appid:
            cfg = getattr(platform_inst, "config", None)
            if isinstance(cfg, dict):
                appid = cfg.get("appid")
        return str(appid).strip() if appid else None

    async def _get_qq_official_avatar_urls(
        self, user_id: str, event: AstrMessageEvent
    ) -> List[str]:
        """按优先级收集 QQ 官方平台的用户头像候选 URL。"""
        urls: List[str] = []

        def _add_url(candidate: Optional[str]) -> None:
            if not isinstance(candidate, str):
                return
            url = candidate.strip()
            if not url:
                return
            if url.startswith("//"):
                url = f"https:{url}"
            elif not url.startswith(("http://", "https://")):
                return
            if url not in urls:
                urls.append(url)

        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        is_guild = is_qq_official_guild(event)

        # 1. 发送者自身：优先使用 AstrBot 4.30+ 挂载的 sender_avatar，其次读原始消息 author.avatar
        if user_id == str(event.get_sender_id() or ""):
            _add_url(event.get_extra("sender_avatar"))
            author = getattr(raw, "author", None)
            _add_url(getattr(author, "avatar", None))
            # C2C 私聊支持按需查询用户资料（AstrBot >= 4.30 提供 event.get_user_info）
            if not urls and not is_guild and event.is_private_chat():
                get_user_info = getattr(event, "get_user_info", None)
                if callable(get_user_info):
                    try:
                        info = await get_user_info(user_id)
                        if isinstance(info, dict):
                            _add_url(info.get("avatar"))
                    except Exception as e:
                        logger.debug(f"QQ 官方获取用户资料失败: {e}")

        # 2. @ 提及的用户：从原始消息 mentions 中读取头像（频道与部分群事件直接携带 avatar）
        for mention in getattr(raw, "mentions", None) or []:
            mention_ids = {
                str(getattr(mention, field, "") or "")
                for field in ("id", "member_openid", "user_openid")
            }
            if user_id in mention_ids:
                _add_url(getattr(mention, "avatar", None))

        # 3. 群聊 / C2C 的 OpenID 公开头像接口（频道 tinyid 不适用此格式）
        if not is_guild:
            appid = self._get_qq_official_appid(event)
            if appid:
                _add_url(f"https://q.qlogo.cn/qqapp/{appid}/{user_id}/640")
                _add_url(f"https://thirdqq.qlogo.cn/qqapp/{appid}/{user_id}/640")

        return urls

    async def _get_avatar(
        self, user_id: str, event: Optional[AstrMessageEvent] = None
    ) -> Optional[bytes]:
        user_id = str(user_id or "").strip()
        if not user_id or user_id in {"all", "qq_official", "unknown_selfid"}:
            return None

        if event is not None and is_qq_official(event):
            candidate_urls = await self._get_qq_official_avatar_urls(user_id, event)
            for idx, url in enumerate(candidate_urls):
                is_last = idx == len(candidate_urls) - 1
                data = await self.api_client._download_image(url, quiet=not is_last)
                if data and filetype.is_image(data):
                    return data
            return None

        if not user_id.isdigit():
            return None
        data = await self.api_client._download_image(
            f"https://q4.qlogo.cn/g?b=qq&nk={user_id}&s=640"
        )
        return data if data and filetype.is_image(data) else None
        
    async def _send_results(self, event: AstrMessageEvent, result_obj: Union[bytes, List[bytes]]):
        """yield-based 发送器，用于图片工具 / 统计等在管道内执行的 handler"""
        async for res in self._prepare_send_results(event, result_obj):
            yield res
    
    async def handle_random_meme(self, event: AstrMessageEvent, arg_text: str):
        try:
            temp_meme_info = MemeInfo(key="", params=MemeParams(min_images=0, max_images=99, min_texts=0, max_texts=99), date_created=datetime.now(), keywords=[])
            initial_texts, initial_images, _, _ = await self.build_meme_payload(event, temp_meme_info, arg_text)
            n_images_initial, n_texts_initial = len(initial_images), len(initial_texts)
            final_arg_text = arg_text
            n_images_filter, n_texts_filter = n_images_initial, n_texts_initial

            if n_images_initial == 0 and n_texts_initial == 0:
                logger.info("检测到无参数随机表情，启用默认文字模式")
                n_texts_filter = 1
                final_arg_text = "请输入文本"
            
            await self._send_and_record(event, "正在寻找合适的表情...")

            # 【核心修正】将列表推导式改为异步 for 循环
            available_memes = []
            for info in self.meme_manager.meme_infos.values():
                if not await self.recorder.is_meme_disabled(info.key, event.get_group_id()):
                    if (info.params.min_images <= n_images_filter <= info.params.max_images and
                        info.params.min_texts <= n_texts_filter <= info.params.max_texts):
                        available_memes.append(info)
            
            if not available_memes:
                await self._send_and_record(event, "找不到能制作这个素材的表情...换个试试？")
                return

            chosen_meme = random.choice(available_memes)
            await self.meme_generate_handler(event, chosen_meme, final_arg_text)

        except (ArgParseError, APIError, TimeoutError) as e:
            await self._send_and_record(event, f"出错了：{e}")
        except Exception as e:
            logger.error(f"随机表情失败: {e}", exc_info=True)
            await self._send_and_record(event, "随机表情失败了...")
