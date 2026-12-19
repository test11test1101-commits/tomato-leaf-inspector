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
import hmac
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
STATE_PATH = OUTPUT_DIR / "site_state.json"
LED_STATE_PATH = OUTPUT_DIR / "led_state.json"
_SITE_ACTIVE_OVERRIDE: bool | None = None
_ESP32_LED_OVERRIDE: bool | None = None
_ESP32_FLIP_OVERRIDE: bool | None = None
_ESP32_CAPTURE_OVERRIDE: bool | None = None
_ESP32_PREVIEW_UNTIL: float = 0.0
_LATEST_PREVIEW_JPEG: bytes | None = None
_TIDB_INITIALIZED: bool = False
_ROBOT_CMD: dict[str, object] = {
    "dir": "stop",
    "mode": "stop",
    "speed": 0,
    "seq": 0,
    "expires_at": 0.0,
}


def _default_site_active() -> bool:
    return os.environ.get("MAINTENANCE_MODE", "true").strip().lower() not in {
        "1",
        "true",
        "yes",
        "on",
    }


def _verify_admin(username: str, password: str) -> bool:
    expected_user = os.environ.get("ADMIN_USER", "admin")
    expected_pass = os.environ.get("ADMIN_PASSWORD", "tomato123")
    return hmac.compare_digest(username, expected_user) and hmac.compare_digest(
        password, expected_pass
    )


def get_site_active() -> bool:
    global _SITE_ACTIVE_OVERRIDE
    if _SITE_ACTIVE_OVERRIDE is not None:
        return _SITE_ACTIVE_OVERRIDE

    if _tidb_configured():
        try:
            init_tidb_table()
            with _get_tidb_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT setting_value FROM site_settings WHERE setting_key = 'site_active'"
                    )
                    row = cur.fetchone()
                    if row is not None:
                        _SITE_ACTIVE_OVERRIDE = row["setting_value"] == "1"
                        return _SITE_ACTIVE_OVERRIDE
        except Exception as exc:
            print(f"TiDB site_active read failed: {exc}")

    if STATE_PATH.exists():
        try:
            data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            _SITE_ACTIVE_OVERRIDE = bool(data.get("active", _default_site_active()))
            return _SITE_ACTIVE_OVERRIDE
        except Exception:
            pass

    _SITE_ACTIVE_OVERRIDE = _default_site_active()
    return _SITE_ACTIVE_OVERRIDE


def set_site_active(active: bool) -> None:
    global _SITE_ACTIVE_OVERRIDE
    _SITE_ACTIVE_OVERRIDE = active

    if _tidb_configured():
        try:
            init_tidb_table()
            with _get_tidb_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO site_settings (setting_key, setting_value)
                        VALUES ('site_active', %s)
                        ON DUPLICATE KEY UPDATE setting_value = VALUES(setting_value)
                        """,
                        ("1" if active else "0",),
                    )
        except Exception as exc:
            print(f"TiDB site_active write failed: {exc}")

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps({"active": active}), encoding="utf-8")


def is_maintenance_mode() -> bool:
    return not get_site_active()


def get_esp32_led() -> bool:
    global _ESP32_LED_OVERRIDE
    if _ESP32_LED_OVERRIDE is not None:
        return _ESP32_LED_OVERRIDE

    if _tidb_configured():
        try:
            init_tidb_table()
            with _get_tidb_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT setting_value FROM site_settings WHERE setting_key = 'esp32_led'"
                    )
                    row = cur.fetchone()
                    if row is not None:
                        _ESP32_LED_OVERRIDE = row["setting_value"] == "1"
                        return _ESP32_LED_OVERRIDE
        except Exception as exc:
            print(f"TiDB esp32_led read failed: {exc}")

    if LED_STATE_PATH.exists():
        try:
            _ESP32_LED_OVERRIDE = bool(json.loads(LED_STATE_PATH.read_text(encoding="utf-8")).get("led", False))
            return _ESP32_LED_OVERRIDE
        except Exception:
            pass
    _ESP32_LED_OVERRIDE = False
    return False


def set_esp32_led(led_on: bool) -> None:
    global _ESP32_LED_OVERRIDE
    _ESP32_LED_OVERRIDE = led_on

    if _tidb_configured():
        try:
            init_tidb_table()
            with _get_tidb_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO site_settings (setting_key, setting_value)
                        VALUES ('esp32_led', %s)
                        ON DUPLICATE KEY UPDATE setting_value = VALUES(setting_value)
                        """,
                        ("1" if led_on else "0",),
                    )
        except Exception as exc:
            print(f"TiDB esp32_led write failed: {exc}")

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    LED_STATE_PATH.write_text(json.dumps({"led": led_on}), encoding="utf-8")


