import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
import queue
import secrets
import socket
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

try:
    from PIL import Image, ImageOps
except ImportError:
    Image = ImageOps = None


def normalize_roles(body: dict[str, Any]) -> dict[str, Any]:
    result = dict(body)
    if isinstance(body.get("input"), list):
        result["input"] = [dict(item, role="system") if isinstance(item, dict) and item.get("role") == "developer"
                           else item for item in body["input"]]
    return result


def strip_unsigned_reasoning(body: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """网关不返回 encrypted_content，这类推理记录模型无法复用；实测回传后会触发网关 content_filter，转发前去掉。"""
    items = body.get("input")
    if not isinstance(items, list):
        return body, 0
    kept = [item for item in items if not (isinstance(item, dict) and item.get("type") == "reasoning"
                                           and not item.get("encrypted_content"))]
    removed = len(items) - len(kept)
    return (dict(body, input=kept) if removed else body), removed


def strip_namespace_tools(body: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """网关不支持 Responses 的 namespace 工具组（如 multi_agent_v1），带上会直接返回 400 upstream_error；转发前去掉整组。"""
    tools = body.get("tools")
    if not isinstance(tools, list):
        return body, 0
    kept = [tool for tool in tools if not (isinstance(tool, dict) and tool.get("type") == "namespace")]
    removed = len(tools) - len(kept)
    return (dict(body, tools=kept) if removed else body), removed


def is_image(part):
    return isinstance(part, dict) and part.get("type") == "input_image"


def now_ms() -> int:
    return int(time.time() * 1000)


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def message_text(item: Any) -> str:
    content = item.get("content") if isinstance(item, dict) else None
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part.get("text", "") for part in content if isinstance(part, dict) and isinstance(part.get("text"), str))
    return ""


def system_prompt_of(body: dict[str, Any]) -> str:
    """Responses 请求把系统提示放在 instructions，或放在 input 开头连续的 developer/system 消息里。"""
    parts = [body["instructions"]] if isinstance(body.get("instructions"), str) and body["instructions"] else []
    items = body.get("input")
    if isinstance(items, list):
        for item in items:
            if not (isinstance(item, dict) and item.get("role") in {"developer", "system"}):
                break
            parts.append(message_text(item))
    return "\n\n".join(part for part in parts if part)


def image_size(raw: bytes) -> dict[str, int]:
    """读 PNG 或 JPEG 头里的像素尺寸；其他格式返回空。"""
    if raw[:8] == b"\x89PNG\r\n\x1a\n" and len(raw) >= 24:
        return {"width": int.from_bytes(raw[16:20], "big"), "height": int.from_bytes(raw[20:24], "big")}
    if raw[:2] == b"\xff\xd8":
        index = 2
        while index + 9 < len(raw):
            if raw[index] != 0xFF:
                index += 1
                continue
            marker = raw[index + 1]
            if marker in {0xD8, 0x01} or 0xD0 <= marker <= 0xD7:
                index += 2
                continue
            length = int.from_bytes(raw[index + 2:index + 4], "big")
            if 0xC0 <= marker <= 0xCF and marker not in {0xC4, 0xC8, 0xCC}:
                return {"height": int.from_bytes(raw[index + 5:index + 7], "big"),
                        "width": int.from_bytes(raw[index + 7:index + 9], "big")}
            index += 2 + max(length, 2)
    return {}


def compact_output(items: list[Any]) -> list[dict[str, Any]]:
    """响应里的助手输出：文本、推理摘要、工具调用（含参数）。"""
    result: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "message":
            result.append({"type": "message", "role": item.get("role", "assistant"), "text": message_text(
                {"content": [dict(p, text=p.get("text", "")) for p in item.get("content", []) if isinstance(p, dict)]})})
        elif kind == "reasoning":
            summary = item.get("summary") if isinstance(item.get("summary"), list) else []
            result.append({"type": "reasoning", "text": "\n".join(str(p.get("text", "")) for p in summary if isinstance(p, dict)).strip()})
        elif kind in {"function_call", "custom_tool_call"}:
            entry = {"type": kind, "call_id": item.get("call_id") or item.get("id"), "name": item.get("name")}
            if item.get("namespace"):
                entry["namespace"] = item["namespace"]
            entry["arguments" if kind == "function_call" else "input"] = item.get("arguments" if kind == "function_call" else "input")
            result.append(entry)
        else:
            result.append({"type": str(kind), "raw": item})
    return result


def convert_tools(tools: Any) -> list[dict[str, Any]]:
    """把 Responses 的工具定义整理成 Chat Completions 风格 {type:function, function:{name,description,parameters}}。
    namespace 展开为独立函数并记下命名空间；自由格式工具和内置工具保留原始定义，保证每个可被调用的名字都有定义。"""
    result: list[dict[str, Any]] = []

    def add(tool: Any, namespace: str = ""):
        if not isinstance(tool, dict):
            return
        kind = tool.get("type")
        if kind == "namespace":
            for nested in tool.get("tools") or []:
                add(nested, str(tool.get("name") or namespace))
            return
        if kind == "function" and tool.get("name"):
            function = {"name": tool["name"], "description": tool.get("description", ""),
                        "parameters": tool.get("parameters") or {"type": "object", "properties": {}}}
            if "strict" in tool:
                function["strict"] = tool["strict"]
            entry: dict[str, Any] = {"type": "function", "function": function}
        elif kind == "custom" and tool.get("name"):
            entry = {"type": "function", "function": {
                "name": tool["name"], "description": tool.get("description", ""),
                "parameters": {"type": "object", "properties": {"input": {"type": "string"}}, "required": ["input"]}},
                "x_responses_tool": tool}
        else:
            name = str(tool.get("name") or kind or "unknown")
            entry = {"type": "function", "function": {"name": name, "description": str(tool.get("description", "")),
                                                      "parameters": {"type": "object", "properties": {}}},
                     "x_responses_tool": tool}
        if namespace:
            entry["namespace"] = namespace
        result.append(entry)

    for tool in tools if isinstance(tools, list) else []:
        add(tool)
    return result


MAX_INCOMING_BYTES = 512 * 1024 * 1024
SIPS = "/usr/bin/sips"
SHRINK_MIN_BYTES = 300 * 1024


def shrink_image_url(url, cache, max_edge=1568, quality=82):
    """优先用 Pillow 缩图，macOS 可回退 sips；失败或未变小时保留原图。"""
    if not isinstance(url, str) or not url.startswith("data:image/") or ";base64," not in url or len(url) < SHRINK_MIN_BYTES:
        return url
    digest = hashlib.sha256(url.encode()).hexdigest()
    if digest in cache:
        return cache[digest]
    result = url
    if Image is not None and ImageOps is not None:
        try:
            raw = base64.b64decode(url.split(",", 1)[1], validate=False)
            with Image.open(io.BytesIO(raw)) as source:
                image = ImageOps.exif_transpose(source)
                image.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
                if image.mode in ("RGBA", "LA") or "transparency" in image.info:
                    rgba = image.convert("RGBA")
                    background = Image.new("RGB", rgba.size, "white")
                    background.paste(rgba, mask=rgba.getchannel("A"))
                    image = background
                else:
                    image = image.convert("RGB")
                output = io.BytesIO()
                image.save(output, format="JPEG", quality=quality, optimize=True)
                candidate = "data:image/jpeg;base64," + base64.b64encode(output.getvalue()).decode()
                if len(candidate) < len(url):
                    result = candidate
        except Image.DecompressionBombError:
            cache[digest] = url
            return url
        except (OSError, ValueError):
            result = url
    if result is url and os.path.exists(SIPS):
        try:
            raw = base64.b64decode(url.split(",", 1)[1], validate=False)
            with tempfile.TemporaryDirectory(prefix="codex-image-") as directory:
                source, target = os.path.join(directory, "source"), os.path.join(directory, "target.jpg")
                with open(source, "wb") as handle:
                    handle.write(raw)
                done = subprocess.run([SIPS, "-Z", str(max_edge), "-s", "format", "jpeg", "-s", "formatOptions", str(quality),
                                       source, "--out", target], capture_output=True, timeout=30)
                if done.returncode == 0 and os.path.isfile(target):
                    with open(target, "rb") as handle:
                        candidate = "data:image/jpeg;base64," + base64.b64encode(handle.read()).decode()
                    if len(candidate) < len(url):
                        result = candidate
        except (OSError, ValueError, subprocess.SubprocessError):
            result = url
    if len(cache) > 256:
        cache.clear()
    cache[digest] = result
    return result


def shrink_images(body: dict[str, Any], cache) -> tuple[dict[str, Any], dict[str, int]]:
    stats = {"shrunk_images": 0, "image_bytes_saved": 0}
    items = body.get("input")
    if not isinstance(items, list):
        return body, stats
    changed = False
    result = []
    for item in items:
        if isinstance(item, dict) and isinstance(item.get("content"), list) and any(is_image(p) for p in item["content"]):
            content = []
            for part in item["content"]:
                if is_image(part):
                    smaller = shrink_image_url(part.get("image_url"), cache)
                    if smaller is not part.get("image_url"):
                        stats["shrunk_images"] += 1
                        stats["image_bytes_saved"] += len(part["image_url"]) - len(smaller)
                        part = dict(part, image_url=smaller)
                        changed = True
                content.append(part)
            item = dict(item, content=content)
        result.append(item)
    return (dict(body, input=result) if changed else body), stats


def relocate_tool_images(body: dict[str, Any], max_images: int = 6) -> tuple[dict[str, Any], dict[str, int]]:
    """网关会把工具结果里的图片 base64 当文本计 Token；把图片移到紧随其后的用户消息中，并只保留最近几张。"""
    stats = {"moved_images": 0, "dropped_images": 0}
    items = body.get("input")
    if not isinstance(items, list):
        return body, stats
    result, pending = [], []
    for item in items + [None]:
        is_output = isinstance(item, dict) and str(item.get("type", "")).endswith("_call_output")
        if pending and not is_output:
            result.append({"type": "message", "role": "user", "content":
                           [{"type": "input_text", "text": "以下图片由上方工具调用返回（call_id：" +
                             ", ".join(sorted({call for call, _ in pending})) + "）："}] + [part for _, part in pending]})
            pending = []
        if item is None:
            break
        if is_output and isinstance(item.get("output"), list) and any(is_image(part) for part in item["output"]):
            texts = []
            for part in item["output"]:
                if is_image(part):
                    pending.append((str(item.get("call_id", "")), part))
                    stats["moved_images"] += 1
                elif isinstance(part, dict) and isinstance(part.get("text"), str):
                    texts.append(part["text"])
                elif isinstance(part, str):
                    texts.append(part)
            texts.append("[图片已附在随后的用户消息中]")
            item = dict(item, output="\n".join(texts))
        result.append(item)
    seen = 0
    for index in range(len(result) - 1, -1, -1):
        item = result[index]
        if not (isinstance(item, dict) and isinstance(item.get("content"), list)
                and any(is_image(part) for part in item["content"])):
            continue
        content = []
        for part in reversed(item["content"]):
            if is_image(part):
                seen += 1
                if seen > max_images:
                    stats["dropped_images"] += 1
                    part = {"type": "input_text", "text": "[较早的图片已省略以节省上下文；需要时请重新查看]"}
            content.append(part)
        result[index] = dict(item, content=list(reversed(content)))
    if not stats["moved_images"] and not stats["dropped_images"]:
        return body, stats
    return dict(body, input=result), stats


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ResponsesBridge:
    def __init__(self, base_url, api_key, max_output_tokens=65536, developer_role="system", on_request=None,
                 idle_timeout: float = 900, heartbeat_seconds: float = 15, relocate_images=True,
                 max_images: "int | Callable[[], int]" = 6, image_dir=None):
        self.relocate_images = relocate_images
        self.max_images = max_images
        self.image_dir = image_dir
        self.seen_items = set()
        self.image_cache = {}
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.max_output_tokens = max_output_tokens
        self.developer_role = developer_role
        self.on_request = on_request
        self.idle_timeout = idle_timeout
        self.heartbeat_seconds = heartbeat_seconds
        self.cancelled = threading.Event()
        self.connections_lock = threading.Lock()
        self.responses = set()
        self.readers = set()
        self.sequence = 0
        self.seen_context = set()
        self.token = secrets.token_urlsafe(32)
        self.opener = build_opener(NoRedirect)
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                pass

            def error(self, status, message):
                data = json.dumps({"error": {"message": message, "type": "local_bridge_error"}}).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(data)
                self.close_connection = True

            def do_POST(self):
                expected_host = "127.0.0.1:" + str(self.server.server_port)
                if (self.headers.get("Host") != expected_host or self.headers.get("Origin")
                        or not secrets.compare_digest(self.headers.get("Authorization", ""), "Bearer " + bridge.token)):
                    return self.error(403, "本地代理认证失败。")
                if self.path not in {"/v1/responses", "/v1/responses/compact"}:
                    return self.error(404, "本地代理只转发 Responses 请求。")
                response_started = False
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length <= 0 or length > MAX_INCOMING_BYTES:
                        return self.error(413, "Codex 发给本地代理的请求超过 " + str(MAX_INCOMING_BYTES // 1024 // 1024)
                                          + "MiB，请点击“总结上下文”后在新线程继续。")
                    body = json.loads(self.rfile.read(length))
                    if not isinstance(body, dict):
                        return self.error(400, "模型请求必须为 JSON 对象。")
                    if bridge.developer_role == "system":
                        body = normalize_roles(body)
                    seq, context = bridge.describe(body)
                    bridge.capture(body, seq)
                    image_stats = {"moved_images": 0, "dropped_images": 0, "incoming_bytes": length}
                    body, image_stats["dropped_reasoning"] = strip_unsigned_reasoning(body)
                    body, image_stats["dropped_namespace_tools"] = strip_namespace_tools(body)
                    if bridge.relocate_images:
                        limit = bridge.max_images() if callable(bridge.max_images) else bridge.max_images
                        body, moved = relocate_tool_images(body, limit)
                        moved["image_limit"] = limit
                        body, shrunk = shrink_images(body, bridge.image_cache)
                        image_stats.update(moved, **shrunk)
                    if self.path == "/v1/responses":
                        body["max_output_tokens"] = bridge.max_output_tokens
                    if bridge.on_request:
                        compact = ("Summarize the coding session for continuation." in json.dumps(body.get("input", ""), ensure_ascii=False))
                        bridge.on_request({"type": "provider.request", "seq": seq, "time": now_ms(), "path": self.path,
                            "model": body.get("model"), "kind": "compact" if compact or self.path.endswith("/compact") else "loop",
                            "thinking_effort": (body.get("reasoning") or {}).get("effort") if isinstance(body.get("reasoning"), dict) else None,
                            "tool_choice": body.get("tool_choice") if isinstance(body.get("tool_choice"), str) else None,
                            **context, **image_stats,
                            "max_output_tokens": body.get("max_output_tokens"),
                            "input_items": len(body.get("input", [])) if isinstance(body.get("input"), list) else 1,
                            "request_bytes": len(json.dumps(body, ensure_ascii=False).encode()),
                            "auto_compact_request": compact})
                    sent_at = time.monotonic()
                    headers = {"Authorization": "Bearer " + bridge.api_key, "Content-Type": "application/json",
                               "Accept": self.headers.get("Accept", "application/json"),
                               "User-Agent": self.headers.get("User-Agent", "codex-local-studio/0.1.0")}
                    for name in ("OpenAI-Beta", "X-Client-Request-Id"):
                        if self.headers.get(name):
                            headers[name] = self.headers[name]
                    request = Request(bridge.base_url + self.path[len("/v1"):],
                                      data=json.dumps(body, ensure_ascii=False).encode(), headers=headers)
                    try:
                        response = bridge.opener.open(request, timeout=bridge.idle_timeout)
                    except HTTPError as error:
                        response = error
                    with bridge.connections_lock:
                        bridge.responses.add(response)
                    try:
                        with response:
                            content_type = response.headers.get("Content-Type", "application/json")
                            self.send_response(response.code)
                            self.send_header("Content-Type", content_type)
                            self.send_header("Cache-Control", "no-store")
                            self.send_header("Connection", "close")
                            self.end_headers()
                            response_started = True
                            self.close_connection = True
                            if "text/event-stream" in content_type and response.code == 200:
                                bridge.stream_response(response, self.wfile, seq, sent_at)
                            else:
                                while not bridge.cancelled.is_set():
                                    chunk = response.read1(65536)
                                    if not chunk:
                                        break
                                    self.wfile.write(chunk)
                                    self.wfile.flush()
                            bridge.report({"type": "provider.response", "seq": seq, "time": now_ms(), "http_status": response.code})
                    finally:
                        with bridge.connections_lock:
                            bridge.responses.discard(response)
                except (BrokenPipeError, ConnectionResetError):
                    bridge.report({"type": "provider.warning", "message": "模型连接或CLI连接已断开。"})
                except (OSError, ValueError) as error:
                    message = "模型代理连接失败：" + str(error).replace(bridge.api_key, "[REDACTED]")
                    bridge.report({"type": "provider.warning", "message": message})
                    if not response_started:
                        self.error(502, message)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = "http://127.0.0.1:" + str(self.server.server_port) + "/v1"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self.thread.start()

    def report(self, event):
        if self.on_request:
            self.on_request(event)

    def save_image(self, url: str) -> dict[str, Any]:
        """把模型实际会看到的图片（缩放后）落盘，返回引用。base64 不进事件，避免每次写盘都重写大文件。"""
        sent = shrink_image_url(url, self.image_cache)
        header, _, data = sent.partition(",")
        raw = base64.b64decode(data, validate=False)
        mime = header[5:].split(";", 1)[0] or "application/octet-stream"
        name = hashlib.sha256(raw).hexdigest() + "." + (mime.split("/")[-1].replace("jpeg", "jpg") or "bin")
        if self.image_dir:
            os.makedirs(self.image_dir, exist_ok=True)
            path = os.path.join(self.image_dir, name)
            if not os.path.exists(path):
                with open(path + ".tmp", "wb") as handle:
                    handle.write(raw)
                os.replace(path + ".tmp", path)
        info = {"file": name, "mime": mime, "bytes": len(raw), "sha256": name.split(".")[0],
                "original_chars": len(url), "shrunk": sent is not url}
        info.update(image_size(raw))
        return info

    def convert_content(self, content: Any) -> Any:
        if isinstance(content, str) or not isinstance(content, list):
            return content
        blocks = []
        for part in content:
            if is_image(part) and isinstance(part.get("image_url"), str) and part["image_url"].startswith("data:image/"):
                try:
                    blocks.append(dict(self.save_image(part["image_url"]), type="image"))
                except (ValueError, OSError) as error:
                    blocks.append({"type": "text", "text": "[图片未能保存：" + str(error) + "]"})
            elif is_image(part):
                blocks.append({"type": "image", "url": str(part.get("image_url", ""))[:500]})
            elif isinstance(part, dict) and isinstance(part.get("text"), str):
                blocks.append({"type": "text", "text": part["text"]})
            elif isinstance(part, str):
                blocks.append({"type": "text", "text": part})
        return blocks

    def capture(self, body: dict[str, Any], seq: int):
        """记录本次请求里新出现的用户消息和工具返回。第一次请求带的是已有历史：只取末尾新的用户消息，其余只做登记。"""
        items = body.get("input")
        if not isinstance(items, list):
            return
        entries: list[tuple[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("type", ""))
            if kind.endswith("_call_output"):
                entries.append(("tool:" + str(item.get("call_id")), item))
            elif item.get("role") == "user":
                entries.append(("user:" + digest(item.get("content")), item))
            else:
                entries.append(("other", item))
        if seq == 1:
            tail = len(entries)
            while tail > 0 and entries[tail - 1][0].startswith("user:"):
                tail -= 1
            fresh = entries[tail:]
            known = entries[:tail]
        else:
            fresh, known = entries, []
        with self.connections_lock:
            for key, _ in known:
                self.seen_items.add(key)
            picked = []
            for key, item in fresh:
                if key == "other" or key in self.seen_items:
                    continue
                self.seen_items.add(key)
                picked.append((key, item))
        messages = []
        for key, item in picked:
            if key.startswith("tool:"):
                output = item.get("output")
                content = self.convert_content(output) if isinstance(output, list) else output
                messages.append({"role": "tool", "tool_call_id": str(item.get("call_id")),
                                 "content": content if content is not None else ""})
            elif key.startswith("user:"):
                messages.append({"role": "user", "content": self.convert_content(item.get("content"))})
        if messages or seq == 1:
            self.report({"type": "provider.items", "seq": seq, "time": now_ms(), "messages": messages,
                         "prior_items": len(known) if seq == 1 else 0})

    def describe(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """给请求编号，并在系统提示或工具定义首次出现时各记录一次完整内容；其余请求只带哈希。"""
        with self.connections_lock:
            self.sequence += 1
            seq = self.sequence
        system_prompt = system_prompt_of(body)
        tools = body.get("tools") if isinstance(body.get("tools"), list) else []
        context = {"system_prompt_hash": hashlib.sha256(system_prompt.encode()).hexdigest() if system_prompt else None,
                   "tools_hash": digest(tools) if tools else None, "tool_count": len(tools)}
        fresh: dict[str, Any] = {}
        with self.connections_lock:
            if context["system_prompt_hash"] and ("system", context["system_prompt_hash"]) not in self.seen_context:
                self.seen_context.add(("system", context["system_prompt_hash"]))
                fresh.update(system_prompt=system_prompt, system_prompt_hash=context["system_prompt_hash"])
            if context["tools_hash"] and ("tools", context["tools_hash"]) not in self.seen_context:
                self.seen_context.add(("tools", context["tools_hash"]))
                fresh.update(tools=convert_tools(tools), tools_hash=context["tools_hash"])
        if fresh:
            self.report({"type": "provider.context", "seq": seq, "time": now_ms(), **fresh})
        return seq, context

    def stream_response(self, response, output, seq=0, sent_at=None):
        chunks = queue.Queue(maxsize=16)
        stop = threading.Event()

        def enqueue(value):
            while not stop.is_set() and not self.cancelled.is_set():
                try:
                    chunks.put(value, timeout=0.1)
                    return
                except queue.Full:
                    pass

        def read_stream():
            try:
                while not stop.is_set() and not self.cancelled.is_set():
                    chunk = response.read1(65536)
                    enqueue(chunk)
                    if not chunk:
                        return
            except (OSError, ValueError) as error:
                enqueue(error)
            except AttributeError as error:
                if not stop.is_set() and not self.cancelled.is_set():
                    enqueue(ConnectionError("上游连接已关闭：" + str(error)))

        reader = threading.Thread(target=read_stream, daemon=True)
        with self.connections_lock:
            self.readers.add(reader)
        reader.start()
        pending = b""
        terminal = False
        last_data = time.monotonic()
        first_token = None
        try:
            while not self.cancelled.is_set():
                try:
                    chunk = chunks.get(timeout=min(self.heartbeat_seconds, self.idle_timeout))
                except queue.Empty:
                    if time.monotonic() - last_data >= self.idle_timeout:
                        raise TimeoutError("上游模型流在空闲超时内未返回数据。")
                    output.write(b": local-studio heartbeat\n\n")
                    output.flush()
                    continue
                if isinstance(chunk, Exception):
                    raise chunk
                if not chunk:
                    if not terminal:
                        raise ConnectionError("上游SSE在完成事件前结束。")
                    break
                last_data = time.monotonic()
                pending += chunk
                while b"\n" in pending:
                    line, pending = pending.split(b"\n", 1)
                    if line.startswith(b"data:"):
                        try:
                            event = json.loads(line[5:].strip())
                            if first_token is None and str(event.get("type", "")).endswith(".delta"):
                                first_token = time.monotonic()
                            if event.get("type") in {"response.completed", "response.incomplete", "response.failed", "error"}:
                                terminal = True
                                result = event.get("response") if isinstance(event.get("response"), dict) else {}
                                items = result.get("output") if isinstance(result.get("output"), list) else []
                                details = result.get("incomplete_details")
                                finished = time.monotonic()
                                report = {"type": "provider.completed", "seq": seq, "time": now_ms(), "event": event.get("type"),
                                          "status": result.get("status"),
                                          "incomplete_reason": details.get("reason") if isinstance(details, dict) else None,
                                          "output_types": [str(item.get("type")) for item in items if isinstance(item, dict)][:50],
                                          "output": compact_output(items),
                                          "response_id": result.get("id"), "model": result.get("model"),
                                          "usage": result.get("usage") if isinstance(result.get("usage"), dict) else None}
                                if sent_at is not None:
                                    report["total_ms"] = int((finished - sent_at) * 1000)
                                    if first_token is not None:
                                        report["first_token_ms"] = int((first_token - sent_at) * 1000)
                                        report["stream_ms"] = int((finished - first_token) * 1000)
                                self.report(report)
                        except (ValueError, AttributeError):
                            pass
                if len(pending) > 2 * 1024 * 1024:
                    raise ValueError("上游SSE单行超过2MiB。")
                output.write(chunk)
                output.flush()
                if terminal:
                    break
            if self.cancelled.is_set():
                return
        except (TimeoutError, ConnectionError, OSError, ValueError) as error:
            if not self.cancelled.is_set():
                message = str(error).replace(self.api_key, "[REDACTED]")
                self.report({"type": "provider.warning", "message": message, "code": "stream_disconnected"})
                event = {"type": "error", "code": "stream_disconnected", "message": message}
                output.write(b"\n\nevent: error\ndata: " + json.dumps(event, ensure_ascii=False).encode() + b"\n\n")
                output.flush()
        finally:
            stop.set()
            self.abort_response(response)
            reader.join(timeout=3)
            with self.connections_lock:
                self.readers.discard(reader)

    @staticmethod
    def abort_response(response):
        try:
            sock = response.fp.raw._sock
            sock.shutdown(socket.SHUT_RDWR)
        except (AttributeError, OSError):
            pass
        try:
            response.close()
        except (OSError, ValueError):
            pass

    def cancel(self):
        self.cancelled.set()
        with self.connections_lock:
            responses = list(self.responses)
        for response in responses:
            self.abort_response(response)

    def close(self):
        self.cancel()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        with self.connections_lock:
            readers = list(self.readers)
        for reader in readers:
            reader.join(timeout=3)
        self.api_key = ""
