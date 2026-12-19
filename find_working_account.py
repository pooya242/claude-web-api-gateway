import asyncio, json, glob, os
from camoufox.async_api import AsyncCamoufox

COOKIE_DIR = '/root/claude-api/cookies'

async def test_acc(path):
    fname = os.path.basename(path)
    with open(path) as f:
        raw = json.load(f)
    cookies = raw.get('cookies', raw) if isinstance(raw, dict) else raw

    try:
        async with AsyncCamoufox(headless='virtual', geoip=True) as browser:
            context = await browser.new_context(storage_state={'cookies': cookies, 'origins': []})
            page = await context.new_page()
            await page.goto('https://claude.ai/new', wait_until='domcontentloaded', timeout=40000)
            await asyncio.sleep(2.0)

            box = page.locator('div.ProseMirror').first
            await box.fill('Test 1+1=?')
            await asyncio.sleep(0.5)

            btn = page.locator('button[data-testid= chat-input-send]').last
            if not await btn.is_enabled():
                return fname, 'send_disabled'
            await btn.click()
            await asyncio.sleep(3.0)

            # Check for toast immediately
            toast = await page.evaluate('''() => {
                const el = document.querySelector('[data-cds=Toast], [role=alert]');
                return el ? el.innerText.trim() : null;
            }''')
            if toast and 'limit' in toast.lower():
                return fname, f'limited: {toast[:40]}'
            
            # Check if generating or response started
            has_stop = await page.evaluate('''() => {
                return !!document.querySelector('button[aria-label*=Stop i], [data-testid=stop-button]');
            }''')
            if has_stop:
                return fname, 'WORKING_GENERATING'

            # Wait another 3s
            await asyncio.sleep(3.0)
            msgs = await page.evaluate('''() => {
                return Array.from(document.querySelectorAll('div[data-message-author-role=assistant], .font-claude-response')).map(e => e.innerText);
            }''')
            if msgs and any(len(m) > 0 for m in msgs):
                return fname, f'WORKING_REPLIED: {msgs[0][:30]}'

            return fname, 'unknown_no_msg'
    except Exception as e:
        return fname, f'error: {e}'

async def main():
    files = sorted(glob.glob(f'{COOKIE_DIR}/*.json'))
    for f in files:
        res = await test_acc(f)
        print(f'{res[0]}: {res[1]}')
        if 'WORKING' in res[1]:
            print(f'==> FOUND WORKING ACCOUNT: {res[0]} <==')
            break

asyncio.run(main())
