#!/usr/bin/env python3
"""
Tests unitarios y de seguridad para Android Media Server Dashboard
Valida:
- Prevención de Path Traversal en upload, cover y delete.
- Restricción estricta de extensiones (solo vídeos e imágenes).
- Streaming por bloques a disco.
"""

import os
import errno
import sys
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from io import BytesIO
from unittest.mock import patch, MagicMock

# Importar el servidor
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "media_server"))

import dashboard_server


class TestMediaDashboardServer(unittest.TestCase):
    def setUp(self):
        # Crear un directorio temporal aislado para simular MEDIA_ROOT
        self.test_dir = Path(tempfile.mkdtemp(prefix="android_media_test_")).resolve()
        self.media_root = (self.test_dir / "media").resolve()
        self.peliculas_dir = (self.media_root / "peliculas").resolve()
        self.series_dir = (self.media_root / "series").resolve()
        self.dashboard_dir = (self.media_root / "dashboard").resolve()

        self.peliculas_dir.mkdir(parents=True)
        self.series_dir.mkdir(parents=True)
        self.dashboard_dir.mkdir(parents=True)

        # Configurar variables del módulo
        self.orig_media_root = dashboard_server.MEDIA_ROOT
        self.orig_pelis = dashboard_server.PELICULAS_DIR
        self.orig_series = dashboard_server.SERIES_DIR
        self.orig_html = dashboard_server.DASHBOARD_HTML

        dashboard_server.MEDIA_ROOT = self.media_root
        dashboard_server.PELICULAS_DIR = self.peliculas_dir
        dashboard_server.SERIES_DIR = self.series_dir
        dashboard_server.DASHBOARD_HTML = REPO_ROOT / "media_server" / "dashboard" / "index.html"

    def tearDown(self):
        dashboard_server.MEDIA_ROOT = self.orig_media_root
        dashboard_server.PELICULAS_DIR = self.orig_pelis
        dashboard_server.SERIES_DIR = self.orig_series
        dashboard_server.DASHBOARD_HTML = self.orig_html
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def _create_mock_handler(self, method="GET", path="/", body=b"", headers=None):
        handler = dashboard_server.MediaDashboardHandler.__new__(dashboard_server.MediaDashboardHandler)
        handler.command = method
        handler.path = path
        handler.request_version = "HTTP/1.1"
        handler.headers = headers or {}
        handler.rfile = BytesIO(body)
        handler.wfile = BytesIO()
        # BaseHTTPRequestHandler.setup() expone el socket aquí; el endpoint de
        # subida le aplica un settimeout, así que el doble debe tenerlo.
        handler.connection = MagicMock()
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()
        handler.send_error = MagicMock()
        return handler

    def test_storage_api(self):
        handler = self._create_mock_handler("GET", "/api/storage")
        handler.do_GET()
        handler.send_response.assert_called_with(200)
        output = json.loads(handler.wfile.getvalue().decode("utf-8"))
        self.assertIn("total_gb", output)
        self.assertIn("free_gb", output)
        self.assertIn("percent_used", output)

    def test_system_metrics_api(self):
        with patch("subprocess.check_output") as mock_subprocess:
            def side_effect(cmd, **kwargs):
                if cmd == ["termux-battery-status"]:
                    return b'{"percentage": 58, "temperature": 26.0, "status": "DISCHARGING", "plugged": "UNPLUGGED", "health": "GOOD", "voltage": 3951}'
                if cmd == ["uptime"]:
                    return b' 12:00:00 up 16 days, 2:30, 0 users, load average: 0.38, 0.39, 0.38'
                raise FileNotFoundError()
            mock_subprocess.side_effect = side_effect

            handler = self._create_mock_handler("GET", "/api/system")
            handler.do_GET()
            handler.send_response.assert_called_with(200)
            data = json.loads(handler.wfile.getvalue().decode("utf-8"))
            self.assertIn("storage", data)
            self.assertIn("battery", data)
            self.assertIn("ram", data)
            self.assertIn("dlna_online", data)
            self.assertIn("uptime", data)
            self.assertEqual(data["battery"]["percentage"], 58)
            self.assertEqual(data["battery"]["temperature"], 26.0)
            self.assertEqual(data["battery"]["status"], "DISCHARGING")
            self.assertTrue(data["battery"]["available"])

    def test_system_metrics_api_fallback_when_subprocess_fails(self):
        with patch("subprocess.check_output", side_effect=FileNotFoundError("termux-battery-status no encontrado")):
            handler = self._create_mock_handler("GET", "/api/system")
            handler.do_GET()
            handler.send_response.assert_called_with(200)
            data = json.loads(handler.wfile.getvalue().decode("utf-8"))
            self.assertIn("battery", data)
            self.assertFalse(data["battery"]["available"])
            self.assertIn("ram", data)
            self.assertIn("storage", data)
            self.assertEqual(data["uptime"], "Activo")

    def test_cors_options(self):
        handler = self._create_mock_handler("OPTIONS", "/api/media")
        handler.do_OPTIONS()
        handler.send_response.assert_called_with(204)
        calls = [c[0] for c in handler.send_header.call_args_list]
        header_keys = [k for k, _ in calls]
        self.assertIn("Access-Control-Allow-Origin", header_keys)
        self.assertIn("Access-Control-Allow-Methods", header_keys)

    def test_cover_path_traversal_blocked(self):
        # 1. Intento de path traversal saliendo de MEDIA_ROOT
        handler = self._create_mock_handler("GET", "/api/cover?path=../../etc/passwd")
        handler.do_GET()
        handler.send_error.assert_called_with(403, "Acceso denegado.")

        # 2. Intento de leer un script python fuera de peliculas/series
        fake_script = self.media_root / "system_script.py"
        fake_script.write_text("RESTRICTED")
        handler2 = self._create_mock_handler("GET", "/api/cover?path=system_script.py")
        handler2.do_GET()
        handler2.send_error.assert_called_with(403, "Acceso denegado.")

        # 3. Intento de leer un archivo que no es imagen
        fake_video = self.peliculas_dir / "pelicula.mkv"
        fake_video.write_bytes(b"MKV_DATA")
        handler3 = self._create_mock_handler("GET", "/api/cover?path=peliculas/pelicula.mkv")
        handler3.do_GET()
        handler3.send_error.assert_called_with(404, "Carátula no encontrada o formato no permitido.")

    def test_cover_valid_serving(self):
        cover_file = self.peliculas_dir / "pelicula.jpg"
        cover_file.write_bytes(b"\xFF\xD8\xFF\xE0JPEGDATA")
        handler = self._create_mock_handler("GET", "/api/cover?path=peliculas/pelicula.jpg")
        handler.do_GET()
        handler.send_response.assert_called_with(200)
        self.assertEqual(handler.wfile.getvalue(), b"\xFF\xD8\xFF\xE0JPEGDATA")

    def test_upload_path_traversal_and_invalid_extensions(self):
        # 1. Nombre con '..' o caracteres de traversal
        handler = self._create_mock_handler("POST", "/api/upload?name=..&category=peliculas")
        handler.do_POST()
        res = json.loads(handler.wfile.getvalue().decode("utf-8"))
        self.assertIn("error", res)

        # 2. Extensión no permitida (script executable)
        handler2 = self._create_mock_handler("POST", "/api/upload?name=exploit.sh&category=peliculas")
        handler2.do_POST()
        res2 = json.loads(handler2.wfile.getvalue().decode("utf-8"))
        self.assertIn("error", res2)
        self.assertIn("Formato no permitido", res2["error"])

    @patch("subprocess.Popen")
    def test_upload_streaming_success(self, mock_popen):
        video_content = b"0" * (128 * 1024)  # 128 KB
        headers = {"Content-Length": str(len(video_content))}
        handler = self._create_mock_handler(
            "POST",
            "/api/upload?name=Matrix.1999.1080p.mkv&category=peliculas",
            body=video_content,
            headers=headers
        )
        handler.do_POST()
        res = json.loads(handler.wfile.getvalue().decode("utf-8"))
        self.assertEqual(res.get("status"), "ok")
        saved_file = self.peliculas_dir / "Matrix.1999.1080p.mkv"
        self.assertTrue(saved_file.exists())
        self.assertEqual(saved_file.stat().st_size, len(video_content))

    def test_delete_security_and_traversal_blocked(self):
        # 1. Intento de borrar archivo fuera de peliculas o series
        fake_root_file = self.media_root / "config.yaml"
        fake_root_file.write_text("config")
        handler = self._create_mock_handler("DELETE", "/api/media?path=config.yaml")
        handler.do_DELETE()
        res = json.loads(handler.wfile.getvalue().decode("utf-8"))
        self.assertIn("error", res)
        self.assertTrue(fake_root_file.exists())

        # 2. Intento de borrar con traversal ../../
        handler2 = self._create_mock_handler("DELETE", "/api/media?path=../../etc/passwd")
        handler2.do_DELETE()
        res2 = json.loads(handler2.wfile.getvalue().decode("utf-8"))
        self.assertIn("error", res2)

    def test_delete_valid_video_and_cover(self):
        video = self.peliculas_dir / "pelicula.mp4"
        cover = self.peliculas_dir / "pelicula.jpg"
        video.write_bytes(b"VIDEO")
        cover.write_bytes(b"COVER")

        handler = self._create_mock_handler("DELETE", "/api/media?path=peliculas/pelicula.mp4")
        handler.do_DELETE()
        res = json.loads(handler.wfile.getvalue().decode("utf-8"))
        self.assertEqual(res.get("status"), "deleted")
        self.assertFalse(video.exists())
        self.assertFalse(cover.exists())

    def test_upload_without_content_length_is_rejected(self):
        # Sin Content-Length el servidor debe responder, no quedarse esperando
        # bytes que nunca llegan (era la causa del "Iniciando..." eterno).
        handler = self._create_mock_handler("POST", "/api/upload?name=v.mp4&category=peliculas")
        handler.do_POST()
        res = json.loads(handler.wfile.getvalue().decode("utf-8"))
        self.assertIn("error", res)
        handler.send_response.assert_called_with(411)
        self.assertFalse((self.peliculas_dir / "v.mp4").exists())

    def test_upload_rejects_chunked_transfer_encoding(self):
        # HTTP/1.0 no soporta chunked: antes se escribían los bytes de framing
        # crudos dentro del vídeo y la petición se colgaba.
        headers = {"Transfer-Encoding": "chunked", "Content-Length": "10"}
        handler = self._create_mock_handler(
            "POST", "/api/upload?name=v.mp4&category=peliculas", body=b"0\r\n\r\n", headers=headers
        )
        handler.do_POST()
        res = json.loads(handler.wfile.getvalue().decode("utf-8"))
        self.assertIn("error", res)
        handler.send_response.assert_called_with(411)
        self.assertFalse((self.peliculas_dir / "v.mp4").exists())

    def test_upload_empty_body_is_rejected(self):
        # Cuerpo vacío = el navegador no pudo leer el archivo seleccionado.
        headers = {"Content-Length": "0"}
        handler = self._create_mock_handler(
            "POST", "/api/upload?name=vacio.mp4&category=peliculas", body=b"", headers=headers
        )
        handler.do_POST()
        res = json.loads(handler.wfile.getvalue().decode("utf-8"))
        self.assertIn("error", res)
        handler.send_response.assert_called_with(400)
        self.assertFalse((self.peliculas_dir / "vacio.mp4").exists())

    def test_upload_client_disconnect_discards_partial(self):
        # Se anuncia 1 MB pero sólo llegan 10 KB: no debe quedar un vídeo
        # incompleto visible en la biblioteca.
        headers = {"Content-Length": str(1024 * 1024)}
        handler = self._create_mock_handler(
            "POST", "/api/upload?name=parcial.mp4&category=peliculas",
            body=b"X" * (10 * 1024), headers=headers
        )
        handler.do_POST()
        self.assertFalse((self.peliculas_dir / "parcial.mp4").exists())

    @patch("subprocess.Popen")
    def test_uploaded_file_survives_response_error(self, mock_popen):
        # Con el archivo ya completo en disco, un fallo al responder (cliente
        # que cerró la conexión) no debe borrar la subida.
        video = b"V" * (80 * 1024)
        headers = {"Content-Length": str(len(video))}
        handler = self._create_mock_handler(
            "POST", "/api/upload?name=ok.mp4&category=peliculas", body=video, headers=headers
        )
        with patch.object(handler, "_send_json", side_effect=BrokenPipeError("cliente cerró")):
            handler.do_POST()
        guardado = self.peliculas_dir / "ok.mp4"
        self.assertTrue(guardado.exists())
        self.assertEqual(guardado.stat().st_size, len(video))

    def test_rename_endpoint(self):
        video = self.peliculas_dir / "antiguo.mp4"
        cover = self.peliculas_dir / "antiguo.jpg"
        video.write_bytes(b"VIDEO")
        cover.write_bytes(b"COVER")

        body = json.dumps({"path": "peliculas/antiguo.mp4", "new_name": "nuevo_nombre.mp4"}).encode("utf-8")
        headers = {"Content-Length": str(len(body))}
        handler = self._create_mock_handler("POST", "/api/media/rename", body=body, headers=headers)
        handler.do_POST()
        res = json.loads(handler.wfile.getvalue().decode("utf-8"))
        self.assertEqual(res.get("status"), "ok")

        new_video = self.peliculas_dir / "nuevo_nombre.mp4"
        new_cover = self.peliculas_dir / "nuevo_nombre.jpg"
        self.assertTrue(new_video.exists())
        self.assertTrue(new_cover.exists())
        self.assertFalse(video.exists())
        self.assertFalse(cover.exists())

    def test_move_endpoint(self):
        video = self.peliculas_dir / "mover.mp4"
        cover = self.peliculas_dir / "mover.jpg"
        video.write_bytes(b"VIDEO")
        cover.write_bytes(b"COVER")

        body = json.dumps({"path": "peliculas/mover.mp4", "destination": "series"}).encode("utf-8")
        headers = {"Content-Length": str(len(body))}
        handler = self._create_mock_handler("POST", "/api/media/move", body=body, headers=headers)
        handler.do_POST()
        res = json.loads(handler.wfile.getvalue().decode("utf-8"))
        self.assertEqual(res.get("status"), "ok")

        dest_video = self.series_dir / "mover.mp4"
        dest_cover = self.series_dir / "mover.jpg"
        self.assertTrue(dest_video.exists())
        self.assertTrue(dest_cover.exists())
        self.assertFalse(video.exists())
        self.assertFalse(cover.exists())

    def test_copy_endpoint(self):
        video = self.peliculas_dir / "copiar.mp4"
        cover = self.peliculas_dir / "copiar.jpg"
        video.write_bytes(b"VIDEO")
        cover.write_bytes(b"COVER")

        body = json.dumps({"path": "peliculas/copiar.mp4", "destination": "series"}).encode("utf-8")
        headers = {"Content-Length": str(len(body))}
        handler = self._create_mock_handler("POST", "/api/media/copy", body=body, headers=headers)
        handler.do_POST()
        res = json.loads(handler.wfile.getvalue().decode("utf-8"))
        self.assertEqual(res.get("status"), "ok")

        dest_video = self.series_dir / "copiar.mp4"
        dest_cover = self.series_dir / "copiar.jpg"
        self.assertTrue(video.exists())
        self.assertTrue(cover.exists())
        self.assertTrue(dest_video.exists())
        self.assertTrue(dest_cover.exists())

    def test_no_hardlinks_and_disk_full(self):
        source = self.peliculas_dir / "video.mp4"
        target = self.series_dir / "video.mp4"
        source.write_bytes(b"movie")
        with patch("os.link", create=True, side_effect=OSError(errno.EOPNOTSUPP, "unsupported")):
            with patch("shutil.copyfileobj", side_effect=OSError(errno.ENOSPC, "full")):
                with self.assertRaises(OSError):
                    dashboard_server.publish_file(source, target)
            self.assertFalse(target.exists())
            self.assertEqual(source.read_bytes(), b"movie")
            dashboard_server.publish_file(source, target)
            self.assertEqual(target.read_bytes(), b"movie")
            with self.assertRaises(FileExistsError):
                dashboard_server.publish_file(source, target)

    @patch("os.link", new=None, create=True)
    def test_termux_without_link(self):
        source = self.peliculas_dir / "video.part"
        target = self.peliculas_dir / "video.mp4"
        source.write_bytes(b"movie")
        dashboard_server.publish_file(source, target, staged=True)
        self.assertFalse(source.exists())
        source.write_bytes(b"second")
        with self.assertRaises(FileExistsError):
            dashboard_server.publish_file(source, target, staged=True)
        self.assertEqual(target.read_bytes(), b"movie")
        dashboard_server.transfer_video(target, self.series_dir / target.name, copy=True)
        self.assertEqual((self.series_dir / target.name).read_bytes(), b"movie")
        self.assertTrue(target.exists())

    @patch("os.link", new=None, create=True)
    def test_termux_move_does_not_duplicate_video(self):
        source = self.peliculas_dir / "video.mp4"
        target = self.series_dir / source.name
        source.write_bytes(b"movie")
        source.with_suffix(".jpg").write_bytes(b"cover")
        inode = source.stat().st_ino
        with patch("os.replace", side_effect=OSError(errno.ENOSPC, "full")):
            with self.assertRaises(OSError):
                dashboard_server.transfer_video(source, target)
        self.assertFalse(target.exists())
        self.assertFalse(target.with_suffix(".jpg").exists())
        self.assertEqual(source.read_bytes(), b"movie")
        dashboard_server.transfer_video(source, target)
        self.assertEqual(target.stat().st_ino, inode)
        self.assertEqual(target.with_suffix(".jpg").read_bytes(), b"cover")
        self.assertFalse(source.exists())

    def test_existing_upload_survives_disconnect(self):
        target = self.peliculas_dir / "film.mp4"
        target.write_bytes(b"original")
        handler = self._create_mock_handler("POST", "/api/upload?name=film.mp4",
                                            body=b"x", headers={"Content-Length": "32"})
        handler.do_POST()
        handler.send_response.assert_called_with(409)
        self.assertEqual(target.read_bytes(), b"original")
        self.assertFalse(list(self.peliculas_dir.glob("*.part")))

    def test_concurrent_upload_preserves_winner(self):
        target = self.peliculas_dir / "film.mp4"
        handler = self._create_mock_handler("POST", "/api/upload?name=film.mp4",
                                            headers={"Content-Length": "1"})
        def receive(size):
            target.write_bytes(b"winner")
            return b"x"
        handler.rfile = MagicMock()
        handler.rfile.read.side_effect = receive
        handler.do_POST()
        handler.send_response.assert_called_with(409)
        self.assertEqual(target.read_bytes(), b"winner")
        self.assertFalse(list(self.peliculas_dir.glob("*.part")))

    def test_move_and_copy_collisions(self):
        source = self.peliculas_dir / "film.mp4"
        source.write_bytes(b"new")
        for name in ("film.mp4", "film_copia.mp4"):
            (self.series_dir / name).write_bytes(b"original")
        body = json.dumps({"path": "peliculas/film.mp4", "destination": "series"}).encode()
        for operation, status in (("move", 409), ("copy", 200)):
            handler = self._create_mock_handler("POST", "/api/media/" + operation,
                                                body=body, headers={"Content-Length": str(len(body))})
            handler.do_POST()
            handler.send_response.assert_called_with(status)
        self.assertEqual(source.read_bytes(), b"new")
        self.assertEqual((self.series_dir / "film.mp4").read_bytes(), b"original")
        self.assertEqual((self.series_dir / "film_copia.mp4").read_bytes(), b"original")
        self.assertEqual((self.series_dir / "film_copia2.mp4").read_bytes(), b"new")
