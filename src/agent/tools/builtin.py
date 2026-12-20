"""The local tools as registry entries: schemas, model-facing descriptions, handlers."""

import asyncio
from typing import Any

from agent.config import Config
from agent.tools.local import list_dir, read_file
from agent.tools.python_runner import run_python
from agent.tools.registry import ToolSpec
from agent.tools.result import ToolResult

# The registry's timeout for run_python must outlast the runner's own, so the runner can kill
# the process group and report cleanly instead of being cancelled from outside.
PYTHON_TIMEOUT_GRACE_S = 5
RESULT_HEADER_ALLOWANCE = 200


def local_tools(config: Config) -> list[ToolSpec]:
    workspace = config.workspace

    async def read_file_tool(args: dict[str, Any]) -> ToolResult:
        return await asyncio.to_thread(
            read_file,
            workspace,
            args["path"],
            max_chars=config.max_result_chars,
            max_bytes=config.max_read_bytes,
        )

    async def list_dir_tool(args: dict[str, Any]) -> ToolResult:
        return await asyncio.to_thread(list_dir, workspace, args.get("path", "."))

    async def run_python_tool(args: dict[str, Any]) -> ToolResult:
        return await run_python(
            workspace,
            args["code"],
            timeout_s=config.python_timeout_s,
            max_chars=config.max_result_chars,
            allow_unsandboxed=config.allow_unsandboxed_python,
        )

    return [
        ToolSpec(
            name="read_file",
            description=(
                "Read a UTF-8 text file from the workspace. Use when you need the contents of "
                "a file. Paths are relative to the workspace root and cannot leave it. "
                "Binary files and very large files are rejected. Long files are truncated."
            ),
            input_schema={
                "type": "object",
                "properties": {"path": {"type": "string", "description": "File path"}},
                "required": ["path"],
                "additionalProperties": False,
            },
            handler=read_file_tool,
        ),
        ToolSpec(
            name="list_dir",
            description=(
                "List the entries of a workspace directory, one per line as name, type and "
                "size. Use when you need to see what files exist. Defaults to the workspace "
                "root. Directories end with a slash. At most 500 entries are shown."
            ),
            input_schema={
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Directory path"}},
                "additionalProperties": False,
            },
            handler=list_dir_tool,
        ),
        ToolSpec(
            name="run_python",
            description=(
                "Run Python code in a separate process with the workspace as its working "
                "directory. Use for calculations, data processing or creating files in the "
                "workspace. Print results to see them. Returns the exit code, stdout and "
                "stderr. Stdin is closed, and runs are stopped after a time limit."
            ),
            input_schema={
                "type": "object",
                "properties": {"code": {"type": "string", "description": "Python source"}},
                "required": ["code"],
                "additionalProperties": False,
            },
            handler=run_python_tool,
            timeout_s=config.python_timeout_s + PYTHON_TIMEOUT_GRACE_S,
            # two streams, each cut to max_result_chars by the runner, plus headers
            max_chars=2 * config.max_result_chars + RESULT_HEADER_ALLOWANCE,
        ),
    ]
