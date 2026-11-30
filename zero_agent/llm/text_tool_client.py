"""text_tool_client — text-based tool-call protocol fallback.

Some models/providers cannot use native function calling (e.g. some o-series
endpoints, open-source models behind relay proxies). For those, TextToolSession
wraps an existing LLM session (LiteLLMSession or AutoFailoverSession) and
emulates tool calling through a text interaction protocol:
    <thinking>...</thinking><summary>...</summary><tool_use>{...}</tool_use>

The wrapped session is called with `tools=None` and a synthetic prompt built
from the message history + tool schema. This keeps logging, history, retries,
cost tracking, and failover behavior inside the existing session stack.

Public API:
    TextToolSession(backend, auto_save_tokens=True, language="en")
        .chat(messages, tools=None) -> Generator[str, None, MockResponse]
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Dict, Generator, List, Optional

from zero_agent.llm.base import MockFunction, MockResponse, MockToolCall, merge_mock_responses


_THINK_RE = re.compile(r"<think(?:ing)?>(.*?)</think(?:ing)?>", re.DOTALL)
_TOOL_USE_TAG_RE = re.compile(
    r"<(tool_use|tool_call)>(.*?)</\1>",
    re.DOTALL,
)
_BAD_JSON_PREFIX = "Failed to parse tool_use JSON: "


class TextToolSession:
    """Text-protocol fallback wrapper around any LLM session.

    Attributes:
        backend: The wrapped session (LiteLLMSession / AutoFailoverSession).
        auto_save_tokens: When True, compress repeated tool descriptions.
        language: Language used for the protocol instructions.
        last_tools: Last emitted tool JSON for staleness detection.
        name / log_path / temperature / max_tokens: delegated to backend.
    """

    def __init__(
        self,
        backend: Any,
        auto_save_tokens: bool = True,
        language: str = "en",
    ) -> None:
        self.backend = backend
        self.auto_save_tokens = auto_save_tokens
        self.language = "zh" if language == "zh" else "en"
        self.last_tools: str = ""
        self._last_tools_json: str = ""
        self.total_cd_tokens: int = 0

    # ---- delegated properties ----
    @property
    def name(self) -> str:
        return getattr(self.backend, "name", "text_tool")

    @property
    def config(self) -> Any:
        return getattr(self.backend, "config", None)

    @property
    def supports_native_images(self) -> bool:
        """Text-protocol prompts flatten messages, so images stay path refs."""
        return False

    @property
    def history(self) -> List[Dict[str, Any]]:
        return getattr(self.backend, "history", [])

    @history.setter
    def history(self, value: List[Dict[str, Any]]) -> None:
        setattr(self.backend, "history", value)

    @property
    def _completed_task_pairs_cache(self) -> list[tuple[str, str]]:
        return getattr(self.backend, "_completed_task_pairs_cache", [])

    @_completed_task_pairs_cache.setter
    def _completed_task_pairs_cache(self, value: list[tuple[str, str]]) -> None:
        setattr(self.backend, "_completed_task_pairs_cache", value)

    def prepare_for_new_task(self) -> None:
        prepare = getattr(self.backend, "prepare_for_new_task", None)
        if callable(prepare):
            prepare()

    def finish_task(self, question: str, answer: str) -> None:
        finish = getattr(self.backend, "finish_task", None)
        if callable(finish):
            finish(question, answer)

    @property
    def system(self) -> str:
        return getattr(self.backend, "system", "")

    @system.setter
    def system(self, value: str) -> None:
        setattr(self.backend, "system", value)

    @property
    def log_path(self) -> Any:
        return getattr(self.backend, "log_path", None)

    @log_path.setter
    def log_path(self, value: Any) -> None:
        setattr(self.backend, "log_path", value)

    @property
    def temperature(self) -> float:
        return getattr(self.backend, "temperature", 1.0)

    @temperature.setter
    def temperature(self, value: float) -> None:
        setattr(self.backend, "temperature", value)

    @property
    def max_tokens(self) -> Optional[int]:
        return getattr(self.backend, "max_tokens", None)

    @max_tokens.setter
    def max_tokens(self, value: Optional[int]) -> None:
        setattr(self.backend, "max_tokens", value)

    @property
    def usage_stats(self) -> dict:
        return getattr(self.backend, "usage_stats", {})

    @property
    def extra_sys_prompt(self) -> str:
        return getattr(self.backend, "extra_sys_prompt", "")

    @extra_sys_prompt.setter
    def extra_sys_prompt(self, value: str) -> None:
        setattr(self.backend, "extra_sys_prompt", value)

    def reset_tool_protocol_cache(self) -> None:
        self.last_tools = ""
        self._last_tools_json = ""


    def close_response_log(self) -> None:
        close = getattr(self.backend, "close_response_log", None)
        if callable(close):
            close()
    # ---- chat: text-protocol emulation ----
    def vision(self, image_input: Any, prompt: str = "详细描述这张图片的内容", **kwargs: Any) -> str:
        """Delegate a stateless vision request to the wrapped backend."""
        return self.backend.vision(image_input, prompt, **kwargs)
    def chat(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        *,
        transform: Optional[Callable[[Any], Any]] = None,
    ) -> Generator[str, None, MockResponse]:
        """Send messages to the wrapped session with a synthetic text protocol.

        The wrapped session receives `tools=None` plus a built prompt that
        includes the interaction protocol and tool schema. Tool calls are
        parsed back from the response text into MockToolCall objects.

        Yields:
            Visible text chunks (excluding <thinking> and <tool_use> blocks).
        Returns:
            MockResponse with parsed tool_calls and visible content.
        """
        # Build the protocol prompt
        full_prompt = self._build_protocol_prompt(messages, tools)

        # Delegate to the wrapped session with no native tools
        raw_text = ""
        backend_response: Optional[MockResponse] = None
        chat_kwargs: Dict[str, Any] = {}
        if transform is not None:
            chat_kwargs["transform"] = transform
        gen = self.backend.chat(full_prompt, tools=None, **chat_kwargs)
        finished = False
        try:
            while True:
                try:
                    chunk = next(gen)
                except StopIteration as exc:
                    backend_response = exc.value
                    finished = True
                    break
                raw_text += chunk
                yield chunk
        finally:
            if not finished and hasattr(gen, "close"):
                gen.close()

        parsed = self._parse_mixed_response(raw_text)
        return merge_mock_responses(parsed, backend_response, raw_text=raw_text, protocol="text")

    # ---- protocol prompt construction ----
    def _build_protocol_prompt(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]],
    ) -> List[Dict[str, Any]]:
        """Build the synthetic messages array with the text protocol.

        The first system message gets the interaction protocol + tool schema
        appended. User/assistant messages are rendered into a single user
        message in the "=== ROLE ===" block format GA uses.
        """
        # Normalize tools for JSON emission
        tools = json.loads(json.dumps(tools, ensure_ascii=False)) if tools else tools
        # Keep the registry schema unchanged so native and text handlers share
        # one authoritative argument contract.
        tool_instruction = self._prepare_tool_instruction(tools)

        # Extract system content
        system_content = ""
        history_msgs: List[Dict[str, Any]] = []
        for m in messages:
            role = (m.get("role") or "").lower()
            if role == "system":
                if not system_content:
                    system_content = str(m.get("content", ""))
                continue
            history_msgs.append(m)

        # Build the synthetic system + user text
        system = ""
        if system_content:
            system += f"{system_content}\n"
        system += tool_instruction

        # Render history into a single user block
        user = ""
        for m in history_msgs:
            role = "USER" if (m.get("role") == "user") else "ASSISTANT"
            user += f"=== {role} ===\n"
            for tr in m.get("tool_results", []) or []:
                tr_content = tr.get("content", "") if isinstance(tr, dict) else str(tr)
                user += f"<tool_result>{tr_content}</tool_result>\n"
            content = m.get("content", "")
            if isinstance(content, list):
                # Multimodal: extract text blocks
                parts = []
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        parts.append(block.get("text", ""))
                    elif isinstance(block, str):
                        parts.append(block)
                content = "\n".join(parts)
            user += str(content) + "\n"
            self.total_cd_tokens += len(user) // 3

        # If conversation is long, reset tool cache to re-emit full schema
        if self.total_cd_tokens > 9000:
            self.last_tools = ""
        user += "=== ASSISTANT ===\n"

        return [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]

    def _prepare_tool_instruction(self, tools: Optional[List[Dict[str, Any]]]) -> str:
        """Build the text protocol tool instruction block.

        Compresses repeated identical tool schemas by emitting a
        "tools still active" pointer when the JSON is unchanged.
        """
        if not tools:
            return ""

        tools_json = json.dumps(tools, ensure_ascii=False, separators=(",", ":"))
        _en = self.language == "en"

        if _en:
            tool_instruction = (
                "\n### Interaction Protocol (must follow strictly, always in effect)\n"
                "Follow these steps to think and act:\n"
                "1. **Think**: Analyze the current situation and strategy inside `<thinking>` tags.\n"
                "2. **Summarize**: Output a minimal one-line (<30 words) physical snapshot in `<summary>`: "
                "new info from last tool result + current tool call intent. This goes into long-term "
                "working memory. Must contain real information, no filler.\n"
                "3. **Act**: If you need to call tools, output one or more **<tool_use> blocks** after your reply, then stop.\n"
                f"\nFormat: ```<tool_use>{{\"name\": \"tool_name\", \"arguments\": {{...}}}}</tool_use>```\n"
                f"\n### Tools (mounted, always in effect):\n{tools_json}\n"
            )
        else:
            tool_instruction = (
                "\n### 交互协议 (必须严格遵守，持续有效)\n"
                "请按照以下步骤思考并行动：\n"
                "1. **思考**: 在 `<thinking>` 标签中先进行思考，分析现状和策略。\n"
                "2. **总结**: 在 `<summary>` 中输出*极为简短*的高度概括的单行（<30字）物理快照，"
                "包括上次工具调用结果产生的新信息+本次工具调用意图。此内容将进入长期工作记忆，"
                "记录关键信息，严禁输出无实际信息增量的描述。\n"
                "3. **行动**: 如需调用工具，请在回复正文之后输出一个（或多个）**<tool_use>块**，然后结束。\n"
                f"\n格式: ```<tool_use>{{\"name\": \"tool_name\", \"arguments\": {{...}}}}</tool_use>```\n"
                f"\n### Tools (mounted, always in effect):\n{tools_json}\n"
            )

        if self.auto_save_tokens and self._last_tools_json == tools_json:
            if _en:
                tool_instruction = (
                    "\n### Tools: still active, **ready to call**. Protocol unchanged.\n"
                )
            else:
                tool_instruction = (
                    "\n### 工具库状态：持续有效，"
                    "**可正常调用**。调用协议沿用。\n"
                )
        else:
            self.total_cd_tokens = 0
        self._last_tools_json = tools_json
        return tool_instruction

    # ---- response parsing ----
    def _parse_mixed_response(self, text: str) -> MockResponse:
        """Parse text-protocol response into MockResponse.

        Extracts <thinking>, <tool_use> blocks, and fallback JSON patterns.
        Visible content excludes thinking and tool_use blocks.
        """
        remaining_text = text
        thinking = ""

        think_match = _THINK_RE.search(text)
        if think_match:
            thinking = think_match.group(1).strip()
            remaining_text = _THINK_RE.sub("", remaining_text, count=0)

        tool_calls, remaining_text = self._parse_text_tool_calls(remaining_text)

        if not tool_calls:
            # Weak fallback: incomplete <tool_use> tag or bare JSON
            json_strs: List[str] = []
            errors: List[str] = []
            if "<tool_use>" in remaining_text:
                weaktoolstr = remaining_text.split("<tool_use>")[-1].strip()
                weaktoolstr_orig = weaktoolstr
                # Strip closing tag suffixes before angle-bracket cleanup
                for suffix in ("</tool_use>", "</tool_call>"):
                    if weaktoolstr.endswith(suffix):
                        weaktoolstr = weaktoolstr[: -len(suffix)].strip()
                # Now strip leading/trailing angle brackets
                weaktoolstr = weaktoolstr.strip("><")
                json_str = weaktoolstr if weaktoolstr.endswith("}") else ""
                if json_str == "" and "```" in weaktoolstr and weaktoolstr.split("```")[0].strip().endswith("}"):
                    json_str = weaktoolstr.split("```")[0].strip()
                if json_str:
                    json_strs.append(json_str)
                else:
                    errors.append(f"{_BAD_JSON_PREFIX}{weaktoolstr_orig[:200]}")
                remaining_text = remaining_text.replace("<tool_use>" + weaktoolstr_orig, "")
            elif '"name":' in remaining_text and '"arguments":' in remaining_text:
                json_match = re.search(r'\{.*"name":.*\}', remaining_text, re.DOTALL)
                if json_match:
                    json_strs.append(json_match.group(0).strip())
                    remaining_text = remaining_text.replace(json_match.group(0), "").strip()

            for json_str in json_strs:
                try:
                    data = json.loads(json_str)
                    if not isinstance(data, dict):
                        tool_calls.append(self._make_bad_json_tool_call(
                            f"tool_use JSON must be an object, got {_json_type_name(data)}"
                        ))
                        continue
                    func_name = data.get("name") or data.get("function") or data.get("tool")
                    args = self._extract_tool_arguments(data)
                    if func_name:
                        tool_calls.append(self._make_tool_call(str(func_name), args))
                    else:
                        tool_calls.append(self._make_bad_json_tool_call("tool_use JSON object missing name"))
                except json.JSONDecodeError:
                    err_msg = f"{_BAD_JSON_PREFIX}{json_str[:200]}"
                    errors.append(err_msg)
                    self.reset_tool_protocol_cache()
                except Exception as exc:
                    tool_calls.append(self._make_bad_json_tool_call(str(exc)))

            if not tool_calls:
                for e in errors:
                    tool_calls.append(self._make_bad_json_tool_call(e))

        return MockResponse(
            thinking=thinking,
            content=remaining_text.strip(),
            tool_calls=tool_calls,
            raw=text,
            stop_reason="tool_use" if tool_calls else "end_turn",
            tool_protocol="text",
        )

    def _parse_text_tool_calls(self, content: str) -> "tuple[List[MockToolCall], str]":
        """Extract tool calls from <tool_use>...</tool_use> tags.

        Also handles fenced JSON inside tags and JSON arrays of tool_use items.
        Returns (tool_calls, remaining_text_without_tool_blocks).
        """
        tcs: List[MockToolCall] = []

        # JSON array: [{"type":"tool_use", "name":..., "input":...}]
        array_prefix = next(
            (p for p in ['[{"type":"tool_use"', '[{"type": "tool_use"'] if p in content),
            None,
        )
        if array_prefix and content.endswith("}]"):
            idx = content.index(array_prefix)
            try:
                raw = json.loads(content[idx:])
            except Exception:
                return [self._make_bad_json_tool_call(f"{_BAD_JSON_PREFIX}{content[idx:idx + 200]}")], content[:idx].strip()
            return [self._make_bad_json_tool_call(
                f"tool_use JSON must be an object, got {_json_type_name(raw)}"
            )], content[:idx].strip()

        # XML-style <tool_use>{...}</tool_use>
        for _, raw_body in _TOOL_USE_TAG_RE.findall(content):
            try:
                d = _tryparse_json(raw_body.strip())
                if d is None:
                    tcs.append(self._make_bad_json_tool_call(f"{_BAD_JSON_PREFIX}{raw_body.strip()[:200]}"))
                    continue
                if not isinstance(d, dict):
                    tcs.append(self._make_bad_json_tool_call(
                        f"tool_use JSON must be an object, got {_json_type_name(d)}"
                    ))
                    continue
                name = d.get("name")
                if not name:
                    tcs.append(self._make_bad_json_tool_call("tool_use JSON object missing name"))
                    continue
                args = self._extract_tool_arguments(d)
                tcs.append(self._make_tool_call(str(name), args))
            except Exception as exc:
                tcs.append(self._make_bad_json_tool_call(str(exc)))

        if tcs:
            content = _TOOL_USE_TAG_RE.sub("", content, count=0).strip()
        return tcs, content

    def _make_tool_call(self, name: str, args: Any) -> MockToolCall:
        """Build a MockToolCall with JSON-object arguments only."""
        if not isinstance(args, dict):
            return self._make_bad_json_tool_call(
                f"tool arguments must be a JSON object, got {_json_type_name(args)}"
            )
        arg_str = json.dumps(args, ensure_ascii=False)
        return MockToolCall(function=MockFunction(name=name, arguments=arg_str))

    def _make_bad_json_tool_call(self, msg: str) -> MockToolCall:
        self.reset_tool_protocol_cache()
        return MockToolCall(
            function=MockFunction(
                name="bad_json",
                arguments=json.dumps({"msg": msg}, ensure_ascii=False),
            )
        )

    @staticmethod
    def _extract_tool_arguments(data: Dict[str, Any]) -> Any:
        for key in ("arguments", "args", "params", "parameters", "input"):
            if key in data:
                return data[key]
        return {}


def _json_type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (int, float)):
        return "number"
    return type(value).__name__


def _tryparse_json(json_str: str) -> Optional[dict]:
    """Try to parse JSON, tolerating fenced code blocks."""
    try:
        return json.loads(json_str)
    except Exception:
        pass
    # Strip markdown fences and leading 'json\n'
    s = json_str.strip().strip("`")
    if s.startswith("json\n"):
        s = s[5:]
    s = s.strip()
    try:
        return json.loads(s)
    except Exception:
        return None
