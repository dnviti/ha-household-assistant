"""A fake `omp --mode rpc`: the same frames as the real one, with the script written in the message.

In the text of the person `FAKE:[...]` lists the steps: ["text", "..."], ["tool", name, arguments],
["together", [name, arguments], ...], ["pause", s], ["cost", usd], ["silent"], ["die"], ["error", http].
With `FAKE:{"mistral": [...], "google": [...]}` every provider follows its own steps.
Without a script it answers repeating the message. The last result of a tool goes into the text with the step ["result"].
"""

import base64
import json
import os
import re
import sys
import threading
import time
import uuid

KEY = os.environ.get("GEMINI_API_KEY") or os.environ["MISTRAL_API_KEY"]
PROVIDER = "mistral" if "MISTRAL_API_KEY" in os.environ else "google"
lock = threading.Lock()
diary = os.environ["HOME"] + "/../diary.jsonl"
account = {"input": 0, "cacheRead": 0, "output": 0, "cost": 0.0}
waiting: dict[str, list] = {}
state = {"tools": [], "abort": threading.Event(), "entries": [
    {"type": "model_usage", "timestamp": "2020-01-01T00:00:00.000Z",
     "usage": {"input": 9, "cacheRead": 9, "output": 9, "cost": {"total": 9}}}]}


def send(**f):
    with lock:
        sys.stdout.write(json.dumps(f) + "\n")
        sys.stdout.flush()


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S.999Z", time.gmtime())


def session():
    os.makedirs(state["folder"], exist_ok=True)
    return state["folder"] + "/entries.jsonl"


def append(file, line):
    """In one write: several processes share the diary, and the tests read it meanwhile."""
    fd = os.open(file, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, (json.dumps(line) + "\n").encode())
    finally:
        os.close(fd)


def note(**f):
    append(diary, {"pid": os.getpid(), **f})


def end_message(cost):
    account["input"] += 600
    account["cacheRead"] += 400
    account["output"] += 50
    account["cost"] += cost
    send(type="message_end", message={"role": "assistant", "stopReason": "stop", "usage": {
        "input": 600, "cacheRead": 400, "output": 50, "cost": {"total": cost}}})


def call(name, arguments):
    key = uuid.uuid4().hex
    waiting[key] = [threading.Event(), None]
    if "invoke_tool" in state["tools"] and name not in state["tools"]:
        name, arguments = "invoke_tool", {"name": name, "arguments": arguments}
    send(type="host_tool_call", id=key, toolCallId="t", toolName=name, arguments=arguments)
    send(type="tool_execution_start", toolCallId="t", toolName=name, args=arguments)
    return key


def wait(key):
    while not waiting[key][0].wait(0.02):
        if state["abort"].is_set():
            send(type="host_tool_cancel", id="x", targetId=key)
            return None
    r = waiting[key][1]
    note(result=r)
    return r


def turn(f):
    state["abort"].clear()
    send(type="response", id=f["id"], command="prompt", success=True)
    text = f["message"]
    if not os.path.exists(session()):
        append(session(), {"type": "session", "id": state["id"], "cwd": os.getcwd()})
    append(session(), {"type": "message", "id": f["id"], "message": {"role": "user"}, "timestamp": now()})
    found = re.search(r"FAKE:([\[{].*[\]}])", text)
    steps = json.loads(found[1]) if found else [["text", "echo: " + text]]
    if isinstance(steps, dict):
        steps = steps[PROVIDER]
    if KEY == "key-not-valid":
        steps = [["error", 400, "API key not valid. Please pass a valid API key."]]
    last = None
    for step, *rest in steps:
        if state["abort"].is_set():
            break
        if step in ("text", "result"):
            text = rest[0] if step == "text" else json.dumps(last, ensure_ascii=False)
            send(type="message_update", assistantMessageEvent={"type": "text_start", "contentIndex": 0})
            for i in range(0, len(text), 40):
                send(type="message_update", assistantMessageEvent={"type": "text_delta", "delta": text[i:i + 40]})
            end_message(0.0001)
        elif step == "tool":
            last = wait(call(*rest))
        elif step == "together":
            for c in [call(*r) for r in rest]:
                wait(c)
        elif step == "pause":
            state["abort"].wait(rest[0])
        elif step == "cost":
            end_message(rest[0])
        elif step == "summary":
            send(type="auto_compaction_start", reason="threshold")
            state["entries"].append({"type": "model_usage", "timestamp": now(),
                                     "usage": {"input": 1000, "cacheRead": 0, "output": 10, "cost": {"total": rest[0]}}})
        elif step == "silent":
            time.sleep(3600)
        elif step == "die":
            os._exit(9)
        elif step == "garbage":
            sys.stdout.write("this is not json\n")
            sys.stdout.flush()
        elif step == "error":
            send(type="prompt_result", id=f["id"], agentInvoked=True, status="error", sessionSettled=True, error={
                "message": rest[1] if rest[1:] else f"{rest[0]} {KEY}", "retryable": False, "httpStatus": rest[0]})
            return
    status = "aborted" if state["abort"].is_set() else "completed"
    send(type="prompt_result", id=f["id"], agentInvoked=True, status=status, sessionSettled=True)
    send(type="session_settled")


note(arguments=sys.argv[1:], environment=dict(os.environ))
if any("unknown-model" in a for a in sys.argv):
    sys.exit('Model "unknown-model" not found')
if KEY == "key-does-not-start":
    sys.exit(1)
send(type="ready", protocolVersion=1, supportedProtocolVersions=[1, 2])
for line in sys.stdin:
    f = json.loads(line)
    kind = f["type"]
    if kind == "host_tool_result":
        if f["id"] in waiting:
            waiting[f["id"]][1] = {k: f[k] for k in ("result", "isError")}
            waiting[f["id"]][0].set()
        continue
    note(command=f)
    if kind == "prompt":
        threading.Thread(target=turn, args=(f,), daemon=True).start()
        continue
    data = {}
    if kind == "abort":
        state["abort"].set()
    elif kind == "get_session_stats":
        data = {"tokens": {k: account[k] for k in ("input", "cacheRead", "output")}, "cost": account["cost"]}
    elif kind == "get_entries":
        data = {"entries": state["entries"]}
        if os.path.exists(session()):
            with open(session()) as d:
                data["entries"] = state["entries"] + [json.loads(r) for r in d]
    elif kind == "set_host_tools":
        state["tools"] = [s["name"] for s in f["tools"]]
    elif kind == "open_session":
        # Like the real one: a session born in another folder is not opened, and the earlier one stays.
        file = f["sessionDir"] + "/entries.jsonl"
        resumed = os.path.exists(file)
        if resumed:
            with open(file) as d:
                header = json.loads(d.readline())
        if resumed and (header["cwd"] != os.getcwd() or header.get("broken")):
            data = {"cancelled": True, "resumed": False}
        else:
            state["folder"], state["id"] = f["sessionDir"], f["sessionId"]
            data = {"cancelled": False, "resumed": resumed}
    elif kind == "get_state":
        data = {"model": {"cost": {"input": 0 if any("no-price" in a for a in sys.argv) else 1.5}}}
    answer = json.dumps({"type": "response", "id": f["id"], "command": kind, "success": True, "data": data})
    if kind == "set_event_filter":
        # The frames in pieces of protocol 2 must work too.
        raw = answer.encode()
        half = len(raw) // 2
        for i, b in enumerate((raw[:half], raw[half:])):
            send(type="rpc_chunk", chunkId="c", index=i, count=2, byteLength=len(raw), data=base64.b64encode(b).decode())
    else:
        send(**json.loads(answer))
