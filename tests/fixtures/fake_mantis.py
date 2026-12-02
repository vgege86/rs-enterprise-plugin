"""
Mantis falso para tests/Mantis.Tests.ps1: lo justo de la API REST para `attach` y `download`.

Uso: python fake_mantis.py <fichero_puerto> <token>
Escucha en 127.0.0.1 en un puerto libre, lo escribe en <fichero_puerto> y atiende hasta que lo
matan. Exige `Authorization: <token>` tal cual, sin "Bearer" (como la instancia real).

Issues (el escenario lo decide el id):
  1  sin adjuntos; el POST anade todo lo enviado.
  2  sin adjuntos; el POST "pierde" el ultimo fichero (200 sin que aparezca).
  3  el POST responde 400 "Files not provided" (lo que daba el multipart files[]).
  4  ya tiene un adjunto "dup.sql"; el POST no anade nada (200 sin efecto).
  5  GET /issues/5/files/9 -> JSON con el fichero en base64 (bytes 0..255).
  6  GET /issues/6/files/9 -> los bytes 0..255 en crudo, sin JSON.
El POST responde 200 con el cuerpo VACIO, como la instancia real.
"""
import base64
import json
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = sys.argv[2]
BINARIO = bytes(range(256))
ADJUNTOS = {1: [], 2: [], 3: [], 4: [{"id": 100, "filename": "dup.sql", "size": 3}]}
_siguiente = [200]


class Manejador(BaseHTTPRequestHandler):
    def log_message(self, *args):  # sin ruido en la salida de Pester
        pass

    def _enviar(self, codigo, cuerpo=b"", tipo="application/json"):
        self.send_response(codigo)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(cuerpo)))
        self.end_headers()
        self.wfile.write(cuerpo)

    def _autorizado(self):
        if self.headers.get("Authorization") != TOKEN:
            self._enviar(401, json.dumps({"message": "API token not found"}).encode())
            return False
        return True

    def do_GET(self):
        if not self._autorizado():
            return
        m = re.fullmatch(r"/api/rest/index\.php/issues/(\d+)/files/(\d+)", self.path)
        if m:
            issue = int(m.group(1))
            if issue == 5:
                cuerpo = {"files": [{"id": 9, "filename": "bin.dat", "content": base64.b64encode(BINARIO).decode()}]}
                return self._enviar(200, json.dumps(cuerpo).encode())
            if issue == 6:
                return self._enviar(200, BINARIO, "application/octet-stream")
            return self._enviar(404)
        m = re.fullmatch(r"/api/rest/index\.php/issues/(\d+)", self.path)
        if m and int(m.group(1)) in ADJUNTOS:
            issue = int(m.group(1))
            return self._enviar(200, json.dumps({"issues": [{"id": issue, "attachments": ADJUNTOS[issue]}]}).encode())
        self._enviar(404, json.dumps({"message": "Issue not found"}).encode())

    def do_POST(self):
        if not self._autorizado():
            return
        m = re.fullmatch(r"/api/rest/index\.php/issues/(\d+)/files", self.path)
        if not m or int(m.group(1)) not in ADJUNTOS:
            return self._enviar(404)
        issue = int(m.group(1))
        largo = int(self.headers.get("Content-Length") or 0)
        try:
            ficheros = json.loads(self.rfile.read(largo).decode("utf-8-sig"))["files"]
        except (ValueError, KeyError, TypeError):
            ficheros = None
        if issue == 3 or not ficheros:
            cuerpo = {"message": "Files not provided", "code": 29, "localized": "Valor no valido para files"}
            return self._enviar(400, json.dumps(cuerpo).encode())
        if issue == 2:
            ficheros = ficheros[:-1]
        if issue == 4:
            ficheros = []
        for f in ficheros:
            _siguiente[0] += 1
            ADJUNTOS[issue].append({"id": _siguiente[0], "filename": f["name"],
                                    "size": len(base64.b64decode(f["content"]))})
        self._enviar(200, b"")


if __name__ == "__main__":
    servidor = ThreadingHTTPServer(("127.0.0.1", 0), Manejador)
    with open(sys.argv[1], "w", encoding="utf-8") as fp:
        fp.write(str(servidor.server_address[1]))
    servidor.serve_forever()
