import os, re, uuid, time, shutil, threading, zipfile, tempfile
from pathlib import Path
from urllib.parse import urlparse
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, HttpUrl
import yt_dlp

BASE = Path(__file__).resolve().parent
SITE = BASE.parent / "site"
TMP = Path(os.getenv("TMPDIR", "/tmp")) / "masharibs-downloader"
TMP.mkdir(parents=True, exist_ok=True)
MAX_BYTES = 1024**3
MAX_PLAYLIST_ITEMS = 20
TTL_SECONDS = 45 * 60
ALLOWED = {"youtube.com","youtu.be","instagram.com","tiktok.com","vm.tiktok.com","pixeldrain.com","gofile.io","gofile.net","buzzheavier.com","buzzheavier.ru","uploadhaven.com"}
JOBS = {}
LOCK = threading.Lock()
app = FastAPI(title="Masharibs Video Downloader")

class LinkRequest(BaseModel):
    url: str
    kind: str = "video"
    quality: str = "best"

def clean_url(raw):
    raw = raw.strip()
    if len(raw) > 3000: raise HTTPException(400, "Link is too long.")
    if not raw.startswith(("https://","http://")): raw = "https://" + raw
    p = urlparse(raw)
    host = (p.hostname or "").lower()
    if p.scheme not in ("http","https") or not host or not any(host == d or host.endswith("."+d) for d in ALLOWED):
        raise HTTPException(400, "This website is not supported.")
    if p.username or p.password: raise HTTPException(400, "Links containing embedded credentials are not accepted.")
    return raw, host

def host_action(url, host):
    if "pixeldrain.com" in host:
        m = re.search(r"/(?:u|d|api/file)/([A-Za-z0-9_-]+)", url)
        if m and "/d/" not in url:
            direct = "https://pixeldrain.com/api/file/" + m.group(1) + "?download"
            return {"action":"external","url":direct,"message":"Pixeldrain direct download link found. It will be opened from Pixeldrain; the file is not relayed through this server."}
        return {"action":"external","url":url,"message":"Open the original Pixeldrain page. Shared folders and some links need the host’s own page."}
    if any(x in host for x in ("gofile","buzzheavier","uploadhaven")):
        return {"action":"external","url":url,"message":"This host may require its own download page, countdown, CAPTCHA or access check. Continue on the original site; this downloader does not upload or mirror the file."}
    return None

def ydl_base():
    return {"quiet":True,"no_warnings":True,"noplaylist":False,"socket_timeout":20,"retries":2,"fragment_retries":2,
            "restrictfilenames":True,"overwrites":True,"cachedir":False}

@app.get("/health")
def health(): return {"ok":True,"service":"Masharibs Video Downloader"}

@app.post("/api/info")
def info(req: LinkRequest):
    url, host = clean_url(req.url)
    external = host_action(url, host)
    if external: return external
    try:
        opts = ydl_base(); opts.update({"skip_download":True,"extract_flat":"in_playlist"})
        with yt_dlp.YoutubeDL(opts) as ydl: data = ydl.extract_info(url, download=False)
    except Exception as e: raise HTTPException(422, "Could not read this link. The post may be private, unsupported, age-restricted, or the platform may have changed.")
    entries = data.get("entries")
    platform = "YouTube" if "youtube" in host or "youtu.be" in host else ("Instagram" if "instagram" in host else "TikTok")
    creator = data.get("channel") or data.get("uploader") or data.get("creator")
    followers = data.get("channel_follower_count") or data.get("follower_count")
    return {"title":data.get("title"),"thumbnail":data.get("thumbnail"),"duration":data.get("duration"),
            "filesize":data.get("filesize") or data.get("filesize_approx"),"creator":creator,
            "creator_label":"Channel" if platform=="YouTube" else "Account","followers":followers,
            "metric_label":"subscribers" if platform=="YouTube" else "followers",
            "platform":platform,"is_playlist":bool(entries is not None),"entries":len(entries) if entries is not None else None}

