#!/usr/bin/env python3
"""
Bot de alertas de chollos de Amazon -> Telegram, con filtro por categorías.

Lee las ofertas nuevas de Chollometro, se queda con las de Amazon y avisa:
  - de las que superen tu umbral (80 % por defecto) en las categorías que elijas;
  - de los "chollazos" (95 % o más) de cualquier categoría, si los tienes activados;
  - de las apps de iOS que se pongan gratis (100 %) en la App Store, si lo activas;
  - de las bajadas de precio de los productos de Amazon que le pidas seguir.
Las categorías y el umbral se cambian desde Telegram con /categorias y /umbral.

Funciona en GitHub Actions como un bucle de varias horas: responde al instante en
Telegram, revisa las ofertas cada pocos minutos y, antes de terminar, se relanza solo.
"""
import datetime
import html
import json
import os
import re
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

sys.stdout.reconfigure(line_buffering=True)   # que los registros salgan al momento en GitHub

# ----------------------------- Configuración -----------------------------
TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
DESCUENTO_MIN = float(os.environ.get("DESCUENTO_MIN") or 80)
UMBRAL_CHOLLAZOS = float(os.environ.get("UMBRAL_CHOLLAZOS") or 95)
MODO = (os.environ.get("MODO") or "normal").strip().lower()
TIENDA = (os.environ.get("TIENDA") or "amazon").strip().lower()
FEEDS = [f.strip() for f in (os.environ.get("FEEDS") or
         "https://www.chollometro.com/rss/nuevos,https://www.chollometro.com/rss"
         ).split(",") if f.strip()]
_excluir = (os.environ.get("EXCLUIR") or "kindle,ebook,e-book").strip()
EXCLUIR = [] if _excluir.lower() == "ninguno" else [
    p.strip().lower() for p in _excluir.split(",") if p.strip()]

# (nombre corto para los botones, nombre exacto de la categoría en Chollometro)
CATEGORIAS = [
    ("Electrónica", "Electrónica"),
    ("Gaming", "Gaming"),
    ("Hogar y oficina", "Hogar, vivienda y oficina"),
    ("Jardín y bricolaje", "Jardín y bricolaje"),
    ("Juguetes y familia", "Juguetes, familia e hijos"),
    ("Moda", "Moda y accesorios"),
    ("Salud y belleza", "Salud y belleza"),
    ("Supermercado", "Supermercado y alimentación"),
    ("Deportes", "Deportes y aire libre"),
    ("Cultura y ocio", "Cine, libros, cultura y ocio"),
    ("Coches y motos", "Coches y motos"),
    ("Otras", "Otras"),
]
VERSION = 11
MURO = Path(__file__).with_name("ofertas.json")   # datos del muro de ofertas (página web)
HISTORIAL = Path(__file__).with_name("historial.json")  # ofertas de los últimos 30 días, para /buscar
HIST_DIAS = 30
HIST_MAX = 1000
MURO_HORAS = 48
MURO_MAX = 150
MAX_SEGUIDOS = 40
MAX_VIGILADAS = 20   # palabras/frases en alerta como máximo
REVISION_PRODUCTO = 6 * 3600   # cada cuánto se reintenta leer el precio en Amazon (suele bloquear)
DURACION = int(os.environ.get("DURACION_MIN") or 330) * 60   # cuánto dura cada tanda
INTERVALO = int(os.environ.get("INTERVALO_SEG") or 240)      # cada cuánto mira ofertas

ESTADO = Path(__file__).with_name("vistos.json")
MAX_VISTOS = 3000
MAX_PAGINAS = 15
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/129.0 Safari/537.36")

PALABRAS_ANTES = (r"(?:antes|pvpr?|p\.v\.p\.?r?\.?|precio\s(?:anterior|habitual|"
                  r"original|recomendado|normal)|era|en\svez\sde|en\slugar\sde|"
                  r"sin\sdescuento)")

AYUDA = ("🤖 <b>Comandos</b>\n"
         "/categorias – elegir departamentos, chollazos y apps iOS gratis\n"
         "/umbral 85 – cambiar el descuento mínimo de aviso\n"
         "/ofertas – muro con todas las ofertas de Amazon (con foto)\n"
         "/buscar lego – buscar ofertas por palabra (marca, producto…)\n"
         "/vigilar lego – que te avise cuando salga un chollo nuevo de eso\n"
         "/excluir fundas – no avisar nunca de ofertas con esa palabra\n"
         "/productos – ver y quitar los productos que sigues\n"
         "📦 Para seguir un producto, mándame su enlace de Amazon "
         "(puedes añadir un precio objetivo detrás, por ejemplo: enlace 25)\n"
         "/estado – ver tu configuración actual\n"
         "/diagnostico – comprobar que todo funciona")

fallo_telegram = False


# ------------------------------ Utilidades -------------------------------
_cache_http = {}


def descargar(url, timeout=20):
    headers = {"User-Agent": UA, "Accept-Language": "es-ES,es;q=0.9"}
    previo = _cache_http.get(url)
    if previo:
        if previo[0]:
            headers["If-None-Match"] = previo[0]
        if previo[1]:
            headers["If-Modified-Since"] = previo[1]
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            cuerpo = r.read().decode("utf-8", errors="replace")
            _cache_http[url] = (r.headers.get("ETag"),
                                r.headers.get("Last-Modified"), cuerpo)
            return cuerpo
    except urllib.error.HTTPError as e:
        if e.code == 304 and previo:   # sin cambios: vale la copia que ya teníamos
            return previo[2]
        raise


def limpiar(texto):
    texto = re.sub(r"<[^>]+>", " ", texto or "")
    return re.sub(r"\s+", " ", html.unescape(texto)).strip()


def normalizar(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


MAPA_CATEGORIAS = {normalizar(feed): feed for _, feed in CATEGORIAS}


def a_numero(s):
    """Convierte '1.299,99' / '12,99' / '1,299.99' / '1.299' en float."""
    if s is None:
        return None
    s = s.strip().replace(" ", "").rstrip(".,")
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(\.\d{3})+", s):
        s = s.replace(".", "")
    try:
        return float(s)
    except ValueError:
        return None


def precio_de(s):
    if not s:
        return None
    if "gratis" in s.lower():
        return 0.0
    m = re.search(r"\d[\d.,]*", s)
    return a_numero(m.group()) if m else None


# ------------------------------ Lectura RSS ------------------------------
def leer_feed(url):
    raiz = ET.fromstring(descargar(url))
    ofertas = []
    for item in raiz.iter():
        if item.tag.split("}")[-1].lower() not in ("item", "entry"):
            continue
        o = {"titulo": "", "link": "", "id": "", "texto": "",
             "tienda": "", "precio": None, "categorias": [], "imagen": ""}
        for hijo in item:
            local = hijo.tag.split("}")[-1].lower()
            valor = (hijo.text or "").strip()
            if local in ("content", "thumbnail") and hijo.get("url"):
                if local == "content" or not o["imagen"]:     # mejor la grande que la miniatura
                    o["imagen"] = hijo.get("url")
            elif local == "title":
                o["titulo"] = limpiar(valor)
            elif local == "link":
                o["link"] = valor or hijo.get("href", "")
            elif local in ("guid", "id"):
                o["id"] = valor
            elif local == "category":
                o["categorias"].append(limpiar(valor or hijo.get("term", "")))
            elif local == "merchant":
                o["tienda"] = hijo.get("name", "") or valor
                o["precio"] = precio_de(hijo.get("price", ""))
            elif local in ("description", "summary", "content", "encoded"):
                o["texto"] += " " + limpiar(valor)
        o["id"] = o["id"] or o["link"]
        if o["id"]:
            ofertas.append(o)
    return ofertas


def categoria_de(o):
    for c in o["categorias"]:
        feed = MAPA_CATEGORIAS.get(normalizar(c))
        if feed:
            return feed
    return "Otras"


def nombre_corto(feed):
    return next((corto for corto, f in CATEGORIAS if f == feed), feed)


# -------------------------- Cálculo del descuento ------------------------
def calcular_descuento(o):
    texto = f"{o['titulo']} {o['texto']}"
    candidatos = []

    patron = (r"-\s?(\d{1,2}(?:[.,]\d)?)\s?%|(\d{1,2}(?:[.,]\d)?)\s?%\s?"
              r"(?:de\s)?(?:dto|descuento|rebaja|off)")
    for m in re.finditer(patron, texto, re.I):
        v = a_numero(m.group(1) or m.group(2))
        if v and 0 < v < 100:
            candidatos.append(v)

    actual = o["precio"]
    if actual is None:
        if re.search(r"\bgratis\b", o["titulo"], re.I):
            actual = 0.0
        else:
            precios = [a_numero(p) for p in re.findall(r"(\d[\d.,]*)\s?€", o["titulo"])]
            precios = [p for p in precios if p is not None]
            if precios:
                actual = min(precios)
    if actual is not None:
        for m in re.finditer(PALABRAS_ANTES + r"[:\s]*(\d[\d.,]*)\s?€", texto, re.I):
            antes = a_numero(m.group(1))
            if antes and antes > actual:
                candidatos.append(round((1 - actual / antes) * 100, 1))

    return (max(candidatos) if candidatos else None), actual


def precios_pagina(o):
    """Abre la página de la oferta y devuelve (precio actual, precio anterior)."""
    try:
        pag = html.unescape(descargar(o["link"]))
    except Exception:
        return None, None
    m_act = re.search(r'"price"\s*:\s*"?(\d+(?:\.\d+)?)', pag)
    m_ant = re.search(r'"nextBestPrice"\s*:\s*"?(\d+(?:\.\d+)?)', pag)
    return (float(m_act.group(1)) if m_act else None,
            float(m_ant.group(1)) if m_ant else None)


def descuento_desde_pagina(o):
    """Plan B: calcula el descuento con los precios de la página de la oferta."""
    actual, antes = precios_pagina(o)
    if actual is not None and antes and antes > actual:
        return round((1 - actual / antes) * 100, 1), actual
    return None, actual


def analizar(lista):
    resultados, paginas = [], 0
    for o in lista:
        desc, actual = calcular_descuento(o)
        if desc is None and paginas < MAX_PAGINAS:
            paginas += 1
            desc, act2 = descuento_desde_pagina(o)
            actual = actual if actual is not None else act2
        resultados.append((o, desc, actual))
    return resultados


# --------------------------- Enlace directo -------------------------------
class _SinRedirecciones(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_abridor = urllib.request.build_opener(_SinRedirecciones)


def es_tienda_final(url):
    host = urllib.parse.urlparse(url).netloc.lower()
    return host.startswith("apps.apple.com") or (
        "amazon." in host and "amzn.to" not in host)


def limpiar_destino(url):
    """Deja el enlace de Amazon en su forma corta /dp/ASIN y quita parámetros a la App Store."""
    u = urllib.parse.urlparse(url)
    if "amazon." in u.netloc:
        m = re.search(r"/(?:dp|gp/product|gp/aw/d|product)/([A-Z0-9]{10})", u.path)
        if m:
            return f"https://{u.netloc}/dp/{m.group(1)}"
    if u.netloc.startswith("apps.apple.com"):
        return f"https://apps.apple.com{u.path}"
    return url


def enlace_visita(o):
    m = re.search(r"(\d{4,})/?$", o["link"]) or re.search(r"(\d{4,})", o["id"])
    if m and "chollometro" in o["link"]:
        return f"https://www.chollometro.com/visit/threadmain/{m.group(1)}"
    return None


def resolver(url, saltos=6, traza=None):
    """Sigue las redirecciones sin llegar a abrir la tienda; devuelve la URL de Amazon/App Store."""
    traza = traza if traza is not None else []
    for _ in range(saltos):
        traza.append(url[:120])
        if es_tienda_final(url):
            return limpiar_destino(url)
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "es-ES,es;q=0.9"})
        try:
            with _abridor.open(req, timeout=15) as r:
                cuerpo = r.read(60000).decode("utf-8", errors="replace")
            m = (re.search(r'http-equiv=["\']refresh["\'][^>]*url=([^"\'>]+)', cuerpo, re.I)
                 or re.search(r'location(?:\.href)?\s*=\s*["\']([^"\']+)', cuerpo))
            if not m:
                traza.append("200 sin redirección")
                return None
            url = urllib.parse.urljoin(url, html.unescape(m.group(1)))
        except urllib.error.HTTPError as e:
            destino = e.headers.get("Location")
            if e.code in (301, 302, 303, 307, 308) and destino:
                url = urllib.parse.urljoin(url, destino)
            else:
                traza.append(f"HTTP {e.code}")
                return None
        except Exception as ex:
            traza.append(f"error: {ex}")
            return None
    return None


