"""基于 litellm 的统一 LLM Session.

LiteLLMSession 封装 litellm.completion()，用一套代码处理所有 LLM 提供商。
支持流式/非流式、工具调用、thinking/reasoning、历史管理等。
"""

from __future__ import annotations

import base64
import copy
import io
import json
import logging
import os
import threading
import time
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Dict, Generator, List, Optional
from urllib.parse import urlsplit

import litellm

from zero_agent.core.config import LLMBackendConfig
from zero_agent.core.exceptions import LLMError
from zero_agent.core.interruption import (
    append_interruption_marker,
    classify_interruption,
)
from zero_agent.llm.base import (
    MockResponse,
    extract_usage_metrics,
    normalize_stop_reason,
    prompt_total_tokens,
    usage_has_cache_metrics,
)
from zero_agent.llm.converters import msgs_claude_to_openai

_logger = logging.getLogger("zero_agent.llm.sessions")


def _redact_error(value: Any, secret: str = "") -> str:
    """Return an exception string safe for diagnostic logs."""
    text = str(value)
    if secret:
        text = text.replace(secret, "<redacted-api-key>")
    return text[:1000]


def _trace_response_output(response: MockResponse) -> dict[str, Any]:
    """Build one consistent response payload for Langfuse."""
    return {
        "content": response.content,
        "thinking": response.thinking,
        "tool_calls": [
            {
                "name": tc.function.name,
                "arguments": tc.function.arguments,
                "id": tc.id,
            }
            for tc in response.tool_calls
        ],
        "stop_reason": response.stop_reason,
    }


def _usage_from_chunk(chunk: Any) -> Any:
    """Return usage for a stream chunk, restoring cache fields if possible.

    litellm normalizes provider usage into its own ``Usage`` model.  OpenAI
    compatible relays (e.g. oai.sb / deepseek) expose cache metrics either as
    top-level fields (``prompt_cache_hit_tokens`` / ``prompt_cache_miss_tokens``)
    or nested under ``prompt_tokens_details.cached_tokens``.  litellm keeps
    those values on the typed model only when the nested object is non-empty,
    so we re-read any raw usage dict attached to the chunk and re-merge cache
    fields that were dropped.

    The original usage object is returned unchanged when no recovery happened,
    which keeps existing callers' identity expectations intact.
    """
    usage = getattr(chunk, "usage", None)
    if usage is None:
        return None

    raw_candidates: List[Any] = []
    model_extra = getattr(chunk, "model_extra", None) or {}
    raw_usage = model_extra.get("usage")
    if isinstance(raw_usage, dict):
        raw_candidates.append(raw_usage)
    elif hasattr(raw_usage, "model_dump"):
        raw_candidates.append(raw_usage.model_dump())
    provider_specific = getattr(chunk, "provider_specific_fields", None)
    if isinstance(provider_specific, dict):
        raw_candidates.append(provider_specific)

    if not raw_candidates:
        return usage

    try:
        if hasattr(usage, "model_dump"):
            data = usage.model_dump()
        elif hasattr(usage, "dict"):
            data = usage.dict()
        else:
            data = dict(vars(usage)) if hasattr(usage, "__dict__") else usage
    except Exception:
        return usage
    if not isinstance(data, dict):
        return usage

    recovered = False
    cache_keys = (
        "prompt_cache_hit_tokens",
        "prompt_cache_miss_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
    )
    for raw in raw_candidates:
        if not isinstance(raw, dict):
            continue
        ptd = raw.get("prompt_tokens_details")
        if isinstance(ptd, dict) and ptd.get("cached_tokens") is not None:
            if not isinstance(data.get("prompt_tokens_details"), dict):
                data["prompt_tokens_details"] = {}
            data["prompt_tokens_details"]["cached_tokens"] = ptd["cached_tokens"]
            recovered = True
        for key in cache_keys:
            if raw.get(key) is not None and data.get(key) is None:
                data[key] = raw[key]
                recovered = True
    return data if recovered else usage


_DEFAULT_IMAGE_MAX_BYTES = 500_000
_JPEG_IMAGE_QUALITY = 80
_JPEG_QUALITY_STEPS = (70, 60, 50, 40)
_IMAGE_SCALE_STEPS = (0.75, 0.5, 0.35, 0.25)
_MIN_IMAGE_EDGE = 100


def _encode_image(image: Any, fmt: str, quality: Optional[int] = None) -> bytes:
    """Encode one Pillow image candidate, returning empty bytes on failure."""
    output = io.BytesIO()
    try:
        if fmt == "JPEG":
            image.convert("RGB").save(
                output,
                format=fmt,
                quality=quality or _JPEG_IMAGE_QUALITY,
                optimize=True,
            )
        else:
            image.save(output, format=fmt, optimize=True)
    except Exception:
        return b""
    return output.getvalue()


def _image_has_alpha(image: Any) -> bool:
    """Whether encoding as JPEG would lose visible transparency."""
    return image.mode in ("RGBA", "LA") or (
        image.mode == "P" and "transparency" in getattr(image, "info", {})
    )


def _image_to_data_url(
    image_input: str | Path | Any,
    max_pixels: int,
    max_bytes: int = _DEFAULT_IMAGE_MAX_BYTES,
) -> str:
    """Convert a path or PIL image to a provider-compatible data URL.

    Mirrors the useful parts of omp's image pipeline instead of blindly
    converting everything to JPEG:

    - tiny images already within the pixel/byte budget keep their original
      PNG/JPEG bytes (screenshots and line art stay lossless);
    - images with alpha stay PNG (JPEG would turn transparency black);
    - larger images try PNG vs JPEG and keep the smaller, then lower JPEG
      quality and dimensions until the byte budget is met.
    """
    try:
        from PIL import Image
    except ImportError as exc:
        raise LLMError("Vision requires Pillow; install zero-agent[memory]") from exc

    original_bytes: Optional[bytes] = None
    original_mime: Optional[str] = None
    if isinstance(image_input, (str, Path)):
        raw = Path(image_input).read_bytes()
        with Image.open(io.BytesIO(raw)) as opened:
            image = opened.copy()
            fmt = (opened.format or "").upper()
            original_mime = Image.MIME.get(fmt)
        original_bytes = raw
    elif hasattr(image_input, "size") and hasattr(image_input, "save"):
        image = image_input
    else:
        raise TypeError("image_input must be an image path or PIL Image")

    width, height = image.size
    within_pixels = max_pixels <= 0 or width * height <= max_pixels
    if (
        original_bytes
        and original_mime in ("image/png", "image/jpeg")
        and within_pixels
        and max_bytes > 0
        and len(original_bytes) <= max_bytes // 4
    ):
        encoded = base64.b64encode(original_bytes).decode("ascii")
        return f"data:{original_mime};base64,{encoded}"

    if not within_pixels:
        scale = (max_pixels / (width * height)) ** 0.5
        image = image.resize(
            (max(1, int(width * scale)), max(1, int(height * scale))),
            Image.Resampling.LANCZOS,
        )

    has_alpha = _image_has_alpha(image)
    if has_alpha and image.mode not in ("RGBA", "LA"):
        image = image.convert("RGBA")

    def encode_candidates(target: Any) -> list[tuple[bytes, str]]:
        candidates: list[tuple[bytes, str]] = []
        png = _encode_image(target, "PNG")
        if png:
            candidates.append((png, "image/png"))
        if not has_alpha:
            jpeg = _encode_image(target, "JPEG", _JPEG_IMAGE_QUALITY)
            if jpeg:
                candidates.append((jpeg, "image/jpeg"))
        return candidates

    candidates = encode_candidates(image)
    if not candidates:
        raise LLMError("Vision image preparation failed: no usable encoder")
    best_bytes, best_mime = min(candidates, key=lambda item: len(item[0]))

    def fits() -> bool:
        return max_bytes <= 0 or len(best_bytes) <= max_bytes

    if not fits() and not has_alpha:
        for quality in _JPEG_QUALITY_STEPS:
            jpeg = _encode_image(image, "JPEG", quality)
            if jpeg and (not best_bytes or len(jpeg) < len(best_bytes)):
                best_bytes, best_mime = jpeg, "image/jpeg"
            if fits():
                break

    if not fits():
        for scale in _IMAGE_SCALE_STEPS:
            width, height = image.size
            target_width = int(width * scale)
            target_height = int(height * scale)
            if target_width < _MIN_IMAGE_EDGE or target_height < _MIN_IMAGE_EDGE:
                break
            if target_width >= width and target_height >= height:
                continue
            resized = image.resize(
                (target_width, target_height),
                Image.Resampling.LANCZOS,
            )
            for candidate, mime in encode_candidates(resized):
                if len(candidate) < len(best_bytes):
                    best_bytes, best_mime = candidate, mime
            if fits():
                break

    encoded = base64.b64encode(best_bytes).decode("ascii")
    return f"data:{best_mime};base64,{encoded}"


