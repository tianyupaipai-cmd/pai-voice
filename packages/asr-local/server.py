#!/usr/bin/env python3
"""PaiVoice 本机转写小服务：Qwen3-ASR-1.7B（8bit，MLX，Apple 芯片）。

只开在 127.0.0.1。realtime-core 的转写链写 PAIVOICE_ASR_CHAIN=local,… 时先问它，没听到 / 出错再交给云端。
  POST /transcribe  {"pcm_b64": 16k 单声道 float32 小端, "context": "空格隔开的热词"}  →  {"ok", "text", "ms"}
  GET  /health
一次只推一句（加锁），启动时先预热一遍，第一句不卡。

别的平台（Linux / Windows / NVIDIA）：只要照上面这个接口回 {"text"} 就行——换成 transformers 版 Qwen3-ASR、
faster-whisper、SenseVoice 都可以，realtime-core 不关心后面是谁。
"""
import base64
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
from mlx_qwen3_asr import transcribe

MODEL = os.getenv("ASR_LOCAL_MODEL", "moona3k/mlx-qwen3-asr-1.7b-8bit")
PORT = int(os.getenv("ASR_LOCAL_PORT", "8793"))
LANGUAGE = os.getenv("ASR_LOCAL_LANGUAGE", "Chinese")
lock = threading.Lock()


def run(pcm: np.ndarray, context: str = "") -> tuple[str, int]:
    t = time.time()
    with lock:
        r = transcribe((pcm.astype(np.float32), 16000), model=MODEL, language=LANGUAGE, context=context or "")
    return (r.text or "").strip(), int((time.time() - t) * 1000)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):   # 不记录说了什么
        pass

    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            return self._send(200, {"ok": True, "model": MODEL})
        self._send(404, {"ok": False})

    def do_POST(self):
        if self.path != "/transcribe":
            return self._send(404, {"ok": False})
        try:
            d = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)))
            pcm = np.frombuffer(base64.b64decode(d["pcm_b64"]), dtype="<f4")
            text, ms = run(pcm, d.get("context", ""))
            self._send(200, {"ok": True, "text": text, "ms": ms})
        except Exception as e:  # noqa: BLE001
            self._send(500, {"ok": False, "error": type(e).__name__})


if __name__ == "__main__":
    print("预热", MODEL, flush=True)
    run(np.zeros(16000, dtype=np.float32))
    print(f"就绪 http://127.0.0.1:{PORT}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
