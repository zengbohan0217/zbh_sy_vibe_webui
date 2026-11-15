"""把一次任务的运行事件整理成 pi-agent-runtime/trajectory-v1 风格的单条 JSONL 记录。

数据全部来自本地代理在转发时记录的真实请求和响应事件；没有记录到的字段保持缺失，不补造。
图片以 base64 data URL 内嵌在对应的工具消息里，与甲方示例一致。
"""
from __future__ import annotations

import base64
from datetime import datetime
import json
from pathlib import Path
from typing import Any

SCHEMA = "pi-agent-runtime/trajectory-v1"
MAX_EMBED_BYTES = 30 * 1024 * 1024


def to_ms(value: Any) -> int | None:
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str) and value:
        try:
            return int(datetime.fromisoformat(value).timestamp() * 1000)
        except ValueError:
            return None
    return None


def usage_of(raw: Any) -> dict[str, int] | None:
    """网关的 input_tokens 不含缓存命中；缓存读取和写入在 input_tokens_details 里。"""
    if not isinstance(raw, dict):
        return None
    details = raw.get("input_tokens_details") or raw.get("prompt_tokens_details") or {}
    result = {"inputOther": int(raw.get("input_tokens", raw.get("prompt_tokens", 0)) or 0),
              "output": int(raw.get("output_tokens", raw.get("completion_tokens", 0)) or 0),
              "inputCacheRead": int(details.get("cached_tokens", 0) or 0),
              "inputCacheCreation": int(details.get("cached_creation_tokens", details.get("cache_creation_tokens", 0)) or 0)}
    reasoning = (raw.get("output_tokens_details") or raw.get("completion_tokens_details") or {}).get("reasoning_tokens")
    if reasoning:
        result["reasoning"] = int(reasoning)
    return result


def embed_content(content: Any, image_dir: Path | None, notes: list[str]) -> Any:
    """把 provider.items 里的图片引用换回 data URL，生成示例里的 image_url 内容块。"""
    if not isinstance(content, list):
        return content
    blocks: list[dict[str, Any]] = []
    for part in content:
        if part.get("type") != "image":
            blocks.append(part)
            continue
        name = part.get("file")
        path = (image_dir / name) if (image_dir and name and Path(name).name == name) else None
        if path is None or not path.is_file():
            notes.append("图片文件缺失：" + str(name))
            blocks.append({"type": "text", "text": "[图片文件缺失：" + str(name) + "]"})
            continue
        if path.stat().st_size > MAX_EMBED_BYTES:
            notes.append("图片过大未内嵌：" + str(name))
            blocks.append({"type": "text", "text": "[图片过大，未内嵌：" + str(name) + "，" + str(path.stat().st_size) + " 字节]"})
            continue
        url = "data:" + part.get("mime", "image/png") + ";base64," + base64.b64encode(path.read_bytes()).decode()
        image = {"url": url, "name": name}
        for field in ("bytes", "width", "height", "sha256"):
            if part.get(field) is not None:
                image[field] = part[field]
        blocks.append({"type": "image_url", "image_url": image})
    return blocks


