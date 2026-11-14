import time
from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    page.goto("http://127.0.0.1:8765", wait_until="networkidle")
    time.sleep(1.5)

    # 1. Test 'b' rail collapse
    def get_rail_width():
        return page.evaluate("""() => {
            const r = document.querySelector('.crail');
            return r ? Math.round(r.getBoundingClientRect().width) : -1;
        }""")

    rw1 = get_rail_width()
    page.keyboard.press("b")
    time.sleep(0.4)
    rw2 = get_rail_width()
    page.keyboard.press("b")
    time.sleep(0.4)
    rw3 = get_rail_width()
    print(f"Rail width with 'b': {rw1}px -> {rw2}px -> {rw3}px")

    # 2. Check Tip implementation
    tip_info = page.evaluate("""() => {
        const triggers = Array.from(document.querySelectorAll('.tip-wrap, .tip, [data-tip]'));
        return {
            count: triggers.length,
            classes: triggers.slice(0, 5).map(t => t.className)
        };
    }""")
    print("Tip primitives:", tip_info)

    page.close()

    # 3. Check Mobile layout
    page_mob = browser.new_page(viewport={"width": 375, "height": 812})
    page_mob.goto("http://127.0.0.1:8765", wait_until="networkidle")
    time.sleep(1.5)

    mob_metrics = page_mob.evaluate("""() => {
        const docW = document.documentElement.scrollWidth;
        const winW = window.innerWidth;
        const cmdBar = document.querySelector('.cmd-bar, header');
        const killBtn = document.querySelector('.btn-kill');
        const rail = document.querySelector('.crail');
        return {
            docW,
            winW,
            hasOverflow: docW > winW,
            cmdBarHeight: cmdBar ? Math.round(cmdBar.getBoundingClientRect().height) : null,
            killBtnVisible: killBtn ? (killBtn.getBoundingClientRect().right <= winW && killBtn.getBoundingClientRect().width > 0) : false,
            railDisplay: rail ? getComputedStyle(rail).display : null,
            railWidth: rail ? Math.round(rail.getBoundingClientRect().width) : null
        };
    }""")
    print("Mobile metrics:", mob_metrics)

    page_mob.close()
    browser.close()