def get_esp32_flip() -> bool:
    global _ESP32_FLIP_OVERRIDE
    if _ESP32_FLIP_OVERRIDE is not None:
        return _ESP32_FLIP_OVERRIDE
    if _tidb_configured():
        try:
            init_tidb_table()
            with _get_tidb_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT setting_value FROM site_settings WHERE setting_key = 'esp32_flip'"
                    )
                    row = cur.fetchone()
                    if row is not None:
                        _ESP32_FLIP_OVERRIDE = row["setting_value"] == "1"
                        return _ESP32_FLIP_OVERRIDE
        except Exception as exc:
            print(f"TiDB esp32_flip read failed: {exc}")
    _ESP32_FLIP_OVERRIDE = True
    return True


def set_esp32_flip(flip: bool) -> None:
    global _ESP32_FLIP_OVERRIDE
    _ESP32_FLIP_OVERRIDE = flip
    if _tidb_configured():
        try:
            init_tidb_table()
            with _get_tidb_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO site_settings (setting_key, setting_value)
                        VALUES ('esp32_flip', %s)
                        ON DUPLICATE KEY UPDATE setting_value = VALUES(setting_value)
                        """,
                        ("1" if flip else "0",),
                    )
        except Exception as exc:
            print(f"TiDB esp32_flip write failed: {exc}")


def get_esp32_capture() -> bool:
    global _ESP32_CAPTURE_OVERRIDE
    if _ESP32_CAPTURE_OVERRIDE is not None:
        return _ESP32_CAPTURE_OVERRIDE
    if _tidb_configured():
        try:
            init_tidb_table()
            with _get_tidb_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT setting_value FROM site_settings WHERE setting_key = 'esp32_capture'"
                    )
                    row = cur.fetchone()
                    if row is not None:
                        _ESP32_CAPTURE_OVERRIDE = row["setting_value"] == "1"
                        return _ESP32_CAPTURE_OVERRIDE
        except Exception as exc:
            print(f"TiDB esp32_capture read failed: {exc}")
    _ESP32_CAPTURE_OVERRIDE = False
    return False


def set_esp32_capture(pending: bool) -> None:
    global _ESP32_CAPTURE_OVERRIDE
    _ESP32_CAPTURE_OVERRIDE = pending
    if _tidb_configured():
        try:
            init_tidb_table()
            with _get_tidb_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO site_settings (setting_key, setting_value)
                        VALUES ('esp32_capture', %s)
                        ON DUPLICATE KEY UPDATE setting_value = VALUES(setting_value)
                        """,
                        ("1" if pending else "0",),
                    )
        except Exception as exc:
            print(f"TiDB esp32_capture write failed: {exc}")


def get_esp32_preview() -> bool:
    return time.time() < _ESP32_PREVIEW_UNTIL


def set_esp32_preview(active: bool) -> None:
    global _ESP32_PREVIEW_UNTIL
    _ESP32_PREVIEW_UNTIL = (time.time() + 25.0) if active else 0.0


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
        connect_timeout=5,
        read_timeout=10,
        write_timeout=10,
        autocommit=True,
        cursorclass=pymysql.cursors.DictCursor,
    )


