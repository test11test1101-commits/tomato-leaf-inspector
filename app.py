#!/usr/bin/env python3
"""
Web UI Server for Tomato Leaf Inspector

Serves a mobile-friendly Tomato & Leaves UI on your local network so you can
upload or capture tomato leaf photos from your cellphone (CP) or laptop.
"""

from __future__ import annotations

import argparse
import base64
import csv
import email.parser
import email.policy
import json
import mimetypes
import os
import socket
import ssl
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

from analyze_leaf import IMAGE_EXTENSIONS, analyze_image, is_ai_available

BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "web"
UPLOAD_DIR = BASE_DIR / "uploads"
OUTPUT_DIR = BASE_DIR / "output"
CSV_PATH = OUTPUT_DIR / "results.csv"


def get_local_ip() -> str:
    """Detect the laptop's LAN/hotspot IP address for cellphone access."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def parse_multipart(content_type: str, body: bytes) -> tuple[dict[str, str], dict[str, tuple[str, bytes]]]:
    """Parse multipart/form-data using the standard-library email parser."""
    header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8")
    msg = email.parser.BytesParser(policy=email.policy.default).parsebytes(header + body)

    fields: dict[str, str] = {}
    files: dict[str, tuple[str, bytes]] = {}
    if not msg.is_multipart():
        return fields, files

    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if not name:
            continue
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if filename:
            files[name] = (filename, payload)
        else:
            fields[name] = payload.decode("utf-8", errors="replace")
    return fields, files


def _tidb_configured() -> bool:
    return bool(os.environ.get("TIDB_HOST") and os.environ.get("TIDB_USER"))


def _get_tidb_conn():
    import pymysql

    ssl_ctx = ssl.create_default_context()
    return pymysql.connect(
        host=os.environ["TIDB_HOST"],
        port=int(os.environ.get("TIDB_PORT", "4000")),
        user=os.environ["TIDB_USER"],
        password=os.environ.get("TIDB_PASSWORD", ""),
        database=os.environ.get("TIDB_DATABASE", "test"),
        ssl={"ssl": ssl_ctx},
        autocommit=True,
        cursorclass=pymysql.cursors.DictCursor,
    )


def init_tidb_table() -> None:
    if not _tidb_configured():
        return
    with _get_tidb_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS leaf_scans (
                    id BIGINT AUTO_INCREMENT PRIMARY KEY,
                    image VARCHAR(255) NOT NULL,
                    total_leaf_pixels INT NOT NULL,
                    healthy_pixels INT NOT NULL,
                    affected_pixels INT NOT NULL,
                    affected_percentage DECIMAL(6, 2) NOT NULL,
                    severity VARCHAR(32) NOT NULL,
                    output_image VARCHAR(255) NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )


def save_result(row: list[str | int]) -> None:
    if _tidb_configured():
        try:
            init_tidb_table()
            with _get_tidb_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO leaf_scans (
                            image, total_leaf_pixels, healthy_pixels,
                            affected_pixels, affected_percentage, severity, output_image
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                        """,
                        tuple(row),
                    )
            return
        except Exception as exc:
            print(f"TiDB save failed, falling back to CSV: {exc}")

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    write_header = not CSV_PATH.exists() or CSV_PATH.stat().st_size == 0
    with CSV_PATH.open("a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if write_header:
            writer.writerow(
                [
                    "image",
                    "total_leaf_pixels",
                    "healthy_pixels",
                    "affected_pixels",
                    "affected_percentage",
                    "severity",
                    "output_image",
                ]
            )
        writer.writerow(row)


def read_history() -> list[dict[str, str]]:
    if _tidb_configured():
        try:
            init_tidb_table()
            with _get_tidb_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT image, total_leaf_pixels, healthy_pixels,
                               affected_pixels, affected_percentage, severity, output_image
                        FROM leaf_scans
                        ORDER BY id DESC
                        LIMIT 25
                        """
                    )
                    rows = cur.fetchall()
            return [
                {k: str(v) for k, v in r.items()}
                for r in rows
            ]
        except Exception as exc:
            print(f"TiDB read failed, falling back to CSV: {exc}")

    if not CSV_PATH.exists():
        return []
    with CSV_PATH.open("r", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    rows.reverse()
    return rows


class LeafUIHandler(BaseHTTPRequestHandler):
    def send_json(self, status: int, payload: object) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_file(self, file_path: Path) -> None:
        if not file_path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND, "File not found")
            return
        ctype, _ = mimetypes.guess_type(str(file_path))
        data = file_path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", ctype or "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        path = unquote(self.path.split("?", 1)[0])
        if path == "/" or path == "/index.html":
            self.send_file(WEB_DIR / "index.html")
            return

        if path == "/api/history":
            self.send_json(HTTPStatus.OK, read_history())
            return

        if path.startswith("/output/"):
            rel_name = Path(path.removeprefix("/output/")).name
            self.send_file(OUTPUT_DIR / rel_name)
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    def do_POST(self) -> None:
        path = unquote(self.path.split("?", 1)[0])
        if path != "/api/analyze":
            self.send_error(HTTPStatus.NOT_FOUND, "Not found")
            return

        content_type = self.headers.get("Content-Type", "")
        content_length = int(self.headers.get("Content-Length", "0"))
        if content_length <= 0 or "multipart/form-data" not in content_type:
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Expected multipart/form-data image upload."})
            return

        body = self.rfile.read(content_length)
        fields, files = parse_multipart(content_type, body)
        if "image" not in files:
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Missing 'image' file field."})
            return

        orig_name, img_bytes = files["image"]
        ext = Path(orig_name).suffix.lower()
        if ext not in IMAGE_EXTENSIONS:
            ext = ".jpg"

        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        safe_stem = "".join(c if c.isalnum() or c in "-_" else "_" for c in Path(orig_name).stem) or "leaf"
        saved_name = f"{safe_stem}_{int(time.time())}{ext}"
        upload_path = UPLOAD_DIR / saved_name
        upload_path.write_bytes(img_bytes)

        use_grabcut = fields.get("grabcut", "0") == "1"
        use_ai = fields.get("ai", "1") == "1"
        try:
            sensitivity = float(fields.get("sensitivity", "0") or 0.0)
        except ValueError:
            sensitivity = 0.0
        try:
            res = analyze_image(
                upload_path,
                OUTPUT_DIR,
                use_grabcut=use_grabcut,
                use_ai=use_ai,
                sensitivity=sensitivity,
            )
        except Exception as exc:
            self.send_json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
            return

        save_result(
            [
                upload_path.name,
                res.total_leaf_pixels,
                res.healthy_pixels,
                res.affected_pixels,
                f"{res.affected_percentage:.2f}",
                res.severity,
                res.output_image_path.name,
            ]
        )

        out_b64 = base64.b64encode(res.output_image_path.read_bytes()).decode("ascii")
        self.send_json(
            HTTPStatus.OK,
            {
                "image": upload_path.name,
                "total_leaf_pixels": res.total_leaf_pixels,
                "healthy_pixels": res.healthy_pixels,
                "affected_pixels": res.affected_pixels,
                "affected_percentage": round(res.affected_percentage, 2),
                "severity": res.severity,
                "ai_used": bool(use_ai and is_ai_available()),
                "output_url": f"/output/{res.output_image_path.name}",
                "output_data_url": f"data:image/png;base64,{out_b64}",
            },
        )


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True


def main() -> None:
    default_port = int(os.environ.get("PORT", "8000"))
    parser = argparse.ArgumentParser(description="Run the Tomato Leaf Inspector web UI.")
    parser.add_argument("--host", default="0.0.0.0", help="Host to bind (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=default_port, help="Port to listen on (default: $PORT or 8000)")
    args = parser.parse_args()

    local_ip = get_local_ip()
    port = args.port
    server = None
    for offset in range(20):
        try:
            server = ReusableThreadingHTTPServer((args.host, port + offset), LeafUIHandler)
            port = port + offset
            break
        except OSError as exc:
            if exc.errno != 98 or offset == 19:
                raise
    assert server is not None

    print("Tomato Leaf Inspector UI is running!")
    print(f"  Laptop browser : http://localhost:{port}")
    print(f"  Cellphone (WiFi): http://{local_ip}:{port}")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down server.")
        server.server_close()


if __name__ == "__main__":
    main()

