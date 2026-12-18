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
import subprocess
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

        # Segunda raíz (microSD) para probar la biblioteca con dos almacenamientos.
        self.external_media_root = (self.test_dir / "external_media").resolve()
        self.external_peliculas_dir = self.external_media_root / "peliculas"
        self.external_series_dir = self.external_media_root / "series"
        self.external_peliculas_dir.mkdir(parents=True)
        self.external_series_dir.mkdir(parents=True)

        # Configurar variables del módulo
        self.orig_media_root = dashboard_server.MEDIA_ROOT
        self.orig_html = dashboard_server.DASHBOARD_HTML

        dashboard_server.MEDIA_ROOT = self.media_root
        dashboard_server.DASHBOARD_HTML = REPO_ROOT / "media_server" / "dashboard" / "index.html"

        self.external_root_patch = patch.object(
            dashboard_server, "get_external_media_root",
            return_value=self.external_media_root,
        )
        self.external_root_patch.start()

    def tearDown(self):
        self.external_root_patch.stop()
        dashboard_server.MEDIA_ROOT = self.orig_media_root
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

    def test_storage_api_lists_internal_and_external(self):
        handler = self._create_mock_handler("GET", "/api/storage")
        handler.do_GET()
        handler.send_response.assert_called_with(200)
        output = json.loads(handler.wfile.getvalue().decode("utf-8"))
        storages = {entry["id"]: entry for entry in output["storages"]}
        self.assertEqual(set(storages), {"internal", "external"})
        self.assertEqual(storages["external"]["label"], "MicroSD")
        for entry in storages.values():
            self.assertIn("total_gb", entry)
            self.assertIn("free_gb", entry)
            self.assertIn("percent_used", entry)

    def test_media_list_tags_items_from_both_storages(self):
        (self.peliculas_dir / "interna.mp4").write_bytes(b"INTERNA")
        (self.external_peliculas_dir / "en_sd.mp4").write_bytes(b"SD")

        handler = self._create_mock_handler("GET", "/api/media")
        handler.do_GET()
        items = {item["filename"]: item for item in json.loads(handler.wfile.getvalue().decode("utf-8"))}

        self.assertEqual(items["interna.mp4"]["storage"], "internal")
        self.assertEqual(items["interna.mp4"]["rel_path"], "peliculas/interna.mp4")
        self.assertEqual(items["en_sd.mp4"]["storage"], "external")
        self.assertEqual(items["en_sd.mp4"]["rel_path"], "peliculas/en_sd.mp4")

    def test_stream_and_cover_work_from_external_storage(self):
        video = self.external_peliculas_dir / "sd_video.mp4"
        cover = self.external_peliculas_dir / "sd_video.jpg"
        video.write_bytes(b"SDVIDEO")
        cover.write_bytes(b"\xff\xd8\xff\xe0SDCOVER")

        stream_handler = self._create_mock_handler(
            "GET", "/api/stream?path=peliculas/sd_video.mp4&storage=external"
        )
        stream_handler.do_GET()
        stream_handler.send_response.assert_called_with(200)
        self.assertEqual(stream_handler.wfile.getvalue(), b"SDVIDEO")

        cover_handler = self._create_mock_handler(
            "GET", "/api/cover?path=peliculas/sd_video.jpg&storage=external"
        )
        cover_handler.do_GET()
        cover_handler.send_response.assert_called_with(200)
        self.assertEqual(cover_handler.wfile.getvalue(), b"\xff\xd8\xff\xe0SDCOVER")

    def test_path_traversal_cannot_cross_storage_roots(self):
        (self.peliculas_dir / "interna.mp4").write_bytes(b"INTERNA")
        (self.external_peliculas_dir / "en_sd.mp4").write_bytes(b"SD")

        # Desde la raíz interna, intentar salir a la SD.
        handler = self._create_mock_handler(
            "GET", "/api/stream?path=../external_media/peliculas/en_sd.mp4&storage=internal"
        )
        handler.do_GET()
        handler.send_error.assert_called_with(403, "Acceso denegado.")

        # Y desde la SD, intentar salir a la raíz interna.
        handler2 = self._create_mock_handler(
            "GET", "/api/cover?path=../media/peliculas/interna.mp4&storage=external"
        )
        handler2.do_GET()
        handler2.send_error.assert_called_with(403, "Acceso denegado.")

    @patch("subprocess.Popen")
    def test_upload_can_target_external_storage(self, mock_popen):
        video_content = b"S" * (96 * 1024)
        headers = {"Content-Length": str(len(video_content))}
        handler = self._create_mock_handler(
            "POST",
            "/api/upload?name=SD.mp4&category=series&storage=external",
            body=video_content,
            headers=headers,
        )
        handler.do_POST()
        res = json.loads(handler.wfile.getvalue().decode("utf-8"))
        self.assertEqual(res.get("status"), "ok")
        self.assertEqual(res.get("storage"), "external")
        saved_file = self.external_series_dir / "SD.mp4"
        self.assertEqual(saved_file.read_bytes(), video_content)
        self.assertFalse((self.series_dir / "SD.mp4").exists())

    def test_rename_and_delete_external_storage(self):
        video = self.external_peliculas_dir / "viejo.mp4"
        cover = self.external_peliculas_dir / "viejo.jpg"
        video.write_bytes(b"VIDEO")
        cover.write_bytes(b"COVER")

        body = json.dumps({
            "path": "peliculas/viejo.mp4", "new_name": "nuevo.mp4", "storage": "external"
        }).encode("utf-8")
        handler = self._create_mock_handler(
            "POST", "/api/media/rename", body=body,
            headers={"Content-Length": str(len(body))},
        )
        handler.do_POST()
        res = json.loads(handler.wfile.getvalue().decode("utf-8"))
        self.assertEqual(res.get("status"), "ok")
        self.assertTrue((self.external_peliculas_dir / "nuevo.mp4").exists())
        self.assertTrue((self.external_peliculas_dir / "nuevo.jpg").exists())

        delete_handler = self._create_mock_handler(
            "DELETE", "/api/media?path=peliculas/nuevo.mp4&storage=external"
        )
        delete_handler.do_DELETE()
        delete_res = json.loads(delete_handler.wfile.getvalue().decode("utf-8"))
        self.assertEqual(delete_res.get("status"), "deleted")
        self.assertFalse((self.external_peliculas_dir / "nuevo.mp4").exists())
        self.assertFalse((self.external_peliculas_dir / "nuevo.jpg").exists())

    def test_move_and_copy_use_the_item_storage(self):
        video = self.external_peliculas_dir / "mover.mp4"
        video.write_bytes(b"VIDEO")

        body = json.dumps({
            "path": "peliculas/mover.mp4", "destination": "series", "storage": "external"
        }).encode("utf-8")
        move_handler = self._create_mock_handler(
            "POST", "/api/media/move", body=body,
            headers={"Content-Length": str(len(body))},
        )
        move_handler.do_POST()
        move_res = json.loads(move_handler.wfile.getvalue().decode("utf-8"))
        self.assertEqual(move_res.get("status"), "ok")
        self.assertTrue((self.external_series_dir / "mover.mp4").exists())
        self.assertFalse((self.series_dir / "mover.mp4").exists())

        copy_body = json.dumps({
            "path": "series/mover.mp4", "destination": "peliculas", "storage": "external"
        }).encode("utf-8")
        copy_handler = self._create_mock_handler(
            "POST", "/api/media/copy", body=copy_body,
            headers={"Content-Length": str(len(copy_body))},
        )
        copy_handler.do_POST()
        copy_res = json.loads(copy_handler.wfile.getvalue().decode("utf-8"))
        self.assertEqual(copy_res.get("status"), "ok")
        self.assertTrue((self.external_peliculas_dir / "mover.mp4").exists())
        self.assertFalse((self.peliculas_dir / "mover.mp4").exists())

    def test_move_on_sd_survives_os_link_eperm_without_copying(self):
        # En la SD FUSE de Android os.link existe pero da EPERM. Un mover debe
        # reservar el nombre y hacer os.replace, no copiar el vídeo completo.
        video = self.external_peliculas_dir / "mover_eperm.mp4"
        target = self.external_series_dir / "mover_eperm.mp4"
        video.write_bytes(b"VIDEO")
        with patch.object(
            dashboard_server.os, "link",
            side_effect=PermissionError(errno.EPERM, "Operation not permitted"),
        ), patch("shutil.copyfileobj", side_effect=AssertionError("no debe copiar el vídeo")):
            dashboard_server.transfer_video(video, target)
        self.assertEqual(target.read_bytes(), b"VIDEO")
        self.assertFalse(video.exists())

    def test_sd_inserted_after_start_becomes_available(self):
        # Arrancar sin SD y meterla después: el sondeo de métricas debe crear
        # media/peliculas|series y empezar a anunciarla sin reiniciar el server.
        shutil.rmtree(self.external_media_root)
        self.assertFalse(self.external_media_root.exists())
        storages = {entry["id"] for entry in dashboard_server.get_storage_metrics_list()}
        self.assertIn("external", storages)
        self.assertTrue(self.external_peliculas_dir.is_dir())
        self.assertTrue(self.external_series_dir.is_dir())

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
            self.assertIn("external", {s["id"] for s in data["storages"]})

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


