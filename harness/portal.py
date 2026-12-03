"""Contest backend (https://fundaiagent.esun-ai-challenge.tw): download the DataPack, check and submit the D-Plan.

The backend is a JSON API behind the 玉山 AI 競技場 SSO, so no browser is needed:
  1. GET  {FUND}/api/auth/login?next=/     → redirect to {ARENA}/sso?event=…&redirect_uri=…&state=…
  2. POST {ARENA}/api/token/               {email, password} → JWT access token
  3. POST {ARENA}/api/sso/authorize/       {event, redirect_uri, state} (Bearer) → {redirect_url}
  4. GET  redirect_url                     → the backend's session cookie (+ csrftoken)
Then, with the session cookie and the X-CSRFToken header on POSTs:
  GET  /api/data-pack/                 today's DataPack (JSON)
  POST /api/submissions/dplan/validate/  dry-run check: not stored, not counted against the 25 a day
  POST /api/submissions/dplan/         submit = pressing 送出; the last one of the day counts
  GET  /api/submissions/today/         window + today's status ("received" once a D-Plan is in)

Credentials come from .env: ESUN_EMAIL, ESUN_PASSWORD. Nothing here logs them.
"""
from __future__ import annotations

import logging
from urllib.parse import parse_qs, urlparse

import requests

from .config import env, settings

FUND = "https://fundaiagent.esun-ai-challenge.tw"
ARENA = "https://esun-ai-challenge.tw"
UA = "Mozilla/5.0 (X11; Linux x86_64) agentic-trading-ops"
TIMEOUT = 30
log = logging.getLogger(__name__)


class PortalError(RuntimeError):
    def __init__(self, msg: str, status: int | None = None, code: str | None = None, data: dict | None = None):
        super().__init__(msg)
        self.status, self.code, self.data = status, code, data or {}


def configured() -> bool:
    """Credentials present and config `portal.enabled` (off since the contest ended)."""
    if not settings().get("portal", {}).get("enabled", True):
        return False
    return bool(env("ESUN_EMAIL", required=False) and env("ESUN_PASSWORD", required=False))


class Portal:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers["User-Agent"] = UA
        self.logged_in = False

    # ---- auth -------------------------------------------------------------------------------------------------
    def login(self) -> None:
        r = self.s.get(f"{FUND}/api/auth/login", params={"next": "/"}, allow_redirects=False, timeout=TIMEOUT)
        loc = r.headers.get("Location", "")
        if r.status_code not in (301, 302, 303, 307) or "/sso" not in loc:
            raise PortalError(f"unexpected login redirect: HTTP {r.status_code} → {loc[:120]}", r.status_code)
        q = {k: v[0] for k, v in parse_qs(urlparse(loc).query).items()}
        t = self.s.post(f"{ARENA}/api/token/", timeout=TIMEOUT,
                        json={"email": env("ESUN_EMAIL"), "password": env("ESUN_PASSWORD")})
        if t.status_code != 200:
            raise PortalError(f"arena login failed: HTTP {t.status_code} {_detail(t)}", t.status_code)
        access = t.json()["access"]
        body = {"event": q.get("event", "fundaiagent")}
        for k in ("redirect_uri", "state"):
            if q.get(k):
                body[k] = q[k]
        a = self.s.post(f"{ARENA}/api/sso/authorize/", json=body, timeout=TIMEOUT,
                        headers={"Authorization": f"Bearer {access}"})
        if a.status_code != 200:
            raise PortalError(f"SSO authorize failed: HTTP {a.status_code} {_detail(a)}", a.status_code)
        c = self.s.get(a.json()["redirect_url"], timeout=TIMEOUT)   # follows back into the backend, sets cookies
        if c.status_code >= 400:
            raise PortalError(f"SSO callback failed: HTTP {c.status_code}", c.status_code)
        self.logged_in = True
        log.info("portal: logged in")

    # ---- calls ------------------------------------------------------------------------------------------------
    def _req(self, method: str, path: str, json_body=None) -> requests.Response:
        if not self.logged_in:
            self.login()
        for attempt in range(2):
            headers = {"Accept": "application/json"}
            if method == "POST":
                headers["X-CSRFToken"] = self.s.cookies.get("csrftoken", domain=urlparse(FUND).hostname) \
                    or self.s.cookies.get("csrftoken") or ""
                headers["Referer"] = f"{FUND}/"
            r = self.s.request(method, f"{FUND}/api{path}", json=json_body, headers=headers, timeout=TIMEOUT)
            if r.status_code == 401 and attempt == 0:
                self.login()
                continue
            return r
        return r

    def _json(self, method: str, path: str, json_body=None) -> dict:
        r = self._req(method, path, json_body)
        data = _body(r)
        if r.status_code >= 400:
            raise PortalError(f"{method} {path}: HTTP {r.status_code} {data.get('code') or ''} "
                              f"{data.get('detail') or ''}".strip(), r.status_code, data.get("code"), data)
        return data

    def today(self) -> dict:
        return self._json("GET", "/submissions/today/")

    def datapack(self) -> dict:
        return self._json("GET", "/data-pack/")

    def validate(self, plan: dict) -> dict:
        return self._json("POST", "/submissions/dplan/validate/", plan)

    def submit(self, plan: dict) -> dict:
        return self._json("POST", "/submissions/dplan/", plan)


def _body(r: requests.Response) -> dict:
    try:
        d = r.json()
        return d if isinstance(d, dict) else {"data": d}
    except ValueError:
        return {"detail": r.text[:200]}


def _detail(r: requests.Response) -> str:
    d = _body(r)
    return str(d.get("detail") or d.get("code") or "")[:200]


def audit_counts(res: dict) -> tuple[int, int]:
    """(bad, warn) from a validate/submit response; bad = red items (the day's trades would be voided)."""
    c = (res.get("audit") or res).get("counts") or res.get("counts") or {}
    return int(c.get("bad") or 0), int(c.get("warn") or 0)


def dplan_status(today: dict) -> str:
    return ((today or {}).get("dplan") or {}).get("status") or "missing"
