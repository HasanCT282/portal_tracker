"""Watch your student portal and alert you when course registration shows up.

Runs on GitHub Actions (watch.yml). Needs these secrets:
PORTAL_URL (login page), PORTAL_USER, PORTAL_PASS, NTFY_TOPIC.
Optional: PAGE_URL (page to watch, if not the one shown after login),
TELEGRAM_USER (@username, for a voice call).
"""
import json
import os
import random
import re
import time

import requests
from playwright.sync_api import sync_playwright

CHECK_EVERY = 120  # seconds; keep it gentle on the portal
KEYWORDS = ["registration", "foreign language", "course reg", "enrol"]
TOPIC = os.environ["NTFY_TOPIC"]  # long random ntfy.sh topic name


def notify(message):
    print("\a" + time.strftime("%H:%M:%S"), message)
    try:
        requests.post(f"https://ntfy.sh/{TOPIC}", data=message.encode(),
                      headers={"Priority": "urgent", "Title": "Portal watcher"},
                      timeout=15).raise_for_status()
    except requests.RequestException as error:
        print("Phone notification failed:", error)


def read_lines(page):
    """Visible text of every frame, with digits removed so clocks don't trigger alerts."""
    lines = set()
    for frame in page.frames:
        try:
            text = frame.inner_text("body", timeout=5000)
        except Exception:
            continue
        for line in text.lower().splitlines():
            line = re.sub(r"\d+", "", line).strip()
            if line:
                lines.add(line)
    return lines


def logged_out(page):
    return any(f.query_selector("input[type=password]") for f in page.frames)


def ask_phone(png):
    """Send a screenshot to your phone and wait up to 10 minutes for your reply."""
    since = int(time.time())
    requests.put(f"https://ntfy.sh/{TOPIC}", data=png, timeout=30,
                 headers={"Filename": "captcha.png", "Priority": "urgent",
                          "Title": f"Send the captcha to {TOPIC}-reply"}).raise_for_status()
    while time.time() - since < 600:
        time.sleep(5)
        response = requests.get(f"https://ntfy.sh/{TOPIC}-reply/json",
                                params={"poll": 1, "since": since}, timeout=30)
        for line in response.text.splitlines():
            item = json.loads(line)
            if item.get("event") == "message":
                return item["message"].strip()
    return None


def pick_undergraduate(page):
    """The page has Employee (default), Undergraduate and Postgraduate logins."""
    word = re.compile(r"under\s*-?\s*graduate", re.I)
    for select in page.locator("select:visible").all():  # dropdown
        for label in select.locator("option").all_inner_texts():
            if word.search(label):
                select.select_option(label=label)
                page.wait_for_load_state("networkidle")
                return
    for role in ("radio", "tab", "button", "link"):
        item = page.get_by_role(role, name=word)
        if item.count():
            item.first.click()
            break
    else:
        page.get_by_text(word).first.click(timeout=10000)
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(1000)


def login(page, username, password):
    """Fill in the login form; you supply the captcha from your phone."""
    for _ in range(3):
        page.reload(wait_until="networkidle")  # fresh captcha
        pick_undergraduate(page)
        answer = ask_phone(page.screenshot())  # taken before anything is filled in
        if not answer:
            return False
        boxes = page.locator(
            "input:visible:not([type=password]):not([type=hidden]):not([type=submit])"
            ":not([type=button]):not([type=checkbox]):not([type=radio])")
        # Assumes box order: username first, captcha last. Adjust if your portal differs.
        boxes.first.fill(username)
        page.locator("input[type=password]:visible").first.fill(password)
        boxes.last.fill(answer)
        boxes.last.press("Enter")
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(3000)
        if not logged_out(page):
            return True
    return False


def open_session(page):
    """Sign in, or reuse the login saved by the previous run."""
    if os.path.exists("saved/url.txt"):
        url = open("saved/url.txt").read()
        try:
            page.goto(url, wait_until="networkidle", timeout=60000)
            if not logged_out(page):
                return url
        except Exception as error:
            print("Could not reuse login:", type(error).__name__)
    call_me("Portal watcher needs a captcha. Open ntfy.")
    return sign_in(page)


def save(page, url, baseline):
    os.makedirs("saved", exist_ok=True)
    page.context.storage_state(path="saved/state.json")
    with open("saved/url.txt", "w") as f:
        f.write(url)
    with open("saved/baseline.json", "w") as f:
        json.dump(sorted(baseline), f)


def sign_in(page):
    page.goto(os.environ["PORTAL_URL"], wait_until="networkidle", timeout=60000)
    if not login(page, os.environ["PORTAL_USER"], os.environ["PORTAL_PASS"]):
        notify("Login failed or no captcha reply. Run the workflow again.")
        raise SystemExit(1)
    url = os.environ.get("PAGE_URL") or page.url
    page.goto(url, wait_until="networkidle", timeout=60000)
    notify("Logged in. Watching now.")
    return url


