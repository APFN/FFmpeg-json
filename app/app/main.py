from fastapi import FastAPI, BackgroundTasks, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import List, Optional, Union
from .video_generator import generate_video
from .webhook_sender import send_webhook
import os
import logging
import uuid
import math
import psutil
import multiprocessing

app = FastAPI()

# Diretório para armazenar os vídeos gerados
VIDEO_OUTPUT_DIR = "video_outputs"
os.makedirs(VIDEO_OUTPUT_DIR, exist_ok=True)

# Montar o diretório de vídeos na rota "/videos"
app.mount("/videos", StaticFiles(directory=VIDEO_OUTPUT_DIR), name="videos")


# Modelos Pydantic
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
    src: str  # Campo obrigatório
    name: Optional[str] = None
    track: Optional[int] = None
    time: Optional[float] = None
    duration: Optional[float] = None
    loop: Optional[bool] = False
    x: Optional[str] = "50%"
    y: Optional[str] = "50%"
    width: Optional[str] = "100%"
    height: Optional[str] = "100%"
    x_anchor: Optional[str] = None
    y_anchor: Optional[str] = None
    fill_color: Optional[str] = None
    stroke_color: Optional[str] = None
    stroke_width: Optional[str] = None
    text: Optional[str] = None
    font_family: Optional[str] = None
    font_size: Optional[str] = None
    animations: Optional[List[Animation]] = None
    zoom: Optional[float] = 0  # Adicionando campo zoom

class Element(SubElement):
    elements: Optional[List[SubElement]] = None

class Scene(BaseModel):
    elements: List[Union[SubElement, Element]]

class VideoRequest(BaseModel):
    output_format: str
    width: int
    height: int
    scenes: List[Scene]
    snapshot_time: Optional[float] = None
    fps: Optional[int] = 30
    exports: Optional[List[dict]] = None  # Para incluir destinos como webhook


# Funções de sistema e recursos
def get_system_resources():
    cpu_count = multiprocessing.cpu_count()
    memory = psutil.virtual_memory()
    return {
        'cpu_cores': cpu_count,
        'total_memory': memory.total,
        'available_memory': memory.available,
        'memory_percent': memory.percent
    }

def calculate_resource_limits():
    resources = get_system_resources()
    safe_memory = int(resources['available_memory'] * 0.8)
    safe_cpu_cores = max(1, math.floor(resources['cpu_cores'] * 0.8))
    return {
        'memory_limit': safe_memory,
        'cpu_cores': safe_cpu_cores,
        'worker_threads': safe_cpu_cores
    }


# Endpoint principal
@app.post("/generate_video")
async def create_video(request: VideoRequest, background_tasks: BackgroundTasks):
    resources = get_system_resources()
    if resources['memory_percent'] > 90:
        raise HTTPException(status_code=503, detail="System resources currently exhausted")
    
    job_id = str(uuid.uuid4())
    response = {"job_id": job_id, "status": "processing"}
    limits = calculate_resource_limits()
    request_dict = request.dict()
    request_dict['resource_limits'] = limits
    request_dict['job_id'] = job_id
    
    # Garantir que o webhook está presente no JSON de entrada
    webhook_url = None
    try:
        webhook_url = request_dict["exports"][0]["destinations"][0]["endpoint"]
    except (KeyError, IndexError):
        raise HTTPException(status_code=400, detail="Webhook URL not found in the input JSON.")

    background_tasks.add_task(process_video_request, request_dict, webhook_url)
    return response

# Função para processar o vídeo em segundo plano
async def process_video_request(json_data: dict, webhook_url: str):
    job_id = json_data["job_id"]
    logging.info(f"\nStarting video generation with Job ID: {job_id} and webhook URL: {webhook_url}\n")
    
    video_generated = generate_video(json_data, job_id)
    
    webhook_data = {"job_id": job_id}
    if video_generated:
        video_url = f"http://localhost:8000/videos/{job_id}_output_video.mp4"
        webhook_data.update({"status": "success", "video_url": video_url})
        logging.info(f"Video generated successfully, URL: {video_url}")
        logging.info(f"Video local path /tmp/{job_id}_output_video.mp4")
    else:
        webhook_data.update({"status": "failure", "error": "Video generation failed"})
        logging.error("Video generation failed.")
    
    try:
        success = send_webhook(webhook_url, webhook_data)
        if success:
            logging.info(f"Webhook sent successfully to {webhook_url}")
        else:
            logging.error("Webhook sending failed")
    except Exception as e:
        logging.error(f"Error sending webhook: {str(e)}", exc_info=True)

# Endpoint para servir os vídeos gerados
@app.get("/video/{job_id}")
async def get_video(job_id: str, background_tasks: BackgroundTasks):
    video_path = os.path.join("/tmp", f"{job_id}_output_video.mp4")
    if not os.path.exists(video_path):
        raise HTTPException(status_code=404, detail="Video not found")
    
    # Agendar exclusão do arquivo após servir
    background_tasks.add_task(delete_file, video_path)
    
    return FileResponse(video_path, media_type="video/mp4", filename=f"{job_id}_output_video.mp4")

# Função para excluir arquivos temporários
def delete_file(file_path: str):
    try:
        if os.path.exists(file_path):
            os.remove(file_path)
            logging.info(f"Deleted file: {file_path}")
    except Exception as e:
        logging.error(f"Failed to delete file {file_path}: {e}", exc_info=True)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
