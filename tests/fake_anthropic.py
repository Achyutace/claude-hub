"""假的第三方模型服务（Anthropic 接口）：不花钱，用来验证「本机 Claude 接的是第三方模型」这条路。

有 Bash 工具时先让它运行 command，再把命令的输出原样当成最后的回答；没有 Bash 就回 OK。
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeAnthropic:
    def __init__(self, command: str = "true"):
        self.command, self.seen = command, []  # seen：(密钥头, 模型名)
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_HEAD(self):
                self.send_response(200)
                self.end_headers()

            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if "count_tokens" in self.path:
                    return self.reply("application/json", json.dumps({"input_tokens": 10}))
                outer.seen.append((self.headers.get("Authorization"), req["model"]))
                block = outer.answer(req)
                if not req.get("stream"):
                    return self.reply("application/json", json.dumps({
                        "id": "m", "type": "message", "role": "assistant", "model": req["model"], "content": [block],
                        "stop_reason": "tool_use" if block["type"] == "tool_use" else "end_turn", "stop_sequence": None,
                        "usage": {"input_tokens": 1, "output_tokens": 1}}))
                self.reply("text/event-stream", outer.sse(req["model"], block))

            def reply(self, kind, text):
                b = text.encode()
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def answer(self, req) -> dict:
        for m in reversed(req["messages"]):
            for x in m["content"] if isinstance(m["content"], list) else []:
                if x.get("type") == "tool_result":
                    c = x["content"]
                    return {"type": "text", "text": c if isinstance(c, str) else "".join(y.get("text", "") for y in c)}
        if any(t.get("name") == "Bash" for t in req.get("tools", [])):
            return {"type": "tool_use", "id": "toolu_1", "name": "Bash",
                    "input": {"command": self.command, "description": "test"}}
        return {"type": "text", "text": "OK"}

    @staticmethod
    def sse(model, block) -> str:
        if block["type"] == "text":
            start, delta = {"type": "text", "text": ""}, {"type": "text_delta", "text": block["text"]}
        else:
            start, delta = {**block, "input": {}}, {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
        stop = "tool_use" if block["type"] == "tool_use" else "end_turn"
        evs = [{"type": "message_start", "message": {"id": "m", "type": "message", "role": "assistant", "model": model, "content": [],
                                                     "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}},
               {"type": "content_block_start", "index": 0, "content_block": start},
               {"type": "content_block_delta", "index": 0, "delta": delta},
               {"type": "content_block_stop", "index": 0},
               {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 1}},
               {"type": "message_stop"}]
        return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in evs)

    def stop(self):
        self.http.shutdown()
        self.http.server_close()
