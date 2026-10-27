import requests
import urllib3
import fitz  # pymupdf — extrae texto Y enlaces reales del PDF
import smtplib
import sys
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.application import MIMEApplication
import json
import os
import hashlib
import re
import io
from datetime import datetime, timedelta
from bs4 import BeautifulSoup

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ══════════════════════════════════════════════════
# CONFIGURACIÓN
# ══════════════════════════════════════════════════
URL_ANM   = "https://www.anm.gov.co/notificaciones-por-avisos"
BASE_ANM  = "https://www.anm.gov.co"
BLOB_BASE = "https://saportalanm.blob.core.windows.net/public-files"

TITULOS = [
    "H6002005-101",
    "H6002005-102",
    "HHII-12-101",
    "HHII-12-102",
    "H5814005-102",
    "JJE-08044-101",
    "SF_42",
    "SF_38",
    "SF_23",
    "SF_157",
    "SF_271",
    "HJID-01-101",
    "IHF-08411-001",
    "KEI-08031-001",
]

EMAIL_FROM = os.environ.get("GMAIL_USER", "alertas.colombianmint@gmail.com")
EMAIL_PASS = os.environ.get("GMAIL_PASS", "")
EMAIL_TO   = "formalizacion@colombianmint.com"
SEEN_FILE  = "seen_notifications.json"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-CO,es;q=0.9",
}

# ══════════════════════════════════════════════════
# SEEN — evitar reenviar notificaciones ya procesadas
# ══════════════════════════════════════════════════
def load_seen():
    if os.path.exists(SEEN_FILE):
        with open(SEEN_FILE, "r") as f:
            return set(json.load(f))
    return set()

def save_seen(seen):
    with open(SEEN_FILE, "w") as f:
        json.dump(list(seen), f)

# ══════════════════════════════════════════════════
# PASO 1 — Página principal ANM
# Obtiene filas de la tabla con:
#   - texto completo de la fila
#   - url_estado_pdf: enlace al PDF de estado (ícono rojo)
# ══════════════════════════════════════════════════
def get_filas_anm():
    """
    Lee TODAS las páginas de la tabla ANM hasta que no haya más resultados.
    """
    filas = []
    page = 1

    DIAS_ATRAS = 10        # Cuántos días hacia atrás revisar
    MAX_PAGES_TOPE = 40    # Tope de seguridad (la ANM tiene miles de páginas)
    limite = datetime.now() - timedelta(days=DIAS_ATRAS)
    fechas_vistas = []

    while page <= MAX_PAGES_TOPE:
        url = f"{URL_ANM}?page={page}" if page > 1 else URL_ANM
        try:
            res = requests.get(url, headers=HEADERS, timeout=30, verify=False)
            res.raise_for_status()
            soup = BeautifulSoup(res.text, "html.parser")

            filas_pagina = []
            for tabla in soup.find_all("table"):
                for tr in tabla.find_all("tr"):
                    celdas = tr.find_all(["td", "th"])
                    if not celdas:
                        continue
                    texto = " | ".join(c.get_text(strip=True) for c in celdas)
                    if not texto.strip():
                        continue

                    url_estado_pdf = None
                    for a in tr.find_all("a", href=True):
                        href = a["href"].strip()
                        if not href:
                            continue
                        if not href.startswith("http"):
                            href = BASE_ANM + href
                        if ("saportalanm" in href or "blob" in href or
                                ".pdf" in href.lower() or
                                "/notificacion" in href.lower() or
                                "aviso" in href.lower()):
                            url_estado_pdf = href
                            break

                    filas_pagina.append({"texto": texto, "url_estado_pdf": url_estado_pdf})

            if not filas_pagina:
                break

            print(f"  Página {page}: {len(filas_pagina)} filas")
            filas.extend(filas_pagina)

            # Fechas de publicación de esta página (primera celda: AAAA-MM-DD)
            fechas_pagina = []
            for fp in filas_pagina:
                m = re.match(r"\s*(\d{4}-\d{2}-\d{2})", fp["texto"])
                if m:
                    try:
                        fechas_pagina.append(datetime.strptime(m.group(1), "%Y-%m-%d"))
                    except ValueError:
                        pass
            fechas_vistas.extend(fechas_pagina)

            # Si toda la página ya es más vieja que el límite, no seguir
            if fechas_pagina and max(fechas_pagina) < limite:
                break

            # Verificar si hay enlace a página siguiente
            siguiente = soup.find("a", {"title": "Ir a la página siguiente"}) or \
                        soup.find("a", rel="next") or \
                        soup.find("li", class_="pager__item--next")
            if not siguiente:
                break

            page += 1

        except Exception as e:
            print(f"  ERROR consultando ANM página {page}: {e}")
            break

    if fechas_vistas:
        print(f"  Cobertura: del {min(fechas_vistas).strftime('%Y-%m-%d')} al {max(fechas_vistas).strftime('%Y-%m-%d')}")
    else:
        print("  AVISO: no se pudieron leer fechas de publicación")
    print(f"  Total filas obtenidas de ANM: {len(filas)} ({page} página(s))")
    return filas

