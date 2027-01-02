"""Line-delimited JSON-RPC framing for the plugin's stdio transport."""
import json
import sys
import threading
import traceback
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait


WORKER_COUNT = 8


def response(rid, result=None, error=None) -> dict:
    r = {"jsonrpc": "2.0", "id": rid}
    if error is not None:
        r["error"] = error
    else:
        r["result"] = result
    return r


def serve(handle, log) -> int:
    write_lock = threading.Lock()

    def emit(obj: dict) -> None:
        line = json.dumps(obj, ensure_ascii=False) + "\n"
        with write_lock:
            sys.stdout.write(line)
            sys.stdout.flush()

    def handle_request(req: dict) -> None:
        try:
            resp = handle(req)
        except Exception as exc:
            log("handler crash on %r:\n%s" % (req.get("method"), traceback.format_exc()))
            if "id" not in req:
                return
            resp = response(req.get("id"), None,
                         {"code": -32603, "message": "Internal error",
                          "data": repr(exc)[:300]})
        if resp is not None:
            emit(resp)

    max_outstanding = 64
    pending = set()
    with ThreadPoolExecutor(max_workers=WORKER_COUNT, thread_name_prefix="guanjia-mcp") as pool:
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except (ValueError, RecursionError) as exc:
                emit(response(None, error={"code": -32700, "message": "Parse error", "data": str(exc)[:200]}))
                continue
            if not isinstance(req, dict):
                emit(response(None, error={"code": -32600, "message": "Invalid Request"}))
                continue
            if req.get("method") == "initialize":
                # Initialize records the host identity used by subsequent tool calls.
                handle_request(req)
                continue
            pending.add(pool.submit(handle_request, req))
            if len(pending) == max_outstanding:
                done, pending = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    future.result()
        for future in as_completed(pending):
            future.result()
    log("stdin EOF, graceful exit")
    return 0
