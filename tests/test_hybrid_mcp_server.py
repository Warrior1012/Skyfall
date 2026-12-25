import json
import threading
import urllib.error
import urllib.request
import pytest
from orchestrator.mcp_server import *

TOKEN="a"*48


def service():
    class Proposal:
        proposal_id="pid-1"
        class Risk: name="L2_CONFIRM"
        risk_level=Risk()
    calls=[]
    svc=SkyfallMCPService(status_fn=lambda:{"privacy_mode":"PRIVATE"},
        observe_fn=lambda:{"window_count":1},propose_fn=lambda objective:Proposal(),
        execute_authorized_fn=lambda pid:calls.append(pid) or {"status":"executed"})
    return svc,calls


def test_allowlist_blocks_self_approval_and_arbitrary_input():
    svc,calls=service()
    assert svc.call_tool("skyfall_status")["privacy_mode"] == "PRIVATE"
    assert svc.call_tool("skyfall_propose",{"objective":"Open Notepad"})["proposal_id"] == "pid-1"
    with pytest.raises(MCPSecurityError): svc.call_tool("shell",{"command":"whoami"})
    with pytest.raises(MCPSecurityError): svc.call_tool("skyfall_execute_authorized",{"proposal_id":"pid-1","approved":True})
    assert calls == []
    assert svc.call_tool("skyfall_execute_authorized",{"proposal_id":"pid-1"})["status"] == "executed"


def test_jsonrpc_rejects_duplicate_keys_and_nan():
    svc,_=service()
    dup=svc.handle_jsonrpc('{"jsonrpc":"2.0","id":1,"method":"tools/list","method":"initialize"}')
    bad=svc.handle_jsonrpc('{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"x":NaN}}')
    assert dup["error"]["code"] == -32700
    assert bad["error"]["code"] == -32700


def test_loopback_and_token_validation():
    assert validate_loopback_host("localhost") == "127.0.0.1"
    with pytest.raises(MCPSecurityError): validate_loopback_host("0.0.0.0")
    with pytest.raises(MCPSecurityError): validate_bearer_token("short")


def test_local_http_server_enforces_bearer_auth():
    svc,_,=service()
    server=create_local_http_server(svc,host="127.0.0.1",port=0,bearer_token=TOKEN)
    thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start()
    try:
        url=f"http://127.0.0.1:{server.server_address[1]}/mcp"
        body=json.dumps({"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"skyfall_status"}}).encode()
        request=urllib.request.Request(url,data=body,headers={"Content-Type":"application/json"},method="POST")
        with pytest.raises(urllib.error.HTTPError) as err: urllib.request.urlopen(request,timeout=3)
        assert err.value.code == 401
        request=urllib.request.Request(url,data=body,headers={"Content-Type":"application/json","Authorization":f"Bearer {TOKEN}"},method="POST")
        with urllib.request.urlopen(request,timeout=3) as resp:
            data=json.loads(resp.read().decode())
        assert data["result"]["content"][0]["text"].find("PRIVATE") >= 0
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=2)


def test_mcp_rejects_unfiltered_private_observation_fields():
    svc = SkyfallMCPService(
        status_fn=lambda: {"privacy_mode": "PRIVATE"},
        observe_fn=lambda: {"ocr_text": "account number"},
        propose_fn=lambda _objective: None,
        execute_authorized_fn=lambda _pid: {"status": "executed"},
    )
    with pytest.raises(MCPSecurityError, match="local/private"):
        svc.call_tool("skyfall_observe")


def test_mcp_rejects_extra_jsonrpc_and_invalid_port_fields():
    svc, _ = service()
    response = svc.handle_jsonrpc('{"jsonrpc":"2.0","id":1,"method":"tools/list","admin":true}')
    assert response["error"]["code"] == -32600
    with pytest.raises(MCPSecurityError):
        create_local_http_server(svc, host="127.0.0.1", port=True, bearer_token=TOKEN)


def test_tool_name_must_be_string():
    svc, _ = service()
    with pytest.raises(MCPSecurityError, match="Tool name must be"):
        svc.call_tool(["skyfall_status"])
