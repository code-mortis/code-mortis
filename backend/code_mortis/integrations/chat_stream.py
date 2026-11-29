"""Read provider text deltas and give Mortis its usual terminal response."""

import asyncio
import json
from collections.abc import Callable

import httpx
from mortis_engine.llm_http import MAX_REQUEST_BYTES, MAX_RESPONSE_BYTES, InferenceError, _json, _request_id

STREAM_PROTOCOLS = {"openai", "openai-responses", "anthropic"}
MAX_EVENT_BYTES = 1024 * 1024
MAX_TEXT_BYTES = 512 * 1024


class StreamError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


async def event_data(response):
    """Frame SSE records before decoding JSON, including split UTF-8 and CRLF."""
    pending = bytearray()
    data = []
    total = size = 0
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > MAX_RESPONSE_BYTES:
            raise StreamError("response_limit", "The provider stream exceeded the transport size limit.")
        start = 0
        while start < len(chunk):
            newline = chunk.find(b"\n", start)
            end = len(chunk) if newline == -1 else newline
            if size + len(pending) + end - start > MAX_EVENT_BYTES:
                raise StreamError("response_limit", "A provider stream event exceeded the size limit.")
            pending.extend(chunk[start:end])
            if newline == -1:
                break
            line = bytes(pending).removesuffix(b"\r")
            size += len(pending) + 1
            pending.clear()
            start = end + 1
            if not line:
                if data:
                    yield b"\n".join(data)
                    data.clear()
                size = 0
            elif line.startswith(b"data:"):
                data.append(line[5:].removeprefix(b" "))


class StreamResult:
    def __init__(self, protocol, on_text):
        self.protocol = protocol
        self.on_text = on_text
        self.text = ""
        self.text_bytes = 0
        self.usage = {}
        self.id = None
        self.stop = None
        self.refused = False
        self.message_started = False
        self.text_blocks = set()
        self.active_blocks = set()

    async def append(self, delta):
        if not isinstance(delta, str):
            raise ValueError
        self.text_bytes += len(delta.encode())
        if self.text_bytes > MAX_TEXT_BYTES:
            raise StreamError("response_limit", "The provider answer exceeded the streaming text limit.")
        self.text += delta
        if delta:
            await asyncio.to_thread(self.on_text, self.text)

    async def chat_completion(self, event):
        if self.id is None:
            self.id = event.get("id")
        if isinstance(event.get("usage"), dict):
            self.usage = event["usage"]
        choices = event["choices"]
        if not isinstance(choices, list) or len(choices) > 1:
            raise ValueError
        if not choices:
            return
        choice = choices[0]
        if choice.get("index", 0) != 0 or self.stop is not None:
            raise ValueError
        delta = choice["delta"]
        if delta.get("tool_calls") or delta.get("function_call"):
            raise ValueError
        if delta.get("refusal"):
            self.refused = True
        if delta.get("content") is not None and not self.refused:
            await self.append(delta["content"])
        self.stop = choice.get("finish_reason")

    async def responses(self, event):
        kind = event["type"]
        if kind == "response.output_text.delta":
            await self.append(event["delta"])
        elif kind in {"response.completed", "response.incomplete", "response.failed"}:
            final = event["response"]
            if isinstance(final.get("usage"), dict):
                self.usage = final["usage"]
            if final.get("status") != kind.removeprefix("response."):
                raise ValueError
            if kind == "response.completed" and self.text:
                text = "".join(block["text"]
                               for item in final["output"] if item["type"] == "message"
                               for block in item["content"] if block["type"] == "output_text")
                if self.text != text:
                    raise ValueError
            return final
        return None

    async def messages(self, event):
        kind = event["type"]
        if kind == "message_start":
            message = event["message"]
            if self.message_started or message["role"] != "assistant" or message["content"]:
                raise ValueError
            self.message_started = True
            self.id = message.get("id")
            self.usage.update(message.get("usage") or {})
        elif kind == "content_block_start":
            index, block = event["index"], event["content_block"]
            if not self.message_started or self.stop is not None or index in self.active_blocks:
                raise ValueError
            self.active_blocks.add(index)
            if block["type"] == "text":
                self.text_blocks.add(index)
                await self.append(block["text"])
            elif block["type"] not in {"thinking", "redacted_thinking"}:
                raise ValueError
        elif kind == "content_block_delta":
            index, delta = event["index"], event["delta"]
            if index not in self.active_blocks or self.stop is not None:
                raise ValueError
            if delta["type"] == "text_delta":
                if index not in self.text_blocks:
                    raise ValueError
                await self.append(delta["text"])
        elif kind == "content_block_stop":
            self.active_blocks.remove(event["index"])
            self.text_blocks.discard(event["index"])
        elif kind == "message_delta":
            if not self.message_started or self.active_blocks:
                raise ValueError
            self.stop = event["delta"].get("stop_reason") or self.stop
            self.usage.update(event.get("usage") or {})
        elif kind == "message_stop":
            if not self.message_started or self.active_blocks or self.stop is None:
                raise ValueError
            return {
                "id": self.id,
                "stop_reason": self.stop,
                "content": [{"type": "text", "text": self.text}],
                "usage": self.usage,
            }
        return None

    async def read(self, response):
        async for frame in event_data(response):
            if frame == b"[DONE]" and self.protocol == "openai" and self.stop is not None:
                message = {"content": self.text, "refusal": self.refused}
                return {"id": self.id, "usage": self.usage,
                        "choices": [{"finish_reason": self.stop, "message": message}]}
            event = _json(frame)
            if not isinstance(event, dict):
                raise ValueError
            if event.get("error") or event.get("type") == "error":
                raise StreamError("provider_error", "The provider stopped the inference stream with an error.")
            if self.protocol == "openai":
                await self.chat_completion(event)
            elif self.protocol == "openai-responses":
                result = await self.responses(event)
                if result is not None:
                    return result
            else:
                result = await self.messages(event)
                if result is not None:
                    return result
        raise StreamError("partial_stream", "The provider stream ended before the answer completed.")


