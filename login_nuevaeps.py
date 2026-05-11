"""
=============================================================================
  Nueva EPS - Bot de Consulta de Estado de Afiliación
  Versión    : 2.2.0  (FlareSolverr Edition)
  Descripción: Automatiza el flujo completo en el portal de Nueva EPS:
               Login → Servicios → IPS → Autorizaciones → Estado Afiliación
               → Consulta de afiliado → Extracción y visualización de datos.

  Características:
    ✔ Bypass de Cloudflare vía FlareSolverr (sin Docker — proceso nohup)
    ✔ Inyección automática de cookies CF en Playwright
    ✔ Anti-detección adicional con playwright-stealth + init scripts
    ✔ Simulación de comportamiento humano (delays, movimiento de mouse)
    ✔ Persistencia de sesión (session.json) para evitar re-login innecesario
    ✔ Solicitud interactiva del afiliado a consultar (tipo doc + número)
    ✔ Extracción completa de datos del afiliado
    ✔ Resultados impresos en consola y guardados en JSON con timestamp

  Requisitos:
    pip install playwright playwright-stealth python-dotenv aiohttp
    playwright install chromium
    # FlareSolverr corriendo en localhost:8191 (ver instrucciones DEPLOY.txt)
=============================================================================
"""

import asyncio
import json
import os
import random
import sys
from datetime import datetime
from pathlib import Path

import aiohttp
from dotenv import load_dotenv, set_key, unset_key
from playwright.async_api import (
    async_playwright,
    BrowserContext,
    Page,
    TimeoutError as PlaywrightTimeoutError,
    Error as PlaywrightError,
)

# playwright-stealth: complemento adicional (opcional si CF sigue bloqueando)
try:
    from playwright_stealth import stealth_async
    STEALTH_AVAILABLE = True
except ImportError:
    STEALTH_AVAILABLE = False

# ---------------------------------------------------------------------------
# Rutas y configuración global
# ---------------------------------------------------------------------------

BASE_DIR     = Path(__file__).parent
ENV_PATH     = BASE_DIR / ".env"
SESSION_FILE = BASE_DIR / "session.json"       # Cookies/estado Playwright
RESULTS_DIR  = BASE_DIR / "resultados"         # Carpeta de resultados JSON
RESULTS_DIR.mkdir(exist_ok=True)

load_dotenv(dotenv_path=ENV_PATH)

# URLs del portal
PORTAL_URL   = "https://portal.nuevaeps.com.co/Portal/home.jspx"
PORTAL_HOST  = "https://portal.nuevaeps.com.co"

# Timeout general para todas las operaciones (ms)
DEFAULT_TIMEOUT = 60_000  # 60 segundos

# Timeout para esperar que Cloudflare libere el challenge (ms)
CLOUDFLARE_TIMEOUT = 30_000  # 30 segundos

# ---------------------------------------------------------------------------
# FlareSolverr — servidor local que resuelve challenges de Cloudflare
# Instalar y ejecutar en el VPS (ver instrucciones al pie del script)
# ---------------------------------------------------------------------------
FLARE_URL     = os.getenv("FLARESOLVERR_URL", "http://localhost:8191/v1")
FLARE_TIMEOUT = 120  # segundos que FlareSolverr espera para resolver el CF challenge

# User-Agent de Chrome real — se sobreescribe con el que devuelva FlareSolverr
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

# ---------------------------------------------------------------------------
# IPS configurada para esta cuenta (ajustar si cambia)
# ---------------------------------------------------------------------------
# Texto exacto de la opción en el select de IPS principal
IPS_LABEL      = "SUBSIDIADO-IPSI WAYUU TALATSHI"
# Texto exacto de la opción en el select de sucursal IPS
SUCURSAL_LABEL = "SUBSIDIADO-IPSI WAYUU TALATSHI"

# ---------------------------------------------------------------------------
# Selectores CSS del formulario de LOGIN
# Los dos puntos (:) en los IDs de JSF/ICEfaces deben escaparse como \\:
# ---------------------------------------------------------------------------
SEL_LOGIN_TIPO_ID = "#loginForm\\:tipoId"
SEL_LOGIN_USUARIO = "#loginForm\\:id"
SEL_LOGIN_CLAVE   = "#loginForm\\:clave"
SEL_LOGIN_BOTON   = "#loginForm\\:loginButton"   # <input type="image">

# ---------------------------------------------------------------------------
# Selectores del flujo de navegación post-login
# REGLA: Nunca usar j_id* (dinámicos). Usar name$=, src*= o texto visible.
# ---------------------------------------------------------------------------
SEL_TAB_SERVICIOS    = "#tabServicios"              # ID estable en la imagen del tab
SEL_DIV_AUTOR        = "div[onclick*='option1161']" # onclick contiene ID de opción estable

# Selects de IPS — el sufijo del name es estable aunque el prefijo j_id cambie
SEL_SELECT_IPS       = "select[name$=':ips']"       # name termina en :ips
SEL_SELECT_SUCURSAL  = "select[name$=':sucIps']"    # name termina en :sucIps
# Botón Aceptar de selección IPS — src contiene nombre de imagen estable
SEL_BOTON_ACEPTAR_IPS = "input[src*='btnAceptar'][type='image']"

# ---------------------------------------------------------------------------
# Selectores del formulario de consulta de afiliado
# Usamos name$= igual que con IPS para evitar prefijos dinámicos
# ---------------------------------------------------------------------------
SEL_CONSUL_TIPO_DOC = "select[name$=':solTipdoc']"
SEL_CONSUL_NUM_DOC  = "input[name$=':itNumdoc']"
SEL_CONSUL_ACEPTAR  = "input[name$=':cbQAfil'][type='image']"