_cache_enlaces = {}


def enlaces(o, traza=None):
    """(enlace directo a la tienda, enlace a Chollometro)."""
    if o["id"] not in _cache_enlaces or traza is not None:
        visita = enlace_visita(o)
        directo = resolver(visita, traza=traza) if visita else None
        _cache_enlaces[o["id"]] = directo or visita or o["link"]
    return _cache_enlaces[o["id"]], o["link"]


def lineas_enlace(o, texto_tienda):
    e = html.escape
    directo, chollometro = enlaces(o)
    lineas = [f'👉 <a href="{e(directo, quote=True)}"><b>{texto_tienda}</b></a>']
    if directo != chollometro:
        lineas.append(f'💬 <a href="{e(chollometro, quote=True)}">Ver en Chollometro</a>')
    return lineas


# ------------------------- Seguimiento de productos -----------------------
UA_AMAZON = {"User-Agent": UA, "Accept-Language": "es-ES,es;q=0.9",
             "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}


def asin_de(url):
    m = re.search(r"/(?:dp|gp/product|gp/aw/d|product|d)/([A-Z0-9]{10})(?:[/?#]|$)", url)
    return m.group(1) if m else None


def precio_texto(t):
    t = html.unescape(t or "").replace("\xa0", " ")
    m = re.search(r"\d[\d.,]*", t)
    return a_numero(m.group()) if m else None


def leer_amazon(asin, dominio="www.amazon.es"):
    """Devuelve (precio, título, motivo_si_falla) leyendo la ficha del producto en Amazon."""
    url = f"https://{dominio}/dp/{asin}"
    try:
        req = urllib.request.Request(url, headers=UA_AMAZON)
        with urllib.request.urlopen(req, timeout=20) as r:
            pag = r.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return None, None, f"Amazon respondió {e.code}"
    except Exception as e:
        return None, None, f"error de conexión ({e.__class__.__name__})"
    if re.search(r"captcha|Robot Check|api-services-support@amazon", pag, re.I) and "productTitle" not in pag:
        return None, None, "Amazon pide verificación (captcha)"
    m = re.search(r'id="productTitle"[^>]*>(.*?)</span>', pag, re.S)
    titulo = limpiar(m.group(1)) if m else None
    precio = None
    for patron in (r'id="corePrice[A-Za-z_]*_div".*?class="a-offscreen">([^<]+)<',
                   r'id="apex_desktop".*?class="a-offscreen">([^<]+)<',
                   r'"priceAmount"\s*:\s*"?([\d.]+)',
                   r'id="priceblock_(?:ourprice|dealprice|saleprice)"[^>]*>([^<]+)<',
                   r'class="a-price-whole">([\d.]+)<.*?class="a-price-fraction">(\d+)<'):
        m = re.search(patron, pag, re.S)
        if m:
            if m.lastindex == 2:
                precio = a_numero(m.group(1).replace(".", "") + "," + m.group(2))
            elif patron.startswith('"priceAmount"'):
                precio = float(m.group(1))
            else:
                precio = precio_texto(m.group(1))
            if precio:
                break
    if precio is None:
        return None, titulo, ("no tiene precio visible (¿agotado o solo de otros vendedores?)"
                              if titulo else "no he encontrado el producto")
    return precio, titulo, None


def enlace_amazon(asin, dominio="www.amazon.es"):
    return f"https://{dominio}/dp/{asin}"


def extraer_enlace_amazon(texto):
    m = re.search(r"https?://\S*(?:amazon\.[a-z.]+|amzn\.[a-z]+|a\.co)/\S*", texto, re.I)
    return m.group(0).rstrip(").,;") if m else None


def titulo_compartido(texto, url):
    """Saca el nombre del producto del texto que pone la app de Amazon al compartir."""
    antes = texto.split(url, 1)[0] if url else ""
    antes = re.sub(r"(?i)^(/seguir|echa un vistazo a( este (producto|artículo))?:?|mira (esto|este producto):?)",
                   "", antes.strip()).strip(" :\"'«»“”-")
    return antes[:150] if len(antes) >= 4 else None


def seguir_producto(estado, texto):
    seguidos = estado.setdefault("seguidos", {})
    url = extraer_enlace_amazon(texto)
    despues = texto.split(url, 1)[1] if url else ""   # el precio objetivo va detrás del enlace
    m = re.search(r"(\d+(?:[.,]\d{1,2})?)\s*€?", despues)
    objetivo = a_numero(m.group(1)) if m else None
    asin = asin_de(url)
    dominio = urllib.parse.urlparse(url).netloc.lower()
    if not asin:                                   # enlace corto (amzn.eu, a.co…): lo resuelvo
        final = resolver(url) or ""
        asin, dominio = asin_de(final), urllib.parse.urlparse(final).netloc.lower()
    if not asin:
        telegram("😕 No he reconocido ese enlace como un producto de Amazon. "
                 "Ábrelo en Amazon, pulsa <b>Compartir</b> y mándamelo desde ahí.")
        return
    if "amazon." not in dominio:
        dominio = "www.amazon.es"
    if asin not in seguidos and len(seguidos) >= MAX_SEGUIDOS:
        telegram(f"Ya sigues {MAX_SEGUIDOS} productos, que es el máximo. Quita alguno con /productos.")
        return
    precio, titulo, motivo = leer_amazon(asin, dominio)
    previo = seguidos.get(asin, {})
    seguidos[asin] = {
        "titulo": titulo or titulo_compartido(texto, url) or previo.get("titulo") or f"Producto {asin}",
        "dominio": dominio, "objetivo": objetivo,
        "minimo": precio if precio is not None else previo.get("minimo"),
        "ultimo": precio, "revisado": time.time(), "avisado": None,
    }
    e = html.escape
    lineas = [("✏️ Actualizado" if previo else "👀 <b>Producto añadido a tu seguimiento</b>"),
              f'<a href="{enlace_amazon(asin, dominio)}">{e(seguidos[asin]["titulo"][:120])}</a>']
    if precio is not None:
        lineas.append(f"💶 Precio ahora: <b>{euros(precio)}</b>")
    else:
        print("Sin precio al añadir", asin, "→", motivo)
        lineas.append("🔔 Te avisaré en cuanto este producto aparezca <b>en oferta en Chollometro</b>, "
                      "con su precio y enlace directo a Amazon.")
        if objetivo:
            lineas.append(f"🎯 Solo te avisaré si la oferta es de <b>{euros(objetivo)}</b> o menos.")
        lineas.append("<i>Amazon no deja que el bot lea sus precios directamente, así que no puedo "
                      "avisarte de bajadas pequeñas que nadie publique.</i>")
    if precio is not None:
        lineas.append(f"🔔 Te avisaré cuando baje a <b>{euros(objetivo)}</b> o menos." if objetivo else
                      "🔔 Te avisaré cada vez que baje de precio.")
    telegram("\n".join(lineas), disable_web_page_preview="true")


def texto_productos(estado):
    seguidos = estado.get("seguidos", {})
    if not seguidos:
        return ("📦 <b>No sigues ningún producto todavía.</b>\n"
                "Mándame el enlace de un producto de Amazon y te avisaré cuando baje de precio.")
    e = html.escape
    lineas = [f"📦 <b>Productos que sigues ({len(seguidos)})</b>"]
    for i, (asin, d) in enumerate(seguidos.items(), 1):
        precio = euros(d["ultimo"]) if d.get("ultimo") is not None else "precio no disponible"
        extra = f" · objetivo {euros(d['objetivo'])}" if d.get("objetivo") else ""
        lineas.append(f'{i}. <a href="{enlace_amazon(asin, d["dominio"])}">{e(d["titulo"][:70])}</a>'
                      f" — {precio}{extra}")
    lineas.append("\n<i>Toca ❌ para dejar de seguir un producto.</i>")
    return "\n".join(lineas)


def teclado_productos(estado):
    filas = [[{"text": f"❌ {i}. {d['titulo'][:30]}", "callback_data": f"d:{asin}"}]
             for i, (asin, d) in enumerate(estado.get("seguidos", {}).items(), 1)]
    return {"inline_keyboard": filas}


def enviar_productos(estado):
    telegram(texto_productos(estado), reply_markup=teclado_productos(estado),
             disable_web_page_preview="true")


def intervalo_revision(d):
    """Si Amazon bloquea, cada reintento espera el doble: 6 h, 12 h, 24 h, 48 h."""
    return REVISION_PRODUCTO * (2 ** min(d.get("fallos", 0), 3))


def comprobar_precios(estado, maximo=6):
    """Mira el precio de los productos seguidos que toque revisar y avisa de las bajadas."""
    seguidos = estado.get("seguidos", {})
    pendientes = sorted((d.get("revisado", 0), asin) for asin, d in seguidos.items()
                        if time.time() - d.get("revisado", 0) >= intervalo_revision(d))
    leidos = fallidos = 0
    for _, asin in pendientes[:maximo]:
        d = seguidos[asin]
        precio, titulo, motivo = leer_amazon(asin, d["dominio"])
        d["revisado"] = time.time()
        if titulo:
            d["titulo"] = titulo
        if precio is None:
            fallidos += 1
            d["fallos"] = d.get("fallos", 0) + 1
            print("No se pudo leer", asin, "→", motivo,
                  f"(fallo {d['fallos']}; próximo intento en "
                  f"{intervalo_revision(d) // 3600} h)")
            continue
        d["fallos"] = 0
        leidos += 1
        d["ultimo"] = precio
        minimo = d.get("minimo")
        objetivo = d.get("objetivo")
        aviso_fallido = False
        if objetivo:
            if precio <= objetivo and (d.get("avisado") is None or precio < d["avisado"]):
                if avisar_bajada(asin, d, minimo or precio, precio, objetivo=True):
                    d["avisado"] = precio
                else:
                    aviso_fallido = True
        elif minimo is not None and precio <= minimo * 0.99:
            if not avisar_bajada(asin, d, minimo, precio):
                aviso_fallido = True
        if aviso_fallido:
            # No se da por avisado ni se baja el mínimo: se reintentará en la
            # próxima revisión en vez de perder la bajada para siempre.
            d["revisado"] = 0
        elif minimo is None or precio < minimo:
            d["minimo"] = precio
    if pendientes:
        print(f"Precios en Amazon: {leidos} leídos, {fallidos} bloqueados")


def avisar_bajada(asin, d, antes, ahora, objetivo=False):
    e = html.escape
    pct = f" (-{(1 - ahora / antes) * 100:.0f}%)" if antes and antes > ahora else ""
    cabecera = ("🎯 <b>¡Ha llegado a tu precio objetivo!</b>" if objetivo
                else "📉 <b>Ha bajado de precio un producto que sigues</b>")
    r = telegram("\n".join([
        cabecera,
        f"<b>{e(d['titulo'][:150])}</b>",
        f"💶 {euros(antes)} → <b>{euros(ahora)}</b>{pct}",
        f'👉 <a href="{enlace_amazon(asin, d["dominio"])}"><b>Abrir en Amazon</b></a>',
    ]))
    return bool(r and r.get("ok"))


def avisos_seguidos_en_chollometro(estado, nuevas):
    """Si un producto que sigues aparece publicado como oferta, avisa aunque Amazon bloquee."""
    seguidos = estado.get("seguidos", {})
    if not seguidos:
        return
    for o in nuevas:
        asin = asin_de(enlaces(o)[0])
        if asin in seguidos:
            d, (desc, actual) = seguidos[asin], calcular_descuento(o)
            e = html.escape
            if d.get("objetivo") and actual is not None and actual > d["objetivo"]:
                print("En oferta pero por encima del objetivo:", asin, actual)
                continue
            enviar("\n".join([
                "🎯 <b>Un producto que sigues está en oferta</b>",
                f"<b>{e(o['titulo'][:300])}</b>",
                (f"💶 {euros(actual)}" if actual is not None else "") +
                (f" (-{desc:.0f}%)" if desc else ""),
            ]), imagen_producto(o), [{"text": "🛒 Abrir en Amazon", "url": enlace_amazon(asin, d["dominio"])},
                                 {"text": "💬 Ver en Chollometro", "url": o["link"]}])


# ------------------------------- Apps iOS --------------------------------
def es_app_ios(o):
    if o["tienda"]:
        return "app store" in o["tienda"].lower()
    texto = f"{o['titulo']} {o['texto']}".lower()
    return bool(re.search(r"\bios\b|iphone|ipad", o["titulo"], re.I)) and "app store" in texto


def es_gratis(o):
    if o["precio"] == 0:
        return True
    return bool(re.search(r"\bgratis\b|-\s?100\s?%|\bfree\b", o["titulo"], re.I))


def precio_anterior(o):
    for m in re.finditer(PALABRAS_ANTES + r"[:\s]*(\d[\d.,]*)\s?€", f"{o['titulo']} {o['texto']}", re.I):
        v = a_numero(m.group(1))
        if v:
            return v
    return precios_pagina(o)[1]


def avisar_app(o, antes):
    e = html.escape
    lineas = ["📱 <b>App de iOS GRATIS (-100%)</b>", f"<b>{e(o['titulo'][:300])}</b>"]
    if antes:
        lineas.append(f"💶 Antes {euros(antes)} → ahora GRATIS")
    lineas.append("<i>Las apps gratis suelen durar poco: si te interesa, descárgala ya y queda en tu cuenta para siempre.</i>")
    return enviar("\n".join(lineas), imagen_producto(o), botones_oferta(o, "📲 Abrir en la App Store"))


# ------------------------------- Telegram --------------------------------
def tg(metodo, **params):
    if not TOKEN:
        print(f"[Telegram no configurado] {metodo}: {params.get('text', '')}\n")
        return None
    datos = {k: json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v
             for k, v in params.items()}
    req = urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/{metodo}",
                                 data=urllib.parse.urlencode(datos).encode())
    try:
        espera = int(params.get("timeout", 0)) + 20
        with urllib.request.urlopen(req, timeout=espera) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        print("Telegram", metodo, e.code, e.read().decode(errors="replace"))
    except Exception as e:
        print("Telegram", metodo, e)
    return None


