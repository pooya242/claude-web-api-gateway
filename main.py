import logging
import time
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from typing import List, Optional, Union, Dict, Any

from browser_manager import PlaywrightManager, ResourceExhaustedError

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("claude-api")

manager = PlaywrightManager()

@asynccontextmanager
async def lifespan(app: FastAPI):
    await manager.startup()
    yield
    await manager.shutdown()

app = FastAPI(title="Claude API", lifespan=lifespan)

class PromptRequest(BaseModel):
    prompt: Optional[str] = None
    prompt1: Optional[str] = None
    prompt2: Optional[str] = ""

class ChatMessage(BaseModel):
    role: str
    content: Union[str, List[Dict[str, Any]]]

class ChatCompletionRequest(BaseModel):
    model: Optional[str] = "claude-3-5-sonnet"
    messages: List[ChatMessage]

@app.get("/health")
async def health():
    now = time.time()
    for s in manager.sessions:
        if s.is_exhausted and now > s.exhausted_until:
            s.is_exhausted = False
    active = sum(1 for s in manager.sessions if not s.is_exhausted)
    return {
        "status": "ok",
        "total_sessions": len(manager.sessions),
        "active_sessions": active,
        "max_concurrent_browsers": 6
    }

@app.post("/prewarm")
@app.get("/prewarm")
async def prewarm():
    try:
        res = await manager.prewarm_session()
        return {"status": "ok", "result": res}
    except Exception as e:
        logger.warning(f"Prewarm endpoint notice: {e}")
        return {"status": "error", "detail": str(e)}

@app.post("/ask")
@app.post("/api/deepseek/user")
async def ask(req: PromptRequest):
    p1 = req.prompt1 or req.prompt
    p2 = req.prompt2
    if not p1:
        raise HTTPException(status_code=400, detail="پرامپت خالی است")
    try:
        ans = await manager.process_prompt(p1, p2)
        return {"status": "success", "response": ans}
    except ResourceExhaustedError:
        raise HTTPException(status_code=429, detail="سقف استفاده تمام اکانت‌ها پر شده است")
    except Exception as e:
        logger.error(f"Error in ask endpoint: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/v1/chat/completions")
async def completions(req: ChatCompletionRequest):
    last_content = req.messages[-1].content
    prompt = last_content if isinstance(last_content, str) else str(last_content)
    try:
        reply = await manager.process_prompt(prompt, None)
        return {
            "id": f"chatcmpl-{int(time.time())}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": req.model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": reply}, "finish_reason": "stop"}]
        }
    except ResourceExhaustedError:
        raise HTTPException(status_code=429, detail="سقف استفاده تمام اکانت‌ها پر شده است")
    except Exception as e:
        logger.error(f"Error in completions endpoint: {e}")
        raise HTTPException(status_code=500, detail=str(e))

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
