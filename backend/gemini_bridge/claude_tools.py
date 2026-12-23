"""Claude Code compatible terminal/file tools (local patch): Read, Write, Edit."""
import base64
import copy
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from collections import OrderedDict
from pathlib import Path
from typing import Annotated, Any

from mcp.server.fastmcp import Image
from mcp.types import ToolAnnotations
from pydantic import Field

from .claude_tool_docs import (
    EDIT_DESCRIPTION,
    EDIT_SCHEMA,
    READ_DESCRIPTION,
    READ_SCHEMA,
    WRITE_DESCRIPTION,
    WRITE_SCHEMA,
)
from .files import commit_temp_file, image_result, prepare_write_target
from .permission_scope import current_session
from .platform_files import open_read, pin_parents, set_file_mode
from .project_edit import MAX_FILE

ACTIONS = ("Read", "Write", "Edit")
MAX_READ_BYTES = 8 * 1024 * 1024
LARGE_READ_BYTES = 64 * 1024 * 1024
DEFAULT_READ_LINES = 2000
MAX_READ_OUTPUT = 256_000
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
MAX_READ_STATE = 4096
FILE_STATE_SUFFIX = " (file state is current in your context — no need to Read it back)"
STALE_MESSAGE = (
    "File has been modified since read, either by the user or by a linter. "
    "Read it again before attempting to write it."
)
NOT_READ_MESSAGE = "File has not been read yet. Read it first before writing to it."
INVALID_NOTEBOOK = (
    'Notebook file is not a valid Jupyter notebook (top-level "cells" must be an array '
    'of cell objects, each with a string or string-array "source").'
)


def _project_file(projects, value: str) -> Path:
    path = projects.file_path(value)
    if any(part.casefold() == ".git" for part in path.parts):
        raise PermissionError("Git metadata is not a project document.")
    return path


def _read_bytes(path: Path, max_bytes: int) -> bytes:
    fd = open_read(path)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Only regular files may be read.")
        if info.st_size > max_bytes:
            raise ValueError(f"File exceeds the {max_bytes // (1024 * 1024)} MiB read limit.")
        data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"File exceeds the {max_bytes // (1024 * 1024)} MiB read limit.")
    return data


def _sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hash_path(path: Path) -> str:
    fd = open_read(path)
    digest = hashlib.sha256()
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Only regular files may be read.")
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _parse_pages(pages: str, total: int | None) -> tuple[int, int]:
    match = re.fullmatch(r"\s*(\d{1,9})(?:\s*(-)\s*(\d{1,9})?)?\s*", pages or "")
    if not match:
        raise ValueError('pages must be a page or range like "3", "1-5", or "3-".')
    start = int(match.group(1))
    if start < 1:
        raise ValueError("pages must use positive page numbers.")
    if match.group(2):
        end = int(match.group(3)) if match.group(3) else (total if total is not None else start)
    else:
        end = start
    if end < start:
        raise ValueError("pages range must be in ascending order.")
    if total is not None:
        if start > total:
            raise ValueError(f"Page {start} is out of range; the PDF has {total} pages.")
        end = min(end, total)
    if end - start + 1 > 20:
        raise ValueError("At most 20 PDF pages may be read per request.")
    return start, end


