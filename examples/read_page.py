#!/usr/bin/env python3
"""Read one public page through the shared browser; print one JSON line.

    python3 -m scout_gate run --site example -- python3 examples/read_page.py https://example.com
"""

import argparse
import json
import os
import signal
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scout_gate import cdp  # noqa: E402

# error_code values listed in trip_codes (see default.toml) stop the whole site.
STATUS_CODES = {401: "LOGIN_REQUIRED", 429: "RATE_LIMITED"}


def fail(url, code, detail):
    print(json.dumps({"ok": False, "url": url, "error_code": code, "detail": detail}, ensure_ascii=False))
    return 1


def main():
    parser = argparse.ArgumentParser(description="Read one public page.")
    parser.add_argument("url")
    parser.add_argument("--wall-selector", help="CSS selector that only matches a verification wall")
    parser.add_argument("--timeout", type=float, default=30, help="seconds for the page to load")
    args = parser.parse_args()
    # The gate stops a command with SIGTERM; unwind so our tab still gets closed.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    url = args.url
    if not url.lower().startswith(("http://", "https://")):
        return fail(url, "BAD_URL", "only http and https URLs are read")

    try:
        with cdp.new_tab() as tab:
            status = tab.navigate(url, args.timeout)
            if status in STATUS_CODES:
                return fail(url, STATUS_CODES[status], f"HTTP {status}")
            if args.wall_selector and tab.evaluate(
                    f"document.querySelector({json.dumps(args.wall_selector)}) !== null"):
                return fail(url, "VERIFY_CHALLENGE", "the wall selector matched")
            if status and status >= 400:
                return fail(url, "HTTP_ERROR", f"HTTP {status}")
            page = tab.evaluate("({url: location.href, title: document.title,"
                                " text: document.body ? document.body.innerText : ''})")
    except cdp.PageTimeout as exc:
        return fail(url, STATUS_CODES.get(exc.status, exc.error_code), str(exc))
    except cdp.CDPError as exc:
        return fail(url, exc.error_code, str(exc))

    # The tab is closed and the browser is no longer needed. Behind the gate,
    # say so (on its own line, flushed) so the next agent can start while we
    # post-process. The site stays locked until this command exits.
    if os.environ.get("SCOUT_GATE") == "1":
        print("SCOUT_GATE_RELEASE", flush=True)

    text = page["text"][:2000]  # stands in for slower work: parsing, saving, ...
    print(json.dumps({"ok": True, "url": page["url"], "title": page["title"], "text": text}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