# ══════════════════════════════════════════════════
# PASO 1b — Si url_estado_pdf es un nodo Drupal (no directo al PDF),
# seguir la redirección/página para encontrar el PDF real
# ══════════════════════════════════════════════════
def resolver_url_pdf_estado(url):
    """
    Si la URL ya apunta a un .pdf en blob storage, la devuelve tal cual.
    Si es una página HTML intermedia, la descarga y busca el enlace al PDF.
    """
    if ".pdf" in url.lower() and "saportalanm" in url:
        return url  # ya es directa

    try:
        res = requests.get(url, headers=HEADERS, timeout=30, verify=False,
                           allow_redirects=True)
        res.raise_for_status()
        content_type = res.headers.get("Content-Type", "")

        # Si la respuesta ya es un PDF
        if "pdf" in content_type.lower():
            return url

        # Si es HTML, buscar el enlace al PDF dentro
        soup = BeautifulSoup(res.text, "html.parser")
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if not href.startswith("http"):
                href = BASE_ANM + href
            if "saportalanm" in href and ".pdf" in href.lower():
                return href
            if "file_notificaciones_por_avisos_tablas" in href:
                return href

        print(f"  AVISO: No se encontró PDF en página intermedia {url}")
        return None

    except Exception as e:
        print(f"  ERROR resolviendo URL intermedia {url}: {e}")
        return None

