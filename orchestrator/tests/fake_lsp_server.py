import json, sys

def read():
    h = b""
    while not h.endswith(b"\r\n\r\n"):
        c = sys.stdin.buffer.read(1)
        if not c: return None
        h += c
    n = int([l for l in h.split(b"\r\n") if l.lower().startswith(b"content-length")][0].split(b":")[1])
    return json.loads(sys.stdin.buffer.read(n))

def send(o):
    d = json.dumps(o).encode()
    sys.stdout.buffer.write(b"Content-Length: %d\r\n\r\n" % len(d) + d); sys.stdout.buffer.flush()

while True:
    m = read()
    if m is None: break
    meth = m.get("method")
    if meth == "initialize": send({"jsonrpc": "2.0", "id": m["id"], "result": {"capabilities": {}}})
    elif meth == "workspace/symbol":
        send({"jsonrpc": "2.0", "id": m["id"], "result": [{"name": m["params"]["query"], "location": {"uri": "file:///fake.py", "range": {"start": {"line": 3, "character": 0}, "end": {"line": 3, "character": 5}}}}] if m["params"]["query"] != "nothing_here" else []})
    elif meth == "textDocument/definition":
        send({"jsonrpc": "2.0", "id": m["id"], "result": {"uri": "file:///def.py", "range": {"start": {"line": 1, "character": 2}, "end": {"line": 1, "character": 4}}}})
    elif meth == "shutdown": send({"jsonrpc": "2.0", "id": m["id"], "result": None})
    elif meth == "exit": break
