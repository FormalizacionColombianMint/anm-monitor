import requests
from bs4 import BeautifulSoup
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import json
import os
import hashlib
from datetime import datetime

# ══════════════════════════════════════════════════
# CONFIGURACIÓN
# ══════════════════════════════════════════════════
URL_ANM = "https://www.anm.gov.co/notificaciones-por-avisos"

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

# ══════════════════════════════════════════════════
# CARGAR NOTIFICACIONES YA VISTAS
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
# SCRAPING ANM
# ══════════════════════════════════════════════════
def get_notificaciones():
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "es-CO,es;q=0.9",
    }
    import urllib3
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    try:
        res = requests.get(URL_ANM, headers=headers, timeout=30, verify=False)
        res.raise_for_status()
        soup = BeautifulSoup(res.text, "html.parser")
        
        notificaciones = []
        
        # Buscar en tablas
        tablas = soup.find_all("table")
        for tabla in tablas:
            filas = tabla.find_all("tr")
            for fila in filas:
                celdas = fila.find_all(["td", "th"])
                texto_fila = " | ".join([c.get_text(strip=True) for c in celdas])
                if texto_fila.strip():
                    notificaciones.append(texto_fila)
        
        # Si no hay tablas, buscar en listas o divs
        if not notificaciones:
            items = soup.find_all(["li", "div", "p"])
            for item in items:
                texto = item.get_text(strip=True)
                if len(texto) > 20:
                    notificaciones.append(texto)
        
        # También guardar el texto completo para búsqueda
        texto_completo = soup.get_text(separator="\n")
        return notificaciones, texto_completo
        
    except Exception as e:
        print(f"Error al consultar ANM: {e}")
        return [], ""

# ══════════════════════════════════════════════════
# BUSCAR TITULOS
# ══════════════════════════════════════════════════
def buscar_titulos(notificaciones, texto_completo):
    encontrados = []
    
    for titulo in TITULOS:
        titulo_upper = titulo.upper()
        # Buscar en cada notificación
        for notif in notificaciones:
            if titulo_upper in notif.upper():
                uid = hashlib.md5((titulo + notif).encode()).hexdigest()
                encontrados.append({
                    "titulo": titulo,
                    "detalle": notif,
                    "uid": uid
                })
        
        # También buscar en texto completo
        if titulo_upper in texto_completo.upper():
            lineas = texto_completo.split("\n")
            for i, linea in enumerate(lineas):
                if titulo_upper in linea.upper() and linea.strip():
                    contexto = "\n".join(lineas[max(0,i-1):i+3])
                    uid = hashlib.md5((titulo + contexto).encode()).hexdigest()
                    # Evitar duplicados
                    if not any(e["uid"] == uid for e in encontrados):
                        encontrados.append({
                            "titulo": titulo,
                            "detalle": contexto.strip(),
                            "uid": uid
                        })
    
    return encontrados

# ══════════════════════════════════════════════════
# ENVIAR CORREO
# ══════════════════════════════════════════════════
def enviar_correo(nuevas):
    if not EMAIL_PASS:
        print("ERROR: GMAIL_PASS no configurado")
        return False
    
    fecha = datetime.now().strftime("%d/%m/%Y %H:%M")
    
    # HTML del correo
    items_html = ""
    for n in nuevas:
        items_html += f"""
        <div style="background:#f8f9fa;border-left:4px solid #c9a227;border-radius:4px;padding:12px 16px;margin-bottom:12px;">
          <div style="font-size:16px;font-weight:700;color:#5c4a2a;">📋 {n['titulo']}</div>
          <div style="font-size:13px;color:#444;margin-top:6px;line-height:1.6;">{n['detalle']}</div>
        </div>"""
    
    html = f"""
    <html><body style="font-family:Segoe UI,sans-serif;background:#f2f0eb;padding:20px;">
      <div style="max-width:600px;margin:0 auto;background:white;border-radius:12px;overflow:hidden;box-shadow:0 4px 12px rgba(0,0,0,0.1);">
        <div style="background:#5c4a2a;color:white;padding:20px 24px;">
          <div style="font-size:20px;font-weight:800;">⛏ Alerta ANM — Nuevas Notificaciones</div>
          <div style="font-size:12px;opacity:0.8;margin-top:4px;">Detectado el {fecha}</div>
        </div>
        <div style="padding:20px;">
          <p style="font-size:14px;color:#444;margin-bottom:16px;">
            Se encontraron <strong>{len(nuevas)} notificación(es) nueva(s)</strong> para tus títulos mineros en la ANM:
          </p>
          {items_html}
          <div style="margin-top:20px;padding-top:16px;border-top:1px solid #eee;">
            <a href="{URL_ANM}" style="background:#5c4a2a;color:white;padding:10px 20px;border-radius:6px;text-decoration:none;font-size:13px;font-weight:700;">
              Ver en ANM →
            </a>
          </div>
        </div>
        <div style="background:#f8f9fa;padding:12px 24px;font-size:11px;color:#7a7570;">
          Este correo fue enviado automáticamente por el Monitor ANM · Colombian Mint
        </div>
      </div>
    </body></html>"""
    
    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = f"⚠️ ANM — {len(nuevas)} nueva(s) notificación(es) para tus títulos"
        msg["From"]    = f"Monitor ANM <{EMAIL_FROM}>"
        msg["To"]      = EMAIL_TO
        msg.attach(MIMEText(html, "html"))
        
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(EMAIL_FROM, EMAIL_PASS)
            server.sendmail(EMAIL_FROM, EMAIL_TO, msg.as_string())
        
        print(f"✅ Correo enviado a {EMAIL_TO}")
        return True
    except Exception as e:
        print(f"❌ Error al enviar correo: {e}")
        return False

# ══════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════
def main():
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M')}] Consultando ANM...")
    
    seen = load_seen()
    notificaciones, texto_completo = get_notificaciones()
    
    if not notificaciones and not texto_completo:
        print("No se pudo obtener datos de la ANM")
        return
    
    print(f"Página obtenida — {len(notificaciones)} elementos encontrados")
    
    encontrados = buscar_titulos(notificaciones, texto_completo)
    print(f"Títulos encontrados en página: {len(encontrados)}")
    
    # Filtrar solo los nuevos (no vistos antes)
    nuevos = [e for e in encontrados if e["uid"] not in seen]
    
    if nuevos:
        print(f"🔔 {len(nuevos)} notificación(es) nueva(s):")
        for n in nuevos:
            print(f"  - {n['titulo']}: {n['detalle'][:80]}...")
        
        if enviar_correo(nuevos):
            # Marcar como vistos
            for n in nuevos:
                seen.add(n["uid"])
            save_seen(seen)
    else:
        print("✅ Sin notificaciones nuevas")

if __name__ == "__main__":
    main()