# ══════════════════════════════════════════════════
# PASO 2 — Descargar PDF de estado y extraer tabla CON enlaces reales
# Usa pymupdf para obtener tanto el texto como los hiperlinks de cada celda
# ══════════════════════════════════════════════════
def parsear_pdf_estado(url_estado_pdf):
    """
    Retorna (lista_filas, pdf_bytes) donde cada fila es:
    {
      expediente, titular, dependencia, num_auto,
      fecha_auto, enlace_txt, url_auto
    }
    url_auto es el enlace REAL extraído del PDF (no construido).
    """
    try:
        res = requests.get(url_estado_pdf, headers=HEADERS, timeout=60, verify=False)
        res.raise_for_status()
        pdf_bytes = res.content

        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        filas_resultado = []

        for page in doc:
            # Extraer todos los enlaces de la página con su rectángulo y URI
            links = page.get_links()  # lista de dicts con 'uri' y 'from' (rect)
            uri_map = []  # [(rect, uri), ...]
            for link in links:
                if link.get("uri"):
                    uri_map.append((fitz.Rect(link["from"]), link["uri"]))


            # Extraer tabla como bloques de texto con posición
            # Usamos el método de tabla de pymupdf (disponible desde v1.23)
            try:
                tabs = page.find_tables()
                for tab in tabs:
                    tabla = tab.extract()
                    # tab.cells contiene las celdas con su rect para cruzar con links
                    for i, fila in enumerate(tabla):
                        if not fila or not fila[0]:
                            continue

                        expediente  = (fila[0] or "").strip()
                        titular     = (fila[1] or "").strip() if len(fila) > 1 else ""
                        dependencia = (fila[2] or "").strip() if len(fila) > 2 else ""
                        num_auto    = (fila[3] or "").strip() if len(fila) > 3 else ""
                        fecha_auto  = (fila[4] or "").strip() if len(fila) > 4 else ""
                        enlace_txt  = (fila[5] or "").strip() if len(fila) > 5 else ""

                        # Saltar encabezados
                        if expediente.upper() in ("EXPEDIENTE", "") or \
                           "ENLACE" in expediente.upper():
                            continue

                        # Buscar el enlace real que corresponde a la celda del enlace (col 5)
                        url_auto = None
                        if tab.cells and i < len(tab.cells):
                            try:
                                # Obtener rect de la celda de enlace (columna 5)
                                celda_rect = tab.cells[i][5] if len(tab.cells[i]) > 5 else None
                                if celda_rect:
                                    celda_fitz = fitz.Rect(celda_rect)
                                    for (link_rect, uri) in uri_map:
                                        # Si el link está dentro del rect de la celda
                                        if celda_fitz.intersects(link_rect):
                                            url_auto = uri
                                            break
                            except Exception:
                                pass

                        # Fallback: buscar por enlace_txt entre todos los links de la página
                        if not url_auto and enlace_txt:
                            for (_, uri) in uri_map:
                                if enlace_txt.replace(" ", "_") in uri or \
                                   enlace_txt.replace(" ", "%20") in uri:
                                    url_auto = uri
                                    break

                        # Último fallback: construir URL por patrón conocido
                        if not url_auto and enlace_txt and \
                           enlace_txt.upper() not in ("ENLACE PARA DESCARGAR AUTO -E INFORME SI APLICA-*", ""):
                            import re
                            nombre = re.sub(r"[\s\xa0\u00a0]+", "_", enlace_txt.strip()).strip("_")
                            if not nombre.lower().endswith(".pdf"):
                                nombre += ".pdf"
                            url_auto = f"{BLOB_BASE}/doc_documentos_anm/{nombre}"
                            print(f"    AVISO: URL construida por patrón para {enlace_txt}")

                        filas_resultado.append({
                            "expediente":  expediente,
                            "titular":     titular,
                            "dependencia": dependencia,
                            "num_auto":    num_auto,
                            "fecha_auto":  fecha_auto,
                            "enlace_txt":  enlace_txt,
                            "url_auto":    url_auto,
                        })

            except Exception as e:
                print(f"  AVISO: find_tables falló en página {page.number}: {e} — intentando extracción por texto")
                # Fallback: extraer texto plano y parsear manualmente
                texto = page.get_text("text")
                for linea in texto.split("\n"):
                    linea = linea.strip()
                    if not linea:
                        continue
                    partes = [p.strip() for p in linea.split("|")]
                    if len(partes) >= 5:
                        filas_resultado.append({
                            "expediente":  partes[0],
                            "titular":     partes[1] if len(partes) > 1 else "",
                            "dependencia": partes[2] if len(partes) > 2 else "",
                            "num_auto":    partes[3] if len(partes) > 3 else "",
                            "fecha_auto":  partes[4] if len(partes) > 4 else "",
                            "enlace_txt":  partes[5] if len(partes) > 5 else "",
                            "url_auto":    None,
                        })

        doc.close()
        print(f"  Filas extraídas del PDF de estado: {len(filas_resultado)}")
        return filas_resultado, pdf_bytes

    except Exception as e:
        print(f"  ERROR parseando PDF de estado {url_estado_pdf}: {e}")
        return [], None

