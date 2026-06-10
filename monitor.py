import requests
import urllib3
import pdfplumber
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.application import MIMEApplication
import json
import os
import hashlib
import io
from datetime import datetime
from bs4 import BeautifulSoup

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ══════════════════════════════════════════════════
# CONFIGURACIÓN
# ══════════════════════════════════════════════════
URL_ANM  = "https://www.anm.gov.co/notificaciones-por-avisos"
BLOB_BASE = "https://saportalanm.blob.core.windows.net/public-files"

TITULOS = [
    "H6002005-101",
    "H6002005-102",
    "HHII-12-101",
    "HHII-12-102",
    "H5814005-101",
    "JJE-08044-101",
    "SF_42",
    "SF_38",
    "SF_23",
    "SF_157",
    "SF_271"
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
# SEEN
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
# PASO 1 — Página ANM: obtener filas con URL al PDF de estado
# ══════════════════════════════════════════════════
def get_filas_anm():
    """
    Retorna lista de dicts:
      { "texto": "...", "url_estado_pdf": "https://saportalanm...tablas/ESTADO_033.pdf" }
    """
    try:
        res = requests.get(URL_ANM, headers=HEADERS, timeout=30, verify=False)
        res.raise_for_status()
        soup = BeautifulSoup(res.text, "html.parser")

        filas = []
        for tabla in soup.find_all("table"):
            for tr in tabla.find_all("tr"):
                celdas = tr.find_all(["td", "th"])
                texto = " | ".join(c.get_text(strip=True) for c in celdas)
                if not texto.strip():
                    continue

                url_pdf = None
                # Buscar enlace al PDF de estado (blob storage / tablas)
                for a in tr.find_all("a", href=True):
                    href = a["href"]
                    if not href.startswith("http"):
                        href = "https://www.anm.gov.co" + href
                    # El ícono PDF lleva a blob con tablas o directamente al PDF
                    if "blob" in href or ".pdf" in href.lower() or "saportalanm" in href:
                        url_pdf = href
                        break
                    # A veces es una URL relativa de nodo Drupal que redirige
                    if "/notificaciones" in href or "aviso" in href.lower():
                        url_pdf = href
                        break

                filas.append({"texto": texto, "url_estado_pdf": url_pdf})

        print(f"  Filas obtenidas de ANM: {len(filas)}")
        return filas

    except Exception as e:
        print(f"Error consultando ANM: {e}")
        return []

# ══════════════════════════════════════════════════
# PASO 2 — Descargar PDF de estado y extraer tabla
# Retorna lista de dicts por fila del PDF:
#   { expediente, titular, dependencia, numero_auto, fecha_auto, url_auto_pdf }
# ══════════════════════════════════════════════════
def parsear_pdf_estado(url_estado_pdf):
    try:
        res = requests.get(url_estado_pdf, headers=HEADERS, timeout=60, verify=False)
        res.raise_for_status()
        pdf_bytes = io.BytesIO(res.content)

        filas_pdf = []
        with pdfplumber.open(pdf_bytes) as pdf:
            for page in pdf.pages:
                tablas = page.extract_tables()
                for tabla in tablas:
                    for fila in tabla:
                        if not fila or not fila[0]:
                            continue
                        # Columnas esperadas: EXPEDIENTE | TITULARES | DEPENDENCIA | NÚMERO AUTO | FECHA AUTO | ENLACE
                        expediente = (fila[0] or "").strip()
                        titular    = (fila[1] or "").strip() if len(fila) > 1 else ""
                        dependencia= (fila[2] or "").strip() if len(fila) > 2 else ""
                        num_auto   = (fila[3] or "").strip() if len(fila) > 3 else ""
                        fecha_auto = (fila[4] or "").strip() if len(fila) > 4 else ""
                        enlace_txt = (fila[5] or "").strip() if len(fila) > 5 else ""

                        # Construir URL del auto PDF desde el texto del enlace
                        # Ej: "GCMD-44_2026" → blob/.../doc_documentos_anm/GCMD-44_2026.pdf
                        url_auto = None
                        if enlace_txt and enlace_txt.upper() not in ("ENLACE PARA DESCARGAR AUTO -E INFORME SI APLICA-*", ""):
                            nombre_archivo = enlace_txt.strip().replace(" ", "_")
                            if not nombre_archivo.lower().endswith(".pdf"):
                                nombre_archivo += ".pdf"
                            url_auto = f"{BLOB_BASE}/doc_documentos_anm/{nombre_archivo}"

                        filas_pdf.append({
                            "expediente": expediente,
                            "titular":    titular,
                            "dependencia":dependencia,
                            "num_auto":   num_auto,
                            "fecha_auto": fecha_auto,
                            "enlace_txt": enlace_txt,
                            "url_auto":   url_auto,
                        })

        return filas_pdf, res.content  # también devolvemos el PDF de estado

    except Exception as e:
        print(f"  Error parseando PDF de estado {url_estado_pdf}: {e}")
        return [], None

# ══════════════════════════════════════════════════
# PASO 3 — Descargar PDF del auto individual
# ══════════════════════════════════════════════════
def descargar_auto_pdf(url_auto, titulo, num_auto):
    if not url_auto:
        return None, None
    try:
        res = requests.get(url_auto, headers=HEADERS, timeout=60, verify=False)
        res.raise_for_status()
        fecha = datetime.now().strftime("%Y%m%d")
        nombre = f"ANM_{titulo.replace('/', '-')}_{num_auto}_{fecha}.pdf"
        print(f"    ✅ Auto descargado: {nombre} ({len(res.content):,} bytes)")
        return res.content, nombre
    except Exception as e:
        print(f"    ⚠ Error descargando auto {url_auto}: {e}")
        return None, None

# ══════════════════════════════════════════════════
# BUSCAR TÍTULOS — flujo completo de 3 pasos
# ══════════════════════════════════════════════════
def buscar_titulos_completo():
    """
    Retorna lista de hallazgos:
    {
      uid, titulo, titular, dependencia, num_auto, fecha_auto,
      url_estado_pdf, url_auto, pdf_estado_bytes, pdf_auto_bytes, pdf_auto_nombre
    }
    """
    filas_anm = get_filas_anm()
    hallazgos = []
    pdfs_estado_procesados = set()  # evitar reprocesar el mismo PDF de estado

    for fila in filas_anm:
        texto_fila = fila["texto"].upper()

        # ¿Alguno de nuestros títulos aparece en esta fila?
        titulos_en_fila = [t for t in TITULOS if t.upper() in texto_fila]
        if not titulos_en_fila:
            continue

        url_estado = fila.get("url_estado_pdf")
        if not url_estado:
            # Sin URL: registrar solo con texto de la fila
            for titulo in titulos_en_fila:
                uid = hashlib.md5((titulo + fila["texto"]).encode()).hexdigest()
                hallazgos.append({
                    "uid": uid, "titulo": titulo,
                    "titular": "", "dependencia": "", "num_auto": "",
                    "fecha_auto": "", "url_estado_pdf": None,
                    "url_auto": None, "pdf_estado_bytes": None,
                    "pdf_auto_bytes": None, "pdf_auto_nombre": None,
                    "detalle_raw": fila["texto"]
                })
            continue

        # Evitar descargar el mismo PDF de estado varias veces
        if url_estado in pdfs_estado_procesados:
            continue
        pdfs_estado_procesados.add(url_estado)

        print(f"  → PDF de estado: {url_estado}")
        filas_pdf, pdf_estado_bytes = parsear_pdf_estado(url_estado)

        for fila_pdf in filas_pdf:
            expediente = fila_pdf["expediente"].upper()
            titulos_match = [t for t in TITULOS if t.upper() == expediente]
            if not titulos_match:
                # También buscar coincidencia parcial (por si hay variaciones)
                titulos_match = [t for t in TITULOS if t.upper() in expediente or expediente in t.upper()]
            if not titulos_match:
                continue

            for titulo in titulos_match:
                uid = hashlib.md5((titulo + fila_pdf["num_auto"] + fila_pdf["fecha_auto"]).encode()).hexdigest()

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
                    "url_estado_pdf":  url_estado,
                    "url_auto":        fila_pdf["url_auto"],
                    "pdf_estado_bytes":pdf_estado_bytes,
                    "pdf_auto_bytes":  pdf_auto_bytes,
                    "pdf_auto_nombre": pdf_auto_nombre,
                    "detalle_raw":     f"{fila_pdf['dependencia']} · Auto {fila_pdf['num_auto']} · {fila_pdf['fecha_auto']}"
                })

    return hallazgos

