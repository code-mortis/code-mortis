"""Bridge Bedrock ConverseStream events to Mortis' normal Converse response validator."""

import asyncio
import re

import httpx
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.eventstream import EventStreamBuffer, ParserError
from botocore.exceptions import BotoCoreError
from mortis_engine import gateway, llm_bedrock, llm_http

STREAM_TYPE = "application/vnd.amazon.eventstream"


def stream_request(request, profile):
    # Mortis validated the endpoint, model, headers and credentials before building
    # this request. Changing the operation requires a signature for the new URL.
    path = request.url.raw_path
    if request.method != "POST" or not path.endswith(b"/converse"):
        raise ValueError("Unexpected Bedrock inference operation")
    url = request.url.copy_with(raw_path=path + b"-stream")
    headers = request.headers.copy()
    headers["Accept"] = STREAM_TYPE
    headers["Accept-Encoding"] = "identity"
    authorization = headers.get("Authorization", "")
    if authorization.startswith("AWS4-HMAC-SHA256 "):
        region = re.search(r"Credential=[^, ]+/\d{8}/([a-z0-9-]+)/bedrock/aws4_request", authorization)
        if not region:
            raise ValueError("Invalid Bedrock signing region")
        for key in ("Authorization", "X-Amz-Date", "X-Amz-Security-Token"):
            headers.pop(key, None)
        session, lock = llm_bedrock._session(profile)
        with lock:
            credentials = session.get_credentials()
            if credentials is None:
                raise ValueError("Bedrock signing credentials are unavailable")
            signed = AWSRequest(method="POST", url=str(url), data=request.content, headers=dict(headers))
            SigV4Auth(credentials.get_frozen_credentials(), "bedrock", region.group(1)).add_auth(signed)
        headers = httpx.Headers(dict(signed.headers))
    wire = httpx.Request("POST", url, headers=headers, content=request.content)
    # Share Mortis' DNS marker so cancellation during endpoint resolution is unspent.
    wire.extensions = request.extensions
    return wire


async def assemble(response, on_text):
    buffer = EventStreamBuffer()
    size = consumed = 0
    message_started = False
    stop_reason, usage, content = None, None, ""
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > llm_http.MAX_RESPONSE_BYTES:
            raise ValueError("Bedrock response exceeds the transport limit")
        buffer.add_data(chunk)
        for frame in buffer:
            consumed += frame.prelude.total_length
            event = frame.headers.get(":event-type")
            if frame.headers.get(":message-type") != "event":
                raise ValueError("Bedrock interrupted the response")
            data = llm_http._json(frame.payload)
            if not isinstance(data, dict):
                raise ValueError("Invalid Bedrock event")
            if event == "messageStart" and not message_started and data.get("role") == "assistant":
                message_started = True
            elif event == "contentBlockDelta" and message_started and not stop_reason:
                delta = data["delta"]
                if "text" in delta:
                    if not isinstance(delta["text"], str) or len(content) + len(delta["text"]) > 160000:
                        raise ValueError("Invalid Bedrock text delta")
                    content += delta["text"]
                    await asyncio.to_thread(on_text, content)
                elif "reasoningContent" not in delta:
                    raise ValueError("Unexpected Bedrock content block")
            elif event in {"contentBlockStart", "contentBlockStop"} and message_started and not stop_reason:
                continue
            elif event == "messageStop" and message_started and not stop_reason:
                stop_reason = data["stopReason"]
                if not isinstance(stop_reason, str) or not stop_reason:
                    raise ValueError("Invalid Bedrock stop reason")
            elif event == "metadata" and stop_reason and usage is None:
                usage = data.get("usage")
                if not isinstance(usage, dict) or any(type(usage.get(key)) is not int or usage[key] < 0
                                                      for key in ("inputTokens", "outputTokens", "totalTokens")):
                    raise ValueError("Invalid Bedrock stream usage")
            else:
                raise ValueError("Unexpected Bedrock event")
    if usage is None or consumed != size:
        raise ValueError("Incomplete Bedrock response")
    return {"output": {"message": {"role": "assistant", "content": [{"text": content}]}},
            "stopReason": stop_reason, "usage": usage}


class ConverseStreamClient:
    def __init__(self, client, profile, on_text):
        self.client, self.profile, self.on_text = client, profile, on_text
        self.build_request = client.build_request

    async def send(self, request, **kwargs):
        try:
            wire = await asyncio.to_thread(stream_request, request, self.profile)
        except (BotoCoreError, ValueError, OSError) as exc:
            raise llm_http.InferenceError("authentication", "Could not prepare the Bedrock streaming request.",
                                          consumption_unknown=False) from exc
        response = await self.client.send(wire, **kwargs)
        if (not response.is_success
                or response.headers.get("content-type", "").partition(";")[0].strip().lower() != STREAM_TYPE):
            return response
        identity = llm_http._request_id(response.headers.get("x-amzn-requestid"))
        try:
            body = await assemble(response, self.on_text)
            return httpx.Response(response.status_code, json=body,
                                  headers={"x-amzn-requestid": identity} if identity else {}, request=request)
        except (AttributeError, ValueError, TypeError, KeyError, ParserError, RecursionError):
            raise llm_http.InferenceError("partial_stream", "The Bedrock response was interrupted or invalid.",
                                          request_id=identity, consumption_unknown=True) from None
        finally:
            await response.aclose()


async def send(connection, credentials, request, *, client, on_text, stopped, timeout):
    transport = ConverseStreamClient(client, connection.get("options", {}).get("aws_profile"), on_text)
    try:
        return await gateway.send(connection, credentials, request, client=transport, stopped=stopped, timeout=timeout)
    except llm_http.InferenceError as exc:
        if not client.dispatched:
            exc.consumption_unknown = False
        raise
    except TimeoutError as exc:
        if client.dispatched:
            raise
        raise llm_http.InferenceError("timeout", "The Bedrock deadline expired before dispatch.",
                                      consumption_unknown=False) from exc