# ══════════════════════════════════════════════════
# PASO 3 — Descargar PDF del auto individual
# ══════════════════════════════════════════════════
def descargar_auto_pdf(url_auto, titulo, num_auto):
    if not url_auto:
        print(f"    AVISO: Sin URL de auto para {titulo}")
        return None, None
    try:
        res = requests.get(url_auto, headers=HEADERS, timeout=60, verify=False)
        res.raise_for_status()
        content_type = res.headers.get("Content-Type", "")
        if "pdf" not in content_type.lower() and not url_auto.lower().endswith(".pdf"):
            print(f"    AVISO: Respuesta de auto no parece PDF (Content-Type: {content_type})")
            return None, None
        fecha = datetime.now().strftime("%Y%m%d")
        nombre = f"ANM_{titulo.replace('/', '-')}_{num_auto}_{fecha}.pdf"
        print(f"    ✅ Auto descargado: {nombre} ({len(res.content):,} bytes)")
        return res.content, nombre
    except Exception as e:
        print(f"    ERROR descargando auto {url_auto}: {e}")
        return None, None

# ══════════════════════════════════════════════════
# FLUJO COMPLETO — 3 pasos integrados
# ══════════════════════════════════════════════════
def _hallazgo_minimo(titulo, fila, url_estado, motivo):
    """Aviso de respaldo: el título está en la ANM pero no se pudo leer el detalle del PDF."""
    uid = hashlib.md5((titulo + fila["texto"]).encode()).hexdigest()
    return {
        "uid": uid, "titulo": titulo,
        "titular": f"(detalle no disponible: {motivo})",
        "dependencia": "", "num_auto": "", "fecha_auto": "",
        "url_estado_pdf": url_estado, "url_auto": None,
        "pdf_auto_bytes": None, "pdf_auto_nombre": None,
        "detalle_raw": fila["texto"][:200],
    }

