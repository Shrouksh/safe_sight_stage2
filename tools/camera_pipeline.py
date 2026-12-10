"""
Live camera -> SafeSight dashboard.

Reads an RTSP camera (or a video file / webcam for testing), runs the PPE model with person tracking and sends
what it sees to the API, the same way tools/fake_pipeline.py does:
  POST /api/ingest/tracks  every few seconds: the person track ids in view (people counts, camera online)
  POST /api/ingest/events  state "start" when a tracked person shows a violation for long enough (with snapshot),
                           state "end" when it has not been seen for END_AFTER seconds

    # Hikvision camera (password from TITAN_CAMERA_PASSWORD or a camera.local.json next to --camera-config)
    python tools/camera_pipeline.py --camera-ip 192.168.1.64 --weights D:/dataset_competetion/runs/yolo11s_adamw_960/weights/best.pt
    # test without a camera
    python tools/camera_pipeline.py --source some_video.mp4 --weights ... --no-record

Like the old E:/github-ai-analyzer/camera_yolo.py: main stream resized to 1280x720, resizable live window (Q stops),
annotated + raw hourly videos and detection images in E:/TITAN_Recordings. VS Code: Run and Debug -> "Dashboard + Camera".

API on another computer: --api http://<host>:8000 and set SAFESIGHT_INGEST_KEY there and here (same value).
Thresholds come from api/class_conf.json, the same file /api/detect uses.
"""
import argparse
import base64
import json
import queue
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import cv2
from ultralytics import YOLO