def _pdf_page_count(path: Path) -> int | None:
    pdfinfo = shutil.which("pdfinfo")
    if not pdfinfo:
        return None
    proc = subprocess.run([pdfinfo, str(path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
    if proc.returncode != 0:
        raise ValueError("pdfinfo failed: " + proc.stderr.decode("utf-8", "replace")[:500])
    match = re.search(rb"^Pages:\s+(\d+)", proc.stdout, re.M)
    return int(match.group(1)) if match else None


def _read_pdf(path: Path, pages: str | None) -> str:
    pdftotext = shutil.which("pdftotext")
    if not pdftotext:
        raise ValueError("pdftotext is not installed; cannot read PDF files.")
    total = _pdf_page_count(path)
    start = end = None
    if pages:
        start, end = _parse_pages(pages, total)
    elif total is not None and total > 10:
        raise ValueError(
            f"PDF has {total} pages, which exceeds the 10-page limit for reading without pages. "
            'Pass pages (e.g., pages: "1-5"; maximum 20 pages per request).'
        )
    cmd = [pdftotext, "-layout"]
    if start is not None and end is not None:
        cmd += ["-f", str(start), "-l", str(end)]
    cmd += [str(path), "-"]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    if proc.returncode != 0:
        raise ValueError("pdftotext failed: " + proc.stderr.decode("utf-8", "replace")[:500])
    text = proc.stdout.decode("utf-8", "replace")
    if len(text) > MAX_READ_OUTPUT:
        text = text[:MAX_READ_OUTPUT] + "\n[truncated; pass pages to read a smaller range]\n"
    if not text.strip():
        return "[No extractable text in the requested PDF pages.]"
    return text


def _render_text(content: str, path: Path, offset: int, limit: int | None) -> str:
    if content == "":
        return "<system-reminder>Warning: the file exists but the contents are empty.</system-reminder>"
    content = content.replace("\r\n", "\n")
    lines = content.split("\n")
    total = len(lines)
    start = max(1, int(offset or 1))
    if start > total:
        return (
            f"<system-reminder>Warning: the file exists but is shorter than the provided offset "
            f"({start}). The file has {total} lines.</system-reminder>"
        )
    count = int(limit) if limit and limit > 0 else DEFAULT_READ_LINES
    end = min(total, start + count - 1)
    out, size, shown = [], 0, start - 1
    for index in range(start - 1, end):
        rendered = f"{index + 1}\t{lines[index]}"
        if len(rendered) > MAX_READ_OUTPUT:
            rendered = rendered[:MAX_READ_OUTPUT] + "...[line truncated]"
        added = len(rendered) + (1 if out else 0)
        if out and size + added > MAX_READ_OUTPUT:
            break
        out.append(rendered)
        size += added
        shown = index + 1
    text = "\n".join(out)
    if shown < total:
        remaining = max(1, shown - start + 1)
        text += (
            f"\n[Truncated: PARTIAL view — {path}: showing lines {start}-{shown} of {total}. "
            f"Call Read with offset={shown + 1} limit={remaining} for the next page.]"
        )
    return text


def _notebook_output_text(out: dict) -> str:
    def join(value) -> str:
        if isinstance(value, str):
            return value
        if isinstance(value, list):
            return "".join(item for item in value if isinstance(item, str))
        return ""

    kind = out.get("output_type")
    if kind == "stream":
        return join(out.get("text"))
    if kind in ("execute_result", "display_data"):
        data = out.get("data")
        return join(data.get("text/plain")) if isinstance(data, dict) else ""
    if kind == "error":
        traceback = out.get("traceback")
        tail = "\n".join(str(item) for item in traceback) if isinstance(traceback, list) else ""
        return f"{out.get('ename', '')}: {out.get('evalue', '')}\n{tail}"
    return ""


def _notebook_image(out: dict):
    data = out.get("data")
    if not isinstance(data, dict):
        return None
    for mime, fmt in (("image/png", "png"), ("image/jpeg", "jpeg")):
        raw = data.get(mime)
        if not isinstance(raw, str):
            continue
        try:
            return Image(data=base64.b64decode("".join(raw.split())), format=fmt)
        except Exception:
            return None
    return None


def _notebook_result(raw: bytes, path: Path) -> Any:
    try:
        notebook = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError(INVALID_NOTEBOOK) from exc
    cells = notebook.get("cells") if isinstance(notebook, dict) else None
    if not isinstance(cells, list):
        raise ValueError(INVALID_NOTEBOOK)
    for cell in cells:
        if not isinstance(cell, dict):
            raise ValueError(INVALID_NOTEBOOK)
        source = cell.get("source")
        if not (isinstance(source, str) or (
            isinstance(source, list) and all(isinstance(item, str) for item in source)
        )):
            raise ValueError(INVALID_NOTEBOOK)
    language = "python"
    metadata = notebook.get("metadata")
    kernel = metadata.get("kernelspec") if isinstance(metadata, dict) else None
    if isinstance(kernel, dict) and isinstance(kernel.get("language"), str) and kernel["language"]:
        language = kernel["language"]

    pieces: list[Any] = []
    for index, cell in enumerate(cells):
        cell_type = cell.get("cell_type") if isinstance(cell.get("cell_type"), str) else ""
        source = cell.get("source")
        source = "".join(source) if isinstance(source, list) else (source or "")
        cell_id = cell.get("id") if isinstance(cell.get("id"), str) and cell.get("id") else f"cell-{index}"
        tags = []
        if cell_type != "code":
            tags.append(f"<cell_type>{cell_type}</cell_type>")
        elif language != "python":
            tags.append(f"<language>{language}</language>")
        block = f'<cell id="{cell_id}">{"".join(tags)}{source}</cell id="{cell_id}">'
        text_outputs: list[str] = []
        images: list[Image] = []
        if cell_type == "code" and isinstance(cell.get("outputs"), list):
            for out in cell["outputs"]:
                if not isinstance(out, dict):
                    continue
                text = _notebook_output_text(out)
                if text:
                    text_outputs.append("\n" + text)
                image = _notebook_image(out)
                if image is not None:
                    images.append(image)
        if images:
            pieces.append(block + "".join(text_outputs))
            pieces.extend(images)
        else:
            pieces.append(block + "".join(text_outputs))
    if not any(isinstance(piece, Image) for piece in pieces):
        return "\n\n".join(pieces)
    merged: list[Any] = []
    for piece in pieces:
        if isinstance(piece, str) and merged and isinstance(merged[-1], str):
            merged[-1] += "\n\n" + piece
        else:
            merged.append(piece)
    return merged


def _resolve(resolver, cid, action, arguments):
    path = _project_file(resolver.projects, arguments["file_path"])
    rights = {"Read": ("read",), "Write": ("write",), "Edit": ("read", "write")}[action]
    return resolver.target_scope(None, rights, [path], action, "")


def register_claude_tools(ctx):
    mcp = ctx.mcp
    read_state: OrderedDict[tuple, str] = OrderedDict()

    def current_scope():
        call = ctx.current_call()
        if call and len(call) > 1:
            return call[1]
        return None

    def state_key():
        session = current_session.get()
        if isinstance(session, dict) and session.get("token"):
            return ("chat", session["token"])
        call = ctx.current_call()
        return ("cid", call[0]) if call else None

    def remember(path: Path, sha: str) -> None:
        key = state_key()
        if key is None:
            return
        entry = (key, str(path))
        read_state[entry] = sha
        read_state.move_to_end(entry)
        while len(read_state) > MAX_READ_STATE:
            read_state.popitem(last=False)

    def saved_sha(path: Path) -> str | None:
        key = state_key()
        if key is None:
            return None
        return read_state.get((key, str(path)))

    def require_read(path: Path) -> str:
        saved = saved_sha(path)
        if saved is None:
            raise ValueError(NOT_READ_MESSAGE)
        return saved

    def missing(path: Path) -> str:
        scope = current_scope()
        cwd = getattr(scope, "checkout", None) if scope is not None else None
        if cwd:
            return f"File does not exist. Note: your current working directory is {cwd}."
        return f"File does not exist: {path}"

    def write_atomic(path: Path, data: bytes, *, create_parents: bool, create_only: bool,
                     expected_sha: str | None = None) -> None:
        if create_parents:
            path.parent.mkdir(parents=True, exist_ok=True)
        with pin_parents(path):
            exists, mode = prepare_write_target(path, overwrite=not create_only)
            fd, temp_path = tempfile.mkstemp(dir=path.parent, prefix=".claude-edit-")
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                    set_file_mode(stream.fileno(), mode)
                if expected_sha is not None and _hash_path(path) != expected_sha:
                    raise ValueError("File changed while staging this edit; nothing was written.")
                commit_temp_file(temp_path, path, exists=exists, overwrite=not create_only)
            finally:
                Path(temp_path).unlink(missing_ok=True)

    def read_limited(path: Path, allow_large: bool) -> bytes:
        max_bytes = LARGE_READ_BYTES if allow_large else MAX_READ_BYTES
        try:
            data = _read_bytes(path, max_bytes)
        except ValueError as exc:
            if not allow_large and "read limit" in str(exc):
                raise ValueError(f"{exc} Set allow_large=true to read up to 64 MiB.") from exc
            raise
        if b"\x00" in data:
            raise ValueError(
                "File has NUL bytes: binary data, UTF-16/UTF-32 without a byte-order mark, "
                "or text with embedded NULs."
            )
        return data

    def decode_text(data: bytes) -> str:
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(
                "File is not valid UTF-8: it uses a legacy encoding such as Windows-1252, "
                "Shift-JIS or GBK, or it is binary."
            ) from exc

    def read_text_file(path: Path) -> tuple[str, str]:
        data = read_limited(path, False)
        return _sha_bytes(data), decode_text(data)

    @mcp.tool(description=READ_DESCRIPTION, annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
    async def Read(
        file_path: Annotated[str, Field(description="The absolute path to the file to read")],
        offset: Annotated[int, Field(ge=0, description="The line number to start reading from. Only provide if the file is too large to read at once")] = 0,
        limit: Annotated[int, Field(gt=0, description="The number of lines to read. Only provide if the file is too large to read at once.")] = DEFAULT_READ_LINES,
        pages: Annotated[str, Field(description='Page range for PDF files (e.g., "1-5", "3", "10-20"). Only applicable to PDF files. Maximum 20 pages per request.')] = "",
        allow_large: Annotated[bool, Field(description="Set to true to read a text file, or a line range of one, that is over the usual size limits, up to what still fits in your context. Only use this when you genuinely need all of it or the user asked for the whole file; otherwise read it in parts with offset and limit, or search it.")] = False,
    ) -> Any:
        """Read a project file with cat -n style line numbers, images, PDF pages, or notebook cells."""
        path = _project_file(ctx.projects, file_path)
        try:
            info = path.stat()
        except FileNotFoundError as exc:
            raise ValueError(missing(path)) from exc
        if stat.S_ISDIR(info.st_mode):
            raise ValueError(f"EISDIR: illegal operation on a directory, read '{path}'")
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Only regular files may be read.")
        suffix = path.suffix.lower()
        if suffix in IMAGE_SUFFIXES:
            result = image_result(
                path, 5 * 1024 * 1024,
                upload_issuer=getattr(ctx.auth, "issuer", None),
                create_download_ticket=getattr(ctx.auth, "create_download_ticket", None),
            )
            remember(path, _hash_path(path))
            return result
        if suffix == ".pdf":
            result = _read_pdf(path, pages or None)
            remember(path, _hash_path(path))
            return result
        data = read_limited(path, allow_large)
        if suffix == ".ipynb":
            if not data:
                remember(path, _sha_bytes(data))
                return "<system-reminder>Warning: the file exists but the contents are empty.</system-reminder>"
            result = _notebook_result(data, path)
            remember(path, _sha_bytes(data))
            return result
        content = decode_text(data)
        remember(path, _sha_bytes(data))
        return _render_text(content, path, offset or 1, limit or None)

    @mcp.tool(description=WRITE_DESCRIPTION, annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False))
    async def Write(
        file_path: Annotated[str, Field(description="The absolute path to the file to write (must be absolute, not relative)")],
        content: Annotated[str, Field(description="The content to write to the file")],
    ) -> Any:
        """Write UTF-8 text to a file, creating parent directories and overwriting after Read."""
        path = _project_file(ctx.projects, file_path)
        data = content.encode("utf-8")
        if len(data) > MAX_FILE:
            raise ValueError("Content exceeds the 8 MiB file limit.")
        if b"\x00" in data:
            raise ValueError("Text files cannot contain NUL bytes.")
        if path.exists():
            if path.is_dir():
                raise ValueError(f"EISDIR: illegal operation on a directory, write '{path}'")
            saved = require_read(path)
            sha, _ = read_text_file(path)
            if sha != saved:
                raise ValueError(STALE_MESSAGE)
            write_atomic(path, data, create_parents=False, create_only=False, expected_sha=saved)
            remember(path, _sha_bytes(data))
            return f"The file {path} has been updated successfully.{FILE_STATE_SUFFIX}"
        write_atomic(path, data, create_parents=True, create_only=True)
        remember(path, _sha_bytes(data))
        return f"File created successfully at: {path}{FILE_STATE_SUFFIX}"

    @mcp.tool(description=EDIT_DESCRIPTION, annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False))
    async def Edit(
        file_path: Annotated[str, Field(description="The absolute path to the file to modify")],
        old_string: Annotated[str, Field(description="The text to replace")],
        new_string: Annotated[str, Field(description="The text to replace it with (must be different from old_string)")],
        replace_all: Annotated[bool, Field(description="Replace all occurrences of old_string (default false)")] = False,
    ) -> Any:
        """Perform an exact string replacement in a file; empty old_string creates a new file."""
        path = _project_file(ctx.projects, file_path)
        if old_string == new_string:
            raise ValueError("No changes to make: old_string and new_string are exactly the same.")
        exists = path.exists()
        if exists:
            if path.is_dir():
                raise ValueError(f"EISDIR: illegal operation on a directory, read '{path}'")
            old_view = old_string.replace("\r\n", "\n")
            new_view = new_string.replace("\r\n", "\n")
            if old_string == "":
                sha, raw = read_text_file(path)
                before = raw.replace("\r\n", "\n")
                if before.strip():
                    raise ValueError("Cannot create new file - file already exists.")
                saved = require_read(path)
                if sha != saved:
                    raise ValueError(STALE_MESSAGE)
                after = new_view
                crlf = "\r\n" in raw
                replaced_all = False
            else:
                saved = require_read(path)
                sha, raw = read_text_file(path)
                if sha != saved:
                    raise ValueError(STALE_MESSAGE)
                before = raw.replace("\r\n", "\n")
                crlf = "\r\n" in raw
                count = before.count(old_view)
                if count == 0:
                    raise ValueError(f"String to replace not found in file.\nString: {old_string}")
                if count > 1 and not replace_all:
                    raise ValueError(
                        f"Found {count} matches of the string to replace, but replace_all is false. "
                        "To replace all occurrences, set replace_all to true. To replace only one occurrence, "
                        "please provide more context to uniquely identify the instance.\n"
                        f"String: {old_string}"
                    )
                after = before.replace(old_view, new_view) if replace_all else before.replace(old_view, new_view, 1)
                replaced_all = bool(replace_all)
            stored = after.replace("\n", "\r\n") if crlf else after
            data = stored.encode("utf-8")
            if len(data) > MAX_FILE:
                raise ValueError("Result would exceed the 8 MiB file limit.")
            if b"\x00" in data:
                raise ValueError("Text files cannot contain NUL bytes.")
            write_atomic(path, data, create_parents=False, create_only=False, expected_sha=saved)
            remember(path, _sha_bytes(data))
            if replaced_all:
                return f"The file {path} has been updated. All occurrences were successfully replaced.{FILE_STATE_SUFFIX}"
            return f"The file {path} has been updated successfully.{FILE_STATE_SUFFIX}"
        if old_string != "":
            raise ValueError(missing(path))
        data = new_string.encode("utf-8")
        if len(data) > MAX_FILE:
            raise ValueError("Result would exceed the 8 MiB file limit.")
        if b"\x00" in data:
            raise ValueError("Text files cannot contain NUL bytes.")
        write_atomic(path, data, create_parents=True, create_only=True)
        remember(path, _sha_bytes(data))
        return f"The file {path} has been updated successfully.{FILE_STATE_SUFFIX}"

    for name, schema in (("Read", READ_SCHEMA), ("Write", WRITE_SCHEMA), ("Edit", EDIT_SCHEMA)):
        tool = mcp._tool_manager.get_tool(name)
        if tool is None:
            raise RuntimeError(f"Tool {name!r} was not registered.")
        tool.parameters = copy.deepcopy(schema)
    ctx.register_tools(ACTIONS, _resolve)
