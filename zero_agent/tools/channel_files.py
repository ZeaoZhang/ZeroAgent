"""Channel-only file capabilities. Never resolve host aliases or expand file refs."""

from __future__ import annotations

import os
from pathlib import Path
import stat

from zero_agent.core.config import AgentConfig
from zero_agent.core.safety import write_denial
from zero_agent.tools.builtin.file import file_read, register_file_tools, replace_file_patch
from zero_agent.tools.registry import ToolRegistry
from zero_agent.utils.text import smart_format


def workspace_file(root: Path, raw: str) -> Path:
    """Accept literal workspace filenames only, including not-yet-created outputs."""
    if not isinstance(raw, str) or not raw.strip() or raw.startswith(('~', '<')):
        raise ValueError('Expected a workspace file path')
    relative = (root / raw).relative_to(root)
    if not relative.parts or '..' in relative.parts or relative.is_reserved():
        raise ValueError('Expected a workspace file path')
    path = root
    for part in relative.parts:
        if os.name == 'nt' and (':' in part or part.endswith(('.', ' '))):
            raise ValueError('Invalid path component')
        path /= part
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError('Links are not allowed')
        if not stat.S_ISDIR(info.st_mode) and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            raise ValueError('Expected an unlinked regular file')
    return path


def open_workspace_file(root: Path, name: str, flags: int) -> int:
    """Don't follow directory swaps or truncate a hard link before fstat."""
    path = workspace_file(root, name)
    truncate = flags & os.O_TRUNC
    flags = (flags & ~os.O_TRUNC) | getattr(os, 'O_BINARY', 0)
    if os.name == 'nt':
        if flags & os.O_CREAT:
            path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, flags, 0o600)
    else:
        directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        parent = os.open(root, directory)
        try:
            for part in path.relative_to(root).parts[:-1]:
                try:
                    child = os.open(part, directory, dir_fd=parent)
                except FileNotFoundError:
                    if not flags & os.O_CREAT:
                        raise
                    os.mkdir(part, 0o700, dir_fd=parent)
                    child = os.open(part, directory, dir_fd=parent)
                os.close(parent)
                parent = child
            fd = os.open(path.name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent)
        finally:
            os.close(parent)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('Only regular workspace files are allowed')
        if truncate:
            os.ftruncate(fd, 0)
        return fd
    except BaseException:
        os.close(fd)
        raise


class _Files:
    def __init__(self, config: AgentConfig):
        self.config = config
        self.root = Path(config.workspace_dir)

    def _open(self, name: str, flags: int) -> int:
        return open_workspace_file(self.root, name, flags)

    def read(self, args, response, handler):
        yield '[Action] Reading workspace file\n'
        result = file_read(
            args.get('path', ''), start=args.get('start', 1), keyword=args.get('keyword'),
            count=args.get('count', 200), show_linenos=args.get('show_linenos', True),
            opener=self._open,
        )
        if result.startswith('Error:'):
            return {'status': 'error', 'error': 'Cannot read this workspace file'}
        return smart_format(result, max_str_len=15000 // max(args.get('_tool_num', 1), 1))

    def write(self, args, response, handler):
        yield '[Action] Writing workspace file\n'
        return self._change(args, patch=False)

    def patch(self, args, response, handler):
        yield '[Action] Patching workspace file\n'
        return self._change(args, patch=True)

    def _change(self, args, *, patch: bool):
        content = args.get('new_content' if patch else 'content')
        mode = 'overwrite' if patch else args.get('mode', 'overwrite')
        if not isinstance(content, str) or '{{file:' in content or (not patch and not content.strip()):
            return {'status': 'error', 'error': 'Supply literal file content, not file references'}
        if mode not in ('overwrite', 'append', 'prepend'):
            return {'status': 'error', 'error': 'Invalid write mode'}
        try:
            path = workspace_file(self.root, args.get('path'))
            if write_denial(str(path), self.config):
                return {'status': 'error', 'error': 'Protected file'}
            newline = '' if patch else None
            if patch or (mode == 'prepend' and path.exists()):
                with open(path, encoding='utf-8', newline=newline, opener=self._open) as stream:
                    previous = stream.read()
                if patch:
                    old = args.get('old_content')
                    if not isinstance(old, str):
                        return {'status': 'error', 'error': 'Expected one unique old_content match'}
                    try:
                        content = replace_file_patch(previous, old, content)
                    except ValueError:
                        return {'status': 'error', 'error': 'Expected one unique old_content match'}
                else:
                    content += previous
            with open(path, 'a' if mode == 'append' else 'w', encoding='utf-8',
                      newline=newline, opener=self._open) as stream:
                stream.write(content)
            return {'status': 'success'}
        except (ValueError, OSError):
            return {'status': 'error', 'error': 'Cannot modify this workspace file'}


def register_channel_files(registry: ToolRegistry, config: AgentConfig, *, group: bool) -> None:
    """Reuse the standard argument schemas and evidence/effect declarations only."""
    definitions = ToolRegistry()
    register_file_tools(definitions, config)
    files = _Files(config)
    read = definitions.get('file_read')
    read.handler = files.read
    registry.register(read)
    if group:
        return
    write = definitions.get('file_write')
    write.handler = files.write
    write.description = 'Create, overwrite, prepend or append literal text in this session workspace.'
    write.parameters['properties']['path']['description'] = 'Workspace file path'
    registry.register(write)
    patch = definitions.get('file_patch')
    patch.handler = files.patch
    patch.parameters['properties']['new_content']['description'] = 'Literal replacement text'
    registry.register(patch)