@lru_cache(maxsize=32)
def _image_ref_to_data_url(
    path: str,
    max_pixels: int,
    max_bytes: int,
    mtime_ns: int,
    size: int,
) -> str:
    """Encode one on-disk image reference, cached by path+mtime+size.

    The cache keeps repeated turns over the same attachment from re-encoding
    the image every request. History still stores only the path.
    """
    return _image_to_data_url(path, max_pixels, max_bytes)


def _vision_messages_for_provider(
    messages: List[Dict[str, Any]],
    provider: str,
) -> List[Dict[str, Any]]:
    """Convert OpenAI image content to Anthropic content blocks when needed."""
    if provider.lower() != "anthropic":
        return messages
    converted: List[Dict[str, Any]] = []
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            converted.append(message)
            continue
        blocks = []
        for part in content:
            if not isinstance(part, dict):
                blocks.append(part)
                continue
            if part.get("type") == "text":
                blocks.append(part)
            elif part.get("type") == "image_url":
                url = (part.get("image_url") or {}).get("url", "")
                if url.startswith("data:") and ";base64," in url:
                    metadata, data = url.split(";base64,", 1)
                    media_type = metadata[5:] or "image/jpeg"
                    blocks.append({
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": media_type,
                            "data": data,
                        },
                    })
                else:
                    blocks.append(part)
            else:
                # Keep tool_result/tool_use and other provider blocks intact;
                # this converter now runs on full chat history, not just the
                # stateless vision request.
                blocks.append(part)
        converted.append({**message, "content": blocks})
    return converted


def _api_host(api_base: str) -> str:
    """Return only the host portion of an API base URL."""
    try:
        return urlsplit(str(api_base)).netloc or "<unknown>"
    except ValueError:
        return "<invalid>"



def _model_cost_map_path(path: str | os.PathLike[str] | None = None) -> Path | None:
    raw = str(path) if path else os.environ.get("ZA_LITELLM_MODEL_COST_MAP")
    if raw:
        return Path(raw).expanduser()
    return None