def run_job(job_id, url, kind, quality):
    job = JOBS[job_id]; folder = TMP / job_id; folder.mkdir(parents=True, exist_ok=True)
    try:
        def hook(d):
            with LOCK:
                job["status"] = "downloading" if d.get("status") == "downloading" else job.get("status","processing")
                job["downloaded"] = d.get("downloaded_bytes") or 0
                job["total"] = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                job["speed"] = d.get("speed") or 0
                job["percent"] = (job["downloaded"] / job["total"] * 100) if job["total"] else 0
        opts = ydl_base()
        opts.update({"outtmpl":str(folder/"%(title).120B-%(id)s.%(ext)s"),"progress_hooks":[hook],
                     "max_filesize":MAX_BYTES,"noplaylist":kind != "playlist","playlistend":MAX_PLAYLIST_ITEMS,
                     "continuedl":False,"nopart":True})
        if kind == "audio":
            opts.update({"format":"bestaudio/best","postprocessors":[{"key":"FFmpegExtractAudio","preferredcodec":"mp3","preferredquality":"192"}]})
        else:
            height = {"1080":1080,"720":720,"480":480,"360":360}.get(quality)
            opts["format"] = (f"bv*[height<={height}]+ba/b[height<={height}]/b" if height else "bv*+ba/b")
            opts["merge_output_format"] = "mp4"
        with yt_dlp.YoutubeDL(opts) as ydl: ydl.download([url])
        files = [p for p in folder.iterdir() if p.is_file() and not p.name.endswith((".part",".ytdl"))]
        if not files: raise RuntimeError("No output file was created. This source may not support the selected format.")
        output = files[0]
        if kind == "playlist":
            archive = folder / "Masharibs-Playlist.zip"
            total = 0
            with zipfile.ZipFile(archive,"w",zipfile.ZIP_DEFLATED) as z:
                for f in files:
                    if f == archive: continue
                    total += f.stat().st_size
                    if total > MAX_BYTES: raise RuntimeError("Playlist ZIP exceeded the 1 GB direct-download limit.")
                    z.write(f, f.name)
            for f in files:
                if f != archive: f.unlink(missing_ok=True)
            output = archive
        size = output.stat().st_size
        if size > MAX_BYTES: raise RuntimeError("This file is over 1 GB. Use the original platform or file-host download page.")
        with LOCK:
            job.update({"status":"finished","path":str(output),"filename":output.name,"total":size,"downloaded":size,"percent":100,"speed":0,"finished_at":time.time()})
    except Exception as e:
        with LOCK: job.update({"status":"error","error":str(e)[:500],"finished_at":time.time()})

@app.post("/api/jobs")
def create_job(req: LinkRequest):
    url, host = clean_url(req.url)
    if host_action(url, host): raise HTTPException(400, "Use the original file-host download page for this link.")
    if req.kind not in ("video","audio","playlist"): raise HTTPException(400,"Unsupported download type.")
    job_id = uuid.uuid4().hex
    with LOCK: JOBS[job_id] = {"status":"queued","percent":0,"downloaded":0,"total":0,"speed":0,"created":time.time()}
    threading.Thread(target=run_job,args=(job_id,url,req.kind,req.quality),daemon=True).start()
    return {"id":job_id}

@app.get("/api/jobs/{job_id}")
def job_status(job_id:str):
    with LOCK: j=JOBS.get(job_id)
    if not j: raise HTTPException(404,"Job not found or expired.")
    return {k:j.get(k) for k in ("status","percent","downloaded","total","speed","filename","error")}

@app.get("/api/jobs/{job_id}/file")
def job_file(job_id:str):
    with LOCK: j=JOBS.get(job_id)
    if not j or j.get("status")!="finished" or not j.get("path"): raise HTTPException(404,"Your download is not ready.")
    p=Path(j["path"])
    if not p.exists(): raise HTTPException(410,"Temporary download has expired.")
    def cleanup():
        try: shutil.rmtree(TMP/job_id,ignore_errors=True)
        finally:
            with LOCK: JOBS.pop(job_id,None)
    return FileResponse(p,filename=j.get("filename","download"),background=BackgroundTask(cleanup))

def cleanup_expired():
    while True:
        time.sleep(300)
        cutoff = time.time() - TTL_SECONDS
        for folder in list(TMP.iterdir()):
            if not folder.is_dir():
                continue
            try:
                if folder.stat().st_mtime < cutoff:
                    shutil.rmtree(folder, ignore_errors=True)
                    with LOCK:
                        JOBS.pop(folder.name, None)
            except OSError:
                pass

@app.on_event("startup")
def startup():
    # Remove abandoned temporary folders left by a prior crash/restart.
    for folder in TMP.iterdir():
        if folder.is_dir():
            try:
                if time.time() - folder.stat().st_mtime > TTL_SECONDS:
                    shutil.rmtree(folder, ignore_errors=True)
            except OSError:
                pass
    threading.Thread(target=cleanup_expired, daemon=True).start()

@app.middleware("http")
async def add_headers(request, call_next):
    response=await call_next(request)
    response.headers["X-Content-Type-Options"]="nosniff"
    response.headers["Referrer-Policy"]="no-referrer"
    response.headers["Cache-Control"]="no-store"
    return response

app.mount("/",StaticFiles(directory=SITE,html=True),name="site")
