"""AutoFailoverSession — 多后端自动容错包装器.

包装多个 LiteLLMSession 实例，提供:
    - 主 session 异常时自动 fallback 到备用 session
    - 定期健康检查，主 session 恢复后自动 spring-back
    - 故障转移时迁移 history 保持对话连续
    - 与 LiteLLMSession 兼容的 chat() 接口
"""

from __future__ import annotations

import copy
import logging
import threading
import time
from typing import Any, Callable, Dict, Generator, List, Optional

from zero_agent.core.config import LLMBackendConfig
from zero_agent.core.exceptions import LLMError
from zero_agent.core.interfaces import LLMClient
from zero_agent.core.interruption import classify_interruption
from zero_agent.llm.base import MockResponse
from zero_agent.llm.sessions import LiteLLMSession
_logger = logging.getLogger("zero_agent.failover")


class AutoFailoverSession:
    """多后端自动容错会话包装器.

    包装一个主 session 和多个备用 session，
    在主 session 失败时自动切换到备用 session，
    并通过定期健康检查在主 session 恢复时自动切回.

    Attributes:
        primary: 主 LiteLLMSession.
        backups: 备用 LiteLLMSession 列表.
        _active: 当前活跃的 session.
        _active_name: 当前活跃 session 的名称.
        _health_check_interval: 健康检查间隔秒数.
        _last_health_check: 上次健康检查的时间戳.
        _lock: 线程锁.
        _fallback_count: 故障转移次数统计.
    """

    def __init__(
        self,
        primary: LLMClient,
        backups: List[LLMClient],
        health_check_interval: int = 60,
    ) -> None:
        """初始化 AutoFailoverSession.

        Args:
            primary: 主 LLM 会话 (LiteLLMSession 或 TextToolSession).
            backups: 备用 LLM 会话列表（按优先级排序）.
            health_check_interval: 健康检查间隔秒数，默认 60s.
        """
        self.primary = primary
        self.backups = backups
        self._active: LLMClient = primary
        self._active_name: str = primary.name
        self._health_check_interval = health_check_interval
        self._last_health_check: float = 0.0
        self._lock = threading.Lock()
        self._fallback_count: int = 0
        self._is_fallback_active: bool = False

    @property
    def name(self) -> str:
        """当前活跃 session 的名称."""
        return self._active_name

    @property
    def config(self) -> LLMBackendConfig:
        """当前活跃 session 的配置."""
        return self._active.config

    @property
    def supports_native_images(self) -> bool:
        """Whether the currently active backend can carry native image blocks."""
        value = getattr(self._active, "supports_native_images", None)
        if value is not None:
            return bool(value)
        return bool(getattr(getattr(self._active, "config", None), "vision", False))

    @property
    def history(self) -> List[Dict[str, Any]]:
        """当前活跃 session 的对话历史."""
        return self._active.history

    @history.setter
    def history(self, value: List[Dict[str, Any]]) -> None:
        """设置当前活跃 session 的对话历史."""
        self._active.history = value

    @property
    def _completed_task_pairs_cache(self) -> list[tuple[str, str]]:
        return getattr(self._active, "_completed_task_pairs_cache", [])

    @_completed_task_pairs_cache.setter
    def _completed_task_pairs_cache(self, value: list[tuple[str, str]]) -> None:
        setattr(self._active, "_completed_task_pairs_cache", value)

    def prepare_for_new_task(self) -> None:
        prepare = getattr(self._active, "prepare_for_new_task", None)
        if callable(prepare):
            prepare()

    def finish_task(self, question: str, answer: str) -> None:
        finish = getattr(self._active, "finish_task", None)
        if callable(finish):
            finish(question, answer)

    @property
    def system(self) -> str:
        """当前活跃 session 的系统提示词."""
        return self._active.system

    @system.setter
    def system(self, value: str) -> None:
        """设置当前活跃 session 的系统提示词."""
        for session in [self.primary] + self.backups:
            session.system = value

    @property
    def log_path(self) -> str | None:
        return getattr(self._active, "log_path", None)

    @log_path.setter
    def log_path(self, value: str | None) -> None:
        for session in [self.primary] + self.backups:
            if hasattr(session, "log_path"):
                session.log_path = value

    def close_response_log(self) -> None:
        for session in [self.primary] + self.backups:
            close = getattr(session, "close_response_log", None)
            if callable(close):
                close()

    @property
    def fallback_count(self) -> int:
        """故障转移次数."""
        return self._fallback_count

    @property
    def is_fallback_active(self) -> bool:
        """当前是否在使用备用 session."""
        return self._is_fallback_active

    def chat(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        *,
        transform: Optional[Callable[[Any], Any]] = None,
    ) -> Generator[str, None, MockResponse]:
        """发送消息到当前活跃的 LLM 后端.

        如果主 session 调用失败，自动 fallback 到备用 session.
        在 fallback 模式下，定期检查主 session 是否恢复.

        Generator 协议与 LiteLLMSession.chat() 完全兼容:
            yield: 流式文本块
            return: MockResponse

        Args:
            messages: 消息列表.
            tools: 工具 schema 列表.

        Yields:
            流式文本块.

        Returns:
            MockResponse 实例.
        """
        self._try_health_check()
        active = self._active
        history_len = len(active.history)

        chat_kwargs: Dict[str, Any] = {}
        if transform is not None:
            chat_kwargs["transform"] = transform

        try:
            mock = yield from active.chat(
                messages=messages, tools=tools, **chat_kwargs,
            )
            interruption = classify_interruption(mock)
            if interruption and interruption.kind == "incomplete" and self.backups:
                content = getattr(mock, "content", "") or ""
                if self._is_immediate_error(content):
                    yield (
                        f"\n[Fallback] 检测到后端错误 ({active.name})，"
                        f"切换到备用后端...\n"
                    )
                    return (
                        yield from self._fallback(
                            messages, tools,
                            RuntimeError(f"stream_error: {content[-200:]}"),
                            source_history_len=history_len,
                            transform=transform,
                        )
                    )
                switched = self._switch_after_partial_interruption()
                if switched:
                    yield (
                        f"\n[Fallback] 检测到流中断 ({active.name})，"
                        f"下一轮将使用备用后端 {self._active.name}。\n"
                    )
            return mock
        except Exception as primary_error:
            if not self.backups:
                raise
            return (
                yield from self._fallback(
                    messages,
                    tools,
                    primary_error,
                    source_history_len=history_len,
                    transform=transform,
                )
            )
    def vision(
        self,
        image_input: Any,
        prompt: str = "详细描述这张图片的内容",
        **kwargs: Any,
    ) -> str:
        """Run a stateless vision request on the active backend."""
        self._try_health_check()
        active = self._active
        try:
            return active.vision(image_input, prompt, **kwargs)
        except Exception as primary_error:
            for backup in self.backups:
                if not hasattr(backup, "vision"):
                    continue
                try:
                    result = backup.vision(image_input, prompt, **kwargs)
                    self._active = backup
                    self._active_name = backup.name
                    self._is_fallback_active = True
                    return result
                except Exception as backup_error:
                    primary_error = backup_error
            raise primary_error


    def _fallback(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]],
        original_error: Exception,
        source_history_len: Optional[int] = None,
        transform: Optional[Callable[[Any], Any]] = None,
    ) -> Generator[str, None, MockResponse]:
        """执行故障转移，依次尝试备用 session（含指数退避）.

        Args:
            messages: 原始消息列表.
            tools: 工具 schema 列表.
            original_error: 主 session 的原始异常.

        Yields:
            流式文本块（含 fallback 状态提示）.

        Returns:
            MockResponse 实例.

        Raises:
            LLMError: 所有备用 session 均失败.
        """
        with self._lock:
            self._fallback_count += 1
            self._is_fallback_active = True

        _logger.warning(
            "主后端 (%s) 不可用，启动故障转移: %s",
            self.primary.name, original_error,
        )
        yield f"\n[Fallback] 主后端 ({self.primary.name}) 不可用，切换到备用后端...\n"

        last_error = original_error
        base_delay = 1.0  # 初始退避 1 秒

        for i, backup in enumerate(self.backups):
            try:
                with self._lock:
                    self._migrate_history(
                        self._active,
                        backup,
                        upto=source_history_len,
                    )
                    backup.system = self._active.system
                    self._active = backup
                    self._active_name = backup.name

                _logger.info("故障转移至备用后端: %s (第 %d 次尝试)", backup.name, i + 1)
                yield f"[Fallback] 使用备用后端: {backup.name}\n"
                backup_kwargs: Dict[str, Any] = {}
                if transform is not None:
                    backup_kwargs["transform"] = transform
                mock = yield from backup.chat(
                    messages=messages, tools=tools, **backup_kwargs,
                )
                return mock
            except Exception as e:
                last_error = e
                _logger.warning("备用后端 %s 失败: %s", backup.name, e)
                yield f"[Fallback] 备用后端 {backup.name} 也失败了\n"
                # 指数退避：重试前等待 base_delay * 2^i，上限 30s
                delay = min(base_delay * (2 ** i), 30.0)
                if i < len(self.backups) - 1:
                    _logger.debug("退避 %.1fs 后尝试下一个备用...", delay)
                    time.sleep(delay)
                continue

        _logger.error("所有 %d 个 LLM 后端均不可用", 1 + len(self.backups))
        raise LLMError(
            f"所有 LLM 后端均不可用（共 {1 + len(self.backups)} 个）"
        ) from last_error

    @staticmethod
    def _is_immediate_error(content: str) -> bool:
        """Return True for pre-stream errors that should try another backend."""

        return (content or "").lstrip().startswith(("!!!Error:", "[Error:"))

    def _switch_after_partial_interruption(self) -> bool:
        """Switch active backend for the next call without replaying this turn."""

        sessions = [self.primary] + self.backups
        if len(sessions) < 2:
            return False
        try:
            current_idx = sessions.index(self._active)
        except ValueError:
            current_idx = 0
        target = sessions[(current_idx + 1) % len(sessions)]
        if target is self._active:
            return False

        with self._lock:
            self._fallback_count += 1
            self._is_fallback_active = target is not self.primary
            self._migrate_history(self._active, target)
            target.system = self._active.system
            self._active = target
            self._active_name = target.name

        _logger.warning(
            "后端 (%s) 流式部分中断，下一轮切换至 %s",
            sessions[current_idx].name,
            target.name,
        )
        return True

    def _try_health_check(self) -> None:
        """如果已 fallback 且超过健康检查间隔，探测主 session.

        若主 session 恢复，自动 spring-back 切回.
        使用 primary config 的 spring_back_multiplier 调节检查频率.
        """
        if not self._is_fallback_active:
            return

        now = time.time()
        interval = self._health_check_interval * getattr(
            self.primary.config, "spring_back_multiplier", 1.0
        )
        if now - self._last_health_check < interval:
            return

        self._last_health_check = now
        if self._probe_session(self.primary):
            with self._lock:
                self._migrate_history(self._active, self.primary)
                self.primary.system = self._active.system
                self._active = self.primary
                self._active_name = self.primary.name
                self._is_fallback_active = False

            _logger.info(
                "主后端 (%s) 已恢复，自动切回（累计 fallback %d 次）",
                self.primary.name, self._fallback_count,
            )
            print(
                f"[Info] 主后端 ({self.primary.name}) 已恢复，"
                f"已自动切回。累计 fallback {self._fallback_count} 次."
            )

    @staticmethod
    def _probe_session(session: LLMClient, timeout: int = 5) -> bool:
        """通过轻量 API 调用探测 session 健康状态.

        使用模型列表 API (GET /v1/models) 检查后端可达性.

        Args:
            session: 待探测的 LiteLLMSession.
            timeout: 超时秒数.

        Returns:
            True 表示 session 健康可用.
        """
        import requests as _requests

        try:
            url = session.config.api_base.rstrip("/") + "/v1/models"
            headers = {"Authorization": f"Bearer {session.config.api_key}"}
            resp = _requests.get(url, headers=headers, timeout=timeout)
            return resp.status_code < 500
        except Exception:
            return False

    @staticmethod
    def _migrate_history(
        source: LLMClient,
        target: LLMClient,
        upto: Optional[int] = None,
    ) -> None:
        """将对话历史从源 session 迁移到目标 session.

        Args:
            source: 源 LiteLLMSession.
            target: 目标 LiteLLMSession.
        """
        history = source.history if upto is None else source.history[:upto]
        target.history = list(history)
        target.system = source.system
        if hasattr(source, "_completed_task_pairs_cache"):
            target._completed_task_pairs_cache = copy.deepcopy(
                source._completed_task_pairs_cache,
            )

    @property
    def usage_stats(self) -> dict:
        """获取当前活跃 session 的累计资源使用统计.

        Returns:
            包含 input/output/cached/requests 的统计字典.
        """
        return self._active.usage_stats

    @property
    def all_usage_stats(self) -> Dict[str, dict]:
        """获取所有 session 的资源使用统计.

        Returns:
            session 名称 → usage_stats 的字典.
        """
        result: Dict[str, dict] = {}
        for session in [self.primary] + self.backups:
            result[session.name] = session.usage_stats
        return result

    @property
    def extra_sys_prompt(self) -> str:
        """额外系统提示词（委托给活跃 session）."""
        return getattr(self._active, "extra_sys_prompt", "")

    @extra_sys_prompt.setter
    def extra_sys_prompt(self, value: str) -> None:
        """设置额外系统提示词（设置到所有 session）."""
        for session in [self.primary] + self.backups:
            setattr(session, "extra_sys_prompt", value)

    @property
    def last_tools(self) -> str:
        """工具描述缓存（委托给活跃 session）."""
        return getattr(self._active, "last_tools", "")

    @last_tools.setter
    def last_tools(self, value: str) -> None:
        """设置工具描述缓存（设置到活跃 session）."""
        setattr(self._active, "last_tools", value)

    def reset_tool_protocol_cache(self) -> None:
        """Reset tool protocol cache on all wrapped sessions that support it."""
        for session in [self.primary] + self.backups:
            reset = getattr(session, "reset_tool_protocol_cache", None)
            if callable(reset):
                reset()
            elif hasattr(session, "last_tools"):
                setattr(session, "last_tools", "")
            if hasattr(session, "_last_tools_json"):
                setattr(session, "_last_tools_json", "")

    @property
    def temperature(self) -> float:
        return self._active.temperature

    @temperature.setter
    def temperature(self, value: float) -> None:
        for session in [self.primary] + self.backups:
            session.temperature = value

    @property
    def max_tokens(self) -> Optional[int]:
        return self._active.max_tokens

    @max_tokens.setter
    def max_tokens(self, value: Optional[int]) -> None:
        for session in [self.primary] + self.backups:
            session.max_tokens = value