def telegram(texto, **extra):
    global fallo_telegram
    extra.setdefault("disable_web_page_preview", "false")
    r = tg("sendMessage", chat_id=CHAT_ID, text=texto, parse_mode="HTML", **extra)
    if TOKEN and not r:
        fallo_telegram = True
    time.sleep(1.1)  # Telegram limita a ~1 mensaje por segundo
    return r


def enviar(texto, imagen=None, botones=None):
    """Manda un mensaje con foto (si la hay) y botones de enlace; si la foto falla, va sin ella."""
    extra = {"reply_markup": {"inline_keyboard": [[b] for b in botones]}} if botones else {}
    if imagen:
        r = tg("sendPhoto", chat_id=CHAT_ID, photo=imagen, caption=texto[:1024],
               parse_mode="HTML", **extra)
        time.sleep(1.1)
        if r and r.get("ok"):
            return r
    r = telegram(texto, disable_web_page_preview="true", **extra)
    return r if r and r.get("ok") else None


def imagen_producto(o):
    """Foto del producto. Si el RSS solo trae el logo de la tienda, la busca en la página de la oferta."""
    if o["id"] in _cache_imagenes:
        return _cache_imagenes[o["id"]]
    img = o.get("imagen") or ""
    if img and "/merchants/" not in img:
        _cache_imagenes[o["id"]] = img
        return img
    m = re.search(r"(\d{4,})/?$", o["link"])
    if not m or "chollometro" not in o["link"]:
        return None
    try:
        pag = descargar(o["link"]).replace("\\/", "/").replace("&amp;", "&")
    except Exception:
        return None
    fotos = re.findall(r"https://static\.chollometro\.com/threads/raw/[A-Za-z0-9]+/" + m.group(1) +
                       r"_\d+/[^\"'\s)]+?\.(?:jpe?g|png|webp)", pag)
    o["imagen"] = ([f for f in fotos if "/768x768/" in f] or fotos)[0] if fotos else ""
    _cache_imagenes[o["id"]] = o["imagen"] or None
    return _cache_imagenes[o["id"]]


