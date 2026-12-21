"""Read-only data tools for one console. Never pass a host path or a shell to the model."""
from __future__ import annotations

import base64
import json
import os
import re
import stat
from contextlib import contextmanager
from itertools import islice
from pathlib import Path

RUN = re.compile(r"cloudphone-(m[0-9]+)-[\w-]+-\d{8}-\d{6}")


def device_roots(root):
    roots = {"current": root}
    if match := RUN.fullmatch(root.name):
        device = match[1]
        state = root.parent / f"vista-watchdog-{device}"
        if not state.is_symlink() and state.is_dir():
            roots["state"] = state
        for path in sorted(root.parent.glob(f"cloudphone-{device}-*"), key=lambda p: p.name[-15:], reverse=True):
            if path != root and RUN.fullmatch(path.name) and not path.is_symlink() and path.is_dir():
                roots[path.name] = path
    return roots


@contextmanager
def opened(roots, path, directory=False):
    # Resolve one component at a time relative to a pinned directory descriptor.
    # Never follow a link, even if a live writer swaps one in during the read.
    parts = path.split("/")
    if (parts[0] not in roots or any(p in ("", ".", "..") for p in parts)
            or "\\" in path or "\x00" in path):
        raise ValueError("Invalid device path")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    root = roots[parts[0]]
    fd = os.open(root, flags | os.O_DIRECTORY)
    try:
        for i, part in enumerate(parts[1:], 1):
            child = os.open(part, flags | (os.O_DIRECTORY if directory or i < len(parts)-1 else 0), dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        if directory:
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError("Not a directory")
        elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Not a regular device file")
        yield fd, info
    finally:
        os.close(fd)


def lookup(roots, name, path, offset=0, query=""):
    if not isinstance(path, str) or type(offset) is not int or offset < 0 or not isinstance(query, str):
        raise ValueError("Invalid arguments")
    if name == "list_files":
        path = path.rstrip("/")
        if path == ".":
            return list(roots)[offset:offset+200]
        with opened(roots, path, directory=True) as (fd, _), os.scandir(fd) as entries:
            page = []
            visible = (item for item in entries if item.is_dir(follow_symlinks=False)
                       or item.is_file(follow_symlinks=False))
            for item in islice(visible, offset, offset+200):
                if item.is_dir(follow_symlinks=False):
                    page.append(item.name + "/")
                elif item.is_file(follow_symlinks=False):
                    page.append(item.name)
            return page
    if name not in ("read", "grep", "read_image", "read_bytes"):
        raise ValueError("Unknown tool")
    with opened(roots, path) as (fd, info):
        if name == "read_image":
            if info.st_size > 12_000_000:
                raise ValueError("Image too large")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                data = stream.read(12_000_001)
            if data.startswith(b"\x89PNG\r\n\x1a\n"):
                mime = "png"
            elif data.startswith(b"\xff\xd8\xff"):
                mime = "jpeg"
            elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
                mime = "webp"
            else:
                raise ValueError("Unknown image format")
            return "data:image/" + mime + ";base64," + base64.b64encode(data).decode()
        os.lseek(fd, offset, os.SEEK_SET)
        if name == "grep":
            if not query or len(query) > 256:
                raise ValueError("Missing search term")
            needle = query.encode()
            data = os.read(fd, 8*1024*1024)
            hits = []
            pos = 0
            while len(hits) < 20 and (index := data.find(needle, pos)) >= 0:
                hits.append([offset+index, data[max(0,index-180):index+len(needle)+300].decode(errors="replace")])
                pos = index + len(needle)
            end = offset + (pos if len(hits) == 20 else max(1, len(data)-len(needle)+1))
            if len(hits) < 20 and offset + len(data) >= info.st_size:
                end = info.st_size
            return dict(matches=hits, next=end if end < info.st_size else None)
        data = os.read(fd, 12288 if name == "read_bytes" else 49152)
        content = base64.b64encode(data).decode() if name == "read_bytes" else data.decode(errors="replace")
        return dict(content=content, size=info.st_size, next=offset+len(data) if offset+len(data)<info.st_size else None)


def tool(name, description):
    props = {"path": {"type": "string"}}
    required = ["path"]
    if name != "read_image":
        props["offset"] = {"type": "integer", "description": "从零开始的字节偏移，列目录时为条目偏移"}
    if name == "grep":
        props["query"] = {"type": "string"}
        required.append("query")
    return dict(type="function", name=name, description=description, strict=False,
                parameters=dict(type="object", properties=props, required=required, additionalProperties=False))


TOOLS = [tool("list_files", "列目录，根为 .，每页 200 项，目录名以 / 结尾"),
         tool("read", "分段读取 UTF-8 文本，next 是下页偏移"),
         tool("grep", "在单个文件内搜索字面量，返回匹配上下文和下一页偏移"),
         tool("read_bytes", "分段读取任意格式文件，返回 base64"),
         tool("read_image", "查看 PNG、JPEG 或 WebP 图片")]


def partial_answer(raw):
    # Only expose the JSON answer string. Tool arguments and citations stay private.
    match = re.search(r'"answer"\s*:\s*"((?:[^"\\]|\\.)*)', raw)
    if not match:
        return ""
    try:
        return json.loads('"' + match[1] + '"')[:6000]
    except ValueError:
        return ""  # Incomplete Unicode escape.


def response(url, key, model, messages, progress):
    import requests

    body = dict(model=model, input=messages, tools=TOOLS, stream=True, store=False,
                reasoning={"effort":"low"}, max_output_tokens=4096)
    with requests.post(url.rstrip("/") + "/responses", json=body, stream=True,
                       headers={"Authorization": "Bearer " + key}, timeout=(8, 80)) as result:
        result.raise_for_status()
        raw = ""
        for line in result.iter_lines(chunk_size=128):
            if line.startswith(b"data:") and line[5:].strip() != b"[DONE]":
                event = json.loads(line[5:])
                if progress and event.get("type") == "response.output_text.delta":
                    raw += event["delta"]
                    if text := partial_answer(raw):
                        progress(text)
                if event.get("type") == "response.completed":
                    return event["response"]["output"]
    raise RuntimeError("Incomplete analysis response")


def ask_model(roots, work, prompt, progress=None):
    from vista.benchmarks.cloudphone import auditor

    url, key = auditor.load_provider_env()
    model = os.getenv("VISTA_AUDITOR_MODEL") or auditor.DEFAULT_AUDITOR_MODEL
    roots = {"report": work, **roots}
    messages = [dict(role="user", content=prompt)]
    seen = set()
    images_left = 6
    for _ in range(16):
        output = response(url, key, model, messages, progress)
        calls = [item for item in output if item["type"] == "function_call"]
        if not calls:
            return "".join(p["text"] for item in output if item["type"] == "message"
                           for p in item["content"] if p["type"] == "output_text").strip(), seen
        # Stateless replay: only continue the tool calls, never forward private reasoning.
        messages.extend(calls)
        images = []
        for call in calls:
            try:
                args = json.loads(call["arguments"])
                name = call["name"]
                if isinstance(args, dict) and isinstance(args.get("path"), str):
                    path = args["path"]
                    if "/" not in path and path not in roots and path not in ("", ".", ".."):
                        args["path"] = "report/" + path
                if name == "read_image" and not images_left:
                    raise ValueError("Image budget exhausted")
                data = lookup(roots, name, **args)
                if name == "read_image":
                    images_left -= 1
                    path = args["path"]
                    if path.startswith("report/"):
                        seen.add(path[7:])
                    images.extend([dict(type="input_text", text=path), dict(type="input_image", image_url=data)])
                    data = "已附图"
                text = json.dumps(data, ensure_ascii=False)
            except (ValueError, TypeError, OSError, OverflowError):
                text = "无法读取。请检查设备范围、路径、格式或读取限额。"
            messages.append(dict(type="function_call_output", call_id=call["call_id"], output=text))
        if images:
            messages.append(dict(role="user", content=images))
    raise RuntimeError("Too many analysis steps")
