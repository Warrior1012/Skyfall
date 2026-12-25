import io
import json

from orchestrator.mcp_stdio import serve_stdio


class _Service:
    def __init__(self):
        self.requests = []

    def handle_jsonrpc(self, payload):
        self.requests.append(payload)
        try:
            request = json.loads(payload)
        except json.JSONDecodeError:
            return {"jsonrpc":"2.0","error":{"code":-32700,"message":"Parse error."}}
        if request.get("method") == "notifications/initialized":
            return {"jsonrpc":"2.0","result":{}}
        return {"jsonrpc":"2.0","id":request.get("id"),"result":{"ok":True}}


def test_stdio_writes_one_response_per_request_and_suppresses_notifications():
    service = _Service()
    incoming = (
        '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n'
        '{"jsonrpc":"2.0","method":"notifications/initialized","params":{}}\n'
        '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}\n'
    )
    stdout = io.StringIO()

    code = serve_stdio(service, stdin=io.StringIO(incoming), stdout=stdout)

    responses = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert code == 0
    assert len(responses) == 2
    assert responses[0]["id"] == 1
    assert responses[1]["id"] == 2
    assert len(service.requests) == 3


def test_stdio_returns_json_rpc_parse_error_for_invalid_json():
    service = _Service()
    stdout = io.StringIO()
    serve_stdio(service, stdin=io.StringIO("{bad json}\n"), stdout=stdout)

    response = json.loads(stdout.getvalue())
    assert response["error"]["code"] == -32700
