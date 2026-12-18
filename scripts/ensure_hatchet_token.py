"""Wait for Hatchet Lite and create a client API token once on first startup."""
from __future__ import annotations

import os
import sys
import time
from http.cookies import SimpleCookie
from pathlib import Path

import httpx


def _extract_cookies(response: httpx.Response) -> dict[str, str]:
    """Parse Set-Cookie headers directly so Domain=localhost cookies still work on hatchet-lite."""
    jar = SimpleCookie()
    for header in response.headers.get_list("set-cookie"):
        jar.load(header)
    return {name: morsel.value for name, morsel in jar.items()}


def main() -> int:
    server_url = os.getenv("HATCHET_SERVER_URL", "http://hatchet-lite:8888").rstrip("/")
    email = os.getenv("HATCHET_ADMIN_EMAIL", "admin@example.com")
    password = os.getenv("HATCHET_ADMIN_PASSWORD", "Admin123!!")
    token_file = Path(os.getenv("HATCHET_CLIENT_TOKEN_FILE", "/shared/hatchet.token"))

    token_file.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + float(os.getenv("HATCHET_INIT_TIMEOUT", "120"))

    session_cookies: dict[str, str] = {}
    with httpx.Client(base_url=server_url, timeout=5.0) as client:
        while time.monotonic() < deadline:
            try:
                login_resp = client.post(
                    "/api/v1/users/login",
                    json={"email": email, "password": password},
                )
                if login_resp.status_code == 200:
                    session_cookies = _extract_cookies(login_resp)
                    if session_cookies:
                        break
            except httpx.HTTPError:
                pass
            time.sleep(2.0)
        else:
            print(f"Timed out waiting for Hatchet at {server_url}", file=sys.stderr)
            return 1

        memberships = client.get("/api/v1/users/memberships", cookies=session_cookies)
        memberships.raise_for_status()
        rows = memberships.json().get("rows", [])
        if not rows:
            print("No tenant membership found for Hatchet admin user", file=sys.stderr)
            return 1
        tenant_id = rows[0]["tenant"]["metadata"]["id"]

        if token_file.exists():
            existing = token_file.read_text(encoding="utf-8").strip()
            if existing.startswith("ey"):
                check = client.get(
                    f"/api/v1/tenants/{tenant_id}/api-tokens",
                    headers={"Authorization": f"Bearer {existing}"},
                )
                if check.status_code == 200:
                    print(f"hatchet token already valid at {token_file}", flush=True)
                    return 0

        token_resp = client.post(
            f"/api/v1/tenants/{tenant_id}/api-tokens",
            json={"name": "letter-room-local"},
            cookies=session_cookies,
        )
        token_resp.raise_for_status()
        token = token_resp.json()["token"].strip()
        token_file.write_text(token + "\n", encoding="utf-8")
        print(f"created Hatchet client token at {token_file} for tenant {tenant_id}", flush=True)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