_cache_imagenes = {}


_muro = None


def url_muro(p=None):
    repo = os.environ.get("GITHUB_REPOSITORY", "manu3m/chollos-bot")
    dueno, nombre = repo.split("/", 1)
    url = os.environ.get("URL_MURO") or f"https://{dueno.lower()}.github.io/{nombre}/"
    if p:
        activas = [c for c, f in CATEGORIAS if p["categorias"].get(f, True)]
        if len(activas) < len(CATEGORIAS):
            url += "?cats=" + urllib.parse.quote(",".join(activas + ["Apps iOS gratis"] * p.get("apps_ios", True)))
    return url


def actualizar_muro(de_tienda, apps):
    """Mantiene ofertas.json con las ofertas de Amazon de las últimas horas para la página del muro."""
    global _muro, _historial
    if _muro is None:
        _muro = _cargar_muro()
    if _historial is None:
        _historial = _cargar_historial()
    ahora, cambiado = time.time(), False
    for o, es_app in [(x, False) for x in de_tienda] + [(x, True) for x in apps]:
        if o["id"] in _muro:
            continue
        if es_app:
            desc, precio = 100.0, 0.0
        else:
            desc, precio = calcular_descuento(o)
            if desc is None:
                desc, p2 = descuento_desde_pagina(o)
                precio = precio if precio is not None else p2
        entrada = {
            "id": o["id"], "t": o["titulo"][:200],
            "c": "Apps iOS gratis" if es_app else nombre_corto(categoria_de(o)),
            "d": desc, "p": precio, "i": imagen_producto(o) or "",
            "u": enlaces(o)[0], "ch": o["link"], "f": int(ahora),
        }
        _muro[o["id"]] = entrada
        if o["id"] not in _historial:
            _historial[o["id"]] = entrada
        cambiado = True
    for k in [k for k, v in _muro.items() if v["f"] < ahora - MURO_HORAS * 3600]:
        del _muro[k]
        cambiado = True
    if len(_muro) > MURO_MAX:
        for k in sorted(_muro, key=lambda k: _muro[k]["f"])[:len(_muro) - MURO_MAX]:
            del _muro[k]
        cambiado = True
    if cambiado or not MURO.exists():
        _escribir_atomico(MURO, json.dumps(
            {"actualizado": int(ahora), "ofertas": list(_muro.values())},
            ensure_ascii=False))
    for k in [k for k, v in _historial.items() if v["f"] < ahora - HIST_DIAS * 86400]:
        del _historial[k]
    if len(_historial) > HIST_MAX:
        for k in sorted(_historial, key=lambda k: _historial[k]["f"])[:len(_historial) - HIST_MAX]:
            del _historial[k]
    _escribir_atomico(HISTORIAL, json.dumps(
        {"actualizado": int(ahora), "ofertas": list(_historial.values())},
        ensure_ascii=False))


_historial = None


def _cargar_historial():
    try:
        return {o["id"]: o for o in json.loads(HISTORIAL.read_text(encoding="utf-8"))["ofertas"]}
    except Exception:
        return {}


def _cargar_muro():
    try:
        return {o["id"]: o for o in json.loads(MURO.read_text(encoding="utf-8"))["ofertas"]}
    except Exception:
        return {}


def buscar_ofertas(estado, consulta, maximo=10):
    """Busca en las ofertas de Amazon de las últimas horas (las del muro).

    Sin acentos y por palabras completas: todas las palabras de la consulta
    deben aparecer en el título o el departamento. Ej.: /buscar lego, /buscar funko.
    """
    global _muro, _historial
    if _historial is None:
        _historial = _cargar_historial()
    if _muro is None:
        _muro = _cargar_muro()
    fuente = _historial or _muro
    palabras = normalizar(consulta).split()
    if not palabras:
        telegram("Escríbelo así, por ejemplo: /buscar lego")
        return
    encontradas = []
    for o in fuente.values():
        texto = normalizar(f"{o.get('t', '')} {o.get('c', '')}")
        if all(pal in texto for pal in palabras):
            encontradas.append(o)
    encontradas.sort(key=lambda o: (o.get("d") is None, -(o.get("d") or 0)))
    if not encontradas:
        telegram(f"🔎 No he encontrado ofertas de <b>{html.escape(consulta)}</b> "
                 f"entre los chollos de Amazon de los últimos {HIST_DIAS} días. "
                 "Prueba con otra palabra o con la marca sola.\n"
                 f"🔔 Si quieres, escribe /vigilar {html.escape(consulta)} y te aviso "
                 "en cuanto salga un chollo nuevo de eso.")
        return
    telegram(f"🔎 <b>{len(encontradas)}</b> oferta(s) de <b>{html.escape(consulta)}</b> "
             f"en Amazon (últimos {HIST_DIAS} días), de mayor a menor descuento:")
    for o in encontradas[:maximo]:
        desc = f"-{o['d']:.0f}% · " if o.get("d") is not None else ""
        precio = f" · 💶 {euros(o['p'])}" if o.get("p") is not None else ""
        botones = [{"text": "🛒 Abrir en Amazon", "url": o["u"]}]
        if o.get("ch") and o["ch"] != o["u"]:
            botones.append({"text": "💬 Ver en Chollometro", "url": o["ch"]})
        enviar(f"🔥 <b>{desc}{html.escape(o['t'][:300])}</b>\n🏷️ {html.escape(o['c'])}{precio}",
               o.get("i") or None, botones)
    if len(encontradas) > maximo:
        telegram(f"…y {len(encontradas) - maximo} más. Afina con otra palabra, "
                 "por ejemplo la marca y el producto.")


def vigiladas_norm(estado):
    """Normaliza estado['vigiladas'] a [{'q': texto, 'max': precio|None}]."""
    norm = []
    for v in estado.get("vigiladas", []):
        if isinstance(v, dict):
            norm.append({"q": v.get("q", ""), "max": v.get("max")})
        else:
            norm.append({"q": str(v), "max": None})
    estado["vigiladas"] = norm
    return norm


def coincide_palabra(consulta, o):
    """True si todas las palabras de la consulta están en el título/departamento."""
    palabras = normalizar(consulta).split()
    texto = normalizar(f"{o.get('titulo') or o.get('t', '')} {categoria_de(o) if 'categorias' in o else o.get('c', '')}")
    return bool(palabras) and all(pal in texto for pal in palabras)


def texto_vigiladas(estado):
    vigiladas = vigiladas_norm(estado)
    if not vigiladas:
        return ("🔔 <b>No vigilas ninguna palabra todavía.</b>\n"
                "Escribe /vigilar seguido de una marca o producto, por ejemplo "
                "<i>/vigilar lego</i>, y te avisaré en cuanto salga un chollo nuevo de eso, "
                "aunque no llegue a tu umbral ni sea de tus departamentos.")
    lineas = [f"🔔 <b>Palabras que vigilas ({len(vigiladas)})</b>"]
    lineas += [f"{i}. {html.escape(v['q'])}" +
               (f" · máx. {euros(v['max'])}" if v.get("max") else "")
               for i, v in enumerate(vigiladas, 1)]
    lineas.append("\n<i>Toca ❌ para dejar de vigilar una.</i>")
    return "\n".join(lineas)


def teclado_vigiladas(estado):
    filas = [[{"text": f"❌ {i}. {v['q'][:30]}", "callback_data": f"w:{i - 1}"}]
             for i, v in enumerate(vigiladas_norm(estado), 1)]
    return {"inline_keyboard": filas}


def enviar_vigiladas(estado):
    telegram(texto_vigiladas(estado), reply_markup=teclado_vigiladas(estado),
             disable_web_page_preview="true")


def vigilar_palabra(estado, consulta):
    # El último número, si lo hay, es el precio máximo: /vigilar lego 40
    consulta = " ".join(consulta.split())[:60]
    maximo = None
    m = __import__("re").search(r"\s(\d+(?:[.,]\d{1,2})?)\s*€?$", consulta)
    if m and len(consulta[:m.start()].strip()) >= 2:
        maximo = a_numero(m.group(1))
        consulta = consulta[:m.start()].strip()
    vigiladas = vigiladas_norm(estado)
    clave = normalizar(consulta)
    if any(normalizar(v["q"]) == clave for v in vigiladas):
        telegram(f"🔔 Ya vigilabas <b>{html.escape(consulta)}</b>.")
        return
    if len(vigiladas) >= MAX_VIGILADAS:
        telegram(f"Ya vigilas {MAX_VIGILADAS} palabras, que es el máximo. "
                 "Quita alguna con /vigilar.")
        return
    vigiladas.append({"q": consulta, "max": maximo})
    telegram(f"🔔 <b>Vigilando «{html.escape(consulta)}»</b>" +
             (f" hasta <b>{euros(maximo)}</b>" if maximo else "") + "\n"
             "Te avisaré en cuanto salga un chollo nuevo de Amazon que lo lleve "
             "en el título, aunque no llegue a tu umbral ni sea de tus departamentos.\n"
             "Para ver o quitar tus palabras: /vigilar")


