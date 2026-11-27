"""Line-delimited JSON-RPC framing for the plugin's stdio transport."""
import json
import sys


def response(rid, result=None, error=None) -> dict:
    r = {"jsonrpc": "2.0", "id": rid}
    if error is not None:
        r["error"] = error
    else:
        r["result"] = result
    return r


def _emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def serve(handle, log) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
        sys.stderr.reconfigure(encoding="utf-8", newline="\n")
    except Exception:
        pass
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception as exc:
            _emit(response(None, None, {"code": -32700, "message": "Parse error",
                                     "data": str(exc)[:200]}))
            continue
        if not isinstance(req, dict):
            _emit(response(None, None, {"code": -32600, "message": "Invalid Request"}))
            continue
        try:
            resp = handle(req)
        except Exception as exc:
            log("handler crash on %r: %r" % (req.get("method"), exc))
            if "id" not in req:
                continue
            resp = response(req.get("id"), None,
                         {"code": -32603, "message": "Internal error",
                          "data": repr(exc)[:300]})
        if resp is not None:
            _emit(resp)
    log("stdin EOF, graceful exit")
    return 0