def build(job: dict[str, Any], image_dir: Path | None = None) -> dict[str, Any]:
    events = job.get("events", [])
    notes: list[str] = []
    system_prompt, tools, tools_hash = "", [], None
    requests: dict[int, dict[str, Any]] = {}
    messages: list[dict[str, Any]] = []
    tool_names: dict[str, str] = {}
    answered: set[str] = set()
    turns: list[dict[str, Any]] = []
    turn_requests: list[int] = []
    current = 0
    prompt_seen = False
    queued: list[dict[str, Any]] = []

    def assistant_message(output: list[dict[str, Any]]) -> dict[str, Any] | None:
        texts = [item.get("text", "") for item in output if item.get("type") == "message" and item.get("text")]
        reasoning = [item.get("text", "") for item in output if item.get("type") == "reasoning" and item.get("text")]
        calls = [item for item in output if item.get("type") in {"function_call", "custom_tool_call"}]
        if not (texts or calls or reasoning):
            return None
        message: dict[str, Any] = {"role": "assistant", "content": "\n".join(texts) or None}
        if calls:
            message["tool_calls"] = []
            for item in calls:
                call_id = str(item.get("call_id") or "")
                name = str(item.get("name") or "")
                arguments = item.get("arguments") if item.get("type") == "function_call" else json.dumps({"input": item.get("input")}, ensure_ascii=False)
                if not isinstance(arguments, str) or not arguments:
                    arguments = "{}"
                call: dict[str, Any] = {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}
                if item.get("namespace"):
                    call["namespace"] = item["namespace"]
                message["tool_calls"].append(call)
                tool_names[call_id] = name
        if reasoning:
            message["reasoning_content"] = "\n\n".join(reasoning)
        return message

    for event in events:
        kind = event.get("type")
        if kind == "provider.context":
            if event.get("system_prompt") and not system_prompt:
                system_prompt = event["system_prompt"]
            if event.get("tools") and not tools:
                tools, tools_hash = event["tools"], event.get("tools_hash")
        elif kind == "provider.items":
            for message in event.get("messages", []):
                message = dict(message)
                message["content"] = embed_content(message.get("content"), image_dir, notes)
                if message["role"] == "tool":
                    call_id = str(message.get("tool_call_id"))
                    message["name"] = tool_names.get(call_id, "")
                    answered.add(call_id)
                elif message["role"] == "user":
                    prompt_seen = True
                queued.append(message)
        elif kind == "provider.request":
            current = int(event.get("seq") or current + 1)
            messages.extend(queued)
            queued = []
            requests.setdefault(current, {})["request"] = event
            turn_requests.append(current)
        elif kind == "provider.response":
            requests.setdefault(int(event.get("seq") or current), {})["response"] = event
        elif kind == "provider.completed":
            seq = int(event.get("seq") or current)
            requests.setdefault(seq, {})["completed"] = event
            message = assistant_message(event.get("output") or [])
            if message:
                messages.append(message)
        elif kind in {"turn.completed", "turn.failed"}:
            turns.append({"event": event, "requests": turn_requests})
            turn_requests = []
    if not prompt_seen:
        messages.insert(0, {"role": "user", "content": job.get("prompt", "")})
        notes.append("请求中没有记录到用户消息，已使用任务提示词补上。")
    for message in messages:
        for call in message.get("tool_calls", []):
            if call["id"] not in answered:
                notes.append("工具调用没有记录到结果：" + call["id"])

    if system_prompt:
        messages.insert(0, {"role": "system", "content": system_prompt})

    request_rows, step_rows, usage_rows = [], [], []
    total: dict[str, int] = {}
    turn_of: dict[int, int] = {}
    for index, turn in enumerate(turns):
        for seq in turn["requests"]:
            turn_of[seq] = index
    steps_in_turn: dict[int, int] = {}
    for position, seq in enumerate(sorted(requests), 1):
        entry = requests[seq]
        sent, done, response = entry.get("request") or {}, entry.get("completed") or {}, entry.get("response") or {}
        turn_id = turn_of.get(seq, len(turns) if turn_requests else max(len(turns) - 1, 0))
        steps_in_turn[turn_id] = steps_in_turn.get(turn_id, 0) + 1
        label = str(turn_id) + "." + str(steps_in_turn[turn_id])
        row = {"type": "llm.request", "agentId": "main", "kind": sent.get("kind", "loop"), "provider": "openai-responses",
               "model": sent.get("model"), "thinkingEffort": sent.get("thinking_effort"),
               "systemPromptHash": sent.get("system_prompt_hash"), "toolsHash": sent.get("tools_hash"),
               "toolCount": sent.get("tool_count"), "inputItems": sent.get("input_items"),
               "requestBytes": sent.get("request_bytes"), "movedImages": sent.get("moved_images"),
               "droppedImages": sent.get("dropped_images"), "shrunkImages": sent.get("shrunk_images"),
               "droppedReasoning": sent.get("dropped_reasoning"), "imageLimit": sent.get("image_limit"),
               "maxOutputTokens": sent.get("max_output_tokens"), "httpStatus": response.get("http_status"),
               "turnStep": label, "time": sent.get("time")}
        request_rows.append({k: v for k, v in row.items() if v is not None})
        if not done:
            continue
        usage = usage_of(done.get("usage"))
        for name, amount in (usage or {}).items():
            total[name] = total.get(name, 0) + amount
        outputs = done.get("output_types") or []
        if done.get("event") == "response.completed":
            reason = "tool_use" if any(t in {"function_call", "custom_tool_call"} for t in outputs) else "end_turn"
        else:
            reason = done.get("incomplete_reason") or done.get("status") or "error"
        step = {"type": "step.end", "turnId": str(turn_id), "step": steps_in_turn[turn_id], "finishReason": reason,
                "usage": usage, "llmFirstTokenLatencyMs": done.get("first_token_ms"),
                "llmStreamDurationMs": done.get("stream_ms"), "llmTotalMs": done.get("total_ms"),
                "messageId": done.get("response_id"), "providerFinishReason": done.get("status"),
                "rawFinishReason": done.get("incomplete_reason") or done.get("event"), "outputTypes": outputs,
                "time": done.get("time")}
        step_rows.append({k: v for k, v in step.items() if v is not None})
        usage_rows.append({k: v for k, v in {"type": "usage.record", "agentId": "main", "model": done.get("model") or sent.get("model"),
                                              "usage": usage, "usageScope": "turn", "time": done.get("time")}.items() if v is not None})

    started, finished = to_ms(job.get("started_at")), to_ms(job.get("finished_at"))
    turn_rows = []
    for index, turn in enumerate(turns):
        event = turn["event"]
        ok = event.get("type") == "turn.completed"
        row: dict[str, Any] = {"type": "turn.ended", "agentId": "main", "turnId": index,
                               "reason": "completed" if ok else "failed", "time": finished}
        if len(turns) == 1 and started and finished:
            row["durationMs"] = finished - started
        if not ok:
            detail = event.get("error")
            row["error"] = detail.get("message") if isinstance(detail, dict) else str(detail)
        turn_rows.append({k: v for k, v in row.items() if v is not None})

    thinking_chars = sum(len(m.get("reasoning_content") or "") for m in messages)
    record: dict[str, Any] = {
        "schema": SCHEMA, "rollout_id": job.get("id"), "session_id": job.get("thread_id"), "agent_id": "main",
        "engine": "codex-cli", "engine_version": "0.167.0", "wire_protocol": "responses",
        "requested_model": job.get("model"), "base_url": job.get("base_url"), "task_id": job.get("task_id"),
        "parent_job_id": job.get("parent_job_id"), "kind": job.get("kind", "task"), "thinking_chars": thinking_chars,
        "messages": messages, "tools": tools, "turns": turn_rows, "usage": usage_rows, "steps": step_rows,
        "requests": request_rows, "usage_total": total, "status": job.get("status"),
    }
    if tools_hash:
        record["tools_hash"] = tools_hash
    for name in ("started_at", "finished_at", "exit_code", "stop_reason", "error", "error_code"):
        if job.get(name) not in (None, ""):
            record[name] = job[name]
    if not tools:
        notes.append("没有记录到工具定义：任务没有经过本地代理，或在发出模型请求前就已结束。")
    if notes:
        record["notes"] = sorted(set(notes))[:20]
    return {k: v for k, v in record.items() if v is not None}


def dumps(record: dict[str, Any]) -> str:
    return json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