def avisar_oferta_palabra(o, desc, actual, categoria, palabra):
    e = html.escape
    cabecera = f"🔔 <b>Nuevo chollo de «{e(palabra)}»</b> en Amazon"
    if desc is not None:
        cabecera += f" · -{desc:.0f}%"
    lineas = [cabecera, f"<b>{e(o['titulo'][:300])}</b>", f"🏷️ {e(nombre_corto(categoria))}"]
    if actual is not None:
        lineas.append(f"💶 {euros(actual)}")
    return enviar("\n".join(lineas), imagen_producto(o), botones_oferta(o))


def enviar_muro(estado):
    p = preferencias(estado)
    n = len(_muro or {})
    telegram("🛍️ <b>Muro de ofertas</b>\n"
             + (f"{n} productos de Amazon de las últimas {MURO_HORAS} horas, con foto y por departamentos. "
                if n else "Las ofertas de Amazon de las últimas horas, con foto y por departamentos. ")
             + "Toca un producto para abrirlo en Amazon.",
             reply_markup={"inline_keyboard": [[{"text": "🛍️ Abrir el muro de ofertas",
                                                 "web_app": {"url": url_muro(p)}}]]})


def botones_oferta(o, texto_tienda="🛒 Abrir en Amazon"):
    directo, chollometro = enlaces(o)
    botones = [{"text": texto_tienda, "url": directo}]
    if directo != chollometro:
        botones.append({"text": "💬 Ver en Chollometro", "url": chollometro})
    return botones


def euros(v):
    return "GRATIS" if v == 0 else f"{v:,.2f} €".replace(",", "X").replace(".", ",").replace("X", ".")


def avisar_oferta(o, desc, actual, categoria, chollazo=False):
    e = html.escape
    cabecera = (f"💥 <b>¡CHOLLAZO! -{desc:.0f}%</b> en Amazon" if chollazo
                else f"🔥 <b>-{desc:.0f}%</b> en Amazon")
    lineas = [cabecera, f"<b>{e(o['titulo'][:300])}</b>", f"🏷️ {e(nombre_corto(categoria))}"]
    if actual is not None:
        lineas.append(f"💶 {euros(actual)}")
    return enviar("\n".join(lineas), imagen_producto(o), botones_oferta(o))


# ------------------------- Preferencias y menú ---------------------------
def preferencias(estado):
    p = estado.setdefault("prefs", {})
    cats = p.setdefault("categorias", {})
    for _, feed in CATEGORIAS:
        cats.setdefault(feed, True)
    p.setdefault("chollazos", True)
    p.setdefault("silencio", True)    # sin avisos de 23:00 a 8:00 salvo chollazos
    p.setdefault("resumen", True)     # resumen diario a las 21:00 con lo mejor del día
    p.setdefault("apps_ios", True)
    p.setdefault("umbral", DESCUENTO_MIN)
    return p


def texto_menu(p):
    return ("⚙️ <b>Filtros de ofertas</b>\n"
            "Toca un departamento para activarlo ✅ o desactivarlo ⬜.\n\n"
            f"🔥 <b>Avisos normales:</b> descuento del {p['umbral']:.0f}% o más, "
            "solo en los departamentos marcados.\n"
            f"💥 <b>Chollazos:</b> descuento del {UMBRAL_CHOLLAZOS:.0f}% o más, "
            "de cualquier departamento (aunque esté desmarcado).\n"
            "📱 <b>Apps iOS gratis:</b> apps de la App Store que pasan a costar 0 €.\n"
            "🌙 <b>Silencio:</b> de 23:00 a 8:00 solo llegan los chollazos.\n"
            "📋 <b>Resumen diario:</b> a las 21:00, lo mejor del día.\n\n"
            "<i>Los cambios se aplican al momento.</i>")


def teclado(p):
    filas, fila = [], []
    for i, (corto, feed) in enumerate(CATEGORIAS):
        marca = "✅" if p["categorias"][feed] else "⬜"
        fila.append({"text": f"{marca} {corto}", "callback_data": f"c:{i}"})
        if len(fila) == 2:
            filas.append(fila)
            fila = []
    if fila:
        filas.append(fila)
    marca = "✅" if p["chollazos"] else "⬜"
    filas.append([{"text": f"{marca} 💥 Chollazos ≥{UMBRAL_CHOLLAZOS:.0f}%",
                   "callback_data": "x"}])
    marca = "✅" if p["apps_ios"] else "⬜"
    filas.append([{"text": f"{marca} 📱 Apps iOS gratis (100%)", "callback_data": "i"}])
    filas.append([{"text": "Marcar todos", "callback_data": "all"},
                  {"text": "Desmarcar todos", "callback_data": "none"}])
    marca = "✅" if p.get("silencio", True) else "⬜"
    filas.append([{"text": f"{marca} 🌙 Silencio 23:00–8:00", "callback_data": "n"}])
    marca = "✅" if p.get("resumen", True) else "⬜"
    filas.append([{"text": f"{marca} 📋 Resumen diario 21:00", "callback_data": "s"}])
    filas.append([{"text": "📦 Mis productos seguidos", "callback_data": "p"}])
    return {"inline_keyboard": filas}


def enviar_menu(p):
    telegram(texto_menu(p), reply_markup=teclado(p))


def resumen(p):
    activas = [c for c, f in CATEGORIAS if p["categorias"][f]]
    return ("📋 <b>Tu configuración</b>\n"
            f"Umbral de aviso: {p['umbral']:.0f}%\n"
            f"Chollazos (≥{UMBRAL_CHOLLAZOS:.0f}%): {'activados' if p['chollazos'] else 'desactivados'}\n"
            f"Apps iOS gratis: {'activadas' if p['apps_ios'] else 'desactivadas'}\n"
            f"Departamentos: {', '.join(activas) if activas else 'ninguno'}")


