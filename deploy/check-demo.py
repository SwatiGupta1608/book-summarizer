"""Evaluator flow in real Chrome against a deployed URL (localhost or the public tunnel URL).

    uv run --no-project --with playwright python deploy/check-demo.py <base-url> backups/demo-credentials.txt

The password is read from the credentials file and never printed. Asks no questions (0 AI calls).
Screenshots go to ./shots/. Expects the demo account made by deploy/create-demo-account.py.
"""
import os, re, sys
from urllib.parse import urlparse
from playwright.sync_api import sync_playwright

BASE, CRED = sys.argv[1].rstrip("/"), sys.argv[2]
c = dict(l.split(": ", 1) for l in open(CRED).read().splitlines())
results, hosts, errs = [], set(), []
def pass_interstitial(page):
    """Microsoft Dev Tunnels shows a one-time anti-phishing page to browsers; click Continue like a visitor."""
    btn = page.locator("button#continue")
    if btn.count():
        btn.click(); page.wait_for_load_state()
        hosts.clear()  # the interstitial itself is Microsoft's page (it loads Google Fonts); check only the app
        check(True, "dev-tunnel anti-phishing page shown once and passed with Continue")

def check(ok, label):
    results.append(bool(ok)); print(("PASS " if ok else "FAIL ") + label, flush=True)

os.makedirs("shots", exist_ok=True)
with sync_playwright() as p:
    b = p.chromium.launch(channel="chrome", headless=True)
    for name, vp in (("desktop", {"width": 1366, "height": 900}), ("mobile", {"width": 390, "height": 844})):
        ctx = b.new_context(viewport=vp); page = ctx.new_page()
        page.on("request", lambda r: hosts.add(f"{urlparse(r.url).scheme}://{urlparse(r.url).netloc}"))
        page.on("console", lambda m: errs.append(m.text) if m.type == "error" else None)
        page.goto(BASE + "/"); pass_interstitial(page); page.wait_for_url("**/login")
        check(page.url.endswith("/login"), f"[{name}] logged-out / redirects to /login")
        if name == "desktop":
            page.get_by_role("button", name="Sign up").click()
            page.get_by_placeholder("you@example.com").fill("someone@example.com")
            page.get_by_placeholder("At least 6 characters").fill("whatever123")
            page.locator("form button:not([type=button])").click()
            page.wait_for_timeout(1500)
            check(page.get_by_text("Sign-up is closed").count() > 0, "[desktop] sign-up closed message shown")
            page.get_by_role("button", name="Log in").first.click()
        page.get_by_placeholder("you@example.com").fill(c["email"])
        page.get_by_placeholder("At least 6 characters").fill(c["password"])
        page.locator("form button:not([type=button])").click()
        page.wait_for_url(BASE + "/")
        page.get_by_text("The Varnholt Chronicle").first.wait_for()
        check(True, f"[{name}] library shows the demo book")
        page.get_by_role("link", name="Open The Varnholt Chronicle").first.click()
        page.wait_for_url("**/books/**")
        page.get_by_text("100 words").first.wait_for(timeout=15000)
        check(True, f"[{name}] book page shows the 100-word summary")
        for d in page.locator("details summary").all(): d.click()
        body = page.inner_text("body")
        check(len(re.findall(r"\bp\. \d+\b", body)) >= 3, f"[{name}] past-session answers show page citations")
        check(page.locator("details").count() >= 1, f"[{name}] past sessions (history) listed")
        sw = page.evaluate("document.documentElement.scrollWidth")
        check(sw <= vp["width"], f"[{name}] no horizontal overflow (scrollWidth {sw})")
        page.screenshot(path=f"shots/demo-{name}.png", full_page=False)
        page.get_by_role("button", name="Log out").click(); page.wait_for_url("**/login")
        page.goto(BASE + "/"); page.wait_for_url("**/login")
        check(True, f"[{name}] logout returns to /login and / stays protected")
        ctx.close()
    b.close()
check(hosts == {BASE}, f"all requests same-origin: {sorted(hosts)}")
check(not [e for e in errs if "401" not in e and "403" not in e], f"no unexpected console errors ({len(errs)} total)")
print(f"{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
