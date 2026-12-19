"""
Browser manager - Camoufox-based ultra-stealth backend for Claude API.
Fixes included:
- Complete Cloudflare cookie sanitization (_cfuvid, __cf_bm, cf_clearance, etc.)
- Single clean prompt insertion (prevents 76k char double-paste bug on 38k prompts)
- Guaranteed send submission with URL/streaming verification (never misses button on large reflow)
- Universal new Claude UI support ([data-is-streaming] + .prose + multi-language support)
- Extended Thinking (Pensando/Thinking) filter so only final answer is returned
- Instant logged-out & rate-limit banner detection with automatic cooldown
- Zero zombie process / RAM leak architecture
"""
from __future__ import annotations

import asyncio
import gc
import json
import logging
import os
import random
import re
import subprocess
import time
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger("claude-api")

COOKIE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies")
PROXIES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "proxies.txt")
TARGET_URL = "https://claude.ai/new"

RESOLUTIONS = [
    (1920, 1080),
    (1366, 768),
    (1440, 900),
    (1536, 864),
    (1600, 900),
    (1280, 800),
    (1280, 720),
]

PROMPT_SELECTORS = [
    '[data-testid="chat-input"]',
    'div.ProseMirror',
    'div[contenteditable="true"]',
    'fieldset textarea',
]
PROMPT_SELECTOR = ", ".join(PROMPT_SELECTORS)

LIMIT_PHRASES = [
    "limit", "reset", "erreicht", "nachrichten", "usage limit",
    "daily limit", "too many messages", "rate limit", "exceeded",
    "capacity", "temporarily unavailable", "hit your limit",
    "dein limit", "out of messages", "out of free messages",
    "reached your limit", "resets at", " l??mite", "l??mite"
]
EXHAUSTED_COOLDOWN = 5 * 60 * 60   # 5 hours

MAX_CONCURRENT_BROWSERS = 3

FIREFOX_USER_PREFS = {
    "network.trr.mode": 2,
    "network.trr.uri": "https://cloudflare-dns.com/dns-query",
    "media.peerconnection.ice.default_address_only": True,
    "media.peerconnection.ice.no_host": True,
    "media.peerconnection.enabled": False,
    "privacy.resistFingerprinting.block_mozAddonManager": True,
    "dom.webaudio.enabled": True,
    "toolkit.telemetry.enabled": False,
    "experiments.supported": False,
    "network.http.http3.enable": True,
    "permissions.default.image": 2,
    "media.autoplay.default": 5,
    "media.video_stats.enabled": False,
}


class ResourceExhaustedError(Exception):
    pass


def _clean_cf_cookies(cookies: list) -> list:
    """Strip all stale Cloudflare challenge and tracking cookies including _cfuvid."""
    def is_cf(c):
        n = c.get("name", "").lower()
        d = c.get("domain", "").lower()
        return (
            "cf_" in n or "__cf" in n or "_cf" in n or "cf-" in n or
            "cloudflare" in n or "cloudflare" in d or
            "clearance" in n or "turnstile" in n
        )
    return [c for c in cookies if not is_cf(c)]


def _fix_same_site(cookies: list) -> list:
    MAP = {
        "no_restriction": "None", "none": "None",
        "lax": "Lax", "strict": "Strict",
    }
    for c in cookies:
        if "sameSite" in c:
            c["sameSite"] = MAP.get(str(c["sameSite"]).lower(), "Lax")
        else:
            c["sameSite"] = "Lax"
    return cookies


