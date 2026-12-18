import json

import httpx
import pytest

from app.a2a_client import A2AClient, A2AError, rpc_url


async def test_send_message_shape_and_completed_task():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["A2A-Version"] == "1.0"
        body = json.loads(request.content)
        assert body["method"] == "SendMessage"
        msg = body["params"]["message"]
        assert msg["role"] == "ROLE_USER"
        assert msg["parts"] == [{"text": "hello"}]
        assert msg["contextId"] == "ctx-1"
        assert body["params"]["configuration"] == {
            "returnImmediately": True
        }
        return httpx.Response(200, json={
            "jsonrpc": "2.0", "id": body["id"],
            "result": {"task": {
                "id": "t1", "contextId": "ctx-1",
                "status": {"state": "TASK_STATE_COMPLETED"},
                "artifacts": [{"artifactId": "a1",
                               "parts": [{"text": "pong"}]}]
            }}
        })

    client = A2AClient(transport=httpx.MockTransport(handler))
    result = await client.send_message(
        endpoint="http://peer", rpc_url="http://peer/rpc",
        token=None, text="hello", context_id="ctx-1"
    )
    assert result.kind == "task"
    assert result.task_id == "t1"
    assert result.state == "TASK_STATE_COMPLETED"
    assert result.text == "pong"

async def test_get_task_accepts_bare_task_result():
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["method"] == "GetTask"
        assert body["params"] == {"id": "t9"}
        return httpx.Response(200, json={
            "jsonrpc": "2.0", "id": body["id"],
            "result": {
                "id": "t9", "contextId": "ctx-9",
                "status": {"state": "TASK_STATE_WORKING"},
                "artifacts": [{"artifactId": "a9",
                               "parts": [{"text": "partial"}]}],
            },
        })

    client = A2AClient(transport=httpx.MockTransport(handler))
    result = await client.get_task(
        endpoint="http://peer", rpc_url="http://peer/rpc",
        token=None, task_id="t9"
    )
    assert result.kind == "task"
    assert result.task_id == "t9"
    assert result.context_id == "ctx-9"
    assert result.state == "TASK_STATE_WORKING"
    assert result.text == "partial"


async def test_send_message_can_request_blocking():
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert "configuration" not in body["params"]
        return httpx.Response(200, json={
            "jsonrpc": "2.0", "id": body["id"],
            "result": {"task": {
                "id": "t2", "contextId": "ctx-2",
                "status": {"state": "TASK_STATE_COMPLETED"},
            }},
        })

    client = A2AClient(transport=httpx.MockTransport(handler))
    result = await client.send_message(
        endpoint="http://peer", rpc_url=None, token=None,
        text="hi", context_id="ctx-2", return_immediately=False
    )
    assert result.state == "TASK_STATE_COMPLETED"


async def test_error_mapping_and_timeout():
    client = A2AClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(401, json={"error": "bad"})
    ))
    with pytest.raises(A2AError) as e:
        await client.send_message(
            endpoint="http://peer", rpc_url=None, token=None,
            text="hi", context_id="ctx"
        )
    assert e.value.code == "auth_error"

    def boom(request):
        raise httpx.ReadTimeout("timeout", request=request)
    client2 = A2AClient(transport=httpx.MockTransport(boom))
    with pytest.raises(A2AError) as e2:
        await client2.get_task(
            endpoint="http://peer", rpc_url=None, token=None, task_id="t1"
        )
    assert e2.value.code == "timeout"

def test_rpc_url_prefers_jsonrpc_interface():
    card = {"supportedInterfaces": [
        {"url": "http://peer/grpc", "protocolBinding": "GRPC"},
        {"url": "http://peer/old", "protocolBinding": "JSONRPC",
         "protocolVersion": "0.3"},
        {"url": "http://peer/rpc", "protocolBinding": "JSONRPC",
         "protocolVersion": "1.0"}
    ]}
    assert rpc_url(card, "http://peer") == "http://peer/rpc"
    assert rpc_url({"url": "http://peer/top"}, "http://peer") == "http://peer/top"
    assert rpc_url({}, "http://peer/") == "http://peer"


async def test_task_result_keeps_status_text_separate_from_artifacts(fake_peer):
    fake_peer.reply_text = '{"summary": "artifact json"}'
    fake_peer.status_text = "人话摘要"
    client = A2AClient()
    result = await client.send_message(
        endpoint=fake_peer.url,
        rpc_url=f"{fake_peer.url}/rpc",
        token=None,
        text="hi",
        context_id="ctx-1",
    )
    assert result.status_text == "人话摘要"
    assert "人话摘要" in result.text
    assert '{"summary": "artifact json"}' in result.text