# ---------------------------------------------------------------------------
# Mapa de tipo de documento → valor en el select de consulta
# ---------------------------------------------------------------------------
TIPO_DOC_MAP: dict[str, str] = {
    "AS": "9",  "CC": "3",  "CD": "10", "CE": "1",
    "CN": "11", "ME": "7",  "NT": "4",  "NU": "8",
    "PE": "13", "PS": "6",  "PT": "15", "RC": "5",
    "SC": "12", "TI": "2",
}

# ---------------------------------------------------------------------------
# Campos a extraer de la página de resultado
# Label descriptivo → ID del input en el DOM
# Nota: los IDs j_id* son generados por ICEfaces; pueden variar si el servidor
#       cambia. Se usa el ID como selector primario y el label como fallback.
# ---------------------------------------------------------------------------
CAMPOS_RESULTADO: dict[str, str] = {
    "Fecha/Hora Consulta":   "appForm:j_id93",
    "Tipo Identificación":   "appForm:j_id98",
    "Identificación":        "appForm:j_id103",
    "Nombre Usuario":        "appForm:j_id108",
    "Estado Afiliación":     "appForm:j_id113",
    "Fecha Nacimiento":      "appForm:j_id118",
    "Edad":                  "appForm:j_id123",
    "Sexo":                  "appForm:j_id128",
    "Dirección Residencia":  "appForm:j_id133",
    "Departamento":          "appForm:j_id138",
    "Municipio":             "appForm:j_id143",
    "Teléfono":              "appForm:j_id148",
    "Tipo Afiliado":         "appForm:j_id153",
    "Categoría Afiliado":    "appForm:j_id158",
    "Semanas Cotizadas":     "appForm:j_id164",
    "IPS Primaria":          "appForm:j_id169",  # <textarea>
}


# ===========================================================================
# Clase principal
# ===========================================================================