def buscar_titulos_completo(seen=None):
    """
    Retorna lista de hallazgos con todos sus datos y PDFs.
    Si se pasa `seen`, no descarga los PDFs de lo ya notificado.
    """
    seen = seen or set()
    filas_anm = get_filas_anm()
    if not filas_anm:
        print("  ERROR: No se obtuvieron filas de la ANM")
        return []

    hallazgos = []
    pdfs_estado_procesados = {}  # url_estado → filas_pdf ya procesadas

    for fila in filas_anm:
        texto_fila = fila["texto"].upper()

        # ¿Alguno de nuestros títulos aparece en el texto de esta fila?
        titulos_en_fila = [t for t in TITULOS if t.upper() in texto_fila]
        if not titulos_en_fila:
            continue

        print(f"  🔍 Título(s) encontrado(s) en fila: {titulos_en_fila}")

        url_estado = fila.get("url_estado_pdf")

        # Sin URL de estado — registrar con datos mínimos
        if not url_estado:
            print(f"  AVISO: Fila con título pero sin URL de estado PDF")
            for titulo in titulos_en_fila:
                uid = hashlib.md5((titulo + fila["texto"]).encode()).hexdigest()
                hallazgos.append({
                    "uid": uid, "titulo": titulo,
                    "titular": "", "dependencia": "", "num_auto": "",
                    "fecha_auto": "", "url_estado_pdf": None,
                    "url_auto": None, "pdf_auto_bytes": None,
                    "pdf_auto_nombre": None,
                    "detalle_raw": fila["texto"]
                })
            continue

        # Resolver URL si es página intermedia Drupal
        url_estado_real = resolver_url_pdf_estado(url_estado)
        if not url_estado_real:
            print(f"  AVISO: No se pudo resolver URL de estado para {titulos_en_fila}")
            for titulo in titulos_en_fila:
                hallazgos.append(_hallazgo_minimo(titulo, fila, url_estado, "no se abrió el PDF de estado"))
            continue

        # Procesar PDF de estado (cachear para no descargarlo varias veces)
        if url_estado_real not in pdfs_estado_procesados:
            filas_pdf, _ = parsear_pdf_estado(url_estado_real)
            pdfs_estado_procesados[url_estado_real] = filas_pdf
        else:
            filas_pdf = pdfs_estado_procesados[url_estado_real]

        if not filas_pdf:
            print(f"  AVISO: PDF de estado vacío o no parseable: {url_estado_real}")
            for titulo in titulos_en_fila:
                hallazgos.append(_hallazgo_minimo(titulo, fila, url_estado_real, "no se pudo leer la tabla del PDF"))
            continue

        titulos_hallados_pdf = set()

        # Buscar nuestros títulos dentro del PDF de estado
        for fila_pdf in filas_pdf:
            expediente = fila_pdf["expediente"].upper().strip()
            if not expediente:
                continue

            titulos_match = [t for t in TITULOS if t.upper() == expediente]
            # Coincidencia parcial como respaldo
            if not titulos_match:
                titulos_match = [t for t in TITULOS
                                 if t.upper() in expediente or expediente in t.upper()]
            if not titulos_match:
                continue

            for titulo in titulos_match:
                titulos_hallados_pdf.add(titulo)
                # UID basado en título + número de auto + fecha (estable entre corridas)
                uid = hashlib.md5(
                    (titulo + fila_pdf["num_auto"] + fila_pdf["fecha_auto"]).encode()
                ).hexdigest()

                # Ya notificado: no descargar de nuevo
                if uid in seen:
                    continue

                # Paso 3: descargar PDF del auto
                pdf_auto_bytes, pdf_auto_nombre = descargar_auto_pdf(
                    fila_pdf["url_auto"], titulo, fila_pdf["num_auto"]
                )

                hallazgos.append({
                    "uid":             uid,
                    "titulo":          titulo,
                    "titular":         fila_pdf["titular"],
                    "dependencia":     fila_pdf["dependencia"],
                    "num_auto":        fila_pdf["num_auto"],
                    "fecha_auto":      fila_pdf["fecha_auto"],
                    "enlace_txt":      fila_pdf["enlace_txt"],
                    "url_estado_pdf":  url_estado_real,
                    "url_auto":        fila_pdf["url_auto"],
                    "pdf_auto_bytes":  pdf_auto_bytes,
                    "pdf_auto_nombre": pdf_auto_nombre,
                    "detalle_raw":     f"{fila_pdf['dependencia']} · Auto {fila_pdf['num_auto']} · {fila_pdf['fecha_auto']}"
                })

        # Título presente en la fila de la ANM pero ausente en lo leído del PDF → avisar igual
        for titulo in titulos_en_fila:
            if titulo not in titulos_hallados_pdf:
                print(f"  AVISO: {titulo} está en la ANM pero no apareció en el PDF leído")
                hallazgos.append(_hallazgo_minimo(titulo, fila, url_estado_real, "no apareció al leer el PDF"))

    # Quitar duplicados por uid
    unicos = {}
    for h in hallazgos:
        unicos.setdefault(h["uid"], h)
    return list(unicos.values())

