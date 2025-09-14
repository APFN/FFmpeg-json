import os
import uuid
import logging
import multiprocessing
import math
import psutil
import json
import time
from multiprocessing import Process
from typing import List, Optional, Union
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
import uvicorn

# Import generate_video from your module
from app.app.video_generator import generate_video
from .webhook_sender import send_webhook_json

# Logging (ajuste o nível a gosto)
logging.basicConfig(level=logging.DEBUG, format='%(asctime)s - %(levelname)s - %(message)s')

app = FastAPI()

# ----------------------------
# Helpers
# ----------------------------
def _abs_url_if_needed(url: str) -> str:
    """
    Torna a URL absoluta caso PUBLIC_BASE_URL esteja setada
    e a URL comece com '/'.
    """
    base = os.getenv("PUBLIC_BASE_URL", "").strip()
    if base and url.startswith("/"):
        return base.rstrip("/") + url
    return url

def _extract_webhook_targets(payload: dict) -> List[str]:
    targets: List[str] = []
    for exp in payload.get("exports", []):
        for dest in exp.get("destinations", []):
            if dest.get("type") == "webhook" and dest.get("endpoint"):
                targets.append(dest["endpoint"])
    return targets

def _notify_webhooks(targets: List[str], body: dict, timeout_s: int = 8) -> None:
    """
    Dispara webhooks de forma simples (chamadas síncronas),
    mas como isso roda no processo filho, não bloqueia o /generate_video.
    """
    if not targets:
        logging.info("Nenhum webhook para notificar.")
        return
    for ep in targets:
        logging.info(f"POST {ep} (enviando JSON com link público)")
        ok = send_webhook_json(ep, body, timeout_s=timeout_s)
        if ok:
            logging.info(f"Webhook enviado com sucesso para {ep}")
        else:
            logging.warning(f"Falha ao enviar webhook para {ep}")

# ----------------------------
# Diretórios e montagem
# ----------------------------
VIDEO_OUTPUT_DIR = "/tmp"  # generate_video escreve em /tmp
os.makedirs(VIDEO_OUTPUT_DIR, exist_ok=True)

# Montar diretório de vídeos (acesso direto a arquivos, se precisar)
app.mount("/videos", StaticFiles(directory=VIDEO_OUTPUT_DIR), name="videos")

# ----------------------------
# Pydantic models
# ----------------------------
class Animation(BaseModel):
    time: float = 0
    duration: float
    type: str
    easing: str = 'linear'
    start_scale: Optional[str] = '0%'
    end_scale: Optional[str] = '100%'
    x_anchor: Optional[str] = '50%'
    y_anchor: Optional[str] = '50%'
    axis: Optional[str] = 'both'
    fade: bool = False

class SubElement(BaseModel):
    id: Optional[str] = None
    type: str
    src: str
    name: Optional[str] = None
    track: Optional[int] = None
    time: Optional[float] = None
    duration: Optional[float] = None
    loop: Optional[bool] = False
    x: Optional[str] = "50%"
    y: Optional[str] = "50%"
    width: Optional[str] = "100%"
    height: Optional[str] = "100%"
    fill_color: Optional[str] = None
    stroke_color: Optional[str] = None
    stroke_width: Optional[str] = None
    text: Optional[str] = None
    font_family: Optional[str] = None
    font_size: Optional[str] = None
    animations: Optional[List[Animation]] = None
    zoom: Optional[float] = 0

class Element(SubElement):
    elements: Optional[List[SubElement]] = None

class Scene(BaseModel):
    elements: List[Union[SubElement, Element]]

# --- NOVOS MODELOS p/ exports/webhook ---
class Destination(BaseModel):
    type: str
    endpoint: Optional[str] = None
    # aceita "content-type" do JSON de entrada
    content_type: Optional[str] = Field(default='application/json', alias='content-type')

class Export(BaseModel):
    destinations: List[Destination]
# ----------------------------------------

class VideoRequest(BaseModel):
    output_format: str = "mp4"
    width: Optional[int] = None
    height: Optional[int] = None
    resolution: Optional[str] = None
    quality: Optional[str] = None
    scenes: List[Scene]
    snapshot_time: Optional[float] = None
    fps: Optional[int] = 30
    # NOVO: aceita o bloco "exports" do seu JSON
    exports: Optional[List[Export]] = None

