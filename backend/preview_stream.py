"""Live MP4 preview that always frees its slot. Plain Popen, so it works on any asyncio loop (Windows and Mac)."""
import asyncio, logging, subprocess, tempfile, threading
from starlette.responses import JSONResponse, StreamingResponse

log = logging.getLogger("uvicorn.error")
START_TIMEOUT, STALL_TIMEOUT = 20, 30


class PreviewResponse(StreamingResponse):
    def __init__(self, ffmpeg, path, start, slots, uid, headers=None):
        super().__init__(iter(()), media_type="video/mp4", headers={"Cache-Control": "no-store", **(headers or {})})
        self.ffmpeg, self.path, self.start, self.slots, self.uid = ffmpeg, path, start, slots, uid

    async def __call__(self, scope, receive, send):
        async def fail(code, text):
            await JSONResponse({"detail": text}, status_code=code)(scope, receive, send)

        for _ in range(25):  # a just-stopped preview needs a moment to free its slot
            if self.slots.acquire(blocking=False):
                break
            await asyncio.sleep(0.1)
        else:
            return await fail(429, "Previews are busy. Stop another preview and retry.")
        proc, err = None, None

        async def read(timeout):
            # A stalled NAS read is ended by killing FFmpeg, which unblocks the reading thread.
            watchdog = threading.Timer(timeout, proc.kill)
            watchdog.start()
            try:
                return await asyncio.to_thread(proc.stdout.read, 65536)
            finally:
                watchdog.cancel()

        try:
            seek = ["-ss", f"{self.start:.2f}"] if self.start > 0 else []
            cmd = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", *seek, "-i", self.path,
                   "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn", "-t", "300",
                   "-vf", "scale='min(1280,iw)':-2,format=yuv420p", "-c:v", "libx264", "-preset", "ultrafast",
                   "-crf", "28", "-threads", "2", "-g", "25", "-c:a", "aac", "-ac", "2", "-b:a", "128k",
                   "-movflags", "frag_keyframe+empty_moov+default_base_moof", "-f", "mp4", "pipe:1"]
            try:
                err = tempfile.TemporaryFile()  # a file, so a chatty FFmpeg can never block on a full pipe
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err, bufsize=0,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                first = await read(START_TIMEOUT)
            except OSError:
                return await fail(503, "Preview could not start. Check the source file and FFmpeg.")
            if not first:
                return await fail(422, "FFmpeg could not decode this clip, or the source did not respond.")

            async def chunks():
                chunk = first
                while chunk:
                    yield chunk
                    chunk = await read(STALL_TIMEOUT)

            self.body_iterator = chunks()
            await super().__call__(scope, receive, send)
        finally:
            # No awaits here: cleanup must finish even when the browser disconnects.
            try:
                if proc is not None:
                    if proc.poll() is None:
                        proc.kill()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        log.warning("Preview process did not exit: %s", self.uid)
                if err is not None:
                    if proc is not None and proc.returncode not in (0, -9):
                        err.seek(max(0, err.seek(0, 2) - 1500))
                        message = err.read().decode(errors="replace").strip()
                        if message:
                            log.warning("Preview %s: %s", self.uid, message)
                    err.close()
            finally:
                self.slots.release()