class NuevaEPSBot:
    """
    Automatiza el flujo completo de consulta de Estado de Afiliación en
    el portal de Nueva EPS, con persistencia de sesión entre ejecuciones.
    """

    def __init__(self, usuario: str, clave: str, headless: bool = True, api_mode: bool = False):
        self.usuario  = usuario
        self.clave    = clave
        self.headless = headless
        # api_mode=True: lanza excepciones en vez de sys.exit() y omite
        # _imprimir_resultado / _guardar_resultado_json (efectos de CLI).
        self.api_mode = api_mode

    # -----------------------------------------------------------------------
    # MÉTODO PRINCIPAL
    # -----------------------------------------------------------------------

    async def ejecutar(self, tipo_doc: str, num_doc: str) -> dict:
        """
        Orquesta todo el flujo con dos rutas posibles:

        RUTA RÁPIDA (sin navegar todo el menú):
          Si existe session_meta.json con una URL de consulta válida, navega
          directamente al formulario en ~2 segundos.

        RUTA COMPLETA (primera vez o sesión expirada):
          Login → Servicios → IPS → Autorizaciones → Estado Afiliación
          Al terminar, guarda la URL para futuras ejecuciones.

        Args:
            tipo_doc : Código del tipo de documento (ej: "CC", "PT").
            num_doc  : Número del documento del afiliado a consultar.

        Returns:
            Diccionario con los datos extraídos del afiliado.
        """
        async with async_playwright() as p:
            browser = await self._iniciar_navegador(p)
            datos: dict = {}

            try:
                # ── PASO 0: Resolver Cloudflare vía FlareSolverr ──────────
                # FlareSolverr abre un navegador real internamente, resuelve
                # el challenge JS/Turnstile y nos devuelve las cookies válidas.
                # Las inyectamos en el contexto de Playwright ANTES de navegar,
                # así Playwright llega al portal ya con las cookies CF activas.
                cf_cookies, cf_user_agent = await self._resolver_cloudflare_via_flaresolverr(
                    PORTAL_URL
                )

                # ── Crear contexto con cookies CF ya inyectadas ───────────
                context = await self._cargar_contexto(
                    browser,
                    cf_user_agent=cf_user_agent,
                    cf_cookies=cf_cookies,
                )
                page    = await context.new_page()
                page.set_default_timeout(DEFAULT_TIMEOUT)

                formulario_listo = False

                # ── RUTA RÁPIDA: navegar directo a la URL de consulta ─────
                url_guardada = self._leer_url_consulta()
                if url_guardada:
                    print("⚡ Intentando acceso directo con URL de sesión guardada...")
                    formulario_listo = await self._intentar_url_directa(page, url_guardada)

                # ── RUTA COMPLETA: login + navegación por menús ───────────
                if not formulario_listo:
                    print("🔄 Iniciando flujo completo (login + navegación)...")

                    sesion_activa = await self._verificar_sesion_activa(page)
                    if not sesion_activa:
                        await self._navegar_al_portal(page)
                        await self._realizar_login(page)
                        await self._guardar_sesion(context)
                    else:
                        print("♻️  Sesión de cookies activa. Se omite el login.")

                    await self._click_tab_servicios(page)
                    await self._click_menu_ips(page)
                    await self._seleccionar_ips_y_sucursal(page)
                    await self._click_autorizaciones(page)
                    await self._click_estado_afiliacion(page)

                # ── Consulta del afiliado ─────────────────────────────────
                datos = await self._consultar_afiliado(page, tipo_doc, num_doc)

                # Guardar la URL del formulario para próximas ejecuciones
                self._guardar_url_consulta(datos.get("_meta", {}).get("url", ""))

                # En modo CLI: imprimir y guardar JSON
                # En modo API: el llamador usa el dict directamente
                if not self.api_mode:
                    self._imprimir_resultado(datos)
                    self._guardar_resultado_json(datos)

            except PlaywrightTimeoutError as e:
                print(f"\n❌ [TIMEOUT] Elemento no cargó a tiempo:\n   {e}")
                self._invalidar_sesion()
                if self.api_mode:
                    raise RuntimeError(f"TIMEOUT: {e}") from e
                sys.exit(1)

            except PlaywrightError as e:
                print(f"\n❌ [PLAYWRIGHT ERROR] {e}")
                if self.api_mode:
                    raise RuntimeError(f"PLAYWRIGHT_ERROR: {e}") from e
                sys.exit(1)

            except Exception as e:
                print(f"\n❌ [ERROR INESPERADO] {type(e).__name__}: {e}")
                if self.api_mode:
                    raise
                sys.exit(1)

            finally:
                await browser.close()
                print("\n🔒 Navegador cerrado.")

            return datos

    # -----------------------------------------------------------------------
    # GESTIÓN DE NAVEGADOR Y SESIÓN
    # -----------------------------------------------------------------------

    async def _iniciar_navegador(self, playwright):
        """Lanza Chromium con flags agresivos para minimizar detección de automatización."""
        print("🚀 Iniciando navegador (modo stealth)...")
        return await playwright.chromium.launch(
            headless=self.headless,
            args=[
                # Anti-detección de automatización
                "--disable-blink-features=AutomationControlled",
                # Requeridos en VPS/Docker sin sandbox de SO
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                # Ocultar indicadores de headless
                "--disable-infobars",
                "--window-size=1366,768",
                "--start-maximized",
                # Simular hardware real (GPU, audio)
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-default-apps",
                # Evitar banners y popups que distraen
                "--disable-extensions",
                "--disable-notifications",
                "--disable-popup-blocking",
                # WebRTC: evitar filtración de IP real del VPS
                "--disable-features=IsolateOrigins",
                "--disable-site-isolation-trials",
            ],
        )

    async def _resolver_cloudflare_via_flaresolverr(
        self, url: str
    ) -> tuple[list, str]:
        """
        Llama a FlareSolverr (proceso local en puerto 8191) para resolver
        el challenge de Cloudflare y obtener las cookies válidas + User-Agent.

        FlareSolverr abre un Chromium real internamente, resuelve el JS/Turnstile
        challenge y devuelve las cookies cf_clearance y __cf_bm que permiten
        navegar el portal sin restricciones.

        Returns:
            (cookies_list, user_agent_string)
            Si FlareSolverr no está disponible, retorna ([], USER_AGENT) y
            el flujo continúa sin bypass (puede fallar si CF sigue activo).
        """
        print("\n🔓 Resolviendo Cloudflare vía FlareSolverr...")
        print(f"   URL objetivo : {url}")
        print(f"   FlareSolverr : {FLARE_URL}")
        print(f"   Timeout      : {FLARE_TIMEOUT}s (FlareSolverr resuelve el challenge)")

        payload = {
            "cmd": "request.get",
            "url": url,
            "maxTimeout": FLARE_TIMEOUT * 1000,  # ms
        }

        try:
            timeout = aiohttp.ClientTimeout(total=FLARE_TIMEOUT + 15)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(FLARE_URL, json=payload) as resp:
                    if resp.status != 200:
                        text = await resp.text()
                        raise RuntimeError(
                            f"FlareSolverr HTTP {resp.status}: {text[:200]}"
                        )
                    data = await resp.json()

            status = data.get("status", "")
            if status != "ok":
                raise RuntimeError(
                    f"FlareSolverr respondió status='{status}': "
                    f"{data.get('message', 'sin detalle')}"
                )

            solution   = data["solution"]
            cookies    = solution.get("cookies", [])
            user_agent = solution.get("userAgent") or USER_AGENT

            cf_names = [c["name"] for c in cookies if "cf" in c["name"].lower()]
            print(f"   ✅ Challenge resuelto. Cookies CF obtenidas: {cf_names or '(ninguna CF, posible que no haya challenge)'}")
            print(f"   🧑 User-Agent: {user_agent[:80]}...")
            return cookies, user_agent

        except aiohttp.ClientConnectorError:
            print("   ⚠️  FlareSolverr NO está corriendo en localhost:8191.")
            print("   ▶  Ejecuta en el VPS: nohup /opt/flaresolverr/flaresolverr &")
            print("   ⚙️  Continuando sin bypass CF (puede fallar si el portal está bloqueado).")
            return [], USER_AGENT

        except Exception as e:
            print(f"   ⚠️  Error llamando FlareSolverr: {e}")
            print("   ⚙️  Continuando sin bypass CF.")
            return [], USER_AGENT

    async def _cargar_contexto(
        self,
        browser,
        cf_user_agent: str = USER_AGENT,
        cf_cookies: list | None = None,
    ) -> BrowserContext:
        """
        Crea un contexto de navegación con:
          - El User-Agent exacto que FlareSolverr usó (CRÍTICO: las cookies CF
            son válidas SOLO con el mismo UA que las generó)
          - La plataforma detectada automáticamente del UA (Linux vs Windows)
          - Las cookies de Cloudflare inyectadas en el contexto
          - Scripts de init que ocultan navigator.webdriver
        Si existe session.json, lo carga para reutilizar cookies ICEfaces.
        """
        # Detectar plataforma del User-Agent para que sec-ch-ua-platform coincida
        # Esto es CRÍTICO: si el UA dice Linux pero el header dice Windows,
        # Cloudflare invalida las cookies cf_clearance inmediatamente.
        if "linux" in cf_user_agent.lower():
            plataforma = '"Linux"'
            # Extraer versión de Chrome del UA para sec-ch-ua
            import re
            m = re.search(r'Chrome/(\d+)', cf_user_agent)
            chrome_ver = m.group(1) if m else "123"
            sec_ch_ua = f'"Google Chrome";v="{chrome_ver}", "Chromium";v="{chrome_ver}", "Not_A Brand";v="24"'
        else:
            plataforma = '"Windows"'
            sec_ch_ua = '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"'

        kwargs = dict(
            user_agent=cf_user_agent,
            viewport={"width": 1366, "height": 768},
            locale="es-CO",
            timezone_id="America/Bogota",
            extra_http_headers={
                "Accept-Language": "es-CO,es;q=0.9,en;q=0.8",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
                "Accept-Encoding": "gzip, deflate, br",
                "sec-ch-ua": sec_ch_ua,
                "sec-ch-ua-mobile": "?0",
                "sec-ch-ua-platform": plataforma,   # Auto-detectado del UA de FlareSolverr
                "Sec-Fetch-Dest": "document",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Site": "none",
                "Sec-Fetch-User": "?1",
                "Upgrade-Insecure-Requests": "1",
            },
        )
        print(f"   🖥️  Plataforma detectada del UA: {plataforma}")

        if SESSION_FILE.exists():
            print(f"   📂 Cargando sesión ICEfaces desde: {SESSION_FILE}")
            kwargs["storage_state"] = str(SESSION_FILE)

        context = await browser.new_context(**kwargs)

        # Inyectar cookies de Cloudflare obtenidas por FlareSolverr
        if cf_cookies:
            cookies_pw = []
            for c in cf_cookies:
                cookie = {
                    "name":     c["name"],
                    "value":    c["value"],
                    "domain":   c.get("domain", ".nuevaeps.com.co"),
                    "path":     c.get("path", "/"),
                    "secure":   c.get("secure", False),
                    "httpOnly": c.get("httpOnly", False),
                }
                ss = c.get("sameSite", "None")
                cookie["sameSite"] = ss if ss in ("Strict", "Lax", "None") else "None"
                if c.get("expirationDate"):
                    cookie["expires"] = int(c["expirationDate"])
                cookies_pw.append(cookie)
            await context.add_cookies(cookies_pw)
            cf_names = [c["name"] for c in cookies_pw if "cf" in c["name"].lower()]
            print(f"   🍪 Cookies CF inyectadas: {cf_names}")

        # Ocultar rastros de automatización
        await context.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
            Object.defineProperty(navigator, 'plugins',   { get: () => [1,2,3,4,5] });
            Object.defineProperty(navigator, 'languages', { get: () => ['es-CO','es','en'] });
            window.chrome = { runtime: {} };
            const _origQuery = window.navigator.permissions.query;
            window.navigator.permissions.query = (p) =>
                p.name === 'notifications'
                    ? Promise.resolve({ state: Notification.permission })
                    : _origQuery(p);
        """)

        return context

    async def _guardar_sesion(self, context: BrowserContext) -> None:
        """Persiste las cookies y localStorage del contexto en session.json."""
        await context.storage_state(path=str(SESSION_FILE))
        print(f"   💾 Cookies guardadas en: {SESSION_FILE}")

    # -----------------------------------------------------------------------
    # GESTIÓN DE URL DE CONSULTA DIRECTA (persistida en .env)
    # -----------------------------------------------------------------------

    def _leer_url_consulta(self) -> str | None:
        """
        Lee la URL de consulta directa desde la variable NUEVAEPS_CONSULTA_URL
        del archivo .env. Retorna None si no existe o está vacía.
        """
        # Recargar .env para obtener el valor más reciente escrito por set_key
        load_dotenv(dotenv_path=ENV_PATH, override=True)
        url = os.getenv("NUEVAEPS_CONSULTA_URL", "").strip()
        guardado_en = os.getenv("NUEVAEPS_URL_GUARDADA_EN", "").strip()
        if url:
            print(f"   📍 URL guardada del: {guardado_en}")
            return url
        return None

    def _guardar_url_consulta(self, url: str) -> None:
        """
        Persiste la URL del formulario (con token de sesión ICEfaces) y el
        timestamp directamente en el archivo .env usando dotenv.set_key().
        Esto centraliza toda la configuración en un solo lugar.
        """
        if not url:
            return
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        set_key(str(ENV_PATH), "NUEVAEPS_CONSULTA_URL",    url)
        set_key(str(ENV_PATH), "NUEVAEPS_URL_GUARDADA_EN", timestamp)
        # Sincronizar en memoria para que la misma ejecución lo vea
        os.environ["NUEVAEPS_CONSULTA_URL"]    = url
        os.environ["NUEVAEPS_URL_GUARDADA_EN"] = timestamp
        print(f"   ⚡ URL de sesión guardada en: {ENV_PATH.name}")

    def _invalidar_sesion(self) -> None:
        """
        Elimina session.json (cookies) y borra las variables de URL del .env
        para forzar un login + navegación completa en el próximo intento.
        """
        # Eliminar archivo de cookies
        if SESSION_FILE.exists():
            SESSION_FILE.unlink()
            print(f"   🗑️  {SESSION_FILE.name} eliminado (sesión inválida).")
        # Borrar variables de URL del .env
        for var in ("NUEVAEPS_CONSULTA_URL", "NUEVAEPS_URL_GUARDADA_EN"):
            unset_key(str(ENV_PATH), var)
            os.environ.pop(var, None)
            print(f"   🗑️  {var} eliminada del .env.")

    async def _intentar_url_directa(self, page: Page, url: str) -> bool:
        """
        Intenta navegar directamente a la URL del formulario de consulta.
        Si el formulario carga correctamente (token válido), retorna True.
        Si el servidor redirige al login o el formulario no aparece
        (token expirado), retorna False para que el flujo completo tome el relevo.

        Args:
            page : Página de Playwright.
            url  : URL directa con token de sesión ICEfaces.

        Returns:
            True si el formulario está disponible, False si el token expiró.
        """
        try:
            print(f"   🌐 Navegando a URL de consulta directa...")
            await page.goto(url, wait_until="networkidle", timeout=20_000)

            # Esperar máx 8 s a que el formulario aparezca (en página o iframe)
            ctx = await self._encontrar_frame(page, SEL_CONSUL_TIPO_DOC, timeout=8.0)

            count = await ctx.locator(SEL_CONSUL_TIPO_DOC).count()
            if count > 0:
                print("   ✅ Formulario accesible directamente. Token válido.")
                return True
            else:
                print("   ⚠️  Formulario no encontrado. Token expirado o sesión cambió.")
                self._invalidar_sesion()
                return False

        except Exception as e:
            print(f"   ⚠️  URL directa falló: {e}")
            self._invalidar_sesion()
            return False


    async def _aplicar_stealth(self, page: Page) -> None:
        """Aplica playwright-stealth a la página para evadir detección de Cloudflare."""
        if STEALTH_AVAILABLE:
            await stealth_async(page)
            print("   🥷 Stealth aplicado a la página.")

    async def _esperar_cloudflare(self, page: Page) -> bool:
        """
        Detecta si Cloudflare está mostrando un challenge y espera a que
        se resuelva automáticamente (Turnstile/JS challenge).

        Returns:
            True  → la página pasó el challenge (URL/título cambiaron).
            False → no se detectó challenge (página normal) o timeout.
        """
        titulo = await page.title()
        url_actual = page.url

        # Indicadores de que Cloudflare interceptó la petición
        cf_signals = [
            "restringido" in titulo.lower(),
            "just a moment" in titulo.lower(),
            "attention required" in titulo.lower(),
            "checking your browser" in titulo.lower(),
            "cf-browser-verification" in url_actual,
        ]

        if not any(cf_signals):
            return False  # No hay challenge activo

        print(f"   ☁️  Cloudflare challenge detectado: '{titulo}'")
        print(f"   ⏳ Esperando resolución automática (máx {CLOUDFLARE_TIMEOUT//1000}s)...")

        try:
            # Esperar a que el título cambie o la URL cambie (challenge resuelto)
            await page.wait_for_function(
                """
                () => {
                    const t = document.title.toLowerCase();
                    return !t.includes('restringido')
                        && !t.includes('just a moment')
                        && !t.includes('attention required')
                        && !t.includes('checking your browser');
                }
                """,
                timeout=CLOUDFLARE_TIMEOUT,
            )
            nuevo_titulo = await page.title()
            print(f"   ✅ Challenge resuelto. Nuevo título: '{nuevo_titulo}'")
            return True

        except PlaywrightTimeoutError:
            print("   ❌ Cloudflare no resolvió el challenge en tiempo.")
            print("   💡 Sugerencia: considera usar FlareSolverr o un proxy residencial.")
            return False

    async def _delay_humano(self, min_ms: int = 500, max_ms: int = 1500) -> None:
        """Pausa aleatoria para simular comportamiento humano."""
        delay = random.uniform(min_ms, max_ms) / 1000
        await asyncio.sleep(delay)

    async def _mover_mouse_random(self, page: Page) -> None:
        """Mueve el mouse a posiciones aleatorias para simular actividad humana."""
        try:
            for _ in range(random.randint(2, 4)):
                x = random.randint(200, 1100)
                y = random.randint(100, 600)
                await page.mouse.move(x, y)
                await asyncio.sleep(random.uniform(0.05, 0.15))
        except Exception:
            pass  # No crítico si falla

    async def _verificar_sesion_activa(self, page: Page) -> bool:
        """
        Navega al portal (con cookies CF ya inyectadas en el contexto)
        y determina si la sesión ICEfaces sigue activa buscando #tabServicios.
        NOTE: Ya NO detectamos challenge de CF aquí — las cookies las
        resolvió FlareSolverr antes de crear el contexto.
        """
        print(f"\n🌐 Verificando sesión en: {PORTAL_URL}")
        try:
            await page.goto(PORTAL_URL, wait_until="domcontentloaded", timeout=DEFAULT_TIMEOUT)
            titulo = await page.title()
            print(f"   📌 Título: '{titulo}'")

            if "restringido" in titulo.lower() or "just a moment" in titulo.lower():
                print("   ⚠️  Portal aún bloqueado por CF. Las cookies CF no fueron suficientes.")
                return False

            # Buscar el tab de Servicios (solo visible si está autenticado)
            tab = page.locator(SEL_TAB_SERVICIOS)
            await tab.wait_for(state="visible", timeout=5_000)
            print("   ✅ Sesión ICEfaces activa.")
            return True
        except Exception:
            return False

    # -----------------------------------------------------------------------
    # FLUJO DE LOGIN
    # -----------------------------------------------------------------------

    async def _navegar_al_portal(self, page: Page) -> None:
        """
        Navega al portal. Las cookies CF ya están inyectadas en el contexto
        por FlareSolverr, por lo que Cloudflare debería dejarnos pasar
        directamente. Solo verificamos que el título sea el del login.
        """
        print(f"\n🌐 Navegando al portal: {PORTAL_URL}")
        await page.goto(PORTAL_URL, wait_until="domcontentloaded", timeout=DEFAULT_TIMEOUT)
        titulo = await page.title()
        print(f"   📌 Título: '{titulo}'")

        if "restringido" in titulo.lower() or "just a moment" in titulo.lower():
            raise PlaywrightError(
                f"Cloudflare sigue bloqueando a pesar de las cookies CF.\n"
                f"  Título: '{titulo}'\n"
                f"  CAUSA: cf_clearance está atada al TLS fingerprint de FlareSolverr,\n"
                f"         que es diferente al de Playwright.\n"
                f"  SOLUCIÓN: Ejecuta el script de enrutamiento de proxy incluido o\n"
                f"            cambia FLARESOLVERR_URL para usar el proxy SOCKS5."
            )

        # Pausa breve antes de interactuar con el formulario
        await self._delay_humano(800, 1500)
        print(f"   ✅ Portal cargado correctamente. Procediendo al login.")

    async def _realizar_login(self, page: Page) -> None:
        """
        Completa el formulario de login con delays humanos entre campos.
        Las cookies CF ya están resueltas por FlareSolverr. Aquí solo
        rellenamos el formulario de autenticación de ICEfaces.
        """
        print("\n🔐 Iniciando login de operador...")

        # 1) Tipo de identificación → CC = valor "3"
        print("   ▸ Tipo de identificación: CC")
        sel_tipo = page.locator(SEL_LOGIN_TIPO_ID)
        await sel_tipo.wait_for(state="visible", timeout=DEFAULT_TIMEOUT)
        await self._delay_humano(300, 700)
        await sel_tipo.select_option(value="3")
        await self._delay_humano(400, 900)

        # 2) Número de usuario (operador del portal) — tipeo carácter a carácter
        print("   ▸ Ingresando usuario...")
        inp_usr = page.locator(SEL_LOGIN_USUARIO)
        await inp_usr.wait_for(state="visible")
        await inp_usr.click()
        await self._delay_humano(200, 500)
        # Tipeo humano: caracter por caracter con delay variable
        for char in self.usuario:
            await inp_usr.type(char, delay=random.uniform(50, 150))
        await self._delay_humano(500, 1000)

        # 3) Contraseña — mismo tipeo humano
        print("   ▸ Ingresando contraseña...")
        inp_clave = page.locator(SEL_LOGIN_CLAVE)
        await inp_clave.wait_for(state="visible")
        await inp_clave.click()
        await self._delay_humano(200, 500)
        for char in self.clave:
            await inp_clave.type(char, delay=random.uniform(60, 180))
        await self._delay_humano(600, 1200)

        # 4) Botón Ingresar (<input type="image" id="loginForm:loginButton">)
        print("   ▸ Haciendo clic en 'Ingresar'...")
        btn = page.locator(SEL_LOGIN_BOTON)
        await btn.wait_for(state="visible")
        # Mover mouse al botón antes de hacer clic (más humano)
        await btn.hover()
        await self._delay_humano(200, 500)
        await btn.click()

        # Esperar respuesta ICEfaces (AJAX)
        try:
            await page.wait_for_load_state("networkidle", timeout=20_000)
        except PlaywrightTimeoutError:
            pass  # ICEfaces puede no disparar networkidle
        print("   ✅ Login completado.")

    # -----------------------------------------------------------------------
    # FLUJO DE NAVEGACIÓN POST-LOGIN
    # -----------------------------------------------------------------------

    async def _click_tab_servicios(self, page: Page) -> None:
        """Hace clic en la pestaña 'Servicios' (img#tabServicios)."""
        print("\n🗂️  Abriendo pestaña 'Servicios'...")
        tab = page.locator(SEL_TAB_SERVICIOS)
        await tab.wait_for(state="visible")
        await tab.click()
        await page.wait_for_load_state("networkidle")
        print("   ✅ Pestaña 'Servicios' activa.")

    async def _click_menu_ips(self, page: Page) -> None:
        """Hace clic en el enlace de menú 'IPS'."""
        print("🏥 Abriendo menú 'IPS'...")
        # Buscar el enlace cuyo texto sea exactamente "IPS" (con espacios/saltos)
        link_ips = page.get_by_role("link", name="IPS")
        await link_ips.wait_for(state="visible")
        await link_ips.click()
        await page.wait_for_load_state("networkidle")
        print("   ✅ Menú 'IPS' abierto.")

    async def _seleccionar_ips_y_sucursal(self, page: Page) -> None:
        """
        Selecciona la IPS principal y luego la sucursal.
        Tras elegir la IPS, ICEfaces ejecuta iceSubmitPartial (AJAX) para cargar
        las sucursales. Esperamos con wait_for_function usando un selector de
        atributo (name$=) que es válido en querySelector — nunca IDs dinámicos.
        Finalmente hace clic en el botón Aceptar para confirmar la selección.
        """
        # 1) Seleccionar IPS principal
        print("🏨 Seleccionando IPS principal...")
        sel_ips = page.locator(SEL_SELECT_IPS)
        await sel_ips.wait_for(state="visible")
        await sel_ips.select_option(label=IPS_LABEL)

        # 2) Esperar que ICEfaces cargue las opciones de sucursal via AJAX.
        #    Usamos querySelector con atributo name$= (válido) en lugar de #id:colon
        print("   ⏳ Esperando carga de sucursales (AJAX)...")
        await page.wait_for_function(
            """
            () => {
                const s = document.querySelector("select[name$=':sucIps']");
                return s && s.options.length > 1;
            }
            """
        )

        # 3) Seleccionar sucursal
        print(f"🏨 Seleccionando sucursal: {SUCURSAL_LABEL}")
        sel_suc = page.locator(SEL_SELECT_SUCURSAL)
        await sel_suc.wait_for(state="visible")
        await sel_suc.select_option(label=SUCURSAL_LABEL)

        # 4) Clic en botón Aceptar para confirmar la IPS seleccionada
        #    (<input type="image" src=".../btnAceptar.gif">) — src es estable
        print("   ▸ Confirmando selección con 'Aceptar'...")
        btn_ok = page.locator(SEL_BOTON_ACEPTAR_IPS)
        await btn_ok.wait_for(state="visible")
        await btn_ok.click()
        await page.wait_for_load_state("networkidle")
        print("   ✅ IPS y sucursal confirmadas.")

    async def _click_autorizaciones(self, page: Page) -> None:
        """
        Hace clic en el div 'Autorizaciones' que ejecuta showOption('option1161').
        """
        print("📋 Abriendo sección 'Autorizaciones'...")
        div_autor = page.locator(SEL_DIV_AUTOR)
        await div_autor.wait_for(state="visible")
        await div_autor.click()
        await page.wait_for_load_state("networkidle")
        print("   ✅ Sección 'Autorizaciones' abierta.")

    async def _click_estado_afiliacion(self, page: Page) -> None:
        """Hace clic en el enlace '- Estado Afiliación'."""
        print("📌 Abriendo 'Estado Afiliación'...")
        link = page.get_by_role("link", name="Estado Afiliación")
        await link.wait_for(state="visible")
        await link.click()
        await page.wait_for_load_state("networkidle")
        print("   ✅ Formulario de consulta cargado.")

    # -----------------------------------------------------------------------
    # HELPER: detectar frame que contiene el formulario
    # -----------------------------------------------------------------------

    async def _encontrar_frame(self, page: Page, selector: str, timeout: float = 10.0):
        """
        Busca en TODOS los frames de la página (principal + iframes anidados)
        el que contenga el elemento indicado por `selector`.

        Los portales ICEfaces/JSF suelen cargar módulos dentro de <iframe>s
        apuntando a subdominios distintos (ej: autorizaciones1.nuevaeps.com.co).
        Playwright no busca dentro de iframes con page.locator() por defecto,
        por eso es necesario iterar page.frames y verificar en cuál vive el elemento.

        Args:
            page     : Objeto Page principal de Playwright.
            selector : Selector CSS a buscar en cada frame.
            timeout  : Segundos máximos de espera para que los frames carguen.

        Returns:
            Frame o Page que contiene el selector (fallback: page principal).
        """
        import time
        deadline = time.monotonic() + timeout

        while time.monotonic() < deadline:
            for frame in page.frames:
                try:
                    # Contar elementos sin lanzar excepción si no existen
                    count = await frame.locator(selector).count()
                    if count > 0:
                        url_frame = frame.url
                        print(f"   📍 Formulario encontrado en frame: {url_frame[:60]}")
                        return frame
                except Exception:
                    continue
            # Esperar un poco antes de reintentar
            await asyncio.sleep(0.5)

        # No se encontró en ningún frame — usar página principal como fallback
        print("   ⚠️  Formulario no encontrado en iframes, usando página principal.")
        return page

    # -----------------------------------------------------------------------
    # CONSULTA DEL AFILIADO
    # -----------------------------------------------------------------------

    async def _consultar_afiliado(
        self, page: Page, tipo_doc: str, num_doc: str
    ) -> dict:
        """
        Rellena el formulario de consulta de Estado de Afiliación.
        Detecta automáticamente si el formulario está en la página principal
        o dentro de un <iframe> (caso habitual en portales ICEfaces/JSF).

        Args:
            tipo_doc : Código del tipo de documento (ej: "CC", "PT").
            num_doc  : Número de documento del afiliado a consultar.

        Returns:
            Diccionario con los campos extraídos del afiliado.
        """
        valor_tipo = TIPO_DOC_MAP.get(tipo_doc.upper())
        if not valor_tipo:
            raise ValueError(
                f"Tipo de documento '{tipo_doc}' no válido. "
                f"Opciones: {', '.join(TIPO_DOC_MAP.keys())}"
            )

        print(f"\n🔍 Consultando afiliado → Tipo: {tipo_doc} | N°: {num_doc}")
        print("   ⏳ Buscando formulario (puede estar en iframe)...")

        # --- Detectar en qué frame vive el formulario ---
        # Esperar hasta 15 s para que el iframe cargue completamente
        ctx = await self._encontrar_frame(page, SEL_CONSUL_TIPO_DOC, timeout=15.0)

        # --- 1) Seleccionar tipo de documento ---
        print(f"   ▸ Seleccionando tipo de documento: {tipo_doc}")
        sel_tipo = ctx.locator(SEL_CONSUL_TIPO_DOC)
        await sel_tipo.wait_for(state="visible", timeout=DEFAULT_TIMEOUT)
        await sel_tipo.select_option(value=valor_tipo)

        # --- 2) Ingresar número de documento ---
        print(f"   ▸ Ingresando número: {num_doc}")
        inp_num = ctx.locator(SEL_CONSUL_NUM_DOC)
        await inp_num.wait_for(state="visible")
        await inp_num.click()
        await inp_num.fill(num_doc)

        # --- 3) Clic en Aceptar ---
        print("   ▸ Enviando consulta...")
        btn_aceptar = ctx.locator(SEL_CONSUL_ACEPTAR)
        await btn_aceptar.wait_for(state="visible")
        await btn_aceptar.click()

        # Esperar respuesta ICEfaces (AJAX)
        await page.wait_for_load_state("networkidle")

        # --- 4) Esperar que aparezcan los resultados ---
        # Usamos el texto del label (estable) en lugar de j_id* dinámicos.
        # wait_for_function funciona tanto en Frame como en Page.
        print("   ⏳ Esperando datos del servidor...")
        await ctx.wait_for_function(
            """
            () => {
                const labels = document.querySelectorAll('label.tituloCampo');
                for (const l of labels) {
                    if (l.textContent.includes('Nombre Usuario')) return true;
                }
                return false;
            }
            """,
            timeout=DEFAULT_TIMEOUT,
        )

        # --- 5) Extraer campos por texto de label (100% independiente de j_id*) ---
        # Buscamos cada <label class="tituloCampo"> por su texto, subimos al <tr>
        # y leemos el <input readonly> o <textarea readonly> de esa fila.
        print("   ✅ Datos recibidos. Extrayendo información...")
        datos: dict = {
            "_meta": {
                "tipo_doc_consultado": tipo_doc.upper(),
                "num_doc_consultado":  num_doc,
                "timestamp":           datetime.now().isoformat(),
                "url":                 ctx.url,
            }
        }

        for label_texto in CAMPOS_RESULTADO:
            valor = await ctx.evaluate(
                """
                (labelTexto) => {
                    const labels = document.querySelectorAll('label.tituloCampo');
                    for (const lbl of labels) {
                        const texto = lbl.textContent.trim().replace(/:$/, '');
                        if (texto === labelTexto.replace(/:$/, '').trim()) {
                            const row = lbl.closest('tr');
                            if (!row) continue;
                            // Preferir textarea, luego input readonly
                            const ta = row.querySelector('textarea[readonly]');
                            if (ta) return ta.value || ta.textContent || '';
                            const inp = row.querySelector('input[readonly]');
                            if (inp) return inp.value || '';
                        }
                    }
                    return '';
                }
                """,
                label_texto,
            )
            datos[label_texto] = (valor or "").strip()

        return datos

    # -----------------------------------------------------------------------
    # SALIDA DE RESULTADOS
    # -----------------------------------------------------------------------

    def _imprimir_resultado(self, datos: dict) -> None:
        """Imprime los datos extraídos en consola con formato visual claro."""
        meta = datos.get("_meta", {})

        print("\n")
        print("═" * 62)
        print("  🏥  NUEVA EPS — ESTADO DE AFILIACIÓN")
        print("═" * 62)
        print(f"  Consulta: {meta.get('tipo_doc_consultado','')} {meta.get('num_doc_consultado','')}")
        print(f"  Fecha   : {meta.get('timestamp','')[:19].replace('T', ' ')}")
        print("─" * 62)

        campos_display = {k: v for k, v in datos.items() if k != "_meta"}
        max_label = max((len(k) for k in campos_display), default=20)

        for label, valor in campos_display.items():
            # Resaltar el estado con color de texto (ANSI) si es activo/inactivo
            if label == "Estado Afiliación":
                if valor.upper() == "ACTIVO":
                    valor_fmt = f"\033[92m{valor}\033[0m"  # verde
                else:
                    valor_fmt = f"\033[91m{valor}\033[0m"  # rojo
            else:
                valor_fmt = valor if valor else "—"

            print(f"  {label:<{max_label}} : {valor_fmt}")

        print("═" * 62)

    def _guardar_resultado_json(self, datos: dict) -> None:
        """Guarda los datos extraídos en un archivo JSON con timestamp."""
        ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        archivo = RESULTS_DIR / f"afiliado_{ts}.json"
        with open(archivo, "w", encoding="utf-8") as f:
            json.dump(datos, f, ensure_ascii=False, indent=4)
        print(f"\n💾 Resultado guardado en: {archivo}")


# ===========================================================================
# Entrada interactiva por consola
# ===========================================================================

def solicitar_datos_afiliado() -> tuple[str, str]:
    """
    Solicita al usuario el tipo y número de documento del afiliado
    ANTES de que el navegador se abra.

    Returns:
        Tupla (tipo_doc, num_doc)
    """
    opciones = ", ".join(TIPO_DOC_MAP.keys())
    print(f"\n{'─' * 50}")
    print("  DATOS DEL AFILIADO A CONSULTAR")
    print(f"{'─' * 50}")
    print(f"  Tipos disponibles: {opciones}")

    while True:
        tipo_doc = input("  ▸ Tipo de documento (ej: CC, TI, PT): ").strip().upper()
        if tipo_doc in TIPO_DOC_MAP:
            break
        print(f"  ⚠️  Tipo '{tipo_doc}' no válido. Intenta de nuevo.")

    while True:
        num_doc = input("  ▸ Número de documento: ").strip()
        if num_doc.isdigit() and len(num_doc) >= 4:
            break
        print("  ⚠️  Ingresa un número de documento válido (solo dígitos).")

    print(f"{'─' * 50}\n")
    return tipo_doc, num_doc


def cargar_credenciales() -> tuple[str, str]:
    """Carga y valida las credenciales del operador desde el archivo .env."""
    usuario = os.getenv("NUEVAEPS_USUARIO")
    clave   = os.getenv("NUEVAEPS_CLAVE")

    faltantes = []
    if not usuario: faltantes.append("NUEVAEPS_USUARIO")
    if not clave:   faltantes.append("NUEVAEPS_CLAVE")

    if faltantes:
        print(f"\n❌ Variables de entorno faltantes: {', '.join(faltantes)}")
        print(f"   Configura el archivo: {ENV_PATH}")
        sys.exit(1)

    return usuario, clave


# ===========================================================================
# Punto de entrada
# ===========================================================================

async def main() -> None:
    print("═" * 62)
    print("  🏥  NUEVA EPS — Bot de Consulta de Estado de Afiliación")
    print("  v2.0.0  |  Powered by Playwright + Python asyncio")
    print("═" * 62)

    # 1) Cargar credenciales del operador (desde .env)
    usuario, clave = cargar_credenciales()
    usuario_masked = f"{'*' * max(0, len(usuario) - 4)}{usuario[-4:]}"
    print(f"\n🔑 Operador: {usuario_masked}")

    # 2) Solicitar datos del afiliado por consola (ANTES de abrir el navegador)
    tipo_doc, num_doc = solicitar_datos_afiliado()

    # 3) Ejecutar el bot
    bot = NuevaEPSBot(usuario=usuario, clave=clave, headless=True)
    await bot.ejecutar(tipo_doc=tipo_doc, num_doc=num_doc)


if __name__ == "__main__":
    asyncio.run(main())