# ----------------------------
# Persistência de status
# ----------------------------
JOBS_DIR = "/tmp/json2video_jobs"
os.makedirs(JOBS_DIR, exist_ok=True)

def _job_file_path(job_id: str) -> str:
    return os.path.join(JOBS_DIR, f"{job_id}.json")

def _write_job_status(job_id: str, payload: dict) -> None:
    path = _job_file_path(job_id)
    payload.setdefault("job_id", job_id)
    payload["updated_at"] = time.time()
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f)

def _read_job_status(job_id: str) -> Optional[dict]:
    path = _job_file_path(job_id)
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)

# ----------------------------
# Execução do job (processo filho)
# ----------------------------
def _run_generate_and_update(json_payload: dict, job_id: str, webhook_targets: List[str]) -> None:
    _write_job_status(job_id, {"status": "processing", "started_at": time.time()})
    try:
        # Gera vídeo (sincrono) e tenta obter URL pública
        public_url = generate_video(json_payload, job_id)

        # Fallback para rota local se não houver URL pública
        if not public_url:
            public_url = f"/video/{job_id}"
        public_url = _abs_url_if_needed(public_url)

        # Atualiza status
        status_body = {
            "status": "done",
            "url": public_url,
            "finished_at": time.time()
        }
        _write_job_status(job_id, status_body)

        # Monta payload para webhook (somente JSON com metadados + URL)
        webhook_body = {
            "job_id": job_id,
            "status": "done",
            "url": public_url,
            "resolution": str(json_payload.get("resolution", "hd")).lower(),
            "quality": json_payload.get("quality", "high"),
        }

        # Dispara webhooks (no processo filho, não bloqueia /generate_video)
        _notify_webhooks(webhook_targets, webhook_body)

    except Exception as e:
        logging.exception("Error while generating video")
        _write_job_status(job_id, {"status": "error", "error": str(e), "finished_at": time.time()})

# ----------------------------
# Endpoints
# ----------------------------
@app.post("/generate_video")
def create_video(request: VideoRequest):
    job_id = str(uuid.uuid4())
    logging.info("Received job %s", job_id)

    # Mapeamento básico de resolução
    res_map = {
        "hd": (1280, 720),
        "fullhd": (1920, 1080),
        "full_hd": (1920, 1080),
        "4k": (3840, 2160),
        "sd": (640, 480),
    }

    payload = request.dict()
    res_name = (payload.get("resolution") or "").lower()
    w, h = res_map.get(res_name, (1280, 720))
    payload["width"] = payload.get("width") or w
    payload["height"] = payload.get("height") or h

    # Extrai webhooks do payload original (antes de qualquer mutação posterior)
    webhook_targets = _extract_webhook_targets(payload)
    logging.info(f"Webhooks detectados: {len(webhook_targets)} -> {webhook_targets}")

    # Status inicial
    _write_job_status(job_id, {"status": "queued", "created_at": time.time()})

    # Roda a geração em processo separado (API responde imediatamente)
    p = Process(
        target=_run_generate_and_update,
        args=(payload, job_id, webhook_targets),
        daemon=True
    )
    p.start()

    # Retorna URL de status (absoluta se houver PUBLIC_BASE_URL)
    status_url = _abs_url_if_needed(f"/status/{job_id}")
    return {"job_id": job_id, "status_url": status_url}

@app.get("/status/{job_id}")
def get_status(job_id: str):
    status = _read_job_status(job_id)
    if not status:
        raise HTTPException(status_code=404, detail="Job not found")
    # também devolve uma url absoluta se houver
    if "url" in status:
        status["url"] = _abs_url_if_needed(status["url"])
    return status

@app.get("/video/{job_id}")
def get_video(job_id: str):
    filename = f"{job_id}_output_video.mp4"
    path = os.path.join(VIDEO_OUTPUT_DIR, filename)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="Video not found")
    return FileResponse(path, media_type="video/mp4", filename=filename)

# ----------------------------
# Entrypoint (uvicorn)
# ----------------------------
if __name__ == "__main__":
    reload_flag = os.getenv("UVICORN_RELOAD", "false").lower() in ("1", "true", "yes")
    uvicorn.run("app.app.main:app", host="0.0.0.0", port=8000, reload=reload_flag)
