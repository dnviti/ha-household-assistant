"""A fake provider for the real OMP: it speaks like the API of Mistral and follows a script.

`steps`: for every request a text, or a list of calls [(tool, arguments), ...] made together.
"""

import json

from aiohttp import web


class FakeModel:
    def __init__(self):
        self.steps, self.requests = [], []
        self.app = web.Application(client_max_size=1 << 28)
        self.app.router.add_post("/v1/chat/completions", self.answer)

    async def answer(self, r):
        self.requests.append(await r.json())
        step = self.steps.pop(0) if self.steps else "Done."
        if isinstance(step, str):
            delta, end = {"content": step}, "stop"
        else:
            n = len(self.requests)
            delta, end = {"tool_calls": [
                {"index": i, "id": f"c{n:04d}{i:04d}", "type": "function",
                 "function": {"name": name, "arguments": json.dumps(a)}} for i, (name, a) in enumerate(step)]}, "tool_calls"
        s = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await s.prepare(r)
        for choice, more in (({"delta": {"role": "assistant", **delta}, "finish_reason": None}, {}),
                             ({"delta": {}, "finish_reason": end}, {"usage": {
                                 "prompt_tokens": 1000, "completion_tokens": 50, "total_tokens": 1050}})):
            piece = {"id": "x", "object": "chat.completion.chunk", "model": "m", "choices": [{"index": 0} | choice]} | more
            await s.write(b"data: " + json.dumps(piece).encode() + b"\n\n")
        await s.write(b"data: [DONE]\n\n")
        return s

    def results(self) -> list[str]:
        """What the model saw from the tools, in the last request."""
        out = []
        for m in self.requests[-1]["messages"]:
            if m["role"] == "tool":
                c = m["content"]
                out.append(c if isinstance(c, str) else "\n".join(p.get("text", "[image]") for p in c))
        return out