class StreamingClient:
    """Enable streaming on the single request already built by Mortis."""

    def __init__(self, client, protocol: str, on_text: Callable[[str], None]):
        self.client = client
        self.build_request = client.build_request
        self.protocol = protocol
        self.on_text = on_text

    @property
    def dispatched(self):
        return self.client.dispatched

    async def send(self, request, **kwargs):
        if request.method != "POST":
            return await self.client.send(request, **kwargs)
        payload = _json(request.content)
        payload["stream"] = True
        if self.protocol == "openai":
            payload["stream_options"] = {**(payload.get("stream_options") or {}), "include_usage": True}
        headers = request.headers.copy()
        headers["accept"] = "text/event-stream, application/json"
        headers["accept-encoding"] = "identity"
        headers.pop("content-length", None)
        content = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
        if len(content) > MAX_REQUEST_BYTES:
            raise ValueError("Inference request exceeded its transport size limit")
        wire = httpx.Request(request.method, request.url, headers=headers, content=content)
        # Share the DNS-stage marker used by Mortis to classify pre-dispatch timeouts.
        wire.extensions = request.extensions
        response = await self.client.send(wire, **kwargs)
        if (not response.is_success or response.headers.get("content-type", "").partition(";")[0].strip().lower()
                != "text/event-stream"):
            # Some compatible endpoints send an ordinary result even when streaming was requested.
            return response
        stream = StreamResult(self.protocol, self.on_text)
        try:
            result = await stream.read(response)
            identity = response.headers.get("x-request-id") or response.headers.get("request-id")
            return httpx.Response(response.status_code, headers={"x-request-id": identity} if identity else {},
                                  json=result, request=request)
        except (KeyError, AttributeError, TypeError, ValueError, RecursionError) as exc:
            code = exc.code if isinstance(exc, StreamError) else "invalid_response"
            message = str(exc) if isinstance(exc, StreamError) else "The provider returned a malformed inference stream."
            # Usage on progress events may be cumulative only through the last received chunk.
            raise InferenceError(code, message, request_id=_request_id(
                response.headers.get("x-request-id") or response.headers.get("request-id") or stream.id),
                retryable=False, consumption_unknown=True) from None
        finally:
            await response.aclose()