ROOT = Path(__file__).resolve().parents[1]
VIOLATION_CLASSES = {"no_helmet": "helmet", "no_vest": "vest"}   # violation class -> what is missing
WINDOW = 10            # frames of history per person
START_HITS = 6         # violation in >= 6 of the last 10 processed frames -> event start (filters single-frame noise)
END_AFTER = 5.0        # seconds without the violation -> event end
TRACKS_EVERY = 3.0     # seconds between /ingest/tracks posts (also keeps the camera "online")


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Api:
    """Posts from a background thread, in order, so a slow or unreachable API never freezes the video loop
    (measured: blocking posts cut a 328-frame test to 38 frames while the API was down)."""

    def __init__(self, base, key):
        self.base, self.key = base.rstrip("/"), key
        self.queue = queue.Queue()
        threading.Thread(target=self._worker, daemon=True).start()

    def send(self, path, body):
        if path.endswith("/tracks") and self.queue.qsize() > 20:
            return                              # API is behind: people counts are refreshed every few seconds anyway
        self.queue.put((path, body))

    def flush(self, timeout=15):
        end = time.time() + timeout
        while self.queue.unfinished_tasks and time.time() < end:
            time.sleep(0.1)

    def _worker(self):
        while True:
            path, body = self.queue.get()
            tries = 0
            while self.post(path, body) == "down" and path.endswith("/events") and tries < 15:
                tries += 1                      # API starting or briefly down: keep event order, retry ~30 s
                time.sleep(2)
            self.queue.task_done()

    def post(self, path, body):
        """'ok', 'rejected' (HTTP error, not retried) or 'down' (unreachable)."""
        headers = {"Content-Type": "application/json"}
        if self.key:
            headers["X-API-Key"] = self.key
        req = urllib.request.Request(self.base + path, json.dumps(body).encode(), headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                r.read()
                return "ok"
        except urllib.error.HTTPError as e:
            print(f"[API] {path} -> {e.code} {e.read()[:200]!r}")
            return "rejected"
        except OSError as e:
            print(f"[API] {path} unreachable: {e}")
            return "down"


class Camera:
    """Keeps only the newest frame so inference never lags behind the live stream; reconnects on loss."""

    ROTATE = {90: cv2.ROTATE_90_CLOCKWISE, 180: cv2.ROTATE_180, 270: cv2.ROTATE_90_COUNTERCLOCKWISE}

    def __init__(self, source, frame_size=None, rotate=0):
        self.source, self.frame, self.id, self.running = source, None, 0, True
        self.frame_size, self.rotate, self.connected = frame_size, rotate, False
        self.cond = threading.Condition()
        self.is_file = isinstance(source, str) and Path(source).exists()

    def _open(self):
        os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "rtsp_transport;tcp"
        cap = cv2.VideoCapture(self.source, cv2.CAP_FFMPEG) if isinstance(self.source, str) else cv2.VideoCapture(self.source)
        return cap if cap.isOpened() else None

    def start(self):
        self.cap = self._open()
        if self.cap is None:
            raise ConnectionError(f"Cannot open {self.describe()} - check IP, user and password")
        self.fps = self.cap.get(cv2.CAP_PROP_FPS) or 25
        self.size = (int(self.cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(self.cap.get(cv2.CAP_PROP_FRAME_HEIGHT)))
        self.connected = True
        threading.Thread(target=self._loop, daemon=True).start()

    def describe(self):
        return self.source.split("@")[-1] if isinstance(self.source, str) else f"webcam {self.source}"

    def _loop(self):
        fails = 0
        while self.running:
            ok, frame = self.cap.read()
            if not ok:
                if self.is_file:                       # end of test video
                    self.running = False
                    break
                fails += 1
                if fails > 25:
                    self.connected = False
                    print("[CAMERA] connection lost, reconnecting...")
                    self.cap.release()
                    while self.running and (cap := self._open()) is None:
                        time.sleep(2)
                    self.cap, fails = cap, 0
                    self.connected = True
                    print("[CAMERA] reconnected")
                else:
                    time.sleep(0.01)
                continue
            fails = 0
            if self.frame_size:                    # like the old camera_yolo.py: 2560x1440 main stream -> 1280x720
                frame = cv2.resize(frame, self.frame_size, interpolation=cv2.INTER_AREA)
            if self.rotate:
                frame = cv2.rotate(frame, self.ROTATE[self.rotate])
            with self.cond:
                self.frame, self.id = frame, self.id + 1
                self.cond.notify_all()
            if self.is_file:
                time.sleep(1 / self.fps)               # play a file at real speed

    def newest(self, last_id):
        with self.cond:
            self.cond.wait_for(lambda: self.id != last_id or not self.running, timeout=10)
            return (self.frame, self.id) if self.id != last_id else (None, last_id)


class Recorder:
    """Hourly MP4 files at a fixed FPS (repeats the newest frame while YOLO is busy), as in the old camera_yolo.py."""

    def __init__(self, out_dir, label, fps=10):
        self.out_dir, self.label, self.fps = Path(out_dir), label, fps
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.lock, self.latest, self.writer, self.hour, self.frames, self.running = threading.Lock(), None, None, None, 0, True
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def update(self, frame):
        with self.lock:
            self.latest = frame

    def _open(self, now, frame):
        if self.writer is not None:
            self.writer.release()
        hour = now.replace(minute=0, second=0, microsecond=0)
        path = self.out_dir / f"TITAN_{hour:%Y%m%d}_{hour:%H}-{(hour.hour + 1) % 24:02d}.mp4"
        if path.exists():
            path = path.with_name(f"{path.stem}_{now:%M%S}.mp4")
        h, w = frame.shape[:2]
        self.writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), self.fps, (w, h))
        self.hour = hour
        print(f"[RECORDER] {self.label} video: {path}")

    def _loop(self):
        period, nxt = 1.0 / self.fps, time.monotonic()
        while self.running:
            t = time.monotonic()
            if t < nxt:
                time.sleep(min(0.01, nxt - t))
                continue
            nxt = t + period if t - nxt > 1 else nxt + period
            with self.lock:
                frame = self.latest
            if frame is None:
                continue
            now = datetime.now()
            try:
                if self.writer is None or self.hour != now.replace(minute=0, second=0, microsecond=0):
                    self._open(now, frame)
                self.writer.write(frame)
                self.frames += 1
            except Exception as e:
                print(f"[RECORDER] error: {e}")

    def stop(self):
        self.running = False
        self.thread.join(timeout=5)
        if self.writer is not None:
            self.writer.release()