def call_me(text="Check your student portal. Course registration may be open."):
    """Telegram voice call through the free CallMeBot service."""
    user = os.environ.get("TELEGRAM_USER")
    if not user:
        return
    try:
        requests.get("https://api.callmebot.com/start.php", timeout=60, params={
            "user": user, "lang": "en-US-Standard-B", "rpt": 3,
            "text": text
        }).raise_for_status()
    except requests.RequestException as error:
        print("Call failed:", type(error).__name__)


def alert(title, lines):
    call_me()
    for _ in range(3):
        notify(f"{title}: " + " | ".join(sorted(lines))[:300])
        time.sleep(10)


def is_up(page):
    try:
        response = page.goto(os.environ["PORTAL_URL"], wait_until="load", timeout=60000)
        return response is not None and response.status < 400 and logged_out_or_in(page)
    except Exception as error:
        print("Portal unreachable:", type(error).__name__)
        return False


def logged_out_or_in(page):
    """A real page has some text; a blank one means the site is still struggling."""
    return bool(read_lines(page))


def wait_until_up(page, stop_at):
    """Wait out an outage, then tell you the portal is back."""
    was_down = False
    while not is_up(page):
        if not was_down:
            notify("Portal is down. I will tell you when it is back.")
            was_down = True
        if time.time() > stop_at:
            return
        time.sleep(CHECK_EVERY)
    if was_down:
        call_me()
        alert_back()


def alert_back():
    for _ in range(3):
        notify("Portal is BACK. Log in and register now.")
        time.sleep(10)


def semester_link(page):
    """'blue', 'grey' or None (not found) for the 'Semester Registration' item."""
    for frame in page.frames:
        try:
            colors = frame.evaluate("""() => {
                const wanted = /semester\\s+registration/i;
                return [...document.querySelectorAll('body *')]
                    .filter(e => !['SCRIPT', 'STYLE'].includes(e.tagName)
                        && wanted.test(e.textContent)
                        && ![...e.children].some(c => wanted.test(c.textContent))
                        && e.getClientRects().length)
                    .map(e => getComputedStyle(e).color);
            }""")
        except Exception:
            continue
        for color in colors:
            r, g, b = (int(float(v)) for v in re.findall(r"[\d.]+", color)[:3])
            if b - r > 60:
                return "blue"
        if colors:
            return "grey"
    return None


def check_link(page, told):
    """Alert once when the item turns blue. Returns whether you have been told."""
    if not told and semester_link(page) == "blue":
        alert("REGISTRATION is OPEN", ["Semester Registration has turned blue"])
        return True
    return told


def main():
    with sync_playwright() as p:
        saved = "saved/state.json" if os.path.exists("saved/state.json") else None
        page = p.chromium.launch().new_context(storage_state=saved).new_page()
        stop_at = time.time() + 5.5 * 3600  # GitHub ends jobs at 6 hours
        wait_until_up(page, stop_at)
        url = open_session(page)
        if os.path.exists("saved/baseline.json"):
            with open("saved/baseline.json") as f:
                baseline = set(json.load(f))  # catches changes between runs
        else:
            call_me("Test call. Portal watcher has started.")
            baseline = read_lines(page)
            present = [l for l in baseline if any(k in l for k in KEYWORDS)]
            if present:
                notify("Already on the page, please check: " + " | ".join(present)[:300])
        save(page, url, baseline)

        state = semester_link(page)
        notify({"grey": "Semester Registration is still grey. Watching it.",
                "blue": "Semester Registration is already BLUE.",
                None: "Could not find Semester Registration on the watched page!"}[state])
        told = check_link(page, False)

        failures = 0
        while time.time() < stop_at:
            time.sleep(CHECK_EVERY + random.randint(0, 20))
            try:
                response = page.goto(url, wait_until="networkidle", timeout=60000)
                if response is not None and response.status >= 500:
                    raise RuntimeError("server error")
                if failures >= 2:
                    alert_back()
                    failures = 0
                if logged_out(page):
                    notify("Session expired. Captcha coming next.")
                    call_me("Portal session expired. Send the captcha in ntfy.")
                    url = sign_in(page)
                    save(page, url, baseline)
                    continue
                told = check_link(page, told)
                new = read_lines(page) - baseline
                failures = 0
            except Exception as error:
                failures += 1
                print("Check failed:", type(error).__name__)
                if failures == 2:
                    notify("Portal seems down. I will tell you when it is back.")
                continue

            if new:
                hit = any(k in line for k in KEYWORDS for line in new)
                alert("REGISTRATION may be OPEN" if hit else "Portal page changed", new)
                baseline |= new
            else:
                print(time.strftime("%H:%M:%S"), "no change")

        save(page, url, baseline)


if __name__ == "__main__":
    main()