def init_tidb_table() -> None:
    global _TIDB_INITIALIZED
    if _TIDB_INITIALIZED or not _tidb_configured():
        return
    with _get_tidb_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS leaf_scans (
                    id BIGINT AUTO_INCREMENT PRIMARY KEY,
                    image VARCHAR(255) NOT NULL,
                    source VARCHAR(64) NOT NULL DEFAULT 'Upload',
                    total_leaf_pixels INT NOT NULL,
                    healthy_pixels INT NOT NULL,
                    affected_pixels INT NOT NULL,
                    affected_percentage DECIMAL(6, 2) NOT NULL,
                    severity VARCHAR(32) NOT NULL,
                    output_image VARCHAR(255) NOT NULL,
                    original_blob MEDIUMBLOB NULL,
                    processed_blob MEDIUMBLOB NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            for col_sql in (
                "ALTER TABLE leaf_scans ADD COLUMN IF NOT EXISTS source VARCHAR(64) NOT NULL DEFAULT 'Upload'",
                "ALTER TABLE leaf_scans ADD COLUMN IF NOT EXISTS original_blob MEDIUMBLOB NULL",
                "ALTER TABLE leaf_scans ADD COLUMN IF NOT EXISTS processed_blob MEDIUMBLOB NULL",
            ):
                try:
                    cur.execute(col_sql)
                except Exception:
                    pass
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS site_settings (
                    setting_key VARCHAR(64) PRIMARY KEY,
                    setting_value VARCHAR(255) NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
                )
                """
            )
    _TIDB_INITIALIZED = True


def _clean_esp32_frame(frame_bytes: bytes, flip: bool) -> bytes:
    """Remove horizontal OV2640 scanlines/banding and optionally rotate 180 degrees."""
    import cv2
    import numpy as np

    arr = np.frombuffer(frame_bytes, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        return frame_bytes

    if flip:
        img = cv2.rotate(img, cv2.ROTATE_180)

    # Row-wise high-pass de-striping + light bilateral smoothing
    img_f = img.astype(np.float32)
    row_means = img_f.mean(axis=1, keepdims=True)
    smooth_means = cv2.GaussianBlur(row_means, (1, 15), 0)
    destriped = np.clip(img_f - (row_means - smooth_means), 0, 255).astype(np.uint8)
    destriped = cv2.bilateralFilter(destriped, d=5, sigmaColor=20, sigmaSpace=20)

    ok, buf = cv2.imencode(".jpg", destriped, [cv2.IMWRITE_JPEG_QUALITY, 85])
    return buf.tobytes() if ok else frame_bytes


def _encode_for_db(file_path: Path, max_dim: int = 900) -> bytes:
    """Compress image to JPEG bytes (max 900px) for fast TiDB BLOB storage."""
    import cv2

    img = cv2.imread(str(file_path))
    if img is None:
        return file_path.read_bytes()
    h, w = img.shape[:2]
    longest = max(h, w)
    if longest > max_dim:
        scale = max_dim / float(longest)
        img = cv2.resize(
            img,
            (max(1, int(round(w * scale))), max(1, int(round(h * scale)))),
            interpolation=cv2.INTER_AREA,
        )
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 82])
    return buf.tobytes() if ok else file_path.read_bytes()


def save_result(
    record: dict[str, str | int],
    original_blob: bytes | None = None,
    processed_blob: bytes | None = None,
) -> None:
    if _tidb_configured():
        try:
            init_tidb_table()
            with _get_tidb_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO leaf_scans (
                            image, source, total_leaf_pixels, healthy_pixels,
                            affected_pixels, affected_percentage, severity, output_image,
                            original_blob, processed_blob
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            record["image"],
                            record["source"],
                            record["total_leaf_pixels"],
                            record["healthy_pixels"],
                            record["affected_pixels"],
                            record["affected_percentage"],
                            record["severity"],
                            record["output_image"],
                            original_blob,
                            processed_blob,
                        ),
                    )
            return
        except Exception as exc:
            print(f"TiDB save failed, falling back to CSV: {exc}")

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "created_at",
        "source",
        "image",
        "total_leaf_pixels",
        "healthy_pixels",
        "affected_pixels",
        "affected_percentage",
        "severity",
        "output_image",
    ]
    write_header = not CSV_PATH.exists() or CSV_PATH.stat().st_size == 0
    with CSV_PATH.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        if write_header:
            writer.writeheader()
        writer.writerow(record)


def _fetch_blob_from_tidb(blob_col: str, match_col: str, filename: str) -> bytes | None:
    if not _tidb_configured():
        return None
    if blob_col not in {"original_blob", "processed_blob"} or match_col not in {"image", "output_image"}:
        return None
    try:
        with _get_tidb_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {blob_col} AS data FROM leaf_scans WHERE {match_col} = %s ORDER BY id DESC LIMIT 1",
                    (filename,),
                )
                row = cur.fetchone()
                if row and row.get("data"):
                    return bytes(row["data"])
    except Exception as exc:
        print(f"TiDB blob read failed: {exc}")
    return None


def read_history(page: int = 1, per_page: int = 10) -> dict[str, object]:
    page = max(1, page)
    per_page = max(1, min(100, per_page))
    offset = (page - 1) * per_page

    if _tidb_configured():
        try:
            init_tidb_table()
            with _get_tidb_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT COUNT(*) AS cnt FROM leaf_scans")
                    total = int(cur.fetchone()["cnt"])
                    cur.execute(
                        """
                        SELECT id, DATE_FORMAT(created_at, '%%Y-%%m-%%d %%H:%%i:%%s') AS created_at,
                               COALESCE(source, 'Upload') AS source,
                               image, total_leaf_pixels, healthy_pixels,
                               affected_pixels, affected_percentage, severity, output_image
                        FROM leaf_scans
                        ORDER BY id DESC
                        LIMIT %s OFFSET %s
                        """,
                        (per_page, offset),
                    )
                    rows = cur.fetchall()
            items = [
                {
                    **{k: str(v) for k, v in r.items()},
                    "original_url": f"/uploads/{r['image']}",
                    "processed_url": f"/output/{r['output_image']}",
                }
                for r in rows
            ]
            total_pages = max(1, (total + per_page - 1) // per_page)
            return {
                "items": items,
                "page": page,
                "per_page": per_page,
                "total": total,
                "total_pages": total_pages,
            }
        except Exception as exc:
            print(f"TiDB read failed, falling back to CSV: {exc}")

    if not CSV_PATH.exists():
        return {"items": [], "page": 1, "per_page": per_page, "total": 0, "total_pages": 1}

    with CSV_PATH.open("r", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    total = len(rows)
    total_pages = max(1, (total + per_page - 1) // per_page)
    # Assign 1-based sequential IDs before reversing
    numbered = []
    for idx, r in enumerate(rows, start=1):
        numbered.append(
            {
                "id": str(idx),
                "created_at": r.get("created_at") or "-",
                "source": r.get("source") or "Upload",
                "image": r.get("image", ""),
                "total_leaf_pixels": r.get("total_leaf_pixels", "0"),
                "healthy_pixels": r.get("healthy_pixels", "0"),
                "affected_pixels": r.get("affected_pixels", "0"),
                "affected_percentage": r.get("affected_percentage", "0"),
                "severity": r.get("severity", "Healthy"),
                "output_image": r.get("output_image", ""),
                "original_url": f"/uploads/{r.get('image', '')}",
                "processed_url": f"/output/{r.get('output_image', '')}",
            }
        )
    numbered.reverse()
    items = numbered[offset : offset + per_page]
    return {
        "items": items,
        "page": page,
        "per_page": per_page,
        "total": total,
        "total_pages": total_pages,
    }


class LeafUIHandler(BaseHTTPRequestHandler):
    def send_json(self, status: int, payload: object) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_bytes(self, data: bytes, content_type: str) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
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

    def send_maintenance(self) -> None:
        maint_file = WEB_DIR / "maintenance.html"
        data = maint_file.read_bytes()
        self.send_response(HTTPStatus.SERVICE_UNAVAILABLE)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Retry-After", "3600")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        raw_path, _, query_str = self.path.partition("?")
        path = unquote(raw_path)

        if is_maintenance_mode():
            if path.startswith("/api/"):
                self.send_json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"error": "Site is currently under maintenance."},
                )
            else:
                self.send_maintenance()
            return

        if path == "/" or path == "/index.html":
            self.send_file(WEB_DIR / "index.html")
            return

        if path == "/api/history":
            from urllib.parse import parse_qs

            qs = parse_qs(query_str)
            try:
                page = int(qs.get("page", ["1"])[0])
            except ValueError:
                page = 1
            try:
                per_page = int(qs.get("per_page", ["10"])[0])
            except ValueError:
                per_page = 10
            self.send_json(HTTPStatus.OK, read_history(page=page, per_page=per_page))
            return

        if path == "/api/latest":
            hist = read_history(page=1, per_page=1)
            latest = hist["items"][0] if hist["items"] else None
            self.send_json(HTTPStatus.OK, {"latest": latest})
            return

        if path == "/api/esp32-led":
            self.send_json(
                HTTPStatus.OK,
                {
                    "led": get_esp32_led(),
                    "flip": get_esp32_flip(),
                    "capture": get_esp32_capture(),
                    "preview": get_esp32_preview(),
                },
            )
            return

        if path == "/api/esp32-preview":
            if _LATEST_PREVIEW_JPEG is None:
                self.send_error(HTTPStatus.NOT_FOUND, "No live preview frame yet.")
                return
            self.send_bytes(_LATEST_PREVIEW_JPEG, "image/jpeg")
            return

        if path == "/api/robot-cmd":
            now = time.time()
            if now > float(_ROBOT_CMD.get("expires_at", 0.0)):
                self.send_json(
                    HTTPStatus.OK,
                    {"dir": "stop", "mode": "stop", "speed": 0, "seq": _ROBOT_CMD["seq"]},
                )
            else:
                self.send_json(
                    HTTPStatus.OK,
                    {
                        "dir": _ROBOT_CMD["dir"],
                        "mode": _ROBOT_CMD["mode"],
                        "speed": _ROBOT_CMD["speed"],
                        "seq": _ROBOT_CMD["seq"],
                    },
                )
            return

        if path.startswith("/output/"):
            rel_name = Path(path.removeprefix("/output/")).name
            local_file = OUTPUT_DIR / rel_name
            if local_file.is_file():
                self.send_file(local_file)
                return
            blob = _fetch_blob_from_tidb("processed_blob", "output_image", rel_name)
            if blob:
                self.send_bytes(blob, "image/jpeg")
                return
            self.send_error(HTTPStatus.NOT_FOUND, "Image not found (expired before DB storage).")
            return

        if path.startswith("/uploads/"):
            rel_name = Path(path.removeprefix("/uploads/")).name
            local_file = UPLOAD_DIR / rel_name
            if local_file.is_file():
                self.send_file(local_file)
                return
            blob = _fetch_blob_from_tidb("original_blob", "image", rel_name)
            if blob:
                self.send_bytes(blob, "image/jpeg")
                return
            self.send_error(HTTPStatus.NOT_FOUND, "Image not found (expired before DB storage).")
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    def do_POST(self) -> None:
        path = unquote(self.path.split("?", 1)[0])
        if path == "/api/site-status":
            content_length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON body."})
                return

            username = str(payload.get("username", ""))
            password = str(payload.get("password", ""))
            action = str(payload.get("action", "")).strip().lower()
            if action not in {"activate", "inactivate"}:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid action."})
                return

            if not _verify_admin(username, password):
                self.send_json(HTTPStatus.UNAUTHORIZED, {"error": "Invalid username or password."})
                return

            new_active = action == "activate"
            set_site_active(new_active)
            self.send_json(HTTPStatus.OK, {"active": new_active})
            return

        if is_maintenance_mode():
            self.send_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"error": "Site is currently under maintenance."},
            )
            return

        if path == "/api/esp32-led":
            content_length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON body."})
                return
            if "led" in payload:
                set_esp32_led(bool(payload["led"]))
            if "flip" in payload:
                set_esp32_flip(bool(payload["flip"]))
            if "preview" in payload:
                set_esp32_preview(bool(payload["preview"]))
            self.send_json(
                HTTPStatus.OK,
                {
                    "led": get_esp32_led(),
                    "flip": get_esp32_flip(),
                    "preview": get_esp32_preview(),
                },
            )
            return

        if path == "/api/esp32-preview":
            global _LATEST_PREVIEW_JPEG
            content_length = int(self.headers.get("Content-Length", "0"))
            if content_length <= 0:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Empty preview frame."})
                return
            frame_bytes = self.rfile.read(content_length)
            _LATEST_PREVIEW_JPEG = _clean_esp32_frame(frame_bytes, flip=get_esp32_flip())
            self.send_json(HTTPStatus.OK, {"ok": True})
            return

        if path == "/api/robot-cmd":
            content_length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON body."})
                return
            direction = str(payload.get("dir", "stop")).strip().lower()
            mode = str(payload.get("mode", "step")).strip().lower()
            if direction not in {"forward", "backward", "stop"}:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid direction."})
                return
            if mode not in {"step", "hold", "stop"}:
                mode = "step"
            if direction == "stop" or mode == "stop":
                speed = 0
                ttl = 0.0
                direction = "stop"
                mode = "stop"
            elif mode == "hold":
                speed = int(payload.get("speed", 255))
                ttl = 1.2
            else:
                speed = int(payload.get("speed", 150))
                ttl = 0.45

            _ROBOT_CMD["dir"] = direction
            _ROBOT_CMD["mode"] = mode
            _ROBOT_CMD["speed"] = max(0, min(255, speed))
            _ROBOT_CMD["seq"] = int(_ROBOT_CMD["seq"]) + 1
            _ROBOT_CMD["expires_at"] = time.time() + ttl
            self.send_json(
                HTTPStatus.OK,
                {
                    "dir": _ROBOT_CMD["dir"],
                    "mode": _ROBOT_CMD["mode"],
                    "speed": _ROBOT_CMD["speed"],
                    "seq": _ROBOT_CMD["seq"],
                },
            )
            return

        if path == "/api/esp32-capture":
            content_length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:
                payload = {}
            use_ai = bool(payload.get("ai", True))
            use_grabcut = bool(payload.get("grabcut", False))
            focus_center = bool(payload.get("focus_center", True))
            try:
                sensitivity = float(payload.get("sensitivity", 0.0) or 0.0)
            except (TypeError, ValueError):
                sensitivity = 0.0

            if _LATEST_PREVIEW_JPEG is not None:
                UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
                saved_name = f"esp32cam_{int(time.time())}.jpg"
                upload_path = UPLOAD_DIR / saved_name
                upload_path.write_bytes(_LATEST_PREVIEW_JPEG)
                try:
                    res = analyze_image(
                        upload_path,
                        OUTPUT_DIR,
                        use_grabcut=use_grabcut,
                        use_ai=use_ai,
                        sensitivity=sensitivity,
                        focus_center=focus_center,
                    )
                except Exception as exc:
                    self.send_json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
                    return

                orig_blob = _encode_for_db(upload_path) if _tidb_configured() else None
                proc_blob = _encode_for_db(res.output_image_path) if _tidb_configured() else None
                save_result(
                    {
                        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "source": "ESP32-CAM",
                        "image": upload_path.name,
                        "total_leaf_pixels": res.total_leaf_pixels,
                        "healthy_pixels": res.healthy_pixels,
                        "affected_pixels": res.affected_pixels,
                        "affected_percentage": f"{res.affected_percentage:.2f}",
                        "severity": res.severity,
                        "output_image": res.output_image_path.name,
                    },
                    original_blob=orig_blob,
                    processed_blob=proc_blob,
                )
                orig_b64 = base64.b64encode(upload_path.read_bytes()).decode("ascii")
                proc_b64 = base64.b64encode(res.output_image_path.read_bytes()).decode("ascii")
                self.send_json(
                    HTTPStatus.OK,
                    {
                        "captured": True,
                        "image": upload_path.name,
                        "source": "ESP32-CAM",
                        "total_leaf_pixels": res.total_leaf_pixels,
                        "healthy_pixels": res.healthy_pixels,
                        "affected_pixels": res.affected_pixels,
                        "affected_percentage": round(res.affected_percentage, 2),
                        "severity": res.severity,
                        "original_data_url": f"data:image/jpeg;base64,{orig_b64}",
                        "output_data_url": f"data:image/png;base64,{proc_b64}",
                    },
                )
                return

            set_esp32_capture(True)
            self.send_json(HTTPStatus.OK, {"capture": True})
            return

        if path == "/api/esp32-upload":
            content_type = self.headers.get("Content-Type", "")
            content_length = int(self.headers.get("Content-Length", "0"))
            if content_length <= 0:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Empty image payload."})
                return

            body = self.rfile.read(content_length)
            if "multipart/form-data" in content_type:
                _, files = parse_multipart(content_type, body)
                if "image" not in files:
                    self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Missing 'image' field."})
                    return
                _, img_bytes = files["image"]
            else:
                img_bytes = body

            UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
            saved_name = f"esp32cam_{int(time.time())}.jpg"
            upload_path = UPLOAD_DIR / saved_name
            upload_path.write_bytes(_clean_esp32_frame(img_bytes, flip=get_esp32_flip()))

            try:
                res = analyze_image(
                    upload_path,
                    OUTPUT_DIR,
                    use_grabcut=False,
                    use_ai=False,
                    focus_center=True,
                )
            except Exception as exc:
                self.send_json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
                return

            orig_blob = _encode_for_db(upload_path) if _tidb_configured() else None
            proc_blob = _encode_for_db(res.output_image_path) if _tidb_configured() else None
            set_esp32_capture(False)
            save_result(
                {
                    "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "source": "ESP32-CAM",
                    "image": upload_path.name,
                    "total_leaf_pixels": res.total_leaf_pixels,
                    "healthy_pixels": res.healthy_pixels,
                    "affected_pixels": res.affected_pixels,
                    "affected_percentage": f"{res.affected_percentage:.2f}",
                    "severity": res.severity,
                    "output_image": res.output_image_path.name,
                },
                original_blob=orig_blob,
                processed_blob=proc_blob,
            )
            self.send_json(
                HTTPStatus.OK,
                {
                    "image": upload_path.name,
                    "source": "ESP32-CAM",
                    "total_leaf_pixels": res.total_leaf_pixels,
                    "affected_pixels": res.affected_pixels,
                    "affected_percentage": round(res.affected_percentage, 2),
                    "severity": res.severity,
                    "led": get_esp32_led(),
                },
            )
            return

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
        focus_center = fields.get("focus_center", "0") == "1"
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
                focus_center=focus_center,
            )
        except Exception as exc:
            self.send_json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
            return

        source = fields.get("source", "Upload").strip() or "Upload"
        orig_blob = _encode_for_db(upload_path) if _tidb_configured() else None
        proc_blob = _encode_for_db(res.output_image_path) if _tidb_configured() else None
        save_result(
            {
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "source": source,
                "image": upload_path.name,
                "total_leaf_pixels": res.total_leaf_pixels,
                "healthy_pixels": res.healthy_pixels,
                "affected_pixels": res.affected_pixels,
                "affected_percentage": f"{res.affected_percentage:.2f}",
                "severity": res.severity,
                "output_image": res.output_image_path.name,
            },
            original_blob=orig_blob,
            processed_blob=proc_blob,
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

