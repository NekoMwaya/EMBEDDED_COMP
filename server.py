import os
import json
import tempfile
import urllib.parse
from typing import Optional

from fastapi import FastAPI, UploadFile, File, Header, HTTPException, Depends
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from dotenv import load_dotenv

import requests
from groq import Groq

import cloud_backend
from cloud_backend import ToolContext, TOOL_DEFINITIONS, run_chat_turn, DEFAULT_GROQ_MODEL, SYSTEM_PROMPT

load_dotenv()

app = FastAPI()

# Validate API Key
API_KEY = os.getenv("API_KEY", "secret123")

def verify_api_key(authorization: str = Header(None)):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Unauthorized")
    token = authorization.split(" ")[1]
    if token != API_KEY:
        raise HTTPException(status_code=401, detail="Unauthorized")
    return token

# Setup Groq Client
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
groq_client = Groq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None

def generate_tts_stream(text: str):
    # Google Translate TTS endpoint chunked streaming
    url = f"https://translate.google.com/translate_tts?ie=UTF-8&tl=en&client=tw-ob&q={urllib.parse.quote(text)}"
    headers = {
        "User-Agent": "Mozilla/5.0"
    }
    with requests.get(url, headers=headers, stream=True) as r:
        if r.status_code == 200:
            for chunk in r.iter_content(chunk_size=4096):
                if chunk:
                    yield chunk
        else:
            yield b"Error fetching TTS"

@app.get("/wakeup")
async def wakeup():
    return {"status": "awake"}

@app.post("/chat")
async def chat(file: UploadFile = File(...), token: str = Depends(verify_api_key)):
    if not groq_client:
        raise HTTPException(status_code=500, detail="Groq API key missing")
    
    # 1. Read audio and send to Groq Whisper
    audio_bytes = await file.read()
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        tmp.write(audio_bytes)
        tmp_path = tmp.name
        
    try:
        with open(tmp_path, "rb") as f:
            transcription = groq_client.audio.transcriptions.create(
                file=(file.filename, f.read()),
                model="whisper-large-v3-turbo",
            )
        user_text = transcription.text
    finally:
        os.remove(tmp_path)
        
    print(f"User said: {user_text}")

    # 2. Process with LLM
    ctx = ToolContext()
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_text}
    ]
    model = os.getenv("GROQ_MODEL", DEFAULT_GROQ_MODEL)
    
    assistant_reply = run_chat_turn(
        messages,
        groq_client,
        TOOL_DEFINITIONS,
        ctx,
        debug=True,
        model=model,
    )
    
    print(f"AI replied: {assistant_reply}")
    
    # 3. Return JSON reply (ESP32 will call /tts next)
    return {"reply": assistant_reply}

def verify_api_key_query(token: str = None):
    if token != API_KEY:
        raise HTTPException(status_code=401, detail="Unauthorized")
    return token

@app.get("/tts")
async def tts(text: str, token: str = Depends(verify_api_key_query)):
    return StreamingResponse(generate_tts_stream(text), media_type="audio/mpeg")


class TaskResult(BaseModel):
    success: bool
    message: str

@app.get("/tasks/pending")
async def get_pending_tasks(token: str = Depends(verify_api_key)):
    if cloud_backend.tasks_col is None:
        return []
    
    # Find one pending and mark it in_progress
    task = cloud_backend.tasks_col.find_one_and_update(
        {"status": "pending"},
        {"$set": {"status": "in_progress"}}
    )
    if task:
        task["_id"] = str(task["_id"])
        if "created_at" in task:
            task["created_at"] = task["created_at"].isoformat()
        return [task]
    return []

@app.post("/tasks/complete/{task_id}")
async def complete_task(task_id: str, result: TaskResult, token: str = Depends(verify_api_key)):
    if cloud_backend.tasks_col is None:
        raise HTTPException(status_code=500, detail="MongoDB not configured")
        
    from bson.objectid import ObjectId
    cloud_backend.tasks_col.update_one(
        {"_id": ObjectId(task_id)},
        {"$set": {"status": "completed", "result": result.dict()}}
    )
    
    print(f"Task {task_id} completed: {result.message}")
    return {"status": "ok"}