def procesar_telegram(estado, espera=0):
    """Espera hasta "espera" segundos a que escribas o pulses algo y lo atiende al momento.
    Devuelve True si ha cambiado algo que haya que guardar.

    Cada update se procesa aislado y el offset avanza ANTES de procesarlo:
    si un update concreto falla, se registra y se sigue con el siguiente,
    en vez de reprocesar el mismo lote en bucle para siempre."""
    p = preferencias(estado)
    if not TOKEN or not CHAT_ID:
        time.sleep(espera)
        return False
    offset = estado.get("tg_offset", 0)
    r = tg("getUpdates", offset=offset, timeout=espera,
           allowed_updates=["message", "callback_query"])
    if not r or not r.get("ok"):
        time.sleep(5)
        return False
    if not r["result"]:
        return False
    menus = set()
    cambios = False
    for u in r["result"]:
        offset = max(offset, u["update_id"] + 1)
        estado["tg_offset"] = offset
        try:
            if "callback_query" in u:
                cq = u["callback_query"]
                msg = cq.get("message") or {}
                if str(msg.get("chat", {}).get("id")) != CHAT_ID:
                    continue
                cambios = True
                d = cq.get("data", "")
                if d == "p":
                    tg("answerCallbackQuery", callback_query_id=cq["id"])
                    enviar_productos(estado)
                    continue
                if d.startswith("e:") and d[2:].isdigit():
                    excluidas = estado.get("excluidas", [])
                    i = int(d[2:])
                    quitada = excluidas.pop(i) if 0 <= i < len(excluidas) else None
                    tg("answerCallbackQuery", callback_query_id=cq["id"],
                       text="✅ Ya no está excluida" if quitada else "Ya estaba quitada")
                    tg("editMessageText", chat_id=CHAT_ID, message_id=msg.get("message_id"),
                       text=texto_excluidas(estado), parse_mode="HTML",
                       disable_web_page_preview="true",
                       reply_markup={"inline_keyboard": [
                           [{"text": f"❌ {j}. {x[:30]}", "callback_data": f"e:{j - 1}"}]
                           for j, x in enumerate(estado.get("excluidas", []), 1)]})
                    continue
                if d.startswith("w:") and d[2:].isdigit():
                    vigiladas = vigiladas_norm(estado)
                    i = int(d[2:])
                    quitada = vigiladas.pop(i) if 0 <= i < len(vigiladas) else None
                    tg("answerCallbackQuery", callback_query_id=cq["id"],
                       text="🗑️ Ya no lo vigilo" if quitada else "Ya estaba quitada")
                    tg("editMessageText", chat_id=CHAT_ID, message_id=msg.get("message_id"),
                       text=texto_vigiladas(estado), parse_mode="HTML",
                       disable_web_page_preview="true", reply_markup=teclado_vigiladas(estado))
                    continue
                if d.startswith("d:"):
                    quitado = estado.get("seguidos", {}).pop(d[2:], None)
                    tg("answerCallbackQuery", callback_query_id=cq["id"],
                       text="🗑️ Ya no lo sigo" if quitado else "Ya estaba quitado")
                    tg("editMessageText", chat_id=CHAT_ID, message_id=msg.get("message_id"),
                       text=texto_productos(estado), parse_mode="HTML",
                       disable_web_page_preview="true", reply_markup=teclado_productos(estado))
                    continue
                if d.startswith("c:") and d[2:].isdigit() and int(d[2:]) < len(CATEGORIAS):
                    feed = CATEGORIAS[int(d[2:])][1]
                    p["categorias"][feed] = not p["categorias"][feed]
                elif d == "x":
                    p["chollazos"] = not p["chollazos"]
                elif d == "i":
                    p["apps_ios"] = not p["apps_ios"]
                elif d == "n":
                    p["silencio"] = not p["silencio"]
                elif d == "s":
                    p["resumen"] = not p["resumen"]
                elif d in ("all", "none"):
                    for _, feed in CATEGORIAS:
                        p["categorias"][feed] = d == "all"
                menus.add(msg.get("message_id"))
                tg("answerCallbackQuery", callback_query_id=cq["id"], text="✅ Cambiado")
            elif "message" in u:
                m = u["message"]
                if str(m.get("chat", {}).get("id")) != CHAT_ID:
                    continue
                cambios = True
                texto = (m.get("text") or "").strip()
                cmd = texto.split()[0].lower().split("@")[0] if texto else ""
                if cmd in ("/start", "/categorias", "/menu", "/filtros"):
                    enviar_menu(p)
                elif cmd == "/umbral":
                    partes = texto.split()
                    v = a_numero(partes[1].replace("%", "")) if len(partes) > 1 else None
                    if v and 1 <= v <= 99:
                        p["umbral"] = v
                        telegram(f"✅ Hecho: te avisaré desde el {v:.0f}% de descuento.")
                    else:
                        telegram("Escríbelo así, por ejemplo: /umbral 85")
                elif cmd == "/estado":
                    telegram(resumen(p))
                elif cmd == "/diagnostico":
                    diagnostico(estado)
                elif cmd == "/ofertas":
                    if re.search(r"lista|mensajes", texto, re.I):
                        listar_ofertas(estado, todas="todas" in texto.lower())
                    else:
                        enviar_muro(estado)
                elif cmd in ("/productos", "/seguimiento"):
                    enviar_productos(estado)
                elif cmd == "/excluir":
                    partes = texto.split(None, 1)
                    if len(partes) > 1:
                        excluir_palabra(estado, partes[1])
                    else:
                        enviar_excluidas(estado)
                elif cmd == "/vigilar":
                    partes = texto.split(None, 1)
                    if len(partes) > 1:
                        vigilar_palabra(estado, partes[1])
                    else:
                        enviar_vigiladas(estado)
                elif cmd == "/buscar":
                    partes = texto.split(None, 1)
                    if len(partes) > 1:
                        buscar_ofertas(estado, partes[1])
                    else:
                        telegram("Escríbelo así, por ejemplo: /buscar lego")
                elif extraer_enlace_amazon(texto):
                    seguir_producto(estado, texto)
                elif cmd == "/seguir":
                    telegram("Mándame el enlace del producto de Amazon, por ejemplo:\n"
                             "/seguir https://www.amazon.es/dp/B0XXXXXXX 25")
                elif texto:
                    telegram(AYUDA)
        except Exception as ex:
            print(f"Error procesando el update {u.get('update_id')}: {ex}")
    for mid in menus:
        if mid:
            tg("editMessageText", chat_id=CHAT_ID, message_id=mid, text=texto_menu(p),
               parse_mode="HTML", reply_markup=teclado(p))
    if menus:
        tg("setChatMenuButton", chat_id=CHAT_ID, menu_button={
            "type": "web_app", "text": "Ofertas", "web_app": {"url": url_muro(p)}})
    estado["tg_offset"] = offset
    return cambios


NOVEDADES = {
    2: ("🆕 <b>Novedad: filtro por departamentos</b>\n"
        "Ahora puedes elegir de qué departamentos quieres avisos, y recibir "
        f"siempre los chollazos de más del {UMBRAL_CHOLLAZOS:.0f}%."),
    3: ("🆕 <b>Novedad: apps de iOS gratis</b>\n"
        "Te avisaré cuando una app de pago de la App Store se ponga gratis (-100%). "
        "Puedes desactivarlo en el menú con el botón 📱."),
    4: ("🆕 <b>Ahora respondo al instante</b>\n"
        "Los botones del menú y los comandos funcionan en el momento. "
        "Los botones que pulsaste antes no se han aplicado: usa este menú nuevo."),
    5: ("🆕 <b>Nuevo comando /ofertas</b>\n"
        "Te enseña todas las ofertas de Amazon publicadas ahora mismo, de mayor a menor "
        "descuento, con enlace directo a Amazon."),
    6: ("🆕 <b>Novedad: sigue productos de Amazon</b>\n"
        "En la app de Amazon abre un producto, pulsa <b>Compartir → Telegram</b> y elige este bot "
        "(o pega aquí el enlace). Te avisaré en cuanto aparezca en oferta.\n"
        "Si quieres un precio máximo, ponlo detrás del enlace (ej. <i>enlace 25</i>).\n"
        "Para verlos o quitarlos: /productos"),
    7: ("ℹ️ Los productos que sigues te avisarán cuando aparezcan en oferta en Chollometro."),
    8: ("🆕 <b>Ofertas con foto y por departamentos</b>\n"
        "/ofertas ahora te las enseña agrupadas por departamento, con la foto de cada producto "
        "y un botón para abrirlo en Amazon. Solo salen tus departamentos marcados; "
        "para verlas todas escribe /ofertas todas."),
    11: ("🆕 <b>Mejoras: tope en /vigilar, /excluir y más</b>\n"
         "• /vigilar lego 40: avísame solo si cuesta 40 € o menos.\n"
         "• /excluir fundas: no me avises nunca de eso.\n"
         "• /buscar ahora mira los últimos 30 días.\n"
         "• Los chollazos del 95%+ se verifican antes de avisar, hay silencio "
         "de 23:00 a 8:00 (salvo chollazos) y resumen diario a las 21:00. "
         "Todo se puede apagar en /categorias."),
    10: ("🆕 <b>Buscador y alertas por palabra</b>\n"
         "Ahora puedes escribir /buscar lego para ver solo los chollos de eso, "
         "y /vigilar lego para que te avise en cuanto salga un chollo nuevo de eso, "
         "aunque no llegue a tu umbral."),
    9: ("🆕 <b>Muro de ofertas</b>\n"
        "Ahora las ofertas se ven en un muro de fotos: toca el botón <b>Ofertas</b> que tienes al lado "
        "del cuadro de escribir (o escribe /ofertas). Puedes filtrar por departamento y ordenarlas, "
        "y al tocar un producto se abre directamente en Amazon."),
}


def presentar_version(estado):
    previa = estado.get("version", 1)
    if previa >= VERSION or not TOKEN or not CHAT_ID:
        return
    if previa < 4:
        # descarta las pulsaciones que se quedaron sin atender con la versión anterior
        r = tg("getUpdates", offset=-1, timeout=0)
        if r and r.get("ok") and r["result"]:
            estado["tg_offset"] = r["result"][-1]["update_id"] + 1
    tg("setMyCommands", commands=[
        {"command": "categorias", "description": "Elegir departamentos, chollazos y apps iOS"},
        {"command": "umbral", "description": "Cambiar el descuento mínimo (ej. /umbral 85)"},
        {"command": "estado", "description": "Ver tu configuración"},
        {"command": "ofertas", "description": "Muro con las ofertas de Amazon (con foto)"},
        {"command": "buscar", "description": "Buscar ofertas por palabra (ej. /buscar lego)"},
        {"command": "vigilar", "description": "Avisos cuando salga un chollo de una palabra (ej. /vigilar lego)"},
        {"command": "excluir", "description": "No avisar de ofertas con una palabra (ej. /excluir fundas)"},
        {"command": "productos", "description": "Ver y quitar los productos que sigues"},
        {"command": "diagnostico", "description": "Comprobar que todo funciona"},
    ])
    textos = [t for v, t in sorted(NOVEDADES.items()) if previa < v <= VERSION]
    if previa < 6:
        textos = [t for t in textos if t != NOVEDADES[7]]
    telegram("\n\n".join(textos))
    if previa < 6:
        enviar_menu(preferencias(estado))
    tg("setChatMenuButton", chat_id=CHAT_ID, menu_button={
        "type": "web_app", "text": "Ofertas", "web_app": {"url": url_muro(preferencias(estado))}})
    estado["version"] = VERSION


# -------------------------------- Estado ---------------------------------
def cargar_estado():
    # Si el fichero principal está corrupto, se intenta el respaldo antes de
    # rendirse: perder el estado borra preferencias, seguidos y el offset.
    for ruta in (ESTADO, ESTADO.with_name(ESTADO.name + ".bak")):
        try:
            datos = json.loads(ruta.read_text(encoding="utf-8"))
            if isinstance(datos, dict):
                if ruta != ESTADO:
                    print(f"Estado principal ilegible: recuperado desde {ruta.name}")
                return datos
        except Exception as ex:
            print(f"No se pudo leer el estado ({ruta.name}): {ex}")
    print("AVISO: estado no recuperable, se empieza de cero.")
    return {"vistos": [], "fallando": False, "iniciado": False}


def _escribir_atomico(ruta, texto):
    """Escribe en un temporal de la misma carpeta y lo renombra: si el proceso
    muere a mitad, el fichero bueno anterior queda intacto."""
    tmp = ruta.with_name(ruta.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(texto)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, ruta)


