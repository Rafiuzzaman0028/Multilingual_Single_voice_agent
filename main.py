import os
import re
import time
import logging
import httpx
import numpy as np
from fastapi import FastAPI, Request, HTTPException, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from dotenv import load_dotenv
from contextlib import asynccontextmanager

# Load environment variables
load_dotenv()

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler()]
)
logger = logging.getLogger("VoiceProxy")

VAPI_SHARED_SECRET = os.getenv("VAPI_SHARED_SECRET")
DEFAULT_VOICE_ID = os.getenv("ELEVENLABS_VOICE_ID", "hpp4J3VqNfWAUOO0d1Us")
ELEVENLABS_API_KEY = os.getenv("ELEVENLABS_API_KEY")

# Global HTTP client to enable keep-alive connection pooling
http_client = None

@asynccontextmanager
async def lifespan(app: FastAPI):
    global http_client
    # Configure high-performance HTTP client with pooled connections
    # This keeps TCP/TLS connections open to ElevenLabs, eliminating handshake overhead (approx 100-200ms saved per turn)
    logger.info("Initializing global HTTP client connection pool...")
    http_client = httpx.AsyncClient(
        timeout=httpx.Timeout(30.0, connect=5.0),
        limits=httpx.Limits(max_keepalive_connections=50, max_connections=100)
    )
    yield
    # Cleanup on shutdown
    logger.info("Closing global HTTP client connection pool...")
    await http_client.aclose()

app = FastAPI(title="BYD Custom Voice Proxy", lifespan=lifespan)

@app.get("/health")
def health():
    return {
        "status": "ok",
        "service": "BYD Custom Voice Proxy",
        "elevenlabs_configured": bool(ELEVENLABS_API_KEY)
    }

def clean_text(text: str) -> str:
    # Remove bracketed tags like [laughs], [sigh], [clears throat], etc.
    cleaned = re.sub(r'\[.*?\]', '', text)
    # Remove asterisks or other markdown formatting
    cleaned = re.sub(r'\*+', '', cleaned)
    # Clean up spaces before punctuation (e.g. "word , word" -> "word, word")
    cleaned = re.sub(r'\s+([,.!?])', r'\1', cleaned)
    # Normalize multiple spaces into single space
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    return cleaned

@app.post("/tts")
@app.post("/api/voice/proxy")
async def voice_proxy(request: Request):
    # Verify Vapi request signature / shared secret if configured
    if VAPI_SHARED_SECRET:
        auth_header = request.headers.get("x-vapi-secret") or request.headers.get("Authorization")
        if not auth_header or VAPI_SHARED_SECRET not in auth_header:
            logger.warning("Unauthorized request: Vapi secret missing or mismatch")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid credentials"
            )

    try:
        body = await request.json()
    except Exception as e:
        logger.error(f"Error parsing JSON request: {e}")
        raise HTTPException(status_code=400, detail="Invalid JSON body")
        
    text = body.get("text", "")
    sample_rate = body.get("sampleRate") or body.get("sample_rate") or 24000
    
    # Extract voiceId from payload
    voice_payload = body.get("voice", {})
    voice_id = None
    if isinstance(voice_payload, dict):
        voice_id = voice_payload.get("voiceId") or voice_payload.get("voice_id")
    
    if not voice_id:
        voice_id = DEFAULT_VOICE_ID
        
    cleaned_text = clean_text(text)
    
    logger.info(f"Incoming TTS Request | Original: '{text}' | Cleaned: '{cleaned_text}' | Voice ID: {voice_id} | Sample Rate: {sample_rate}Hz")
    
    if not cleaned_text:
        logger.info("Cleaned text is empty. Returning 100ms silent buffer.")
        # Generate 100ms of silent PCM audio (16-bit = 2 bytes per sample)
        num_samples = int(sample_rate * 0.1)
        silence_chunk = b"\x00" * (num_samples * 2)
        return StreamingResponse(iter([silence_chunk]), media_type="audio/pcm")
        
    if not ELEVENLABS_API_KEY:
        logger.error("ELEVENLABS_API_KEY is not configured in environment")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="ElevenLabs API key not configured"
        )
        
    # Map sample rate
    el_sample_rate = sample_rate
    needs_resampling = False
    
    if sample_rate == 8000:
        el_sample_rate = 16000
        needs_resampling = True
    elif sample_rate == 48000:
        el_sample_rate = 24000
        needs_resampling = True
    elif sample_rate not in [16000, 22050, 24000, 44100]:
        el_sample_rate = 24000
        needs_resampling = True
        
    el_format = f"pcm_{el_sample_rate}"
    
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}/stream?output_format={el_format}"
    headers = {
        "xi-api-key": ELEVENLABS_API_KEY,
        "Content-Type": "application/json"
    }
    el_body = {
        "text": cleaned_text,
        "model_id": "eleven_v3",
        "voice_settings": {
            "stability": 0.5,
            "similarity_boost": 0.8
        }
    }
    
    start_time = time.time()
    
    async def stream_generator():
        ttfb_logged = False
        remainder = b""
        
        try:
            # Reuses the global, pooled client connection
            async with http_client.stream("POST", url, headers=headers, json=el_body) as response:
                if response.status_code != 200:
                    error_content = await response.aread()
                    logger.error(f"ElevenLabs API error: {response.status_code} - {error_content.decode('utf-8', errors='ignore')}")
                    raise HTTPException(status_code=response.status_code, detail="ElevenLabs stream error")
                    
                async for chunk in response.aiter_bytes():
                    if not ttfb_logged:
                        ttfb = (time.time() - start_time) * 1000
                        logger.info(f"Time-to-First-Byte (TTFB) from ElevenLabs: {ttfb:.2f} ms")
                        ttfb_logged = True
                        
                    # Align chunk to 2-byte sample boundary (16-bit PCM)
                    data = remainder + chunk
                    align_len = (len(data) // 2) * 2
                    process_data = data[:align_len]
                    remainder = data[align_len:]
                    
                    if not process_data:
                        continue
                        
                    if needs_resampling:
                        samples = np.frombuffer(process_data, dtype=np.int16)
                        if sample_rate == 8000:
                            resampled_data = samples[::2].tobytes()
                        elif sample_rate == 48000:
                            resampled_data = np.repeat(samples, 2).tobytes()
                        else:
                            resampled_data = process_data
                        yield resampled_data
                    else:
                        yield process_data
                        
                # Send remaining samples
                if remainder and len(remainder) >= 2:
                    if needs_resampling:
                        samples = np.frombuffer(remainder[:2], dtype=np.int16)
                        if sample_rate == 8000:
                            pass
                        elif sample_rate == 48000:
                            yield np.repeat(samples, 2).tobytes()
                    else:
                        yield remainder[:2]
                        
        except Exception as e:
            logger.error(f"Exception during ElevenLabs stream: {e}")
            raise
            
        total_time = (time.time() - start_time) * 1000
        logger.info(f"Streaming finished. Total duration: {total_time:.2f} ms")

    return StreamingResponse(stream_generator(), media_type="audio/pcm")

if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", 8001))
    uvicorn.run(app, host="0.0.0.0", port=port)