def _load_storage(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    if isinstance(raw, list):
        clean = _clean_cf_cookies(raw)
        return {"cookies": _fix_same_site(clean), "origins": []}
    raw.setdefault("origins", [])
    cookies = _clean_cf_cookies(raw.get("cookies", []))
    raw["cookies"] = _fix_same_site(cookies)
    return raw


def _clean_zombie_browsers():
    if os.name != "nt":
        try:
            subprocess.run(["pkill", "-9", "-f", "camoufox"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            subprocess.run(["killall", "-9", "camoufox-bin"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            subprocess.run(["pkill", "-9", "-f", "Xvfb"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            subprocess.run("rm -rf /tmp/playwright_firefoxdev_profile-* /tmp/playwright-artifacts-* /tmp/.X*-lock", shell=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        except Exception:
            pass
    gc.collect()


def _get_cookie_index(filename: str) -> int:
    m = re.search(r"\d+", filename)
    return int(m.group(0)) if m else 999


def _load_proxies() -> list[dict]:
    proxies = []
    lines = []
    env_proxies = os.environ.get("CLAUDE_PROXIES", "")
    if env_proxies.strip():
        lines.extend([p.strip() for p in env_proxies.split(",") if p.strip()])

    if os.path.exists(PROXIES_FILE):
        try:
            with open(PROXIES_FILE, encoding="utf-8") as f:
                for line in f:
                    s = line.strip()
                    if s and not s.startswith("#"):
                        lines.append(s)
        except Exception as e:
            logger.warning("Could not read proxies.txt: %s", e)

    for line in lines:
        if line.startswith(("http://", "https://", "socks5://")):
            proxies.append({"server": line})
        elif ":" in line:
            parts = line.split(":")
            if len(parts) == 4:
                h, p, u, pw = parts
                proxies.append({"server": f"http://{h}:{p}", "username": u, "password": pw})
            elif len(parts) == 2:
                h, p = parts
                proxies.append({"server": f"http://{h}:{p}"})
    return proxies


def parse_reset_seconds(text: str) -> float:
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)

    m_12 = re.search(r"(\d{1,2}):(\d{2})\s*(AM|PM)", text, re.I)
    if m_12:
        hour = int(m_12.group(1))
        minute = int(m_12.group(2))
        meridiem = m_12.group(3).upper()
        if meridiem == "PM" and hour != 12:
            hour += 12
        elif meridiem == "AM" and hour == 12:
            hour = 0
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        diff = (target - now).total_seconds()
        if diff < 0:
            diff += 86400
        return max(diff + 30, 300)

    m_24 = re.search(r"\b(\d{1,2}):(\d{2})\b", text)
    if m_24:
        hour = int(m_24.group(1))
        minute = int(m_24.group(2))
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        diff = (target - now).total_seconds()
        if diff < 0:
            diff += 86400
        return max(diff + 30, 300)

    m_min = re.search(r"(\d+)\s*(minute|min)", text, re.I)
    if m_min:
        return float(m_min.group(1)) * 60 + 30

    m_hr = re.search(r"(\d+)\s*(hour|std|stunde)", text, re.I)
    if m_hr:
        return float(m_hr.group(1)) * 3600 + 60

    return EXHAUSTED_COOLDOWN


@dataclass
class SessionData:
    storage: dict
    session_id: int
    is_exhausted: bool = False
    exhausted_until: float = 0.0
    cookie_file: Optional[str] = None


class PlaywrightManager:
    def __init__(self):
        self.sessions: list[SessionData] = []
        self._current_index = 0
        self.session_lock = asyncio.Lock()
        self.in_use_sessions: set[int] = set()
        self.concurrency_semaphore = asyncio.Semaphore(MAX_CONCURRENT_BROWSERS)
        self.proxies: list[dict] = []
        self._req_counter = 0

    async def startup(self) -> None:
        _clean_zombie_browsers()
        self.proxies = _load_proxies()
        proxy_info = f"{len(self.proxies)} proxies configured" if self.proxies else "direct mode (WebRTC & DoH protected)"
        logger.info(
            "Initialising Claude account pool (Ultra-Stealth, max %d concurrent, %s)...",
            MAX_CONCURRENT_BROWSERS, proxy_info
        )
        if not os.path.exists(COOKIE_DIR):
            os.makedirs(COOKIE_DIR, exist_ok=True)

        files = sorted(
            [f for f in os.listdir(COOKIE_DIR) if f.endswith(".json")],
            key=_get_cookie_index
        )
        for fname in files:
            path = os.path.join(COOKIE_DIR, fname)
            try:
                storage = _load_storage(path)
            except Exception as exc:
                logger.warning("Could not load %s: %s - skipping", fname, exc)
                continue
            idx = _get_cookie_index(fname)
            self.sessions.append(SessionData(storage, idx, cookie_file=path))
        logger.info("Loaded %d accounts into Claude pool.", len(self.sessions))

    async def shutdown(self) -> None:
        _clean_zombie_browsers()
        logger.info("Claude manager shutdown complete.")

    async def prewarm_session(self) -> dict:
        """Lightweight readiness check without spawning orphan background browsers."""
        active = sum(1 for s in self.sessions if not s.is_exhausted)
        return {"status": "ready", "active_sessions": active}

    async def _acquire_session(self) -> SessionData:
        async with self.session_lock:
            now = time.time()
            n = len(self.sessions)
            if n == 0:
                raise ResourceExhaustedError("No Claude sessions loaded.")

            earliest_reset = float("inf")
            for _ in range(n):
                s = self.sessions[self._current_index]
                self._current_index = (self._current_index + 1) % n

                if s.is_exhausted:
                    if now > s.exhausted_until:
                        s.is_exhausted = False
                        logger.info("Session %d cooldown expired - re-activating.", s.session_id)
                    else:
                        earliest_reset = min(earliest_reset, s.exhausted_until)
                        continue

                if not s.is_exhausted and s.session_id not in self.in_use_sessions:
                    self.in_use_sessions.add(s.session_id)
                    return s

            reset_in = int(earliest_reset - now) if earliest_reset != float("inf") else 300
            raise ResourceExhaustedError(f"All Claude accounts are exhausted or in use. Earliest reset in {reset_in}s.")

    async def _release_session(self, session: SessionData):
        async with self.session_lock:
            self.in_use_sessions.discard(session.session_id)
            self._req_counter += 1
            if len(self.in_use_sessions) == 0 and self._req_counter % 10 == 0:
                _clean_zombie_browsers()

    async def process_prompt(self, prompt1: str, prompt2: Optional[str] = None) -> str:
        async with self.concurrency_semaphore:
            await asyncio.sleep(random.uniform(0.1, 0.4))

            total = len(self.sessions)
            last_exc: Optional[Exception] = None
            general_fail_count = 0

            for attempt in range(max(total, 1)):
                try:
                    session = await self._acquire_session()
                except ResourceExhaustedError as e:
                    logger.error("No available sessions: %s", e)
                    raise

                stage_info = f"Stage 1 ({len(prompt1)} chars)"
                if prompt2:
                    stage_info += f" + Stage 2 ({len(prompt2)} chars)"
                logger.info("Routing request -> session %d [%s]", session.session_id, stage_info)

                try:
                    result = await asyncio.wait_for(self._run_one(session, prompt1, prompt2), timeout=180.0)
                    return result
                except asyncio.TimeoutError:
                    last_exc = TimeoutError(f"Session {session.session_id} timed out after 180s")
                    general_fail_count += 1
                    logger.warning("Session %d timed out after 180s. Rotating to next session...", session.session_id)
                    continue
                except ResourceExhaustedError as e:
                    last_exc = e
                    session.is_exhausted = True
                    err_str = str(e)
                    if "LoggedOut" in err_str:
                        cooldown = 86400.0  # 24h cooldown for logged-out accounts
                    else:
                        cooldown = parse_reset_seconds(err_str)
                    session.exhausted_until = time.time() + cooldown
                    from datetime import datetime, timezone
                    reset_str = datetime.fromtimestamp(session.exhausted_until, timezone.utc).strftime("%H:%M:%S")
                    logger.warning("Session %d exhausted/limited: %s. Cooldown for %ds (until %s UTC). Rotating...",
                                   session.session_id, e, int(cooldown), reset_str)
                    continue
                except Exception as exc:
                    last_exc = exc
                    general_fail_count += 1
                    logger.error("Session %d unexpected error: %s", session.session_id, exc)
                    if general_fail_count < min(total, 18):
                        logger.info("Retrying with next available session...")
                        continue
                    raise
                finally:
                    await self._release_session(session)

            raise ResourceExhaustedError(str(last_exc or "All available accounts exhausted."))

    async def _check_toast(self, page) -> Optional[str]:
        """Check for rate limit toast or inline banner in DOM."""
        try:
            toast = await page.evaluate("""() => {
                const els = Array.from(document.querySelectorAll('[data-cds="Toast"], [role="alert"], [class*="toast" i], [class*="banner" i]'));
                for (const el of els) {
                    const t = (el.innerText || '').trim();
                    if (t && t.length < 300) return t;
                }
                return null;
            }""")
            if toast and any(p in toast.lower() for p in LIMIT_PHRASES):
                clean = " ".join(toast.split())
                return clean[:120]
        except Exception:
            pass
        return None

    async def _send_and_wait(self, page, session_id: int, prompt_text: str, stage_name: str, min_messages: int = 1) -> str:
        logger.info("Session %d: [%s] waiting for input box...", session_id, stage_name)

        has_input = False
        for _ in range(35):
            if "login" in page.url.lower() or "logout" in page.url.lower():
                raise ResourceExhaustedError(f"Session {session_id} LoggedOut: redirected to {page.url}")
            try:
                has_input = await asyncio.wait_for(page.evaluate("""() => {
                    const el = document.querySelector('[data-testid="chat-input"], div.ProseMirror, div[contenteditable="true"], fieldset textarea');
                    return !!el;
                }"""), timeout=5.0)
                if has_input:
                    break
            except Exception:
                pass
            await asyncio.sleep(1.0)

        if not has_input:
            raise RuntimeError(f"Session {session_id}: [{stage_name}] Input box not found after 35s.")

        toast_err = await self._check_toast(page)
        if toast_err:
            raise ResourceExhaustedError(f"Session {session_id}: Pre-send rate limit toast: {toast_err}")

        # Count existing assistant rows before sending
        prev_rows = await page.evaluate("""() => {
            return document.querySelectorAll('[data-is-streaming], div[data-message-author-role="assistant"]').length;
        }""")

        # Insert prompt cleanly ONCE (no double paste!)
        logger.info("Session %d: [%s] inserting prompt (%d chars)...", session_id, stage_name, len(prompt_text))
        inserted = False
        try:
            inserted = await page.evaluate(
                """(text) => {
                    const els = Array.from(document.querySelectorAll('[data-testid="chat-input"], div.ProseMirror, div[contenteditable="true"], fieldset textarea'));
                    if (!els.length) return false;
                    const el = els[els.length - 1];
                    el.focus();
                    document.execCommand('selectAll', false, null);
                    document.execCommand('insertText', false, text);
                    el.dispatchEvent(new Event('input', { bubbles: true }));
                    return el.innerText.trim().length > 0;
                }""",
                prompt_text,
            )
        except Exception as e:
            logger.warning("Session %d: JS insert failed (%s), trying fallback...", session_id, e)

        if not inserted:
            try:
                box = page.locator('[data-testid="chat-input"], div.ProseMirror, div[contenteditable="true"], fieldset textarea').last
                await box.fill(prompt_text)
                inserted = True
            except Exception as fill_err:
                logger.warning("Session %d: Locator fill fallback failed: %s", session_id, fill_err)

        if not inserted:
            raise RuntimeError(f"Session {session_id}: [{stage_name}] Failed to insert prompt text.")

        await asyncio.sleep(0.25)

        # Reliable Send: Click send button via JS / testid and verify submission!
        sent = False
        for send_attempt in range(20):
            toast_err = await self._check_toast(page)
            if toast_err:
                raise ResourceExhaustedError(f"Session {session_id}: Rate limit toast while preparing to send: {toast_err}")

            clicked = await page.evaluate("""() => {
                const sendBtn = document.querySelector('button[data-testid="chat-input-send"]') ||
                    Array.from(document.querySelectorAll('button')).reverse().find(b => {
                        const l = (b.getAttribute('aria-label') || '').toLowerCase();
                        const id = (b.getAttribute('data-testid') || '').toLowerCase();
                        return l.includes('send') || l.includes('enviar') || l.includes('skicka') || l.includes('l??het??') || l.includes('ipadala') || id.includes('send');
                    });
                if (sendBtn && !sendBtn.disabled && sendBtn.getAttribute('aria-disabled') !== 'true') {
                    sendBtn.click();
                    return true;
                }
                return false;
            }""")
            if clicked:
                logger.info("Session %d: [%s] clicked send button.", session_id, stage_name)
                sent = True
                break
            await asyncio.sleep(0.2)

        if not sent:
            try:
                await page.keyboard.press("Enter")
                logger.info("Session %d: [%s] pressed Enter to submit.", session_id, stage_name)
                sent = True
            except Exception:
                pass

        # Verify that submission actually started; if text is still sitting in the input box after 1.5s, press Enter / click again!
        await asyncio.sleep(1.2)
        still_unsent = await page.evaluate("""() => {
            const el = document.querySelector('[data-testid="chat-input"], div.ProseMirror, div[contenteditable="true"]');
            const sendBtn = document.querySelector('button[data-testid="chat-input-send"]');
            if (el && el.innerText.trim().length > 20 && sendBtn && !sendBtn.disabled) {
                sendBtn.click();
                return true;
            }
            return false;
        }""")
        if still_unsent:
            logger.info("Session %d: [%s] re-triggered send button click.", session_id, stage_name)
            try:
                await page.keyboard.press("Enter")
            except Exception:
                pass
            await asyncio.sleep(0.8)

        toast_err = await self._check_toast(page)
        if toast_err:
            raise ResourceExhaustedError(f"Session {session_id}: Immediate rate limit toast after send: {toast_err}")

        # Poll for streaming and completion
        logger.info("Session %d: [%s] streaming response...", session_id, stage_name)
        prev_text = ""
        stable_count = 0
        saw_streaming = False

        for loop_idx in range(360):  # up to 144s (360 * 0.4s)
            await asyncio.sleep(0.4)

            toast_err = await self._check_toast(page)
            if toast_err:
                raise ResourceExhaustedError(f"Session {session_id}: Rate limit toast during streaming: {toast_err}")

            try:
                data = await page.evaluate(f'''() => {{
                    const stopBtn = !!document.querySelector('button[data-testid="stop-button"], button[aria-label*="Stop" i], button[aria-label*="Detener" i], button[aria-label*="Lopeta" i], button[aria-label*="Stoppa" i]');
                    const streamingRows = Array.from(document.querySelectorAll('[data-is-streaming]'));
                    
                    if (streamingRows.length >= {min_messages}) {{
                        const lastRow = streamingRows[streamingRows.length - 1];
                        const isRowStreaming = lastRow.getAttribute('data-is-streaming') === 'true';
                        
                        // Find prose blocks inside lastRow that are NOT inside a thinking/thought collapsible
                        const allProse = Array.from(lastRow.querySelectorAll('[data-cds="Prose"], .font-claude-response, [class*="font-claude-response"], .prose'));
                        const cleanProse = allProse.filter(p => !p.closest('details, [class*="thinking" i], [class*="thought" i], [class*="collapsible" i], [aria-expanded]'));
                        
                        let text = '';
                        if (cleanProse.length > 0) {{
                            text = cleanProse.map(p => {{
                                const c = p.cloneNode(true);
                                c.querySelectorAll('details, [class*="thinking" i], [class*="thought" i], button').forEach(x => x.remove());
                                return c.innerText.trim();
                            }}).filter(Boolean).join('\\n\\n');
                        }}
                        return {{
                            text: text.trim(),
                            generating: isRowStreaming || stopBtn,
                            count: streamingRows.length
                        }};
                    }}

                    // Legacy fallback if [data-is-streaming] is not present
                    let assistantMsgs = Array.from(document.querySelectorAll('div[data-message-author-role="assistant"]'));
                    if (!assistantMsgs.length) {{
                        assistantMsgs = Array.from(document.querySelectorAll('.font-claude-response, [class*="font-claude-response"], [data-cds="Prose"]'));
                    }}
                    if (!assistantMsgs.length || assistantMsgs.length < {min_messages}) {{
                        return {{ text: "", generating: true, count: assistantMsgs.length }};
                    }}
                    const last = assistantMsgs[assistantMsgs.length - 1];
                    const clone = last.cloneNode(true);
                    clone.querySelectorAll('details, [class*="thinking" i], [class*="thought" i], button').forEach(t => t.remove());
                    return {{
                        text: clone.innerText.trim(),
                        generating: stopBtn,
                        count: assistantMsgs.length
                    }};
                }}''')
            except Exception as eval_err:
                if "destroyed" in str(eval_err).lower() or "navigation" in str(eval_err).lower():
                    await asyncio.sleep(1.0)
                    continue
                raise

            current_text = data.get("text", "")
            is_generating = data.get("generating", False)
            msg_count = data.get("count", 0)

            if is_generating:
                saw_streaming = True
                stable_count = 0
                prev_text = current_text
                continue

            if msg_count >= min_messages and len(current_text) > 0:
                if current_text == prev_text:
                    stable_count += 1
                    is_json_done = current_text.strip().endswith("}") and ('"action"' in current_text or '"confidence"' in current_text)
                    has_signal = any(k in current_text for k in ["ACTION:", "ACTION :", "**ACTION", "HOLD", "BUY_LIMIT", "SELL_LIMIT"])

                    if is_json_done:
                        logger.info("Session %d: [%s] Fast JSON complete (%d chars).", session_id, stage_name, len(current_text))
                        break
                    elif has_signal and stable_count >= 2:
                        logger.info("Session %d: [%s] Signal received and stable (%d chars).", session_id, stage_name, len(current_text))
                        break
                    elif not is_generating and stable_count >= 2:
                        logger.info("Session %d: [%s] Generation complete and stable (%d chars).", session_id, stage_name, len(current_text))
                        break
                    elif stable_count >= 5:
                        logger.info("Session %d: [%s] Response stable (%d chars).", session_id, stage_name, len(current_text))
                        break
                else:
                    stable_count = 0
                    prev_text = current_text

        # Clean private-use icon characters if any
        current_text = re.sub(r"[\ue000-\uf8ff]", "", current_text).strip()

        low = current_text.lower()
        if any(p in low for p in LIMIT_PHRASES) and len(current_text) < 200:
            raise ResourceExhaustedError(f"Claude message limit reached in text: {current_text[:80]}")

        if not current_text:
            # Check if page shows rate limit in body before raising generic error
            try:
                body_low = (await page.evaluate("() => document.body ? document.body.innerText.toLowerCase() : ''"))
                if any(p in body_low for p in ["reached your limit", "out of free messages", "usage limit", "dein limit", "limit erreicht", "resets at"]):
                    raise ResourceExhaustedError(f"Session {session_id}: Rate limit detected on page body.")
            except ResourceExhaustedError:
                raise
            except Exception:
                pass
            raise RuntimeError(f"Session {session_id}: [{stage_name}] Received 0 chars from Claude.")

        logger.info("Session %d: [%s] response received (%d chars).", session_id, stage_name, len(current_text))
        return current_text

    async def _run_one(self, session: SessionData, prompt1: str, prompt2: Optional[str] = None) -> str:
        screen_w, screen_h = random.choice(RESOLUTIONS)
        target_os = random.choice(["windows", "macos"])
        proxy = self.proxies[session.session_id % len(self.proxies)] if self.proxies else None
        proxy_desc = f"via proxy {proxy.get('server')}" if proxy else "direct (WebRTC & DoH shield active)"

        # Use Camoufox on Linux server; fallback to Playwright Chromium on Windows if Camoufox binary isn't installed
        use_camoufox = (os.name != "nt")

        context = None
        page = None

        try:
            if use_camoufox:
                from camoufox.async_api import AsyncCamoufox
                logger.info(
                    "Session %d: launching Camoufox Ultra-Stealth (OS: %s, res: %dx%d, %s)...",
                    session.session_id, target_os, screen_w, screen_h, proxy_desc
                )
                launch_kwargs = {
                    "headless": "virtual",
                    "humanize": True,
                    "geoip": True,
                    "os": target_os,
                    "firefox_user_prefs": FIREFOX_USER_PREFS,
                }
                if proxy:
                    launch_kwargs["proxy"] = proxy
                browser_cm = AsyncCamoufox(**launch_kwargs)
            else:
                from playwright.async_api import async_playwright
                logger.info("Session %d: launching Chromium Stealth (res: %dx%d)...", session.session_id, screen_w, screen_h)
                browser_cm = None

            if use_camoufox:
                async with browser_cm as browser:
                    return await self._execute_in_browser(browser, session, prompt1, prompt2, screen_w, screen_h, is_chromium=False)
            else:
                from playwright.async_api import async_playwright
                async with async_playwright() as pw:
                    browser = await pw.chromium.launch(
                        headless=True,
                        args=[
                            "--disable-blink-features=AutomationControlled",
                            "--disable-features=IsolateOrigins,site-per-process",
                            "--no-sandbox",
                        ]
                    )
                    try:
                        return await self._execute_in_browser(browser, session, prompt1, prompt2, screen_w, screen_h, is_chromium=True)
                    finally:
                        await browser.close()
        finally:
            gc.collect()

    async def _execute_in_browser(self, browser, session: SessionData, prompt1: str, prompt2: Optional[str], screen_w: int, screen_h: int, is_chromium: bool = False) -> str:
        context = None
        page = None
        try:
            ctx_kwargs = {
                "storage_state": session.storage,
                "viewport": {"width": screen_w, "height": screen_h},
            }
            if is_chromium:
                ctx_kwargs["user_agent"] = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/0.0.0.0 Safari/537.36"

            context = await browser.new_context(**ctx_kwargs)
            page = await context.new_page()

            if is_chromium:
                try:
                    from playwright_stealth import Stealth
                    await Stealth().apply_stealth_async(page)
                except Exception:
                    pass

            async def _block_heavy(route):
                r_type = route.request.resource_type
                r_url = route.request.url.lower()
                if "cloudflare" in r_url or "turnstile" in r_url or "challenge" in r_url:
                    await route.continue_()
                elif r_type in ("image", "media", "font"):
                    await route.abort()
                else:
                    await route.continue_()

            await page.route("**/*", _block_heavy)

            logger.info("Session %d: navigating to claude.ai...", session.session_id)
            await page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=60_000)

            for attempt_cf in range(18):
                title = await page.title()
                url = page.url.lower()
                if "login" in url or "logout" in url:
                    logger.warning("Session %d: account is logged out (%s).", session.session_id, url)
                    raise ResourceExhaustedError(f"Session {session.session_id} LoggedOut: needs re-login")
                if "just a moment" not in title.lower() and "challenge" not in url:
                    break
                logger.info("Session %d: waiting on Cloudflare challenge (%d/18)...", session.session_id, attempt_cf + 1)
                try:
                    await page.mouse.move(screen_w // 2 + random.randint(-50, 50), screen_h // 2 + random.randint(-50, 50), steps=6)
                except Exception:
                    pass
                await asyncio.sleep(1.0)

            title = await page.title()
            url = page.url.lower()
            if "login" in url or "logout" in url:
                raise ResourceExhaustedError(f"Session {session.session_id} LoggedOut: needs re-login")
            if "just a moment" in title.lower() or "challenge" in url:
                logger.error("Session %d: Cloudflare challenge detected and did not resolve.", session.session_id)
                raise RuntimeError(f"Cloudflare challenge encountered on session {session.session_id}")

            await asyncio.sleep(random.uniform(1.0, 1.8))

            # Dismiss modal popups if any
            for _ in range(2):
                try:
                    dismissed = await page.evaluate("""() => {
                        const btns = Array.from(document.querySelectorAll('button, div[role="button"]'));
                        const target = btns.find(b => {
                            const t = (b.innerText || '').toLowerCase();
                            return ['acknowledge', 'accept', 'got it', 'continue', 'next', 'maybe later', 'confirm'].some(k => t.includes(k));
                        });
                        if (target && !target.disabled) {
                            target.click();
                            return true;
                        }
                        return false;
                    }""")
                    if dismissed:
                        await asyncio.sleep(0.6)
                    else:
                        break
                except Exception:
                    break

            # Stage 1: Send prompt1
            ans1 = await self._send_and_wait(page, session.session_id, prompt1, "Stage 1", min_messages=1)
            final_text = ans1

            # Stage 2: Send prompt2 in the same chat if provided
            if prompt2 and prompt2.strip():
                logger.info("Session %d: Stage 1 complete (%d chars). Pausing before Stage 2...", session.session_id, len(ans1))
                await asyncio.sleep(random.uniform(2.0, 3.2))
                ans2 = await self._send_and_wait(page, session.session_id, prompt2.strip(), "Stage 2", min_messages=2)
                final_text = ans2

            # Save refreshed session cookies
            if session.cookie_file and os.path.exists(session.cookie_file):
                try:
                    await context.storage_state(path=session.cookie_file)
                    session.storage = _load_storage(session.cookie_file)
                except Exception:
                    pass

            return final_text
        finally:
            if page:
                try:
                    await page.close()
                except Exception:
                    pass
            if context:
                try:
                    await context.close()
                except Exception:
                    pass
            logger.info("Session %d: browser closed, RAM flushed.", session.session_id)