# ══════════════════════════════════════════════════
# ENVIAR CORREO CON PDF(s) ADJUNTOS
# ══════════════════════════════════════════════════
def enviar_correo(nuevos):
    if not EMAIL_PASS:
        print("ERROR: GMAIL_PASS no configurado en secrets")
        return False

    fecha = datetime.now().strftime("%d/%m/%Y %H:%M")
    adjuntos = [(n["pdf_auto_nombre"], n["pdf_auto_bytes"])
                for n in nuevos
                if n.get("pdf_auto_bytes") and n.get("pdf_auto_nombre")]

    items_html = ""
    for n in nuevos:
        if n.get("pdf_auto_nombre"):
            badge = f'<span style="background:#2e7d32;color:white;font-size:11px;padding:2px 8px;border-radius:10px;margin-left:8px;">📎 {n["pdf_auto_nombre"]}</span>'
        elif n.get("url_auto"):
            badge = '<span style="background:#e65100;color:white;font-size:11px;padding:2px 8px;border-radius:10px;margin-left:8px;">⚠ PDF no descargado</span>'
        else:
            badge = '<span style="background:#757575;color:white;font-size:11px;padding:2px 8px;border-radius:10px;margin-left:8px;">Sin enlace PDF</span>'

        link_estado = (f'<a href="{n["url_estado_pdf"]}" style="font-size:12px;color:#5c4a2a;margin-right:12px;">Ver estado →</a>'
                       if n.get("url_estado_pdf") else "")
        link_auto   = (f'<a href="{n["url_auto"]}" style="font-size:12px;color:#5c4a2a;">Descargar auto →</a>'
                       if n.get("url_auto") else "")

        items_html += f"""
        <div style="background:#f8f9fa;border-left:4px solid #c9a227;border-radius:4px;padding:12px 16px;margin-bottom:12px;">
          <div style="font-size:16px;font-weight:700;color:#5c4a2a;">📋 {n['titulo']}{badge}</div>
          <table style="margin-top:8px;font-size:13px;color:#444;border-collapse:collapse;">
            <tr><td style="padding:2px 12px 2px 0;color:#888;">Titular</td><td>{n.get('titular') or '—'}</td></tr>
            <tr><td style="padding:2px 12px 2px 0;color:#888;">Dependencia</td><td>{n.get('dependencia') or '—'}</td></tr>
            <tr><td style="padding:2px 12px 2px 0;color:#888;">Auto No.</td><td>{n.get('num_auto') or '—'}</td></tr>
            <tr><td style="padding:2px 12px 2px 0;color:#888;">Fecha</td><td>{n.get('fecha_auto') or '—'}</td></tr>
          </table>
          <div style="margin-top:10px;">{link_estado}{link_auto}</div>
        </div>"""

    resumen = f"{len(adjuntos)} PDF(s) adjunto(s)" if adjuntos else "Sin PDFs adjuntos"

    html = f"""
    <html><body style="font-family:Segoe UI,sans-serif;background:#f2f0eb;padding:20px;">
      <div style="max-width:620px;margin:0 auto;background:white;border-radius:12px;overflow:hidden;box-shadow:0 4px 12px rgba(0,0,0,0.1);">
        <div style="background:#5c4a2a;color:white;padding:20px 24px;">
          <div style="font-size:20px;font-weight:800;">⛏ Alerta ANM — Nuevas Notificaciones</div>
          <div style="font-size:12px;opacity:0.8;margin-top:4px;">Detectado el {fecha} · {resumen}</div>
        </div>
        <div style="padding:20px;">
          <p style="font-size:14px;color:#444;margin-bottom:16px;">
            Se encontraron <strong>{len(nuevos)} notificación(es) nueva(s)</strong> para tus títulos mineros:
          </p>
          {items_html}
          <div style="margin-top:20px;padding-top:16px;border-top:1px solid #eee;">
            <a href="{URL_ANM}" style="background:#5c4a2a;color:white;padding:10px 20px;border-radius:6px;text-decoration:none;font-size:13px;font-weight:700;">
              Ver en ANM →
            </a>
          </div>
        </div>
        <div style="background:#f8f9fa;padding:12px 24px;font-size:11px;color:#7a7570;">
          Enviado automáticamente por Monitor ANM · Colombian Mint
        </div>
      </div>
    </body></html>"""

    try:
        msg = MIMEMultipart("mixed")
        msg["Subject"] = f"⚠️ ANM — {len(nuevos)} notificación(es) · {resumen}"
        msg["From"]    = f"Monitor ANM <{EMAIL_FROM}>"
        msg["To"]      = EMAIL_TO

        parte_html = MIMEMultipart("alternative")
        parte_html.attach(MIMEText(html, "html"))
        msg.attach(parte_html)

        for nombre_pdf, bytes_pdf in adjuntos:
            adj = MIMEApplication(bytes_pdf, _subtype="pdf")
            adj.add_header("Content-Disposition", "attachment", filename=nombre_pdf)
            msg.attach(adj)

        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(EMAIL_FROM, EMAIL_PASS)
            server.sendmail(EMAIL_FROM, EMAIL_TO, msg.as_string())

        print(f"✅ Correo enviado a {EMAIL_TO} ({len(adjuntos)} PDF(s) adjunto(s))")
        return True

    except Exception as e:
        print(f"ERROR enviando correo: {e}")
        return False