# ══════════════════════════════════════════════════
# ENVIAR CORREO
# ══════════════════════════════════════════════════
def enviar_correo(nuevos):
    if not EMAIL_PASS:
        print("ERROR: GMAIL_PASS no configurado")
        return False

    fecha = datetime.now().strftime("%d/%m/%Y %H:%M")
    adjuntos = []  # (nombre, bytes)

    items_html = ""
    for n in nuevos:
        # Adjuntar PDF del auto (el más importante)
        if n.get("pdf_auto_bytes") and n.get("pdf_auto_nombre"):
            adjuntos.append((n["pdf_auto_nombre"], n["pdf_auto_bytes"]))
            badge = f'<span style="background:#2e7d32;color:white;font-size:11px;padding:2px 8px;border-radius:10px;margin-left:8px;">📎 {n["pdf_auto_nombre"]}</span>'
        elif n.get("url_auto"):
            badge = '<span style="background:#e65100;color:white;font-size:11px;padding:2px 8px;border-radius:10px;margin-left:8px;">⚠ PDF no descargado</span>'
        else:
            badge = '<span style="background:#757575;color:white;font-size:11px;padding:2px 8px;border-radius:10px;margin-left:8px;">Sin enlace PDF</span>'

        link_estado = ""
        if n.get("url_estado_pdf"):
            link_estado = f'<a href="{n["url_estado_pdf"]}" style="font-size:12px;color:#5c4a2a;margin-right:12px;">Ver estado →</a>'
        link_auto = ""
        if n.get("url_auto"):
            link_auto = f'<a href="{n["url_auto"]}" style="font-size:12px;color:#5c4a2a;">Descargar auto →</a>'

        items_html += f"""
        <div style="background:#f8f9fa;border-left:4px solid #c9a227;border-radius:4px;padding:12px 16px;margin-bottom:12px;">
          <div style="font-size:16px;font-weight:700;color:#5c4a2a;">📋 {n['titulo']}{badge}</div>
          <table style="margin-top:8px;font-size:13px;color:#444;border-collapse:collapse;">
            <tr><td style="padding:2px 12px 2px 0;color:#888;">Titular</td><td>{n.get('titular','—')}</td></tr>
            <tr><td style="padding:2px 12px 2px 0;color:#888;">Dependencia</td><td>{n.get('dependencia','—')}</td></tr>
            <tr><td style="padding:2px 12px 2px 0;color:#888;">Auto No.</td><td>{n.get('num_auto','—')}</td></tr>
            <tr><td style="padding:2px 12px 2px 0;color:#888;">Fecha</td><td>{n.get('fecha_auto','—')}</td></tr>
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
        print(f"❌ Error enviando correo: {e}")
        return False

# ══════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════
def main():
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M')}] Consultando ANM...")
    seen = load_seen()

    hallazgos = buscar_titulos_completo()
    print(f"Total hallazgos: {len(hallazgos)}")

    nuevos = [h for h in hallazgos if h["uid"] not in seen]

    if nuevos:
        print(f"🔔 {len(nuevos)} notificación(es) nueva(s):")
        for n in nuevos:
            print(f"  - {n['titulo']} | Auto {n['num_auto']} | {n['fecha_auto']}")
        if enviar_correo(nuevos):
            for n in nuevos:
                seen.add(n["uid"])
            save_seen(seen)
    else:
        print("✅ Sin notificaciones nuevas")

if __name__ == "__main__":
    main()