def guardar_estado(estado):
    estado["vistos"] = estado.get("vistos", [])[-MAX_VISTOS:]
    texto = json.dumps(estado, ensure_ascii=False, indent=0)
    _escribir_atomico(ESTADO, texto)
    try:  # respaldo local por si el principal se corrompe en otra escritura
        _escribir_atomico(ESTADO.with_name(ESTADO.name + ".bak"), texto)
    except Exception as ex:
        print("No se pudo guardar el respaldo del estado:", ex)


# --------------------- Hora, silencio, resumen y chollazos ----------------
try:
    from zoneinfo import ZoneInfo
    _TZ = ZoneInfo("Europe/Madrid")
except Exception:
    _TZ = None


def ahora_local():
    return datetime.datetime.now(_TZ) if _TZ else datetime.datetime.now()


def silencio_activo(p):
    if not p.get("silencio", True):
        return False
    h = ahora_local().hour
    return h >= 23 or h < 8


def verificar_chollazo(o, desc):
    """Contrasta un descuentazo con los precios reales de la página de la oferta.

    Devuelve (descuento_a_usar, precio_a_usar, es_chollazo_confirmado).
    Si la página no da precios, no hay prueba en contra y se acepta el del feed.
    """
    vd, va = descuento_desde_pagina(o)
    if vd is None:
        return desc, None, True
    if vd >= UMBRAL_CHOLLAZOS:
        return vd, va, True
    if desc - vd >= 15:
        print(f"Descuento inflado en «{o['titulo'][:60]}»: feed {desc}% vs página {vd}%")
        return vd, va, False
    return vd, va, False


def registrar_resumen(estado, o, desc, precio):
    hoy = ahora_local().date().isoformat()
    if estado.get("del_dia_fecha") != hoy:
        estado["del_dia"], estado["del_dia_fecha"] = [], hoy
    estado["del_dia"].append({"t": o["titulo"][:150], "d": desc, "p": precio,
                               "u": enlaces(o)[0]})
    estado["del_dia"] = sorted(estado["del_dia"],
                               key=lambda x: (x["d"] is None, -(x["d"] or 0)))[:20]


def quiza_resumen_diario(estado):
    p = preferencias(estado)
    if not p.get("resumen", True):
        return False
    ahora = ahora_local()
    hoy = ahora.date().isoformat()
    if ahora.hour < 21 or estado.get("ultimo_resumen") == hoy:
        return False
    estado["ultimo_resumen"] = hoy
    items = estado.get("del_dia", []) if estado.get("del_dia_fecha") == hoy else []
    estado["del_dia"] = []
    if not items:
        return True
    e = html.escape
    lineas = ["📋 <b>Lo mejor de hoy</b>"]
    for x in items[:5]:
        d = f"-{x['d']:.0f}% · " if x.get("d") is not None else ""
        pr = f" · {euros(x['p'])}" if x.get("p") is not None else ""
        lineas.append(f'🔥 {d}<a href="{x["u"]}">{e(x["t"])}</a>{pr}')
    telegram("\n".join(lineas))
    return True


# --------------------------------- Main ----------------------------------
def es_de_tienda(o):
    base = f"{o['tienda']} {o['titulo']} {o['link']}"
    if not o["tienda"]:
        base += " " + o["texto"]
    return TIENDA in base.lower()


def excluido(o, estado=None):
    t = o["titulo"].lower()
    palabras = list(EXCLUIR)
    if estado:
        palabras += [x.lower() for x in estado.get("excluidas", [])]
    return any(pal in t for pal in palabras)


def texto_excluidas(estado):
    excluidas = estado.get("excluidas", [])
    if not excluidas:
        return ("🚫 <b>No has excluido ninguna palabra.</b>\n"
                "Escribe /excluir seguido de una palabra, por ejemplo <i>/excluir fundas</i>, "
                "y nunca te avisaré de ofertas que la lleven en el título.")
    lineas = [f"🚫 <b>Palabras excluidas ({len(excluidas)})</b>"]
    lineas += [f"{i}. {html.escape(x)}" for i, x in enumerate(excluidas, 1)]
    lineas.append("\n<i>Toca ❌ para quitar una exclusión.</i>")
    return "\n".join(lineas)


def enviar_excluidas(estado):
    filas = [[{"text": f"❌ {i}. {x[:30]}", "callback_data": f"e:{i - 1}"}]
             for i, x in enumerate(estado.get("excluidas", []), 1)]
    telegram(texto_excluidas(estado),
             reply_markup={"inline_keyboard": filas}, disable_web_page_preview="true")


def excluir_palabra(estado, palabra):
    palabra = " ".join(palabra.split())[:40]
    excluidas = estado.setdefault("excluidas", [])
    if any(x.lower() == palabra.lower() for x in excluidas):
        telegram(f"🚫 Ya tenías excluido <b>{html.escape(palabra)}</b>.")
        return
    excluidas.append(palabra)
    telegram(f"🚫 <b>Excluido «{html.escape(palabra)}»</b>\n"
             "No te avisaré de ofertas que lo lleven en el título.\n"
             "Para ver o quitar exclusiones: /excluir")


def leer_ofertas():
    ofertas, errores = {}, []
    for url in FEEDS:
        try:
            for o in leer_feed(url):
                ofertas.setdefault(o["id"], o)
        except Exception as ex:
            errores.append(f"{url} → {ex}")
            print("Error leyendo", url, "→", ex)
    return list(ofertas.values()), errores


def diagnostico(estado):
    p = preferencias(estado)
    ofertas, errores = leer_ofertas()
    if not ofertas:
        telegram("⚠️ <b>No he podido leer las ofertas.</b>\n"
                 + html.escape("\n".join(errores))[:900])
        return
    de_tienda = [o for o in ofertas if es_de_tienda(o) and not excluido(o, estado)]
    apps = [o for o in ofertas if es_app_ios(o) and es_gratis(o)]
    res = analizar(de_tienda)
    con_desc = sorted([r for r in res if r[1] is not None], key=lambda r: r[1], reverse=True)
    por_cat = {}
    for o in de_tienda:
        c = nombre_corto(categoria_de(o))
        por_cat[c] = por_cat.get(c, 0) + 1
    msg = ["🧪 <b>Diagnóstico del bot</b>",
           f"Ofertas leídas: {len(ofertas)}",
           f"De {TIENDA.capitalize()}: {len(de_tienda)}",
           f"Con descuento detectado: {len(con_desc)}",
           f"Superan tu umbral del {p['umbral']:.0f}%: {sum(1 for r in con_desc if r[1] >= p['umbral'])}",
           f"Apps iOS gratis ahora: {len(apps)}",
           "Por departamento: " + html.escape(", ".join(
               f"{c} {n}" for c, n in sorted(por_cat.items(), key=lambda x: -x[1])))]
    if de_tienda:
        traza = []
        directo, _ = enlaces(de_tienda[0], traza=traza)
        print("Traza del enlace directo:", " -> ".join(traza))
        if es_tienda_final(directo):
            msg.append("Enlace directo a Amazon: ✅ funciona")
            asin = asin_de(directo)
            if asin:
                precio, _, motivo = leer_amazon(asin, urllib.parse.urlparse(directo).netloc)
                print("Lectura de Amazon:", asin, precio, motivo)
                msg.append("Lectura de precios en Amazon: " + (f"✅ funciona ({euros(precio)})" if precio
                           else "⚠️ " + html.escape(motivo or "sin datos")))
        else:
            msg.append("Enlace directo a Amazon: ⚠️ no disponible ("
                       + html.escape(traza[-1] if traza else "?")[:80] + ")")
    if errores:
        msg.append("Fuentes con error: " + html.escape("; ".join(errores))[:400])
    if con_desc:
        msg.append("\n<b>Los 5 mayores descuentos ahora mismo:</b>")
        for o, d, a in con_desc[:5]:
            msg.append(f'• -{d:.0f}% <a href="{html.escape(enlaces(o)[0], quote=True)}">'
                       f'{html.escape(o["titulo"][:70])}</a>')
    msg.append("\n<i>Esto es solo una comprobación. Para ver todas las ofertas de Amazon "
               "publicadas ahora mismo, escribe /ofertas.</i>")
    telegram("\n".join(msg), disable_web_page_preview="true")


def listar_ofertas(estado, todas=False):
    """Envía las ofertas de Amazon de ahora, agrupadas por departamento y con foto."""
    p = preferencias(estado)
    telegram("⏳ Buscando las ofertas de Amazon de ahora mismo…")
    ofertas, errores = leer_ofertas()
    de_tienda = [o for o in ofertas if es_de_tienda(o) and not excluido(o, estado)]
    if not de_tienda:
        telegram("No hay ofertas de Amazon publicadas en este momento." if ofertas else
                 "⚠️ No he podido leer las ofertas ahora mismo. Prueba en unos minutos.")
        return
    grupos = {}
    for o, d, a in analizar(de_tienda):
        grupos.setdefault(categoria_de(o), []).append((o, d, a))
    orden = [feed for _, feed in CATEGORIAS if feed in grupos]
    ocultas = [] if todas else [f for f in orden if not p["categorias"].get(f, True)]
    orden = [f for f in orden if f not in ocultas]
    total = sum(len(grupos[f]) for f in orden)
    resumen = [f"🛒 <b>{total} ofertas de Amazon ahora mismo</b>, por departamento:"]
    resumen += [f"• {html.escape(nombre_corto(f))}: {len(grupos[f])}" for f in orden]
    if ocultas:
        n = sum(len(grupos[f]) for f in ocultas)
        resumen.append(f"\n<i>He ocultado {n} de departamentos que tienes desmarcados. "
                       "Para verlas también: /ofertas todas</i>")
    telegram("\n".join(resumen))
    enviadas = 0
    for f in orden:
        if enviadas >= 40:
            telegram("<i>Hay más ofertas, pero corto aquí para no llenarte el chat.</i>")
            break
        lista = sorted(grupos[f], key=lambda r: (r[1] is None, -(r[1] or 0)))
        telegram(f"📂 <b>{html.escape(nombre_corto(f))}</b> · {len(lista)} "
                 f"oferta{'s' if len(lista) != 1 else ''}")
        for o, d, a in lista[:40 - enviadas]:
            cabecera = " · ".join(x for x in (f"<b>-{d:.0f}%</b>" if d is not None else "",
                                                f"<b>{euros(a)}</b>" if a is not None else "") if x)
            texto = (cabecera + "\n" if cabecera else "") + html.escape(o["titulo"][:300])
            enviar(texto, imagen_producto(o), botones_oferta(o))
            enviadas += 1


