"""Post-deploy smoke test: is the deployment actually usable?

    python scripts/smoke_test.py https://<ip>.nip.io --origin https://<site>.vercel.app
    python scripts/smoke_test.py https://<ip>.nip.io --skip-chat   # no LLM call

Read-only apart from one chat question (skippable), and it only needs the
public demo account. Exits non-zero on the first failed check, so it can gate
a deploy script or CI job.
"""

from __future__ import annotations

import argparse
import sys
import time

import httpx

DEMO = {"username": "demo@lumen.dev", "password": "try-lumen-demo"}


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  {'PASS' if ok else 'FAIL'}  {name}{f'  ({detail})' if detail else ''}")
    if not ok:
        sys.exit(1)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("base_url")
    parser.add_argument("--origin", help="frontend origin that must pass CORS")
    parser.add_argument("--skip-chat", action="store_true", help="don't spend an LLM call")
    args = parser.parse_args()
    base = args.base_url.rstrip("/")
    api = f"{base}/api/v1"

    with httpx.Client(timeout=60) as http:
        res = http.get(f"{base}/health")
        check("health", res.status_code == 200, res.text[:80])
        check("HTTPS", res.url.scheme == "https" or not base.startswith("https"))

        res = http.post(f"{api}/auth/login", data=DEMO)
        check("demo login", res.status_code == 200, f"HTTP {res.status_code}")
        auth = {"Authorization": f"Bearer {res.json()['access_token']}"}

        docs = http.get(f"{api}/documents/", headers=auth).json()
        ready = [d["filename"] for d in docs if d["status"] == "completed"]
        check("demo documents indexed", len(ready) >= 1, f"{len(ready)} ready: {', '.join(ready)}")

        if args.origin:
            res = http.options(
                f"{api}/auth/login",
                headers={"Origin": args.origin, "Access-Control-Request-Method": "POST"},
            )
            allowed = res.headers.get("access-control-allow-origin", "")
            check("CORS allows the frontend", allowed == args.origin, allowed or "no header")

        if not args.skip_chat:
            start = time.perf_counter()
            res = http.post(
                f"{api}/chat/",
                json={"message": "What is the hotel cap in London?"},
                headers=auth,
                timeout=120,
            )
            body = res.json() if res.status_code == 200 else {}
            took = time.perf_counter() - start
            check(
                "chat answers", res.status_code == 200 and bool(body.get("message")), f"{took:.1f}s"
            )
            check("answer cites a source", bool(body.get("sources")))
            report = body.get("verification")
            if body.get("cached"):
                print(
                    "  info  answer served from the semantic cache (no figure check on cached answers)"
                )
            elif report:
                print(f"  info  figures verified: {report['verified']}/{report['checked']}")

    print("smoke test passed")


if __name__ == "__main__":
    main()