def register_model_cost_map(path: str | os.PathLike[str] | None = None) -> bool:
    """Overlay LiteLLM's bundled cost map with a configured local cache."""
    resolved = _model_cost_map_path(path)
    if resolved is None or not resolved.is_file():
        return False

    try:
        data = json.loads(resolved.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return False
        try:
            from litellm.litellm_core_utils.get_model_cost_map import (
                _expand_model_aliases,
            )

            data = _expand_model_aliases(data)
        except Exception:
            pass

        litellm.model_cost.update(data)
        if hasattr(litellm, "add_known_models"):
            litellm.add_known_models(model_cost_map=data)

        try:
            from litellm.utils import _invalidate_model_cost_lowercase_map

            _invalidate_model_cost_lowercase_map()
        except Exception:
            pass
    except Exception:
        return False

    return True


litellm.suppress_debug_info = True


class LiteLLMSession:
    """基于 litellm 的统一 LLM 会话.

    封装 litellm.completion()，自动处理:
    - 提供商路由（Anthropic / OpenAI / DeepSeek / 等）
    - 流式和非流式响应
    - 原生工具调用
    - 消息历史管理
    - 上下文窗口裁剪

    Attributes:
        config: LLM 后端配置.
        history: 对话历史列表（OpenAI 消息格式）.
        system: 系统提示词.
        name: 会话名称（后端别名）.
    """

    def __init__(
        self,
        config: LLMBackendConfig,
        log_dir: Optional[str] = None,
        sessions_dir: Optional[str] = None,
        session_log_path: Optional[str] = None,
        tracer: Any | None = None,
    ) -> None:
        """初始化 LLM 会话.

        Args:
            config: 单个 LLM 后端的配置.
            log_dir: LLM 调用日志输出目录，None 时不记录.
            sessions_dir: 会话历史日志目录，None 时不记录.
            tracer: Optional Langfuse tracer for concrete completion calls.
        """
        self.config = config
        self._tracer = tracer
        self._history: List[Dict[str, Any]] = []
        self._completed_task_pairs_cache: List[tuple[str, str]] = []
        self.lock = threading.Lock()
        self.system = ""
        self.name = config.name or config.model
        self._context_window = config.context_window
        # DeepSeek 模型有更大的上下文窗口；先抬高窗口，预算才能按最终窗口推导。
        if "deepseek" in config.model.lower():
            self._context_window = max(self._context_window, 70000)
        configured_budget = getattr(config, "context_budget_tokens", None)
        if configured_budget is not None:
            self._context_budget_tokens = max(1000, int(configured_budget))
        else:
            # Use half the window so trimming starts well before the model limit
            # while leaving room for the current turn and tool schemas.
            self._context_budget_tokens = max(10000, int(self._context_window * 0.5))
        self._context_budget_configured = configured_budget is not None
        self._tool_output_max_chars = max(
            200,
            int(getattr(config, "tool_output_max_chars", 4000) or 4000),
        )
        self._log_dir = log_dir
        self._sessions_dir = sessions_dir
        self._session_log_path = session_log_path
        self._response_log_closed = False
        self._response_log_lock = threading.Lock()
        self.temperature = config.temperature
        self.max_tokens = config.max_tokens
        self.tools: Optional[List[Dict[str, Any]]] = None
        self._last_tools_json = ""

        # 资源使用追踪
        self._total_input_tokens: int = 0
        self._total_output_tokens: int = 0
        self._total_cache_read_tokens: int = 0
        self._total_cache_creation_tokens: int = 0
        self._total_cache_miss_tokens: int = 0
        self._total_cached_tokens: int = 0
        self._total_requests: int = 0
        self._cache_metrics_available: bool = False
        self._last_prompt_tokens: int = 0
        self._trim_keep_rate = 0.5

    @property
    def supports_native_images(self) -> bool:
        """Whether this session can carry image blocks in normal chat."""
        return bool(getattr(self.config, "vision", False))

    @property
    def history(self) -> List[Dict[str, Any]]:
        return self._history

    @history.setter
    def history(self, value: List[Dict[str, Any]]) -> None:
        # Explicit history replacement (/new, restore, backend migration) must
        # invalidate completed-pair state derived from the previous history.
        self._history = value
        self._completed_task_pairs_cache = []

    def _start_generation(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]],
        *,
        stream: bool,
        model: Optional[str] = None,
        input_value: Any = None,
    ) -> Any:
        """Start one best-effort generation observation."""
        if self._tracer is None:
            return None
        try:
            return self._tracer.start_generation(
                name="llm-call",
                model=model or self.config.model,
                input=input_value
                if input_value is not None
                else {"messages": messages, "tools": tools or []},
                model_parameters={
                    "temperature": self.config.temperature,
                    "stream": stream,
                    "max_tokens": self.config.max_tokens,
                },
            )
        except Exception:
            _logger.warning("Langfuse generation creation failed", exc_info=True)
            return None

    def _finish_generation(
        self,
        observation: Any,
        *,
        output: Any,
        usage: Any,
        level: Optional[str] = None,
        status_message: Optional[str] = None,
    ) -> None:
        """Finish one best-effort generation observation."""
        if observation is None or self._tracer is None:
            return
        try:
            self._tracer.finish_generation(
                observation,
                output=output,
                usage=usage,
                level=level,
                status_message=status_message,
            )
        except Exception:
            _logger.warning("Langfuse generation finalization failed", exc_info=True)

    def reset_tool_protocol_cache(self) -> None:
        """Clear the text-tool protocol marker."""
        self._last_tools_json = ""

    @property
    def log_path(self) -> str | None:
        if self._session_log_path:
            return self._session_log_path
        if self._sessions_dir:
            return os.path.join(
                os.path.abspath(self._sessions_dir),
                f"model_responses_{os.getpid()}.txt",
            )
        return None

    @log_path.setter
    def log_path(self, value: str | None) -> None:
        self._session_log_path = value


    def close_response_log(self) -> None:
        """Permanently disable response-log writes for this session."""
        with self._response_log_lock:
            self._response_log_closed = True
            self._session_log_path = None
    @property
    def last_tools(self) -> str:
        """Text-tool protocol marker; native-only mode leaves it empty."""
        return self._last_tools_json

    @last_tools.setter
    def last_tools(self, value: str) -> None:
        """Set the text-tool protocol marker."""
        self._last_tools_json = value

    def chat(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        *,
        transform: Optional[Callable[[Any], Any]] = None,
    ) -> Generator[str, None, MockResponse]:
        """发送消息到 LLM 并获取流式响应.

        ``transform`` 接收 :class:`LlmRequest`，在完整历史组装完成、provider
        转换之前执行。原始消息先进入 history，变换只作用于本次 wire 请求，
        因此插件改写不会污染后续轮次。
        """
        request_started = time.monotonic()
        with self.lock:
            normalized_messages = self._normalize_incoming_messages(messages)
            self.history.extend(normalized_messages)
            self._trim_history()
            history_messages = self._history_without_session_system()
            system_prompt = self.system

        if transform is not None:
            # 只把当前轮消息交给插件，前缀历史保持原对象；这样既隔离了
            # 跨轮状态，也不必每轮深拷贝整段历史。
            current_count = min(len(normalized_messages), len(history_messages))
            if current_count:
                prior = history_messages[:-current_count]
                current = history_messages[-current_count:]
            else:
                prior, current = history_messages, []
            current, tools, system_prompt = self._apply_request_transform(
                current, tools, transform, system_prompt,
            )
            full_messages: List[Dict[str, Any]] = []
            if system_prompt:
                full_messages.append(
                    {"role": "system", "content": system_prompt},
                )
            full_messages.extend(prior)
            full_messages.extend(current)
        else:
            full_messages = self._assemble_messages()
        full_messages = self._prepare_messages(full_messages)

        tools = self._sanitize_tools(tools)
        _logger.info(
            "llm_request backend=%s model=%s api_host=%s stream=%s messages=%d tools=%d",
            self.name,
            self.config.model,
            _api_host(self.config.api_base),
            bool(self.config.stream),
            len(normalized_messages),
            len(tools or []),
        )
        prompt_log = json.dumps(full_messages, ensure_ascii=False, indent=2)
        if self.config.api_key:
            prompt_log = prompt_log.replace(
                self.config.api_key,
                "<redacted-api-key>",
            )
        self._write_llm_log("Prompt", prompt_log)

        try:
            if self.config.stream:
                mock = yield from self._stream_chat(full_messages, tools)
            else:
                mock = yield from self._sync_chat(full_messages, tools)

            elapsed_ms = round((time.monotonic() - request_started) * 1000, 1)
            _logger.info(
                "llm_response backend=%s model=%s elapsed_ms=%s stop_reason=%s tool_calls=%d",
                self.name,
                self.config.model,
                elapsed_ms,
                mock.stop_reason,
                len(mock.tool_calls or []),
            )
            resp_log = {
                "content": mock.content[:2000] if mock.content else "",
                "tool_calls": [
                    {"name": tc.function.name, "arguments": tc.function.arguments[:500]}
                    for tc in (mock.tool_calls or [])
                ],
                "thinking": mock.thinking[:500] if mock.thinking else "",
                "stop_reason": mock.stop_reason,
            }
            self._write_llm_log("Response", json.dumps(resp_log, ensure_ascii=False, indent=2))
            self._write_model_response_log(messages, mock)
            return mock
        except Exception as e:
            elapsed_ms = round((time.monotonic() - request_started) * 1000, 1)
            safe_error = _redact_error(e, self.config.api_key)
            _logger.error(
                "llm_failure backend=%s model=%s api_host=%s elapsed_ms=%s error_type=%s error=%s",
                self.name,
                self.config.model,
                _api_host(self.config.api_base),
                elapsed_ms,
                type(e).__name__,
                safe_error,
            )
            self._write_llm_log(
                "Failure",
                json.dumps(
                    {
                        "backend": self.name,
                        "model": self.config.model,
                        "api_host": _api_host(self.config.api_base),
                        "elapsed_ms": elapsed_ms,
                        "error_type": type(e).__name__,
                        "error": safe_error,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
            )
            raise LLMError(
                f"LLM 调用失败 [{self.name}]: {safe_error}"
            ) from e

    def _stream_chat(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]],
    ) -> Generator[str, None, MockResponse]:
        """流式调用 LLM.

        Yields:
            逐块文本内容.

        Returns:
            聚合后的 MockResponse.
        """
        kwargs = self._build_completion_kwargs(messages, tools, stream=True)
        generation = self._start_generation(messages, tools, stream=True)
        generation_finished = False
        stream_error: Optional[BaseException] = None
        collected_content = ""
        collected_thinking = ""
        collected_tool_calls: Dict[int, Dict[str, Any]] = {}
        final_response = None
        final_stop_reason: Any = None
        stream_interrupted = False
        stream_chunks: List[Any] = []

        def finish_generation(
            output: Any,
            usage: Any,
            level: Optional[str] = None,
            status_message: Optional[str] = None,
        ) -> None:
            nonlocal generation_finished
            if generation_finished:
                return
            generation_finished = True
            self._finish_generation(
                generation,
                output=output,
                usage=usage,
                level=level,
                status_message=status_message,
            )

        try:
            response = litellm.completion(**kwargs)
            try:
                for chunk in response:
                    stream_chunks.append(chunk)
                    final_response = chunk
                    try:
                        choice = chunk.choices[0]
                        delta = (
                            choice.delta
                            if hasattr(choice, "delta") and choice.delta
                            else None
                        )

                        if delta:
                            if hasattr(delta, "content") and delta.content:
                                collected_content += delta.content
                                yield delta.content

                            if (
                                hasattr(delta, "reasoning_content")
                                and delta.reasoning_content
                            ):
                                collected_thinking += delta.reasoning_content

                            if hasattr(delta, "tool_calls") and delta.tool_calls:
                                for tc_delta in delta.tool_calls:
                                    idx = (
                                        tc_delta.index
                                        if hasattr(tc_delta, "index")
                                        else 0
                                    )
                                    if idx not in collected_tool_calls:
                                        collected_tool_calls[idx] = {
                                            "id": "",
                                            "name": "",
                                            "arguments": "",
                                        }
                                    tc = collected_tool_calls[idx]
                                    if hasattr(tc_delta, "id") and tc_delta.id:
                                        tc["id"] = tc_delta.id
                                    if (
                                        hasattr(tc_delta, "function")
                                        and tc_delta.function
                                    ):
                                        if (
                                            hasattr(tc_delta.function, "name")
                                            and tc_delta.function.name
                                        ):
                                            tc["name"] = tc_delta.function.name
                                        if (
                                            hasattr(tc_delta.function, "arguments")
                                            and tc_delta.function.arguments
                                        ):
                                            tc["arguments"] += tc_delta.function.arguments

                        if hasattr(choice, "finish_reason") and choice.finish_reason:
                            final_stop_reason = choice.finish_reason
                    except (AttributeError, IndexError):
                        continue
            except Exception as exc:
                stream_error = exc
                stream_interrupted = True
                if collected_content:
                    collected_content += "\n[!!! 流异常中断"

            if collected_content and final_response:
                try:
                    if not final_response.choices[0].message:
                        pass
                except Exception:
                    pass

            mock = MockResponse.from_litellm_response(
                final_response,
                streamed_text=collected_content,
            )
            if stream_interrupted:
                if not mock.content:
                    mock.content = ""
                mock.content = append_interruption_marker(mock.content, "incomplete")
                mock.stop_reason = "stream_interrupted"
            else:
                interruption = classify_interruption(mock)
                if interruption:
                    mock.content = append_interruption_marker(
                        mock.content,
                        interruption.kind,
                    )

            if not mock.thinking and collected_thinking:
                mock.thinking = collected_thinking

            if not mock.tool_calls and collected_tool_calls:
                from zero_agent.llm.base import MockFunction, MockToolCall

                mock.tool_calls = [
                    MockToolCall(
                        function=MockFunction(
                            name=tc["name"],
                            arguments=tc["arguments"],
                        ),
                        id=tc["id"],
                    )
                    for _, tc in sorted(collected_tool_calls.items())
                ]
                if not classify_interruption(mock):
                    mock.stop_reason = "tool_use"

            if not stream_interrupted:
                has_tool_calls = bool(mock.tool_calls)
                stop_source = final_stop_reason or mock.stop_reason
                mock.stop_reason = normalize_stop_reason(
                    stop_source,
                    has_tool_calls=has_tool_calls,
                )
            mock.usage = next(
                (
                    usage
                    for usage in (
                        _usage_from_chunk(chunk)
                        for chunk in reversed(stream_chunks)
                    )
                    if usage
                ),
                _usage_from_chunk(final_response),
            )
            mock.tool_protocol = "native"

            finish_generation(
                output=_trace_response_output(mock),
                usage=mock.usage,
                level="ERROR" if stream_error is not None else None,
                status_message=(
                    _redact_error(stream_error, self.config.api_key)
                    if stream_error is not None
                    else None
                ),
            )

            self._record_usage(
                mock.usage,
                streamed_text=collected_content,
            )
            # A timed-out or interrupted stream is visible to the UI, but it is
            # not a valid assistant turn. Keeping it in history causes the next
            # retry to replay partial tool JSON and steadily amplifies context.
            if classify_interruption(mock) is None:
                self._record_assistant(mock)
            return mock
        except BaseException as exc:
            finish_generation(
                output={"content": collected_content} if collected_content else None,
                usage=_usage_from_chunk(final_response),
                level="ERROR",
                status_message=_redact_error(exc, self.config.api_key),
            )
            raise

    def _sync_chat(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]],
    ) -> Generator[str, None, MockResponse]:
        """非流式调用 LLM."""
        kwargs = self._build_completion_kwargs(messages, tools, stream=False)
        generation = self._start_generation(messages, tools, stream=False)
        try:
            response = litellm.completion(**kwargs)
            mock = MockResponse.from_litellm_response(response)
            interruption = classify_interruption(mock)
            if interruption:
                mock.content = append_interruption_marker(mock.content, interruption.kind)
            self._finish_generation(
                generation,
                output=_trace_response_output(mock),
                usage=mock.usage,
            )
            yield mock.content
            self._record_usage(mock.usage)
            if interruption is None:
                self._record_assistant(mock)
            return mock
        except Exception as exc:
            self._finish_generation(
                generation,
                output=None,
                usage=None,
                level="ERROR",
                status_message=_redact_error(exc, self.config.api_key),
            )
            raise

    def vision(
        self,
        image_input: str | Path | Any,
        prompt: str = "详细描述这张图片的内容",
        *,
        max_pixels: Optional[int] = None,
        timeout: Optional[int] = None,
    ) -> str:
        """Send one image request through this configured backend.

        Args:
            image_input: Image path or PIL image object.
            prompt: Text instruction accompanying the image.
            max_pixels: Optional local resize ceiling.
            timeout: Optional request timeout override in seconds.

        Returns:
            The text returned by the configured vision model.

        Raises:
            LLMError: If the backend is text-only, image preparation fails,
                or the provider returns an invalid/error response.
        """
        if not self.config.vision:
            raise LLMError(f"LLM backend '{self.name}' does not support vision")

        try:
            image_url = _image_to_data_url(
                image_input,
                max_pixels or self.config.vision_max_pixels,
                int(getattr(self.config, "vision_max_bytes", 0) or 0),
            )
        except LLMError:
            raise
        except Exception as exc:
            raise LLMError(f"Vision image preparation failed: {exc}") from exc

        content = [
            {"type": "text", "text": prompt or "详细描述这张图片的内容"},
            {
                "type": "image_url",
                "image_url": {
                    "url": image_url,
                    "detail": self.config.vision_detail,
                },
            },
        ]
        messages = _vision_messages_for_provider(
            [{"role": "user", "content": content}],
            self.config.provider,
        )
        kwargs = self._build_completion_kwargs(messages, tools=None, stream=False)
        vision_model = self.config.vision_model or self.config.model
        kwargs["model"] = vision_model
        if self.config.vision_max_tokens:
            kwargs["max_tokens"] = self.config.vision_max_tokens
        if timeout is not None:
            kwargs["timeout"] = timeout

        generation = self._start_generation(
            messages,
            None,
            stream=False,
            model=vision_model,
            input_value={"messages": messages},
        )
        try:
            response = litellm.completion(**kwargs)
            message = response.choices[0].message
            text = getattr(message, "content", "")
            if isinstance(text, list):
                text = "".join(
                    str(part.get("text", ""))
                    for part in text
                    if isinstance(part, dict) and part.get("type") == "text"
                )
            if not text:
                raise ValueError("vision response did not contain text")
            result = str(text)
            self._finish_generation(
                generation,
                output={"content": result},
                usage=getattr(response, "usage", None),
            )
            return result
        except Exception as exc:
            safe_error = _redact_error(exc, self.config.api_key)
            self._finish_generation(
                generation,
                output=None,
                usage=None,
                level="ERROR",
                status_message=safe_error,
            )
            raise LLMError(f"Vision call failed [{self.name}]: {safe_error}") from exc

    def _build_completion_kwargs(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]],
        stream: bool,
    ) -> Dict[str, Any]:
        """构建传递给 litellm.completion() 的参数.

        Args:
            messages: 消息列表.
            tools: 工具 schema 列表.
            stream: 是否流式.

        Returns:
            litellm.completion() 的关键字参数字典.
        """
        messages = self._provider_messages(messages)

        kwargs: Dict[str, Any] = {
            "model": self.config.model,
            "messages": messages,
            "stream": stream,
            "api_key": self.config.api_key,
            "api_base": self.config.api_base,
            "temperature": self.config.temperature,
        }
        if self.config.litellm_settings:
            kwargs.update(self.config.litellm_settings)
        if self.config.provider:
            kwargs["custom_llm_provider"] = self.config.provider

        # OpenAI 兼容 provider 流式请求需显式请求 usage chunk（cache 指标依赖它）。
        # 未显式请求时 litellm 默认丢弃流式 usage，导致 _record_usage 收不到
        # cache 字段、前端 Cache 显示 n/a（方案 A 修复的一部分）。
        if stream and (self.config.provider or "").lower() == "openai":
            kwargs.setdefault("stream_options", {}).setdefault("include_usage", True)

        if self.config.max_tokens:
            kwargs["max_tokens"] = self.config.max_tokens

        # Tool schema 缓存：Anthropic 原生与 Claude relay 都标记最后一个 tool。
        provider = (self.config.provider or "").lower()
        if tools and ("anthropic" in provider or "claude" in provider):
            tools = list(tools)
            if tools:
                tools[-1] = {**tools[-1], "cache_control": {"type": "ephemeral"}}

        if tools:
            kwargs["tools"] = tools

        if self.config.max_retries:
            kwargs["num_retries"] = self.config.max_retries

        if self.config.connect_timeout:
            import httpx
            kwargs["timeout"] = httpx.Timeout(
                timeout=self.config.read_timeout,
                connect=self.config.connect_timeout,
            )

        if self.config.proxy:
            # 设置环境变量供 litellm httpx 客户端使用（trust_env=True）
            os.environ["HTTP_PROXY"] = self.config.proxy
            os.environ["HTTPS_PROXY"] = self.config.proxy

        # 自定义 HTTP 标头（CC relay 等场景）
        if self.config.extra_headers:
            kwargs["extra_headers"] = self.config.extra_headers

        # service_tier (OpenAI)
        if self.config.service_tier:
            kwargs["service_tier"] = self.config.service_tier

        # SSL 验证
        if not self.config.verify:
            kwargs["ssl_verify"] = False

        # Claude thinking 支持
        # Explicit thinking configuration is forwarded to compatible relays.
        if self.config.thinking_type:
            thinking = {"type": self.config.thinking_type}
            if self.config.thinking_type == "enabled" and self.config.thinking_budget_tokens:
                thinking["budget_tokens"] = self.config.thinking_budget_tokens
            kwargs["thinking"] = thinking

        # reasoning_effort (OpenAI o-series, Claude 等)
        if self.config.reasoning_effort:
            kwargs["reasoning_effort"] = self.config.reasoning_effort

        # Responses API 模式
        if self.config.api_mode and self.config.api_mode != "chat_completions":
            kwargs["api_mode"] = self.config.api_mode

        return kwargs

    # Keep the wire payload bounded: old attachments stay as path markers but
    # are not re-encoded into every request.
    _MAX_CONTEXT_IMAGES = 4

    @staticmethod
    def _content_has_marker(msg: Dict[str, Any], marker: str) -> bool:
        content = msg.get("content")
        if isinstance(content, str):
            return marker in content
        if isinstance(content, list):
            return any(
                isinstance(part, dict)
                and part.get("type") == "text"
                and marker in str(part.get("text") or "")
                for part in content
            )
        return False

    def _expand_image_refs(
        self,
        messages: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Expand path-only image refs into provider image blocks.

        History keeps ``{"type": "image_ref", "path": ...}``; the base64 data
        URL exists only in the outgoing request. Text-only backends get the
        path marker instead, so the ``vision`` tool remains the fallback.
        """
        image_msg_indices = [
            index
            for index, msg in enumerate(messages)
            if isinstance(msg.get("content"), list)
            and any(
                isinstance(part, dict) and part.get("type") == "image_ref"
                for part in msg["content"]
            )
        ]
        if not image_msg_indices:
            return messages
        last_image_index = image_msg_indices[-1]

        vision_enabled = bool(getattr(self.config, "vision", False))
        max_pixels = int(getattr(self.config, "vision_max_pixels", 0) or 0)
        max_bytes = int(getattr(self.config, "vision_max_bytes", 0) or 0)
        detail = str(getattr(self.config, "vision_detail", "auto") or "auto")
        older_remaining = sum(
            1
            for index, msg in enumerate(messages)
            if index != last_image_index
            and isinstance(msg.get("content"), list)
            for part in msg["content"]
            if isinstance(part, dict) and part.get("type") == "image_ref"
        )
        expanded: List[Dict[str, Any]] = []

        for index, msg in enumerate(messages):
            content = msg.get("content")
            if not isinstance(content, list):
                expanded.append(msg)
                continue

            new_content: List[Any] = []
            changed = False
            for part in content:
                if not isinstance(part, dict) or part.get("type") != "image_ref":
                    new_content.append(part)
                    continue

                changed = True
                is_latest = index == last_image_index
                keep = is_latest or older_remaining <= self._MAX_CONTEXT_IMAGES
                if not is_latest:
                    older_remaining -= 1
                path = str(part.get("path") or "")
                marker = f"[image:{path}]"

                if not keep or not vision_enabled:
                    if not self._content_has_marker(msg, marker):
                        new_content.append({"type": "text", "text": marker})
                    continue

                try:
                    info = os.stat(path)
                    url = _image_ref_to_data_url(
                        path,
                        int(part.get("max_pixels") or max_pixels),
                        int(part.get("max_bytes") or max_bytes),
                        int(info.st_mtime_ns),
                        int(info.st_size),
                    )
                except Exception as exc:
                    _logger.warning(
                        "Failed to expand image ref path=%s: %s",
                        path,
                        _redact_error(exc, self.config.api_key),
                    )
                    new_content.append({
                        "type": "text",
                        "text": f"[image unavailable: {path}]",
                    })
                    continue

                new_content.append({
                    "type": "image_url",
                    "image_url": {
                        "url": url,
                        "detail": str(part.get("detail") or detail),
                    },
                })

            expanded.append({**msg, "content": new_content} if changed else msg)

        return expanded

    def _provider_messages(self, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Return messages in the wire format expected by the configured API."""
        provider = (self.config.provider or "").lower()
        api_mode = self.config.api_mode or "chat_completions"
        messages = self._expand_image_refs(messages)
        if provider == "anthropic":
            return _vision_messages_for_provider(messages, provider)
        if api_mode == "chat_completions":
            return self._fix_messages(msgs_claude_to_openai(messages))
        return messages

    def _assemble_messages(self) -> List[Dict[str, Any]]:
        """从历史组装原始消息列表（system + history，不做 provider 修复）."""
        messages: List[Dict[str, Any]] = []
        if self.system:
            messages.append({"role": "system", "content": self.system})
        messages.extend(self._history_without_session_system())
        return messages

    def _prepare_messages(
        self,
        messages: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """修复消息格式并标记缓存，准备发送给 provider."""
        messages = self._fix_messages(messages)

        # 标记 Anthropic 缓存
        messages = self._stamp_cache_markers(
            messages, provider=self.config.provider,
        )

        return messages

    def _build_messages(self) -> List[Dict[str, Any]]:
        """从历史构建完整的消息列表，包含 system prompt.

        自动修复消息格式并标记缓存.

        Returns:
            完整的消息列表.
        """
        return self._prepare_messages(self._assemble_messages())

    def _apply_request_transform(
        self,
        current_messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]],
        transform: Callable[[Any], Any],
        system_prompt: Optional[str],
    ) -> tuple[List[Dict[str, Any]], Optional[List[Dict[str, Any]]], Optional[str]]:
        """对当前轮消息应用扩展变换，不影响 history.

        Args:
            current_messages: 本轮的原始消息（history 尾部）.
            tools: 工具 schema 列表.
            transform: ``ExtensionRuntime.run_llm_request``.
            system_prompt: 当前 system prompt.

        Returns:
            ``(变换后的本轮消息, 变换后的工具 schema, 变换后的 system prompt)``.
        """
        from zero_agent.extensions.events import LlmRequest

        request = LlmRequest(
            model=self.config.model,
            messages=copy.deepcopy(current_messages),
            tools=copy.deepcopy(list(tools or [])),
            system_prompt=system_prompt,
        )
        updated = transform(request)
        if not isinstance(updated, LlmRequest):
            return current_messages, tools, system_prompt

        return list(updated.messages), updated.tools, updated.system_prompt

    @staticmethod
    def _completed_task_pairs(history: List[Dict[str, Any]]) -> List[tuple[str, str]]:
        """Recover completed exchanges, including histories saved before compaction."""
        if history and len(history) % 2 == 0 and all(
            history[i].get("role") == "user"
            and history[i + 1].get("role") == "assistant"
            and not history[i + 1].get("tool_calls")
            and "### [WORKING MEMORY]" not in str(history[i].get("content") or "")
            for i in range(0, len(history), 2)
        ):
            return [
                (str(history[i].get("content") or ""), str(history[i + 1].get("content") or ""))
                for i in range(max(0, len(history) - 6), len(history), 2)
            ]
        pairs: List[tuple[str, str]] = []
        question = ""
        for index, message in enumerate(history):
            role = message.get("role")
            content = message.get("content")
            if role == "user" and not question and isinstance(content, str):
                if "### [WORKING MEMORY]" not in content and not content.lstrip().startswith("[SYSTEM]"):
                    question = content
            elif role == "assistant" and question:
                answer = ""
                for call in message.get("tool_calls") or []:
                    function = call.get("function") or {}
                    if function.get("name") != "complete_task":
                        continue
                    call_id = call.get("id")
                    if call_id and any(
                        later.get("role") == "tool"
                        and later.get("tool_call_id") == call_id
                        for later in history[index + 1:]
                    ):
                        # A tool result means the completion was rejected and
                        # the same task continued.
                        continue
                    try:
                        answer = str(json.loads(function.get("arguments") or "{}").get("answer") or "")
                    except (TypeError, ValueError):
                        pass
                if answer:
                    pairs.append((question, answer))
                    question = ""
        return pairs[-3:]

    @staticmethod
    def _compact_task_pairs(pairs: List[tuple[str, str]]) -> List[Dict[str, Any]]:
        history: List[Dict[str, Any]] = []
        for question, answer in pairs[-3:]:
            history.append({"role": "user", "content": question[:2000]})
            # Keep both the opening and conclusion of long answers.
            if len(answer) > 12000:
                answer = answer[:6000] + "\n[earlier answer omitted]\n" + answer[-6000:]
            history.append({"role": "assistant", "content": answer})
        return history

    def prepare_for_new_task(self) -> None:
        """Remove old tool transcripts before a new user request is appended."""
        with self.lock:
            pairs = self._completed_task_pairs_cache or self._completed_task_pairs(self.history)
            self.history = self._compact_task_pairs(pairs)
            self._completed_task_pairs_cache = pairs[-3:]

    def finish_task(self, question: str, answer: str) -> None:
        """Keep a short conversation history after certified completion."""
        with self.lock:
            pairs = list(self._completed_task_pairs_cache)
            if not pairs or pairs[-1] != (question, answer):
                pairs.append((question, answer))
            pairs = pairs[-3:]
            self.history = self._compact_task_pairs(pairs)
            self._completed_task_pairs_cache = pairs

    def _normalize_incoming_messages(
        self,
        messages: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Normalize loop messages before storing them in session history."""
        normalized: List[Dict[str, Any]] = []

        for raw_msg in messages:
            msg = dict(raw_msg)
            role = str(msg.get("role", "user")).lower()

            if role == "system":
                content = msg.get("content", "")
                if content:
                    self.system = str(content)
                continue

            tool_results = msg.pop("tool_results", None) or []
            if tool_results:
                fallback_texts: List[str] = []
                for result in tool_results:
                    tool_use_id = str(result.get("tool_use_id") or "")
                    content = result.get("content", "")
                    if not isinstance(content, str):
                        content = str(content)
                    if tool_use_id:
                        normalized.append({
                            "role": "tool",
                            "tool_call_id": tool_use_id,
                            "content": content,
                        })
                    else:
                        fallback_texts.append(
                            f"<tool_result>{content}</tool_result>"
                        )

                content = msg.get("content", "")
                if fallback_texts:
                    msg["content"] = "\n".join(
                        fallback_texts + ([str(content)] if content else [])
                    )
                if str(msg.get("content", "")).strip():
                    normalized.append(msg)
                continue

            normalized.append(msg)

        return normalized

    def _history_without_session_system(self) -> List[Dict[str, Any]]:
        """Return history entries, excluding system prompts owned by session."""
        result: List[Dict[str, Any]] = []
        for msg in self.history:
            if msg.get("role") == "system":
                continue
            result.append(msg)
        return result

    def _trim_history(self) -> None:
        """裁剪历史消息，防止超出上下文窗口.

        始终限制工具输出长度；仅在超过软预算时改写旧消息，避免
        周期性压缩破坏可复用的提示词前缀。仍超出 target 时从最早
        消息开始删到 user 边界。
        """
        if self._context_window < 1000 and not self._context_budget_configured:
            # Preserve the small-window behavior used by callers and tests that
            # deliberately lower _context_window at runtime.
            cap = self._context_window * 3
        else:
            # Measured mixed CJK/ASCII history runs ~3.2 chars per token; use 3
            # so the character cap never exceeds the configured token budget.
            cap = self._context_budget_tokens * 3
        target = int(cap * getattr(self, "_trim_keep_rate", 0.6))

        def cost() -> int:
            return sum(len(json.dumps(m, ensure_ascii=False)) for m in self.history)

        self._compress_history_tags(
            self.history,
            compress_old_tags=False,
            max_len=self._tool_output_max_chars,
        )
        print(f"[Debug] Current context: {cost()} chars, {len(self.history)} messages.")
        if cost() <= cap:
            return

        self._compress_history_tags(
            self.history,
            keep_recent=4,
            force=True,
            max_len=self._tool_output_max_chars,
        )
        if cost() <= target:
            return

        while len(self.history) > 9 and cost() > target:
            self.history.pop(0)
            while self.history and self.history[0].get("role") != "user":
                self.history.pop(0)
            if self.history and self.history[0].get("role") == "user":
                self.history[0] = self._sanitize_leading_user_msg(self.history[0])
        print(f"[Debug] Trimmed context, current: {cost()} chars, {len(self.history)} messages.")

    def _record_assistant(self, mock: MockResponse) -> None:
        """将助手响应追加到历史.

        Args:
            mock: MockResponse 实例.
        """
        msg: Dict[str, Any] = {"role": "assistant", "content": mock.content or ""}

        if mock.tool_calls:
            msg["tool_calls"] = [
                {
                    "id": tc.id or f"call_{i}",
                    "type": "function",
                    "function": {
                        "name": tc.function.name,
                        "arguments": tc.function.arguments,
                    },
                }
                for i, tc in enumerate(mock.tool_calls)
            ]
            # 如果有 tool_calls，content 可能为 None
            if not mock.content:
                msg["content"] = None

        if mock.thinking:
            msg["reasoning_content"] = mock.thinking

        with self.lock:
            self.history.append(msg)

    @staticmethod
    def _sanitize_tools(
        tools: Optional[List[Dict[str, Any]]],
    ) -> Optional[List[Dict[str, Any]]]:
        """Return a detached copy of native provider tool schemas.

        Args:
            tools: 原始工具 schema 列表.

        Returns:
            Provider-native tool schema copy, unchanged semantically.
        """
        if not tools:
            return tools
        return json.loads(json.dumps(tools, ensure_ascii=False))

    # ---- 粘连 JSON 解析 ----

    @staticmethod
    def _try_parse_tool_args(raw: str) -> dict:
        """尝试解析可能粘连/残缺的 JSON 对象字符串.

        处理 LLM 输出中的各种异常格式:
            - 粘连 JSON: {..}{..}
            - 残缺 JSON: 尾部缺失括号
            - markdown 代码块包装: ```json ... ```
            - 反引号包装: `` {...} ``

        Args:
            raw: 原始 JSON 参数字符串.

        Returns:
            解析后的参数字典.

        Raises:
            ValueError: 所有解析策略均失败.
        """
        import json as _json
        import re as _re

        # 策略 1: 直接解析
        try:
            return _json.loads(raw)
        except _json.JSONDecodeError:
            pass

        # 策略 2: 去除反引号和 "json" 前缀后重试
        try:
            cleaned = raw.strip().strip("`").replace("json\n", "", 1).strip()
            return _json.loads(cleaned)
        except _json.JSONDecodeError:
            pass

        # 策略 3: 尝试删除末尾 1 个字符（处理残缺 JSON）
        try:
            return _json.loads(raw[:-1])
        except (_json.JSONDecodeError, IndexError):
            pass

        # 策略 4: 找到最后一个 '}' 并截断到此处
        try:
            if "}" in raw:
                truncated = raw[: raw.rfind("}") + 1]
                return _json.loads(truncated)
        except _json.JSONDecodeError:
            pass

        # 策略 5: 正则分割粘连的 JSON 对象，取第一个完整对象
        try:
            parts = _re.split(r"(?<=\})(?=\s*\{)", raw)
            for part in parts:
                part = part.strip()
                if part.startswith("{"):
                    return _json.loads(part)
        except Exception:
            pass

        # 策略 6: 清理 markdown 代码块包装后重试
        cleaned = _re.sub(r"^```(?:json)?\s*", "", raw.strip())
        cleaned = _re.sub(r"\s*```$", "", cleaned)
        try:
            return _json.loads(cleaned)
        except _json.JSONDecodeError:
            pass

        # 策略 7: 提取第一个 { } 块
        match = _re.search(r"\{.*\}", raw, _re.DOTALL)
        if match:
            try:
                return _json.loads(match.group(0))
            except _json.JSONDecodeError:
                pass

        raise ValueError(f"无法解析工具参数: {raw[:200]}")

    # ---- 历史压缩 ----

    @staticmethod
    def _compress_history_tags(
        history: list[dict],
        keep_recent: int = 10,
        max_len: int = 4000,
        force: bool = False,
        interval: int = 5,
        compress_old_tags: bool = True,
    ) -> list[dict]:
        """Bound tool output and optionally compress old history tags."""
        import re as _re

        truncation_marker = "\n...[Truncated]...\n"
        pats = {
            tag: _re.compile(rf"(<{tag}>)([\s\S]*?)(</{tag}>)")
            for tag in ("thinking", "think", "tool_use", "tool_result")
        }
        hist_pat = _re.compile(r"<(history|key_info|earlier_context)>[\s\S]*?</\1>")

        def _trunc_str(s: Any) -> Any:
            if not isinstance(s, str) or len(s) <= max_len:
                return s
            keep = max(0, (max_len - len(truncation_marker)) // 2)
            return s[:keep] + truncation_marker + (s[-keep:] if keep else "")

        def _trunc(text: str) -> str:
            text = hist_pat.sub(lambda m: f"<{m.group(1)}>[...]</{m.group(1)}>", text)
            for pat in pats.values():
                text = pat.sub(
                    lambda m: m.group(1) + _trunc_str(m.group(2)) + m.group(3),
                    text,
                )
            return text

        def _trunc_recent_tool_results(text: str) -> str:
            """Bound tagged tool output even when it is in the recent window."""
            pat = pats["tool_result"]
            return pat.sub(
                lambda m: m.group(1) + _trunc_str(m.group(2)) + m.group(3),
                text,
            )

        # Bound tool results before the next request, even when the periodic
        # compression interval has not elapsed. Browser output may be huge.
        for msg in history:
            content = msg.get("content")
            if isinstance(content, str):
                if msg.get("role") == "tool":
                    msg["content"] = _trunc_str(content)
                else:
                    msg["content"] = _trunc_recent_tool_results(content)
            elif isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "text" and isinstance(block.get("text"), str):
                        block["text"] = _trunc_recent_tool_results(block["text"])
                    elif block.get("type") == "tool_result":
                        tool_content = block.get("content")
                        if isinstance(tool_content, str):
                            block["content"] = _trunc_str(tool_content)
                        elif isinstance(tool_content, list):
                            for sub in tool_content:
                                if isinstance(sub, dict) and sub.get("type") == "text":
                                    sub["text"] = _trunc_str(sub.get("text"))

        if not compress_old_tags:
            return history

        cd = getattr(LiteLLMSession._compress_history_tags, "_cd", 0) + 1
        if force:
            cd = 0
        LiteLLMSession._compress_history_tags._cd = cd
        if not force and cd % interval != 0:
            return history

        before = sum(len(json.dumps(m, ensure_ascii=False)) for m in history)

        for i, msg in enumerate(history):
            recent = i >= len(history) - keep_recent
            content = msg.get("content")
            if isinstance(content, str):
                if msg.get("role") == "tool":
                    continue
                if recent:
                    msg["content"] = _trunc_recent_tool_results(content)
                else:
                    msg["content"] = _trunc(content)
            elif isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    block_type = block.get("type")
                    if block_type == "text" and isinstance(block.get("text"), str):
                        block["text"] = (
                            _trunc_recent_tool_results(block["text"])
                            if recent
                            else _trunc(block["text"])
                        )
                    elif block_type == "tool_use" and isinstance(block.get("input"), dict):
                        for key, value in block["input"].items():
                            block["input"][key] = _trunc_str(value)

        print(
            "[Cut] "
            f"{before} -> {sum(len(json.dumps(m, ensure_ascii=False)) for m in history)}"
        )
        return history

    @staticmethod
    def _sanitize_leading_user_msg(msg: dict) -> dict:
        """Rewrite leading user tool_result blocks as text."""
        msg = dict(msg)
        content = msg.get("content")
        if not isinstance(content, list):
            return msg
        texts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_result":
                block_content = block.get("content", "")
                if isinstance(block_content, list):
                    texts.extend(
                        str(b.get("text", ""))
                        for b in block_content
                        if isinstance(b, dict)
                    )
                else:
                    texts.append(str(block_content))
            elif block.get("type") == "text":
                texts.append(str(block.get("text", "")))

        msg["content"] = [{"type": "text", "text": "\n".join(t for t in texts if t)}]
        return msg

    # ---- 消息格式修复 ----

    @staticmethod
    def _fix_messages(messages: list[dict]) -> list[dict]:
        """修复 Anthropic/OpenAI 消息格式问题.

        修复:
            1. 合并相同角色的连续消息.
            2. 修复孤立的 tool_result（无对应 tool_use）.
            3. 修复孤立的 tool_use（无对应 result 的转为纯文本）.
            4. 确保首条消息为 user/system 角色.

        Args:
            messages: 原始消息列表.

        Returns:
            修复后的消息列表.
        """
        if not messages:
            return messages

        # 1. 合并相同角色的连续文本消息.
        # Tool results must stay one message per tool_call_id to preserve
        # provider protocol continuity after multi-tool assistant turns.
        merged = []
        for msg in messages:
            role = msg.get("role", "")
            if (
                role != "tool"
                and merged
                and merged[-1].get("role") == role
                and not msg.get("tool_calls")
                and not merged[-1].get("tool_calls")
            ):
                prev_content = merged[-1].get("content", "")
                curr_content = msg.get("content", "")
                if isinstance(prev_content, str) and isinstance(curr_content, str):
                    merged[-1] = {
                        **merged[-1],
                        "content": prev_content + "\n" + curr_content,
                    }
                    continue
            merged.append(msg)

        # 2. 修复孤立的 tool_result: 收集所有 tool_use ids.
        tool_use_ids = {
            tc_id
            for msg in merged
            if msg.get("role") == "assistant"
            for tc in (msg.get("tool_calls") or [])
            for tc_id in [tc.get("id", "")]
            if tc_id
        }

        # 3. 修复孤立 / 不完整的 tool_use 序列.
        fixed = []
        i = 0
        while i < len(merged):
            msg = merged[i]
            if msg.get("role") == "tool":
                tc_id = msg.get("tool_call_id", "")
                if tc_id and tc_id not in tool_use_ids:
                    # 孤儿 tool_result: 注入 "(error)" 标记
                    content = msg.get("content", "")
                    fixed.append({
                        "role": "user",
                        "content": f"(error) orphan tool_result id={tc_id}: {content}",
                    })
                    i += 1
                    continue
            elif msg.get("role") == "assistant":
                tool_calls = msg.get("tool_calls", [])
                expected_ids = [
                    str(tc.get("id") or "")
                    for tc in tool_calls
                    if tc.get("id")
                ]
                if expected_ids:
                    fixed.append(msg)
                    i += 1
                    seen_ids: set[str] = set()
                    while i < len(merged) and merged[i].get("role") == "tool":
                        tool_msg = merged[i]
                        tc_id = str(tool_msg.get("tool_call_id") or "")
                        if tc_id in expected_ids and tc_id not in seen_ids:
                            fixed.append(tool_msg)
                            seen_ids.add(tc_id)
                        elif tc_id and tc_id not in tool_use_ids:
                            fixed.append({
                                "role": "user",
                                "content": (
                                    f"(error) orphan tool_result id={tc_id}: "
                                    f"{tool_msg.get('content', '')}"
                                ),
                            })
                        i += 1
                    for missing_id in expected_ids:
                        if missing_id not in seen_ids:
                            fixed.append({
                                "role": "tool",
                                "tool_call_id": missing_id,
                                "content": (
                                    "[tool_result missing: previous tool call "
                                    "was interrupted before a result was recorded]"
                                ),
                            })
                    continue
            fixed.append(msg)
            i += 1

        # 4. 确保首条消息为 user/system
        if fixed and fixed[0].get("role") not in ("user", "system"):
            fixed.insert(0, {"role": "user", "content": "Hello"})

        return fixed

    # ---- 缓存控制标记 ----

    @staticmethod
    def _stamp_cache_markers(
        messages: list[dict],
        provider: str = "",
    ) -> list[dict]:
        """在消息上设置 cache_control 标记.

        对 Anthropic 模型启用 prompt caching:
            - System prompt → "persistent" 缓存（跨请求复用）
            - 最后 2 条 user 消息 → "ephemeral" 缓存

        也支持 OAI 兼容端点（OpenRouter 等）通过 Claude 模型时的缓存标记.

        Args:
            messages: 消息列表.
            provider: 后端提供商类型 ("claude", "openai" 等).

        Returns:
            标记后的消息列表.
        """
        if not messages:
            return messages

        provider_lower = provider.lower()
        is_claude_provider = (
            "anthropic" in provider_lower or "claude" in provider_lower
        )
        is_oai_claude_relay = (
            not is_claude_provider
            and LiteLLMSession._has_claude_model_in_messages(messages)
        )

        if not is_claude_provider and not is_oai_claude_relay:
            return messages

        user_indices = [
            i for i, m in enumerate(messages)
            if m.get("role") == "user"
        ]
        stamp_indices = set(user_indices[-2:])  # 最后 2 条 user 消息

        result = []
        for i, msg in enumerate(messages):
            role = msg.get("role", "")
            content = msg.get("content", "")

            # System prompt → persistent cache
            if role == "system" and isinstance(content, str) and content:
                if is_claude_provider:
                    msg = {
                        **msg,
                        "content": [{
                            "type": "text",
                            "text": content,
                            "cache_control": {"type": "persistent"},
                        }],
                    }
                # OAI relay: system 也用 ephemeral（OAI 不区分 persistent）
                elif is_oai_claude_relay:
                    msg = {
                        **msg,
                        "content": [{
                            "type": "text",
                            "text": content,
                            "cache_control": {"type": "ephemeral"},
                        }],
                    }
            # 最后 2 条 user 消息 → ephemeral cache
            elif i in stamp_indices:
                if isinstance(content, str):
                    msg = {
                        **msg,
                        "content": [{
                            "type": "text",
                            "text": content,
                            "cache_control": {"type": "ephemeral"},
                        }],
                    }
                elif isinstance(content, list):
                    # OAI relay: 为 content list 中最后一个 text block 标记
                    content_list = list(content)
                    for j in range(len(content_list) - 1, -1, -1):
                        if isinstance(content_list[j], dict) and content_list[j].get("type") == "text":
                            content_list[j] = {**content_list[j], "cache_control": {"type": "ephemeral"}}
                            break
                    msg = {**msg, "content": content_list}
            result.append(msg)

        return result

    @staticmethod
    def _has_claude_model_in_messages(messages: list[dict]) -> bool:
        """检测消息历史中是否包含 Claude 模型的 tool_use 标记.

        用于判断 OAI 兼容中继场景是否需要缓存标记.
        """
        for msg in messages:
            content = msg.get("content")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict):
                        block_type = block.get("type", "")
                        if block_type in ("tool_use", "tool_result"):
                            return True
        return False

    # ---- Thinking block 边界处理 ----

    @staticmethod
    def _keep_claude_block(block: dict) -> bool:
        """判断 Claude content block 是否应保留.

        过滤掉无签名（signature）的 thinking block.

        Args:
            block: 单个 content block 字典.

        Returns:
            True 表示保留，False 表示丢弃.
        """
        if not isinstance(block, dict):
            return True
        if block.get("type") != "thinking":
            return True
        return bool(block.get("signature"))

    @staticmethod
    def _drop_unsigned_thinking(messages: list[dict]) -> list[dict]:
        """删除消息中无签名的 thinking blocks.

        某些 API 版本要求 thinking block 必须带有签名，
        否则会拒绝请求.

        Args:
            messages: 消息列表.

        Returns:
            过滤后的消息列表.
        """
        for msg in messages:
            content = msg.get("content")
            if isinstance(content, list):
                msg["content"] = [
                    b for b in content
                    if LiteLLMSession._keep_claude_block(b)
                ]
        return messages

    @staticmethod
    def _ensure_thinking_blocks(messages: list[dict], model: str) -> list[dict]:
        """DeepSeek 模型需要在历史中保留 thinking blocks.

        DeepSeek 要求 assistant 消息中至少有一个 thinking block，
        否则会报错。此函数为缺失 thinking 的历史消息注入占位符.

        Args:
            messages: 消息列表.
            model: 模型名称（用于判断是否需要处理）.

        Returns:
            补充后的消息列表.
        """
        if "deepseek" not in model.lower():
            return messages
        for msg in messages:
            if msg.get("role") != "assistant":
                continue
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            has_thinking = any(
                isinstance(b, dict) and b.get("type") == "thinking"
                for b in content
            )
            if not has_thinking:
                msg["content"] = [
                    {
                        "type": "thinking",
                        "thinking": "...",
                        "signature": "placeholder",
                    },
                    *content,
                ]
        return messages

    @staticmethod
    def _ensure_text_block(blocks: list[dict]) -> Optional[str]:
        """若响应有 thinking 但无 text block，注入合成摘要.

        某些模型返回的响应可能只有 thinking 没有 text，
        这会导致后续轮次出现空 content 错误.
        从 thinking 第一行提取摘要注入为 text block.

        Args:
            blocks: 响应的 content blocks 列表.

        Returns:
            注入的摘要文本，若无需注入则返回 None.
        """
        if any(b.get("type") == "text" for b in blocks):
            return None
        thinking = next(
            (b.get("thinking", "") for b in blocks if b.get("type") == "thinking"),
            "",
        )
        if not thinking:
            return None
        line = thinking.strip().split("\n", 1)[0]
        summary = (
            "<summary>" + (line[:60] + "..." if len(line) > 60 else line) + "</summary>"
        )
        blocks.insert(1, {"type": "text", "text": summary})
        return summary

    # ---- LLM 调用日志 ----

    def _record_usage(self, usage: Any, streamed_text: str = "") -> None:
        """Record normalized token usage and cache metadata."""
        if usage is None:
            self._last_prompt_tokens = 0
            self._cache_metrics_available = False
            if streamed_text:
                self._total_output_tokens += max(len(streamed_text) // 3, 1)
            self._total_requests += 1
            return

        metrics = extract_usage_metrics(usage)
        # Raw Anthropic usage reports uncached input separately; LiteLLM's
        # normalized Usage already folds cache read/creation into prompt_tokens.
        self._last_prompt_tokens = prompt_total_tokens(usage, metrics)
        self._total_input_tokens += self._last_prompt_tokens
        self._total_output_tokens += metrics["output_tokens"]
        self._total_cache_read_tokens += metrics["cache_read_tokens"]
        self._total_cache_creation_tokens += metrics["cache_creation_tokens"]
        self._total_cache_miss_tokens += metrics["cache_miss_tokens"]
        self._total_cached_tokens = self._total_cache_read_tokens
        self._cache_metrics_available = (
            (self._total_requests == 0 or self._cache_metrics_available)
            and usage_has_cache_metrics(usage)
        )
        self._total_requests += 1

        parts = [
            f"[Usage] #{self._total_requests} input={metrics['input_tokens']}"
        ]
        if metrics["output_tokens"]:
            parts.append(f"output={metrics['output_tokens']}")
        if metrics["cache_read_tokens"]:
            parts.append(f"cache_read={metrics['cache_read_tokens']}")
        if metrics["cache_creation_tokens"]:
            parts.append(f"cache_create={metrics['cache_creation_tokens']}")
        if self._cache_metrics_available:
            denominator = self._total_cache_read_tokens + self._total_cache_miss_tokens
            hit_rate = self._total_cache_read_tokens / denominator * 100 if denominator else 0.0
            parts.append(f"cumulative_cache_hit={hit_rate:.1f}%")
        print(" ".join(parts))

    @property
    def usage_stats(self) -> dict:
        """Return cumulative input/output/cache usage statistics."""
        denominator = self._total_cache_read_tokens + self._total_cache_miss_tokens
        return {
            "total_requests": self._total_requests,
            "total_input_tokens": self._total_input_tokens,
            "total_output_tokens": self._total_output_tokens,
            "total_cached_tokens": self._total_cache_read_tokens,
            "total_cache_read_tokens": self._total_cache_read_tokens,
            "total_cache_creation_tokens": self._total_cache_creation_tokens,
            "total_cache_miss_tokens": self._total_cache_miss_tokens,
            "cache_hit_rate": self._total_cache_read_tokens / denominator * 100 if denominator else 0.0,
            "cache_metrics_available": self._cache_metrics_available,
            "last_prompt_tokens": self._last_prompt_tokens,
        }

    def _write_llm_log(self, label: str, content: str) -> None:
        """将 LLM 交互日志写入文件.

        Args:
            label: 日志标签 (e.g., "Prompt", "Response").
            content: 日志内容.
        """
        import os
        import time

        log_dir = getattr(self, "_log_dir", None)
        if not log_dir:
            return

        os.makedirs(log_dir, exist_ok=True)
        safe_name = self.name.replace("/", "_").replace("\\", "_")
        log_path = os.path.join(log_dir, f"{safe_name}.log")

        timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
        entry = (
            f"\n{'=' * 60}\n"
            f"[{timestamp}] {label}\n"
            f"{'=' * 60}\n"
            f"{content}\n"
        )

        try:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(entry)
        except Exception:
            pass

    def _write_model_response_log(
        self, messages: List[Dict[str, Any]], mock: MockResponse
    ) -> None:
        """Write Prompt/Response pair to sessions_dir for session history.

        Format is parseable by continue_cmd._pairs():
            === Prompt === {timestamp}
            {json of the last user/tool message}
            === Response === {timestamp}
            {repr of content blocks}

        Args:
            messages: The message list sent to the LLM for this turn.
            mock: The MockResponse from the LLM.
        """
        with self._response_log_lock:
            if self._response_log_closed or (
                not self._sessions_dir and not self._session_log_path
            ):
                return
            if self._session_log_path:
                log_path = self._session_log_path
                os.makedirs(os.path.dirname(os.path.abspath(log_path)), exist_ok=True)
            else:
                os.makedirs(self._sessions_dir, exist_ok=True)
                log_path = os.path.join(self._sessions_dir, f"model_responses_{os.getpid()}.txt")

            prompt_msg = messages[-1] if messages else {}
            blocks: List[Dict[str, Any]] = []
            if mock.content:
                blocks.append({"type": "text", "text": mock.content})
            for tc in (mock.tool_calls or []):
                try:
                    args = json.loads(tc.function.arguments)
                except (json.JSONDecodeError, TypeError):
                    args = {}
                blocks.append({
                    "type": "tool_use",
                    "name": tc.function.name,
                    "input": args,
                    "id": getattr(tc, "id", ""),
                })
            if mock.thinking:
                blocks.append({"type": "thinking", "thinking": mock.thinking})

            ts = time.strftime("%Y-%m-%d %H:%M:%S")
            try:
                with open(log_path, "a", encoding="utf-8") as f:
                    f.write(f"=== Prompt === {ts}\n"
                            f"{json.dumps(prompt_msg, ensure_ascii=False)}\n")
                    f.write(f"=== Response === {ts}\n{repr(blocks)}\n")
            except Exception:
                pass
