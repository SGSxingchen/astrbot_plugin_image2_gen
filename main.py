import asyncio
import base64
import os
import time
from pathlib import Path
from typing import Any

import aiohttp

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image as ImageComp
from astrbot.api.message_components import Reply as ReplyComp
from astrbot.api.star import Context, Star, register
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path


@register(
    "astrbot_plugin_image2_gen",
    "SGSxingchen",
    "调用 OpenAI 兼容 /v1/images 接口（gpt-image-2）生成或编辑图片并发送",
    "1.2.0",
    "https://github.com/SGSxingchen/astrbot_plugin_image2_gen",
)
class Image2GenPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config or {}
        self.api_key = (
            self._cfg("api_key", "")
            or os.getenv("IMAGE2_API_KEY")
            or os.getenv("OPENAI_API_KEY")
            or ""
        )
        self.base_url = str(self._cfg("base_url", "https://api.openai.com/v1")).rstrip(
            "/"
        )
        self.model = str(self._cfg("model", "gpt-image-2"))
        self.timeout = int(self._cfg("timeout", 180))
        # 各类提示语，全部允许用户在配置里覆盖；留空则跳过该提示。
        self.msg_generating = str(
            self._cfg("msg_generating", "收到啦，希娅开始画图了，可能要等一小会儿嘛...")
        )
        self.msg_editing = str(
            self._cfg("msg_editing", "收到啦，希娅开始改图了，可能要等一小会儿嘛...")
        )
        self.msg_tool_dispatched = str(
            self._cfg(
                "msg_tool_dispatched",
                "画图任务已派发到后台{ref_note}，画好后会自动把图发送到当前会话。"
                "请你（LLM）直接给用户一句简短的等待提示，不要重复 prompt，也不要复述这个回执。",
            )
        )
        self.msg_tool_ref_note = str(
            self._cfg("msg_tool_ref_note", "（基于参考图改图）")
        )
        self.msg_generate_failed = str(
            self._cfg("msg_generate_failed", "生成失败了呀：{error}")
        )
        self.data_dir = (
            Path(get_astrbot_plugin_data_path()) / "astrbot_plugin_image2_gen"
        )
        self.image_dir = self.data_dir / "images"
        self.image_dir.mkdir(parents=True, exist_ok=True)
        # Keep background generation tasks referenced until completion.
        self._bg_tasks: set[asyncio.Task] = set()

    def _cfg(self, key: str, default: Any = None) -> Any:
        if hasattr(self.config, "get"):
            return self.config.get(key, default)
        return default

    @filter.command("image2", alias={"生图2", "画图2", "i2"})
    async def image2(
        self,
        event: AstrMessageEvent,
    ):
        """调用 image-2 生成图片。用法：/image2 一只白猫坐在月亮上

        如果同时附带（或引用）了一张图片，会自动走 /images/edits 端点做改图。

        指令剩余文本直接从 event.message_str 里截取，避免与框架按 handler 形参注入
        关键字参数（如 args=）的逻辑冲突。
        """
        raw = (event.message_str or "").strip()
        # 去掉指令前缀 image2/生图2/画图2/i2
        for prefix in ("image2", "生图2", "画图2", "i2"):
            if raw.lower().startswith(prefix.lower()):
                raw = raw[len(prefix) :].strip()
                break
        prompt = raw
        if not prompt:
            yield event.plain_result(
                "用法：/image2 提示词\n例如：/image2 一只白猫坐在月亮上，柔和月光，水彩风格"
            )
            return
        if not self.api_key:
            yield event.plain_result(
                "还没有配置 API Key 呢，请在插件配置里填写 api_key，或设置 IMAGE2_API_KEY/OPENAI_API_KEY。"
            )
            return

        ref_path: str | None = None
        try:
            ref_path = await self._extract_event_image(event)
        except Exception as exc:
            logger.warning(f"image-2 提取消息图片失败：{exc}")

        notice = self.msg_editing if ref_path else self.msg_generating
        if notice:
            yield event.plain_result(notice)
        try:
            image_path = await self._generate_image(prompt, image_url=ref_path)
        except Exception as exc:
            logger.exception("image-2 generation failed")
            yield event.plain_result(self._format_failed(exc))
            return

        yield event.image_result(image_path)

    @filter.llm_tool(name="image2_generate")
    async def image2_generate(
        self,
        event: AstrMessageEvent,
        prompt: str,
        image_url: str = "",
    ) -> str:
        """调用 image-2 模型生成图片，并把图片直接发送给当前用户。

        什么时候用：当用户明确要求"画一张/生成一张/出一张图"，或描述了一个想看到的画面，
        或者给出了一张参考图希望基于它再画/改图时调用。
        生成的图片由框架直接发送给用户，工具的返回值是给你（LLM）看的执行回执，不要把它原文复述给用户。

        Args:
            prompt(string): 图片描述，自然语言即可，可写画面、风格、构图、光影等
            image_url(string): 可选。参考图的 http(s) URL 或 data:image/...;base64,... 链接；不需要时留空字符串
        """
        if not self.api_key:
            return "调用失败：image-2 插件未配置 API Key。请提示用户在插件配置里填写 api_key。"
        prompt = (prompt or "").strip()
        if not prompt:
            return "调用失败：prompt 为空。请补充画面描述后再调用。"
        ref = (image_url or "").strip() or None
        # 如果 LLM 没显式给参考图，尝试从当前消息里找一张
        if not ref:
            try:
                ref = await self._extract_event_image(event)
            except Exception as exc:
                logger.warning(f"image-2 提取消息图片失败：{exc}")
                ref = None

        # 生图耗时通常超过框架的 tool_call_timeout（默认 60s），
        # 这里把真正的生图+发送丢到后台任务里跑，工具立即返回回执给 LLM，
        # 画完后再用 event.send 主动把图推到当前会话。
        task = asyncio.create_task(
            self._background_generate_and_send(event, prompt, ref)
        )
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

        ref_note = self.msg_tool_ref_note if ref else ""
        try:
            return self.msg_tool_dispatched.format(ref_note=ref_note)
        except (KeyError, IndexError):
            # 用户自定义文本里如果没写 {ref_note} 占位符也不报错
            return self.msg_tool_dispatched

    async def _background_generate_and_send(
        self,
        event: AstrMessageEvent,
        prompt: str,
        ref: str | None,
    ) -> None:
        """后台执行：生图 + 主动推送给当前会话。异常只记日志，不抛出。"""
        try:
            image_path = await self._generate_image(prompt, image_url=ref)
        except Exception as exc:
            logger.exception("image-2 background generation failed")
            try:
                await event.send(event.plain_result(self._format_failed(exc)))
            except Exception:
                logger.exception("image-2 send error notice failed")
            return
        try:
            await event.send(event.image_result(image_path))
        except Exception:
            logger.exception("image-2 background send failed")

    @filter.command("image2_config", alias={"生图2配置"})
    async def image2_config(self, event: AstrMessageEvent):
        """查看 image-2 插件当前配置摘要。"""
        masked_key = "未配置"
        if self.api_key:
            masked_key = self.api_key[:6] + "..." + self.api_key[-4:]
        yield event.plain_result(
            "Image-2 生图配置：\n"
            f"base_url: {self.base_url}\n"
            f"model: {self.model}\n"
            f"timeout: {self.timeout}s\n"
            f"api_key: {masked_key}"
        )

    async def _generate_image(self, prompt: str, image_url: str | None = None) -> str:
        """生图入口，自动对 502/504/stream disconnected 等瞬时错做重试。"""
        max_retry = 2
        delay = 3.0
        last_exc: Exception | None = None
        for attempt in range(max_retry + 1):
            try:
                return await self._generate_image_once(prompt, image_url)
            except Exception as exc:
                msg = str(exc)
                transient = (
                    "HTTP 502" in msg
                    or "HTTP 504" in msg
                    or "stream disconnected" in msg
                    or isinstance(exc, asyncio.TimeoutError)
                    or "ServerDisconnectedError" in type(exc).__name__
                )
                last_exc = exc
                if attempt < max_retry and transient:
                    logger.warning(
                        f"image-2 第 {attempt + 1} 次生图失败（瞬时错），{delay}s 后重试：{msg[:200]}"
                    )
                    await asyncio.sleep(delay)
                    delay *= 1.5
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    async def _generate_image_once(
        self, prompt: str, image_url: str | None = None
    ) -> str:
        """调 OpenAI 兼容的 /v1/images/generations 或 /v1/images/edits 端点生成图片。

        gpt-image-2 在 CLIProxyAPI/OpenAI 都只走 images.generations / images.edits，
        不支持 responses + image_generation tool 的方式。
        - 没有 image_url：走 /images/generations，body 用 JSON。
        - 有 image_url：走 /images/edits，body 用 JSON，images=[{image_url: ...}]，
          image_url 支持 http(s) URL 或 data:image/...;base64,... 形式。
        """
        if image_url:
            ref = await self._normalize_image_ref(image_url)
            url = f"{self.base_url}/images/edits"
            payload: dict[str, Any] = {
                "model": self.model,
                "prompt": prompt,
                "images": [{"image_url": ref}],
            }
        else:
            url = f"{self.base_url}/images/generations"
            payload = {
                "model": self.model,
                "prompt": prompt,
            }
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        timeout = aiohttp.ClientTimeout(total=self.timeout)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, headers=headers, json=payload) as resp:
                text = await resp.text()
                if resp.status >= 400:
                    raise RuntimeError(f"HTTP {resp.status}: {text[:600]}")
                try:
                    data = await resp.json()
                except Exception as exc:
                    raise RuntimeError(f"接口没有返回 JSON：{text[:300]}") from exc

        b64 = self._extract_b64(data)
        if not b64:
            raise RuntimeError(f"接口返回里没有图片数据：{str(data)[:600]}")

        image_bytes = base64.b64decode(b64)
        filename = f"image2_{int(time.time() * 1000)}.png"
        path = self.image_dir / filename
        path.write_bytes(image_bytes)
        return str(path)

    def _format_failed(self, exc: BaseException) -> str:
        """格式化生图失败提示语，支持 {error} 占位符。"""
        tpl = self.msg_generate_failed or "生成失败了：{error}"
        try:
            return tpl.format(error=exc)
        except (KeyError, IndexError):
            return f"{tpl} {exc}"

    async def _extract_event_image(self, event: AstrMessageEvent) -> str | None:
        """从当前消息事件里提取一张参考图，返回本地文件路径。

        覆盖：
        - 直接随消息发送的图片（OneBot/aiocqhttp 的 Image 段）
        - 引用消息里的第一张图片
        若无图片则返回 None。
        """
        msg_obj = getattr(event, "message_obj", None)
        chain = getattr(msg_obj, "message", None) if msg_obj else None
        if not chain:
            return None

        target: ImageComp | None = None
        for comp in chain:
            if isinstance(comp, ImageComp):
                target = comp
                break
            if isinstance(comp, ReplyComp):
                sub_chain = getattr(comp, "chain", None) or []
                for sub in sub_chain:
                    if isinstance(sub, ImageComp):
                        target = sub
                        break
                if target is not None:
                    break

        if target is None:
            return None
        try:
            local_path = await target.convert_to_file_path()
        except Exception as exc:
            logger.warning(f"image-2 转本地路径失败：{exc}")
            return None
        if local_path and Path(local_path).exists():
            return local_path
        return None

    async def _normalize_image_ref(self, ref: str) -> str:
        """把参考图引用规整成 data URL 或保留远端 http(s) URL。

        - data:image/...;base64,... 直接返回
        - http(s):// 直接返回（CPA/OpenAI 端会自行下载）
        - file:///、本地绝对/相对路径 → 读文件转 data URL
        """
        ref = ref.strip()
        if ref.startswith("data:"):
            return ref
        if ref.startswith("http://") or ref.startswith("https://"):
            return ref
        # file:// 协议头剥掉
        local_ref = ref
        if local_ref.startswith("file:///"):
            local_ref = local_ref[len("file://") :]  # 保留前导 /
        elif local_ref.startswith("file://"):
            local_ref = local_ref[len("file://") :]
        # 本地文件
        p = Path(local_ref)
        if p.exists() and p.is_file():
            suffix = p.suffix.lower().lstrip(".") or "png"
            mime = "image/jpeg" if suffix in ("jpg", "jpeg") else f"image/{suffix}"
            b64 = base64.b64encode(p.read_bytes()).decode("ascii")
            return f"data:{mime};base64,{b64}"
        raise RuntimeError(f"参考图引用无法识别：{ref[:120]}")

    def _extract_b64(self, data: Any) -> str | None:
        """从 Responses API 返回里把 image_generation_call 的 b64 抠出来。"""
        # 1. output[*] 里有 type == image_generation_call 的项，result 字段是 base64
        outputs = data.get("output") if isinstance(data, dict) else None
        if isinstance(outputs, list):
            for item in outputs:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "image_generation_call":
                    result = item.get("result") or item.get("b64_json")
                    if isinstance(result, str) and result:
                        return result
                # 兼容某些实现把图片塞在 content 里
                content = item.get("content")
                if isinstance(content, list):
                    for c in content:
                        if not isinstance(c, dict):
                            continue
                        if c.get("type") in ("output_image", "image"):
                            b64 = c.get("b64_json") or c.get("image_base64")
                            if isinstance(b64, str) and b64:
                                return b64
        # 2. 退化兼容：images/generations 风格的 data[*]
        items = data.get("data") if isinstance(data, dict) else None
        if isinstance(items, list) and items:
            first = items[0]
            if isinstance(first, dict):
                b64 = first.get("b64_json")
                if isinstance(b64, str) and b64:
                    return b64
        return None

    async def terminate(self):
        """Clean up background generation tasks when the plugin is unloaded."""
        if self._bg_tasks:
            logger.info("Cancelling %s image-2 background task(s)", len(self._bg_tasks))
            for task in self._bg_tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
            self._bg_tasks.clear()
        logger.info("astrbot_plugin_image2_gen terminated")