class TestSetupMediaServer(unittest.TestCase):
    def test_setup_adds_sd_media_dirs_with_physical_path(self):
        script = (REPO_ROOT / "media_server" / "setup_media_server.sh").read_text(encoding="utf-8")
        inicio = script.index("# 4b.")
        fin = script.index("# 5. Copiar script")
        bloque = script[inicio:fin]
        with tempfile.TemporaryDirectory(prefix="poco_setup_sd_") as tmp:
            root = Path(tmp).resolve()
            volume = root / "AB12-CD34"
            app_files = volume / "Android" / "data" / "com.termux" / "files"
            app_files.mkdir(parents=True)
            home = root / "home"
            storage = home / "storage"
            storage.mkdir(parents=True)
            (storage / "external-1").symlink_to(app_files, target_is_directory=True)
            config_dir = root / "config"
            config_dir.mkdir()
            config = config_dir / "minidlna.conf"
            config.write_text("# base\n", encoding="utf-8")

            env = os.environ.copy()
            env["HOME"] = str(home)
            env["CONFIG_DIR"] = str(config_dir)
            result = subprocess.run(
                ["/bin/bash", "-c", "set -euo pipefail\n" + bloque],
                env=env, capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            contenido = config.read_text(encoding="utf-8")
            self.assertIn(f"media_dir=V,{volume}/media/peliculas", contenido)
            self.assertIn(f"media_dir=V,{volume}/media/series", contenido)
            self.assertTrue((volume / "media" / "peliculas").is_dir())
            self.assertTrue((volume / "media" / "series").is_dir())


class TestExternalStorageDiscovery(unittest.TestCase):
    def test_detects_volume_from_termux_external_symlink(self):
        with tempfile.TemporaryDirectory(prefix="poco_sd_discovery_") as tmp:
            root = Path(tmp).resolve()
            volume = root / "AB12-CD34"
            app_files = volume / "Android" / "data" / "com.termux" / "files"
            app_files.mkdir(parents=True)
            home = root / "home"
            (home / "storage").mkdir(parents=True)
            (home / "storage" / "external-1").symlink_to(app_files, target_is_directory=True)

            with patch.object(dashboard_server, "HOME_DIR", home):
                self.assertEqual(dashboard_server.get_external_media_root(), volume / "media")

    def test_ignores_internal_emulated_storage(self):
        with tempfile.TemporaryDirectory(prefix="poco_sd_discovery_") as tmp:
            root = Path(tmp).resolve()
            internal = root / "emulated" / "0" / "Android" / "data" / "com.termux" / "files"
            internal.mkdir(parents=True)
            home = root / "home"
            (home / "storage").mkdir(parents=True)
            (home / "storage" / "external-0").symlink_to(internal, target_is_directory=True)

            with patch.object(dashboard_server, "HOME_DIR", home):
                self.assertIsNone(dashboard_server.get_external_media_root())

    def test_returns_none_when_there_are_no_links(self):
        with tempfile.TemporaryDirectory(prefix="poco_sd_discovery_") as tmp:
            with patch.object(dashboard_server, "HOME_DIR", Path(tmp).resolve()):
                self.assertIsNone(dashboard_server.get_external_media_root())


class TestDualStorageFrontend(unittest.TestCase):
    def setUp(self):
        self.html = (REPO_ROOT / "media_server" / "dashboard" / "index.html").read_text(encoding="utf-8")

    def test_storage_controls_and_i18n(self):
        self.assertIn('id="btn-storage-internal"', self.html)
        self.assertIn('id="btn-storage-external"', self.html)
        self.assertIn('data-i18n="uploadStorageLabel"', self.html)
        self.assertIn('data-i18n-aria="uploadStorageAria"', self.html)
        self.assertEqual(self.html.count('storageCardWithSd:'), 2)
        self.assertEqual(self.html.count('hwStorageWithSd:'), 2)
        self.assertIn('function setUploadStorage(', self.html)
        self.assertIn("let activeUploadStorage = 'internal';", self.html)

    def test_storage_is_propagated_to_requests(self):
        self.assertIn("storage: storage", self.html)
        self.assertIn("&storage=${encodeURIComponent(item.storage || 'internal')}", self.html)
        self.assertIn('storage=${encodeURIComponent(storageId)}', self.html)
        self.assertIn('uploadManager.addFiles(compatible, activeUploadCategory, activeUploadStorage);', self.html)
        self.assertIn("&storage=${encodeURIComponent(activeUploadStorage)}", self.html)


class TestStartServicesScript(unittest.TestCase):
    def _run_script(self, hermes_present):
        with tempfile.TemporaryDirectory(prefix="start_services_test_") as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            log = root / "calls.log"

            def stub(name, body):
                path = bin_dir / name
                path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
                path.chmod(0o755)

            stub("termux-wake-lock", f'echo wake >> "{log}"')
            stub("sshd", f'echo sshd >> "{log}"')
            stub("pgrep", "exit 1")
            # En un arranque limpio pm2 describe sale con código 1 y stdout vacío.
            stub("pm2", f'echo "$*" >> "{log}"\n'
                        f'if [ "$1" = describe ] && [ {1 if hermes_present else 0} = 0 ]; then exit 1; fi\n'
                        'exit 0')
            home = root / "home"
            (home / ".termux" / "boot").mkdir(parents=True)
            env = os.environ.copy()
            env["HOME"] = str(home)
            env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
            result = subprocess.run(
                ["/bin/bash", str(REPO_ROOT / "start-services.sh")],
                env=env, capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return log.read_text(encoding="utf-8")

    def test_clean_boot_runs_pm2_resurrect(self):
        calls = self._run_script(hermes_present=False)
        self.assertIn("describe hermes", calls)
        self.assertIn("resurrect", calls)
        self.assertIn("sshd", calls)

    def test_when_hermes_is_online_does_not_resurrect(self):
        calls = self._run_script(hermes_present=True)
        self.assertNotIn("resurrect", calls)