# ══════════════════════════════════════════════════
# MODO TEST — python monitor.py --test
# Usa el PDF de estado real de febrero para verificar
# todo el flujo sin esperar una notificación nueva
# ══════════════════════════════════════════════════
def main_test():
    print(f"[TEST] {datetime.now().strftime('%Y-%m-%d %H:%M')} — Modo prueba")

    # URL real del PDF de estado que vimos con H6002005-101
    url_estado_test = (
        "https://saportalanm.blob.core.windows.net/public-files/"
        "file_notificaciones_por_avisos_tablas/"
        "ESTADO%2033%20DE%2019%20DE%20FEBRERO%20DE%202026.pdf"
    )

    print(f"[TEST] Parseando PDF de estado real...")
    filas_pdf, _ = parsear_pdf_estado(url_estado_test)
    print(f"[TEST] Filas extraídas: {len(filas_pdf)}")

    hallazgos_test = []
    for fila_pdf in filas_pdf:
        expediente = fila_pdf["expediente"].upper().strip()
        titulos_match = [t for t in TITULOS if t.upper() == expediente]
        if not titulos_match:
            titulos_match = [t for t in TITULOS
                             if t.upper() in expediente or expediente in t.upper()]
        if not titulos_match:
            continue

        for titulo in titulos_match:
            print(f"[TEST] ✅ Título encontrado: {titulo} | Auto {fila_pdf['num_auto']} | URL: {fila_pdf['url_auto']}")
            pdf_bytes, pdf_nombre = descargar_auto_pdf(
                fila_pdf["url_auto"], titulo, fila_pdf["num_auto"]
            )
            hallazgos_test.append({
                "uid":             "test-" + titulo,
                "titulo":          titulo,
                "titular":         fila_pdf["titular"],
                "dependencia":     fila_pdf["dependencia"],
                "num_auto":        fila_pdf["num_auto"],
                "fecha_auto":      fila_pdf["fecha_auto"],
                "enlace_txt":      fila_pdf["enlace_txt"],
                "url_estado_pdf":  url_estado_test,
                "url_auto":        fila_pdf["url_auto"],
                "pdf_auto_bytes":  pdf_bytes,
                "pdf_auto_nombre": pdf_nombre,
                "detalle_raw":     fila_pdf["dependencia"],
            })

    if not hallazgos_test:
        print("[TEST] ⚠ No se encontraron títulos en el PDF de prueba — revisa la URL del estado")
        return

    print(f"[TEST] Enviando correo con {len(hallazgos_test)} hallazgo(s)...")
    if enviar_correo(hallazgos_test):
        print("[TEST] ✅ Correo enviado — revisa formalizacion@colombianmint.com")
    else:
        print("[TEST] ❌ Error enviando — revisa GMAIL_USER y GMAIL_PASS en secrets")

# ══════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════
def main():
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M')}] Consultando ANM...")
    seen = load_seen()

    hallazgos = buscar_titulos_completo(seen)
    print(f"Total hallazgos: {len(hallazgos)}")

    nuevos = [h for h in hallazgos if h["uid"] not in seen]

    if nuevos:
        print(f"🔔 {len(nuevos)} notificación(es) nueva(s):")
        for n in nuevos:
            print(f"  - {n['titulo']} | Auto {n['num_auto']} | {n['fecha_auto']}")
        # Lotes de 5 para no superar el límite de adjuntos de Gmail (25 MB)
        TAM_LOTE = 5
        for i in range(0, len(nuevos), TAM_LOTE):
            lote = nuevos[i:i + TAM_LOTE]
            if enviar_correo(lote):
                for n in lote:
                    seen.add(n["uid"])
                save_seen(seen)
    else:
        print("✅ Sin notificaciones nuevas")

if __name__ == "__main__":
    if "--test" in sys.argv:
        main_test()
    else:
        main()
