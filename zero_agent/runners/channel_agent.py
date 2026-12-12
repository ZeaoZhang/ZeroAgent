"""Construct a channel session without inheriting host capabilities or state."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import os
from pathlib import Path

from zero_agent.core.agent import PromptAssembly, ZeroAgent
from zero_agent.core.config import AgentConfig
from zero_agent.core.handler import BaseHandler
from zero_agent.core.types import StepOutcome
from zero_agent.memory.manager import MemoryManager
from zero_agent.runners.agent_runner import AgentRunner
from zero_agent.tools.builtin.control import register_control_tools
from zero_agent.tools.builtin.user import register_user_tools
from zero_agent.tools.channel_files import open_workspace_file, register_channel_files, workspace_file
from zero_agent.tools.registry import ToolRegistry
from zero_agent.utils.image_input import IMAGE_REF_TYPE, build_initial_user_content


def workspace_attachment(root: Path, name) -> Path:
    path = workspace_file(root, os.fspath(name))
    if not path.is_file():
        raise ValueError('Expected a workspace attachment')
    return path


def open_workspace_attachment(root: Path, name: str):
    """Open for delivery under the same ownership rules as the session read tool."""
    return os.fdopen(open_workspace_file(root, name, os.O_RDONLY), 'rb')


class _ChannelMemory(MemoryManager):
    """Keep activity scoped; do not seed or inject a personal profile, SOPs or preferences."""

    def init_memory(self) -> None:
        Path(self.memory_dir).mkdir(mode=0o700, parents=True, exist_ok=True)

    def get_global_memory_context(self, project_id: str = '', task_kind: str = '') -> str:
        return '\nOnly the current conversation workspace is accessible. Use relative file paths.\n'


class _ChannelHandler(BaseHandler):
    def dispatch(self, tool_name, args, response, index=0, tool_num=1):
        # BaseHandler also calls do_<name> without a registry entry. In particular,
        # enter_plan_mode would otherwise let a model bind an arbitrary host path.
        if tool_name not in ('no_tool', 'bad_json') and self.registry.get(tool_name) is None:
            return StepOutcome({'status': 'error', 'error': 'Tool not available in this conversation'})
        try:
            if tool_name in ('file_read', 'file_write', 'file_patch'):
                args['path'] = str(workspace_file(Path(self.cwd), args.get('path')))
            elif tool_name == 'declare_outputs':
                paths = args.get('paths')
                if not isinstance(paths, list):
                    raise ValueError('Expected output paths')
                args['paths'] = [str(workspace_file(Path(self.cwd), path)) for path in paths]
        except (OSError, ValueError):
            return StepOutcome({'status': 'error', 'error': 'Expected a file inside this workspace'})
        return (yield from super().dispatch(tool_name, args, response, index, tool_num))


class _ChannelAgent(ZeroAgent):
    # extensions_enabled=False retains the safety gate but normally still installs
    # host project, tracing and worldline plugins. These do not belong in a chat.
    _INTERNAL_EXTENSIONS = ()
    _reply_images: tuple[str, ...] = ()

    def reload_config(self) -> bool:
        # A YAML reload would replace the session paths and enable host plugins.
        return False

    def _checkpoint_source(self) -> str:
        return 'channel'

    def _build_prompt_assembly(self, *, prompt_capabilities=()) -> PromptAssembly:
        assembly = super()._build_prompt_assembly(prompt_capabilities=prompt_capabilities)
        return PromptAssembly(tuple(b for b in assembly.blocks if b.name != 'self_modification'))

    def _workspace_image(self, path) -> bool:
        if not isinstance(path, str):
            return False
        try:
            return str(workspace_attachment(Path(self.config.workspace_dir), path)) == path
        except (OSError, ValueError):
            return False

    def restore_checkpoint(self, checkpoint):
        # Old archives could embed an earlier session's image refs in a checkpoint.
        if isinstance(checkpoint, dict):
            checkpoint = checkpoint.copy()
            for field in ('history', 'pending_messages'):
                messages = checkpoint.get(field)
                if not isinstance(messages, list):
                    continue
                for index, message in enumerate(messages):
                    content = message.get('content') if isinstance(message, dict) else None
                    if not isinstance(content, list):
                        continue
                    owned = [
                        block for block in content
                        if (not isinstance(block, dict) or block.get('type') != IMAGE_REF_TYPE
                            or self._workspace_image(block.get('path')))
                    ]
                    if len(owned) == len(content):
                        continue
                    if messages is checkpoint.get(field):
                        checkpoint[field] = messages.copy()
                    checkpoint[field][index] = {**message, 'content': owned or ''}
        return super().restore_checkpoint(checkpoint)

    def _pending_continuation_content(self, pending, answer):
        content = super()._pending_continuation_content(pending, answer)
        return build_initial_user_content(content, self._reply_images) or content

    def run(self, user_input, system_prompt=None, initial_user_content=None, **kwargs):
        # Attachments bypass tool dispatch. Only literal workspace files may
        # reach the backend's native-image conversion.
        root = Path(self.config.workspace_dir)
        images = []
        if isinstance(initial_user_content, list):
            for block in initial_user_content:
                if block.get('type') == IMAGE_REF_TYPE:
                    path = block.get('path')
                    if not self._workspace_image(path):
                        raise ValueError('Expected an absolute workspace image path')
                    images.append(path)
        if kwargs.get('plan_path'):
            raise ValueError('Channel sessions do not support host plans')
        if kwargs.get('expected_artifacts'):
            kwargs['expected_artifacts'] = tuple(
                str(workspace_file(root, path)) for path in kwargs['expected_artifacts']
            )
        if system_prompt is not None:
            kwargs['system_prompt'] = system_prompt
        if initial_user_content is not None:
            kwargs['initial_user_content'] = initial_user_content
        if not images or self.pending_task_state is None:
            return super().run(user_input, **kwargs)
        return self._run_with_reply_images(user_input, tuple(images), kwargs)

    def _run_with_reply_images(self, user_input, images, kwargs):
        self._reply_images = images
        try:
            return (yield from super().run(user_input, **kwargs))
        finally:
            self._reply_images = ()


def make_runner(config: AgentConfig, directory: Path, session_id: str, *, group: bool) -> AgentRunner:
    """Build one isolated runner. The router owns checkpoint restore and shutdown."""
    if not session_id:
        raise ValueError('A channel session ID is required')
    directory = directory.resolve()
    workspace = directory / 'workspace'
    sessions = directory / 'sessions'
    memory = directory / 'memory'
    for path in (workspace, sessions, memory):
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.resolve() != path:
            raise ValueError('Session directories must not be links')

    # replace drops process-local attributes (including YAML source and desktop IDs).
    # Deep-copy the retained backend settings, which are mutable during a session.
    scoped = deepcopy(replace(
        config, workspace_dir=str(workspace), memory_dir=str(memory), sessions_dir=str(sessions),
        log_dir=str(sessions) if config.log_dir else None, langfuse=None, enable_worldline=False,
        extensions_home=str(directory), extensions_enabled=False, browser_tools='off',
        extensions_hot_reload=False, extensions_core_restart=False, peer_hint=False,
        extra_write_roots=[], safety_allow_paths=[], permission_mode='ask',
    ))
    scoped._checkpoint_session_id = session_id
    scoped._checkpoint_source = 'channel'

    controls = ToolRegistry()
    register_control_tools(controls, scoped)
    registry = ToolRegistry()
    registry.register(controls.get('complete_task'))
    if not group:
        registry.register(controls.get('declare_outputs'))
    register_user_tools(registry, scoped)
    register_channel_files(registry, scoped, group=group)

    # Supplying a registry also opts out of rebuilding all builtins on /llm.
    agent = _ChannelAgent(
        scoped, handler=_ChannelHandler(registry, scoped.workspace_dir), registry=registry,
        session_log_path=str(sessions / 'model_responses.txt'),
    )
    agent.memory = _ChannelMemory(scoped.memory_dir, scoped.workspace_dir, scoped.resolved_language)
    return AgentRunner(agent, shared_commands=False)