def assign(violation_box, persons):
    """Track id of the person whose box contains the centre of the violation box (smallest such person)."""
    cx, cy = (violation_box[0] + violation_box[2]) / 2, (violation_box[1] + violation_box[3]) / 2
    best = None
    for tid, (x1, y1, x2, y2) in persons.items():
        pad = 0.1 * (x2 - x1)
        if x1 - pad <= cx <= x2 + pad and y1 - pad <= cy <= y2:
            area = (x2 - x1) * (y2 - y1)
            if best is None or area < best[1]:
                best = (tid, area)
    return best[0] if best else None


def event_name(missing):
    if missing == {"no_helmet", "no_vest"}:
        return "no_helmet_no_vest"
    return next(iter(missing))


def snapshot_b64(frame, box):
    img = frame.copy()
    x1, y1, x2, y2 = map(int, box)
    cv2.rectangle(img, (x1, y1), (x2, y2), (38, 38, 220), 4)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 80])
    return base64.b64encode(buf.tobytes()).decode() if ok else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--weights", default=os.environ.get("SAFESIGHT_WEIGHTS"), required=not os.environ.get("SAFESIGHT_WEIGHTS"))
    ap.add_argument("--source", help="video file, webcam index or full RTSP URL (instead of --camera-ip)")
    ap.add_argument("--camera-ip", help="Hikvision camera IP, e.g. 192.168.1.64")
    ap.add_argument("--camera-user", default="admin")
    ap.add_argument("--channel", default="101", help="101 = main stream, 102 = sub stream")
    ap.add_argument("--camera-config", default=str(ROOT / "camera.local.json"),
                    help='JSON file {"password": "..."} (never commit it); TITAN_CAMERA_PASSWORD wins if set')
    ap.add_argument("--camera-id", default="cam1", help="camera id shown in the dashboard")
    ap.add_argument("--api", default="http://127.0.0.1:8000")
    ap.add_argument("--imgsz", type=int, default=640)
    ap.add_argument("--device", default=None)
    ap.add_argument("--no-show", action="store_true", help="no live window (the window is on by default)")
    ap.add_argument("--frame-size", default="1280x720",
                    help="resize camera frames to WxH before YOLO (old script: 1280x720); 'none' keeps the original")
    ap.add_argument("--rotate", type=int, choices=(0, 90, 180, 270), default=0,
                    help="rotate frames clockwise if the camera is mounted turned")
    ap.add_argument("--record-dir", default=r"E:\TITAN_Recordings",
                    help="annotated + raw hourly videos and detection images, as the old script")
    ap.add_argument("--no-record", action="store_true", help="do not record videos / detection images")
    ap.add_argument("--save-frames", metavar="DIR", help="save raw (unannotated) frames here for labelling later")
    ap.add_argument("--save-every", type=float, default=2.0, help="seconds between saved frames (default 2)")
    a = ap.parse_args()

    if a.camera_ip:
        pw = os.environ.get("TITAN_CAMERA_PASSWORD")
        if not pw and Path(a.camera_config).exists():
            pw = json.loads(Path(a.camera_config).read_text(encoding="utf-8"))["password"]
        if not pw:
            raise SystemExit("Camera password missing: set TITAN_CAMERA_PASSWORD or create --camera-config")
        source = f"rtsp://{quote(a.camera_user, safe='')}:{quote(pw, safe='')}@{a.camera_ip}:554/Streaming/Channels/{a.channel}"
    elif a.source is not None:
        source = int(a.source) if a.source.isdigit() else a.source
    else:
        raise SystemExit("Give --camera-ip or --source")

    conf_file = Path(os.environ.get("SAFESIGHT_CLASS_CONF", ROOT / "api" / "class_conf.json"))
    cc = json.loads(conf_file.read_text(encoding="utf-8")) if conf_file.exists() else {}
    default_conf, class_conf = float(cc.get("default", 0.4)), {k: float(v) for k, v in cc.get("classes", {}).items()}
    min_conf = min([default_conf, *class_conf.values()])

    model = YOLO(a.weights)
    names = model.names
    if "person" not in names.values() or "no_helmet" not in names.values():
        raise SystemExit(f"{a.weights} is not the PPE model (classes: {list(names.values())})")
    import numpy as np
    model.track(np.zeros((360, 640, 3), np.uint8), persist=True, imgsz=a.imgsz, device=a.device, verbose=False,
                tracker="bytetrack.yaml")          # warm-up (first call loads the tracker, several seconds)
    model.predictor.trackers[0].reset()
    api = Api(a.api, os.environ.get("SAFESIGHT_INGEST_KEY", ""))
    frame_size = None if a.frame_size.lower() == "none" else tuple(int(v) for v in a.frame_size.lower().split("x"))
    cam = Camera(source, frame_size, a.rotate)
    cam.start()
    print(f"[CAMERA] connected: {cam.size[0]}x{cam.size[1]}"
          + (f" -> resized to {frame_size[0]}x{frame_size[1]}" if frame_size else ""))
    rec = raw_rec = None
    if not a.no_record:
        rec_dir = Path(a.record_dir)
        rec, raw_rec = Recorder(rec_dir / "videos", "Annotated"), Recorder(rec_dir / "videos_raw", "Raw")
        (rec_dir / "detections").mkdir(parents=True, exist_ok=True)
    next_det_save, ai_fps, t_last = 0.0, 0.0, time.monotonic()
    if not a.no_show:
        cv2.namedWindow("SafeSight live", cv2.WINDOW_NORMAL)       # resizable, like the old script
        cv2.resizeWindow("SafeSight live", 1280, 720)
    print(f"[START] {cam.describe()} -> {a.api} as {a.camera_id} | weights {a.weights} | thresholds {default_conf} {class_conf}")

    history = {}        # track id -> deque of sets of violation classes seen per frame
    last_seen = {}      # track id -> time last seen at all
    open_events = {}    # track id -> {"event_id", "violation", "last_hit"}
    last_id, next_tracks, frames, t0 = 0, 0.0, 0, time.time()
    save_dir, next_save, saved = (Path(a.save_frames) if a.save_frames else None), 0.0, 0
    if save_dir:
        save_dir.mkdir(parents=True, exist_ok=True)

    try:
        while cam.running or cam.id != last_id:
            frame, last_id = cam.newest(last_id)
            if frame is None:
                continue
            r = model.track(frame, persist=True, imgsz=a.imgsz, conf=min_conf, device=a.device, verbose=False,
                            tracker="bytetrack.yaml")[0]
            frames += 1
            now = time.time()
            if save_dir and now >= next_save:
                if cv2.imwrite(str(save_dir / f"{a.camera_id}_{datetime.now():%Y%m%d_%H%M%S}.jpg"), frame):
                    saved += 1
                next_save = now + a.save_every
            persons, violations = {}, []
            boxes = r.boxes
            for i in range(len(boxes)):
                label, conf = names[int(boxes.cls[i])], float(boxes.conf[i])
                if conf < class_conf.get(label, default_conf):
                    continue
                xyxy = boxes.xyxy[i].tolist()
                if label == "person" and boxes.id is not None:
                    persons[int(boxes.id[i])] = xyxy
                elif label in VIOLATION_CLASSES:
                    violations.append((label, conf, xyxy))

            seen_now = {tid: set() for tid in persons}
            best = {}
            for label, conf, box in violations:
                tid = assign(box, persons)
                if tid is None:
                    continue        # a violation must belong to a tracked person (avoids alarms on loose objects)
                seen_now[tid].add(label)
                if conf > best.get(tid, (0,))[0]:
                    best[tid] = (conf, persons[tid])
            for tid, labels in seen_now.items():
                history.setdefault(tid, deque(maxlen=WINDOW)).append(labels)
                last_seen[tid] = now

            for tid, h in history.items():
                if tid not in seen_now:
                    continue
                counts = {v: sum(v in s for s in h) for v in VIOLATION_CLASSES}
                missing = {v for v, n in counts.items() if n >= START_HITS}
                ev = open_events.get(tid)
                if missing and ev is None:
                    conf, box = best.get(tid, (0.5, persons[tid]))
                    name = event_name(missing)
                    body = {"event_id": str(uuid.uuid4()), "camera_id": a.camera_id, "track_id": tid, "violation": name,
                            "state": "start", "ts": now_iso(), "confidence": round(conf, 2),
                            "bbox": [round(x, 1) for x in box], "snapshot_jpeg_base64": snapshot_b64(frame, box)}
                    api.send("/api/ingest/events", body)
                    open_events[tid] = {"event_id": body["event_id"], "violation": name, "last_hit": now}
                    print(f"[EVENT] start {name} person {tid} ({conf:.2f})")
                elif ev is not None and seen_now[tid]:
                    ev["last_hit"] = now

            for tid in list(open_events):
                ev = open_events[tid]
                if now - ev["last_hit"] >= END_AFTER:
                    api.send("/api/ingest/events", {"event_id": ev["event_id"], "camera_id": a.camera_id, "track_id": tid,
                                                    "violation": ev["violation"], "state": "end", "ts": now_iso()})
                    print(f"[EVENT] end   {ev['violation']} person {tid}")
                    del open_events[tid]
            for tid in [t for t, s in last_seen.items() if now - s > 30 and t not in open_events]:
                history.pop(tid, None); last_seen.pop(tid, None)

            if now >= next_tracks:
                api.send("/api/ingest/tracks", {"camera_id": a.camera_id, "ts": now_iso(), "track_ids": sorted(persons)})
                next_tracks = now + TRACKS_EVERY
                print(f"[STATUS] {frames / (now - t0):.1f} FPS | people in view {len(persons)} | open events {len(open_events)}")

            tm = time.monotonic()
            ai_fps = (0.9 * ai_fps + 0.1 / max(0.001, tm - t_last)) if frames > 1 else 0.0
            t_last = tm
            annotated = r.plot(labels=True, conf=True, line_width=2)
            h = annotated.shape[0]
            cv2.putText(annotated, f"{datetime.now():%Y-%m-%d %H:%M:%S} | AI: {ai_fps:.1f} FPS | People: {len(persons)} | "
                        f"Open alerts: {len(open_events)}", (8, h - 10), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 255, 255), 2)
            if not cam.connected:
                cv2.putText(annotated, "CAMERA RECONNECTING", (8, h - 45), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 0, 255), 2)
            if rec:
                rec.update(annotated)
                raw_rec.update(frame)
                if len(r.boxes) and now >= next_det_save:
                    cv2.imwrite(str(Path(a.record_dir) / "detections" / f"DETECTION_{datetime.now():%Y%m%d_%H%M%S}.jpg"), annotated)
                    next_det_save = now + 5
            if not a.no_show:
                cv2.imshow("SafeSight live", annotated)
                if cv2.waitKey(1) & 0xFF == ord("q"):
                    break
    except KeyboardInterrupt:
        pass
    finally:
        for tid, ev in open_events.items():
            api.send("/api/ingest/events", {"event_id": ev["event_id"], "camera_id": a.camera_id, "track_id": tid,
                                            "violation": ev["violation"], "state": "end", "ts": now_iso()})
        cam.running = False
        api.flush()                             # let queued events (incl. the "end"s above) reach the dashboard
        if rec:
            rec.stop()
            raw_rec.stop()
        cv2.destroyAllWindows()
        print(f"[STOP] {frames} frames processed" + (f", {saved} raw frames saved to {save_dir}" if save_dir else ""))


if __name__ == "__main__":
    main()
