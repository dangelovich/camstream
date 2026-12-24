#!/usr/bin/env python3
"""
Low-latency MJPEG streaming server for Raspberry Pi Camera v3
Accessible at: http://127.0.0.1:8080/webcam/

Lag reduction strategies:
  - Hardware MJPEG encoder (MJPEGEncoder uses V4L2/BCM2835 by default)
  - Dropped-frame policy: slow clients are skipped, never block the encoder
  - TCP_NODELAY to flush packets immediately
  - Tunable resolution & framerate via constants below
"""

import io
import logging
import socket
import socketserver
import threading
from http import server
from picamera2 import Picamera2
from picamera2.encoders import MJPEGEncoder, Quality
from picamera2.outputs import FileOutput
from urllib.parse import urlparse, parse_qs

# --- Tune these to trade resolution/quality for latency ---
STREAM_WIDTH   = 1280
STREAM_HEIGHT  = 720
STREAM_FPS     = 30
STREAM_QUALITY = Quality.MEDIUM   # VERY_LOW / LOW / MEDIUM / HIGH / VERY_HIGH
# ----------------------------------------------------------

# Autofocus settings
AUTOFOCUS_MODE = 2   # 0=Off, 1=Auto, 2=Continuous
    
HOST = "127.0.0.1"
PORT = 8080

PAGE = """\
<html>
<head>
    <title>Pi Camera Stream</title>
    <style>
        body { margin: 0; background: #000; display: flex; justify-content: center; align-items: center; height: 100vh; }
        img { max-width: 100%; max-height: 100vh; }
    </style>
</head>
<body>
    <img src="stream.mjpg" />
</body>
</html>
"""

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


class StreamingOutput(io.BufferedIOBase):
    """
    Receives encoded frames from picamera2 and notifies waiting clients.
    Uses a simple "latest frame wins" model — a slow client will skip frames
    rather than causing the encoder to block.
    """
    def __init__(self):
        self.frame = None
        self.condition = threading.Condition()

    def write(self, buf):
        with self.condition:
            self.frame = buf
            self.condition.notify_all()


class StreamingHandler(server.BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        # Flush each JPEG immediately rather than waiting for Nagle buffering
        self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path == "/webcam/stream.mjpg" and query.get("action") == ["snapshot"]:
            with output.condition:
                output.condition.wait()
                frame = output.frame
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", len(frame))
            self.end_headers()
            self.wfile.write(frame)

        if path in ("/webcam", "/webcam/"):
            content = PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", len(content))
            self.end_headers()
            self.wfile.write(content)

        elif path == "/webcam/stream.mjpg":
            self.send_response(200)
            self.send_header("Age", 0)
            self.send_header("Cache-Control", "no-cache, private")
            self.send_header("Pragma", "no-cache")
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=FRAME")
            self.end_headers()
            try:
                while True:
                    with output.condition:
                        output.condition.wait()
                        frame = output.frame
                    # If the client can't keep up, the write will throw and
                    # disconnect it cleanly without stalling the encoder.
                    self.wfile.write(b"--FRAME\r\n")
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", len(frame))
                    self.end_headers()
                    self.wfile.write(frame)
                    self.wfile.write(b"\r\n")
            except (BrokenPipeError, ConnectionResetError):
                logging.info("Client disconnected cleanly: %s", self.client_address)
            except Exception as e:
                logging.warning("Client %s dropped: %s", self.client_address, e)
        elif path == "/webcam/snapshot.jpg":
            with output.condition:
                output.condition.wait()
                frame = output.frame

                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", len(frame))
                self.end_headers()
                self.wfile.write(frame)
        else:
            self.send_error(404)
            self.end_headers()

    def log_message(self, format, *args):
        pass  # silence per-request access log; remove to re-enable


class StreamingServer(socketserver.ThreadingMixIn, server.HTTPServer):
    allow_reuse_address = True
    daemon_threads = True


# --- Camera initialisation ---
picam2 = Picamera2()

video_config = picam2.create_video_configuration(
    main={"size": (STREAM_WIDTH, STREAM_HEIGHT)},
    controls={"FrameRate": STREAM_FPS, "AfMode": AUTOFOCUS_MODE},
    buffer_count=4,   # small ring buffer keeps latency low
)
picam2.configure(video_config)

output = StreamingOutput()
encoder = MJPEGEncoder()

picam2.start_recording(encoder, FileOutput(output), quality=STREAM_QUALITY)

try:
    address = (HOST, PORT)
    httpd = StreamingServer(address, StreamingHandler)
    logging.info("Streaming at http://%s:%d/webcam/", HOST, PORT)
    logging.info("MJPEG feed  at http://%s:%d/webcam/stream.mjpg", HOST, PORT)
    logging.info(
        "Resolution: %dx%d @ %dfps, quality: %s",
        STREAM_WIDTH, STREAM_HEIGHT, STREAM_FPS, STREAM_QUALITY.name
    )
    httpd.serve_forever()
finally:
    picam2.stop_recording()

