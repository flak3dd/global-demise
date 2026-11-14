import json
import time
from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    page.goto("http://127.0.0.1:8765", wait_until="networkidle")
    time.sleep(2)

    # 1. Inspect Fonts & CSS tokens
    tokens = page.evaluate("""() => {
        const root = getComputedStyle(document.documentElement);
        return {
            bg: root.getPropertyValue('--bg').trim(),
            surfaceRail: root.getPropertyValue('--surface-rail').trim(),
            panel: root.getPropertyValue('--panel').trim(),
            raised: root.getPropertyValue('--raised').trim(),
            raised2: root.getPropertyValue('--raised-2').trim(),
            hair: root.getPropertyValue('--hair').trim(),
            text: root.getPropertyValue('--text').trim(),
            calm: root.getPropertyValue('--calm').trim(),
            anxiety: root.getPropertyValue('--anxiety').trim(),
            panic: root.getPropertyValue('--panic').trim(),
            geo: root.getPropertyValue('--geo').trim(),
        };
    }""")

    # 2. Inspect CommandBar
    cmdbar = page.evaluate("""() => {
        const bar = document.querySelector('header, .command-bar, .top-bar');
        return {
            exists: !!bar,
            text: bar ? bar.innerText.replace(/\\s+/g, ' ') : null,
        };
    }""")

    # 3. Inspect CommodityRail
    rail = page.evaluate("""() => {
        const railEl = document.querySelector('.commodity-rail, aside, .rail');
        const items = Array.from(document.querySelectorAll('.commodity-rail li, aside li, .rail-card'));
        const nestedButtons = document.querySelectorAll('button button, [role=\"button\"] button, button [role=\"button\"]').length;
        return {
            exists: !!railEl,
            width: railEl ? getComputedStyle(railEl).width : null,
            itemCount: items.length,
            items: items.map(it => it.innerText.replace(/\\s+/g, ' ')),
            nestedButtons: nestedButtons,
        };
    }""")

    # 4. Inspect WorkspaceNav
    nav = page.evaluate("""() => {
        const navEl = document.querySelector('.workspace-nav, nav');
        const tabs = Array.from(document.querySelectorAll('.workspace-nav button, nav button')).map(b => ({
            text: b.innerText.replace(/\\s+/g, ' '),
            ariaSelected: b.getAttribute('aria-selected'),
            active: b.classList.contains('active') || b.getAttribute('aria-selected') === 'true'
        }));
        const scope = document.querySelector('.scope-indicator, .workspace-nav .scope, [class*=\"scope\"]');
        return {
            tabs: tabs,
            scope: scope ? scope.innerText.replace(/\\s+/g, ' ') : null
        };
    }""")

    # 5. Check Tab 1 Content
    tab1_content = page.evaluate("""() => {
        return {
            chart: !!document.querySelector('.main-chart, .chart-container, [class*=\"chart\"]'),
            news: !!document.querySelector('.news-panel, [class*=\"news\"]'),
            regimeHero: !!document.querySelector('.regime-hero, [class*=\"regime\"]'),
            attention: !!document.querySelector('.attention-panel, [class*=\"attention\"]'),
            positions: !!document.querySelector('.positions-table, [class*=\"position\"]'),
        };
    }""")

    print("=== TOKENS ===")
    print(json.dumps(tokens, indent=2))
    print("\n=== COMMAND BAR ===")
    print(json.dumps(cmdbar, indent=2))
    print("\n=== COMMODITY RAIL ===")
    print(json.dumps(rail, indent=2))
    print("\n=== WORKSPACE NAV ===")
    print(json.dumps(nav, indent=2))
    print("\n=== TAB 1 COMPONENTS ===")
    print(json.dumps(tab1_content, indent=2))

    browser.close()