def revisar_ofertas(estado):
    p = preferencias(estado)
    vistos = set(estado["vistos"])
    ofertas, errores = leer_ofertas()

    if not ofertas:
        if not estado.get("fallando"):
            telegram("⚠️ <b>No he podido leer las ofertas.</b>\n"
                     + html.escape("\n".join(errores))[:900])
        estado["fallando"] = True
        return
    if estado.get("fallando"):
        telegram("✅ Vuelvo a leer ofertas con normalidad.")
        estado["fallando"] = False
    fallidas = set()   # ids cuyo aviso no salió: no se marcan como vistas
    retenidas = set()  # ids en espera por horas de silencio: tampoco se marcan

    de_tienda = [o for o in ofertas if es_de_tienda(o) and not excluido(o, estado)]
    apps = [o for o in ofertas if es_app_ios(o) and es_gratis(o)]
    try:
        actualizar_muro(de_tienda, apps)
    except Exception as ex:
        print("Error actualizando el muro:", ex)

    if not estado.get("iniciado"):
        telegram(f"✅ <b>Bot activado</b>\nHe leído {len(ofertas)} ofertas "
                 f"({len(de_tienda)} de {TIENDA.capitalize()}). Te avisaré en cuanto "
                 f"aparezca un descuento del {p['umbral']:.0f}% o más.")
        estado["iniciado"] = True
    else:
        nuevas = [o for o in de_tienda if o["id"] not in vistos]
        try:
            avisos_seguidos_en_chollometro(estado, nuevas)
        except Exception as ex:
            print("Error comprobando productos seguidos en Chollometro:", ex)
        if not p["chollazos"]:
            nuevas = [o for o in nuevas if p["categorias"].get(categoria_de(o), True)]
        vigiladas = vigiladas_norm(estado)
        silencio = silencio_activo(p)
        for o, d, a in analizar(nuevas):
            cat = categoria_de(o)
            palabra = next((v["q"] for v in vigiladas
                            if coincide_palabra(v["q"], o)
                            and not (v.get("max") and a is not None and a > v["max"])
                            and not (v.get("max") and a is None and o["precio"] is not None
                                     and o["precio"] > v["max"])), None)
            es_candidato_chollazo = (d is not None and p["chollazos"]
                                     and d >= UMBRAL_CHOLLAZOS)
            # En horas de silencio solo pasan los (posibles) chollazos; el resto
            # no se marca como visto y se avisará cuando termine el silencio.
            if silencio and not es_candidato_chollazo:
                if palabra or (d is not None and p["categorias"].get(cat, True)
                               and d >= p["umbral"]):
                    retenidas.add(o["id"])
                continue
            avisado = False
            if es_candidato_chollazo:
                dv, av, confirmado = verificar_chollazo(o, d)
                if confirmado:
                    avisado = True
                    if avisar_oferta(o, dv, av if av is not None else a, cat, chollazo=True):
                        registrar_resumen(estado, o, dv, av if av is not None else a)
                    else:
                        fallidas.add(o["id"])
                else:
                    d, a = dv, (av if av is not None else a)  # sigue como oferta normal
            if not avisado:
                if d is not None and p["categorias"].get(cat, True) and d >= p["umbral"]:
                    if avisar_oferta(o, d, a, cat):
                        registrar_resumen(estado, o, d, a)
                    else:
                        fallidas.add(o["id"])
                elif palabra:
                    # Alerta por palabra: avisa aunque no llegue al umbral ni sea
                    # de un departamento marcado, y sin duplicar si ya salió arriba.
                    if avisar_oferta_palabra(o, d, a, cat, palabra):
                        registrar_resumen(estado, o, d, a)
                    else:
                        fallidas.add(o["id"])
        if p["apps_ios"]:
            for o in apps:
                if o["id"] not in vistos:
                    if not avisar_app(o, precio_anterior(o)):
                        fallidas.add(o["id"])

    for o in ofertas:
        if o["id"] not in vistos and o["id"] not in fallidas and o["id"] not in retenidas:
            estado["vistos"].append(o["id"])
            vistos.add(o["id"])
    if fallidas:
        print(f"{len(fallidas)} aviso(s) no se pudieron enviar; se reintentarán.")
    if retenidas:
        print(f"{len(retenidas)} aviso(s) en espera por horas de silencio.")


# --------------------------- GitHub (estado y relanzar) -------------------
EN_GITHUB = bool(os.environ.get("GITHUB_ACTIONS"))


def git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True)


def git_guardar():
    """Sube vistos.json al repositorio para no perder el estado."""
    if not EN_GITHUB:
        return
    git("config", "user.name", "bot-chollos")
    git("config", "user.email", "bot-chollos@users.noreply.github.com")
    git("add", "vistos.json")
    respaldo = ESTADO.with_name(ESTADO.name + ".bak")
    if respaldo.exists():
        git("add", respaldo.name)   # que el respaldo también sobreviva entre tandas
    if MURO.exists():
        git("add", "ofertas.json")
    if HISTORIAL.exists():
        git("add", "historial.json")
    if git("diff", "--staged", "--quiet").returncode == 0:
        return
    git("commit", "-q", "-m", "Actualiza estado")
    git("pull", "--rebase", "-q", "origin", "main")
    r = git("push", "-q", "origin", "HEAD:main")
    if r.returncode:
        print("No se pudo subir el estado:", r.stderr[-300:])


def huella_codigo(ref):
    return git("rev-parse", f"{ref}:bot.py").stdout.strip() + \
        git("rev-parse", f"{ref}:.github/workflows/alertas.yml").stdout.strip()


def codigo_cambiado(huella_inicial):
    if not EN_GITHUB:
        return False
    git("fetch", "-q", "origin", "main")
    return huella_codigo("origin/main") not in ("", huella_inicial)


def relanzar():
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        return
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/actions/workflows/alertas.yml/dispatches",
        data=json.dumps({"ref": "main", "inputs": {"modo": "normal"}}).encode(),
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "User-Agent": "chollos-bot"}, method="POST")
    try:
        urllib.request.urlopen(req, timeout=20)
        print("Siguiente tanda programada.")
    except Exception as e:
        print("No se pudo relanzar:", e)


# --------------------------------- Main ----------------------------------
def main():
    estado = cargar_estado()
    estado.setdefault("vistos", [])

    if MODO == "diagnostico":
        diagnostico(estado)   # no toca Telegram ni el estado del bot en marcha
        return

    huella = huella_codigo("HEAD") if EN_GITHUB else ""
    presentar_version(estado)
    guardar_estado(estado)
    git_guardar()

    inicio = time.time()
    ultimo_feed = ultimo_guardado = ultima_comprobacion = 0.0
    while time.time() - inicio < DURACION:
        ahora = time.time()
        if ahora - ultimo_feed >= INTERVALO:
            try:
                revisar_ofertas(estado)
            except Exception as ex:
                print("Error revisando ofertas:", ex)
            try:
                comprobar_precios(estado)
            except Exception as ex:
                print("Error comprobando precios:", ex)
            guardar_estado(estado)
            ultimo_feed = time.time()
        try:
            if quiza_resumen_diario(estado):
                guardar_estado(estado)
        except Exception as ex:
            print("Error en el resumen diario:", ex)
        if ahora - ultimo_guardado >= 6 * 3600:
            # Red de seguridad: el estado se sube al empezar, al terminar y
            # cuando cambian preferencias/seguidos/vigiladas, no cada 15 min.
            git_guardar()
            ultimo_guardado = time.time()
        if ahora - ultima_comprobacion >= 600:
            ultima_comprobacion = time.time()
            if codigo_cambiado(huella):
                print("Hay una versión nueva del bot: reinicio para cargarla.")
                break
        espera = int(max(1, min(50, INTERVALO - (time.time() - ultimo_feed))))
        try:
            cambios = procesar_telegram(estado, espera)
        except Exception as ex:
            print("Error atendiendo Telegram:", ex)
            cambios = False
            time.sleep(5)
        if cambios:
            guardar_estado(estado)
            git_guardar()
            ultimo_guardado = time.time()

    guardar_estado(estado)
    git_guardar()
    relanzar()


if __name__ == "__main__":
    main()
    # en modo bucle un fallo puntual de Telegram no debe marcar la tanda como fallida
    sys.exit(1 if fallo_telegram and MODO == "diagnostico" else 0)
