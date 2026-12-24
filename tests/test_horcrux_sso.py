"""Horcrux 계정으로 로그인 — 가짜 Horcrux 플랫폼(OIDC 공급자)을 띄워 흐름 전체를 검증한다.

가짜 플랫폼은 실제처럼 ES256 으로 ID 토큰에 서명하고, PAR · PKCE(S256) · Basic 인증을 확인한다.
뒤쪽은 플랫폼이 Eureka 로 보내는 백채널 로그아웃 토큰 · 계정 이벤트 토큰(같은 키로 서명)을 받는 쪽의 검증.
"""

import base64
import hashlib
import time
import uuid
from urllib.parse import parse_qs, urlparse

import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import select

from education.config import get_settings
from education.db import models as m
from education.services import horcrux

ISS = "https://hx.test"
CLIENT_ID, SECRET = "hxc_eureka", "hxs_secret"
REDIRECT = "http://localhost:8000/api/auth/horcrux/callback"
CONSENT = {"over_14": True, "agreed_terms": True}


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class FakePlatform:
    def __init__(self):
        self.key, self.kid = ec.generate_private_key(ec.SECP256R1()), "k1"
        self.par: dict[str, dict] = {}
        self.codes: dict[str, dict] = {}
        self.user = {"sub": "hx-user-1", "email": "Teacher@Horcrux.dev", "email_verified": False, "name": "신선생"}
        self.calls: list[str] = []
        self.with_par = True
        self.meta_issuer = ISS
        self.tamper: dict = {}  # ID 토큰·사용자 정보를 일부러 틀리게
        self.sid = "pub-sid-1"  # 플랫폼 세션의 공개 sid (ID 토큰에 담긴다)

    # --- 브라우저가 플랫폼에서 로그인·동의를 마치면 코드를 받는다 ---
    def login(self, authorize_url: str) -> dict:
        q = {k: v[0] for k, v in parse_qs(urlparse(authorize_url).query).items()}
        params = self.par.pop(q["request_uri"]) if "request_uri" in q else q
        assert params["client_id"] == CLIENT_ID
        code = uuid.uuid4().hex
        self.codes[code] = params
        return {"code": code, "state": params["state"], "iss": ISS}

    def _authed(self, req: httpx2.Request) -> bool:
        expected = "Basic " + base64.b64encode(f"{CLIENT_ID}:{SECRET}".encode()).decode()
        return req.headers.get("authorization") == expected

    def id_token(self, params: dict) -> str:
        now = int(time.time())
        claims = {"iss": ISS, "aud": CLIENT_ID, "azp": CLIENT_ID, "sub": self.user["sub"], "iat": now, "exp": now + 600,
                  "nonce": params.get("nonce"), "email": self.user["email"], "name": self.user["name"], "sid": self.sid}
        claims |= self.tamper.get("claims", {})
        key = self.tamper.get("key", self.key)
        return jwt.encode(claims, key, algorithm="ES256",
                          headers={"kid": self.tamper.get("kid", self.kid), "typ": self.tamper.get("typ", "JWT")})

    # --- 플랫폼 → Eureka: 백채널 로그아웃 · 계정 이벤트 ---
    def push_token(self, typ: str, events: dict, *, key=None, kid=None, **claims) -> str:
        now = int(time.time())
        body = {"iss": ISS, "aud": CLIENT_ID, "iat": now, "exp": now + 120, "jti": uuid.uuid4().hex, "events": events} | claims
        body = {k: v for k, v in body.items() if v is not None}
        return jwt.encode(body, key or self.key, algorithm="ES256", headers={"kid": kid or self.kid, "typ": typ})

    def logout_token(self, sub: str | None = "hx-user-1", sid: str | None = None, **kw) -> str:
        return self.push_token(kw.pop("typ", "logout+jwt"), kw.pop("events", {horcrux.BACKCHANNEL_LOGOUT_EVENT: {}}), sub=sub, sid=sid, **kw)

    def event_token(self, event: str, data: dict | None = None, sub: str = "hx-user-1", **kw) -> str:
        return self.push_token(kw.pop("typ", "secevent+jwt"), {horcrux.EVENT_PREFIX + event: data or {}}, sub=sub, **kw)

    def handler(self, req: httpx2.Request) -> httpx2.Response:
        path = req.url.path
        self.calls.append(path)
        form = {k: v[0] for k, v in parse_qs(req.content.decode()).items()} if req.method == "POST" else {}
        if path == "/.well-known/openid-configuration":
            doc = {"issuer": self.meta_issuer, "authorization_endpoint": f"{ISS}/oauth/authorize",
                   "token_endpoint": f"{ISS}/oauth/token", "userinfo_endpoint": f"{ISS}/oauth/userinfo",
                   "jwks_uri": f"{ISS}/oauth/jwks"}
            if self.with_par:
                doc["pushed_authorization_request_endpoint"] = f"{ISS}/oauth/par"
            return httpx2.Response(200, json=doc)
        if path == "/oauth/par":
            if not self._authed(req):
                return httpx2.Response(401, json={"error": "invalid_client"})
            uri = f"urn:ietf:params:oauth:request_uri:{uuid.uuid4().hex}"
            self.par[uri] = form | {"client_id": CLIENT_ID}
            return httpx2.Response(201, json={"request_uri": uri, "expires_in": 60})
        if path == "/oauth/token":
            params = self.codes.pop(form.get("code", ""), None)
            if not self._authed(req):
                return httpx2.Response(401, json={"error": "invalid_client"})
            challenge = _b64(hashlib.sha256(form.get("code_verifier", "").encode()).digest())
            if params is None or form.get("redirect_uri") != params["redirect_uri"] or challenge != params["code_challenge"]:
                return httpx2.Response(400, json={"error": "invalid_grant"})
            return httpx2.Response(200, json={"access_token": "at-" + uuid.uuid4().hex, "token_type": "Bearer",
                                              "expires_in": 600, "id_token": self.id_token(params)})
        if path == "/oauth/jwks":
            jwk = jwt.algorithms.ECAlgorithm.to_jwk(self.key.public_key(), as_dict=True)
            return httpx2.Response(200, json={"keys": [jwk | {"kid": self.kid, "alg": "ES256", "use": "sig"}]})
        if path == "/oauth/userinfo":
            if not req.headers.get("authorization", "").startswith("Bearer at-"):
                return httpx2.Response(401, json={"error": "invalid_token"})
            return httpx2.Response(200, json=self.user | self.tamper.get("userinfo", {}))
        return httpx2.Response(404)


@pytest.fixture
def platform(monkeypatch):
    s = get_settings()
    for k, v in {"horcrux_issuer": ISS, "horcrux_client_id": CLIENT_ID, "horcrux_client_secret": SECRET,
                 "public_base_url": "http://localhost:8000"}.items():
        monkeypatch.setattr(s, k, v)
    p = FakePlatform()
    monkeypatch.setattr(horcrux, "_client", lambda: httpx2.Client(transport=httpx2.MockTransport(p.handler)))
    horcrux._meta.update(at=0.0, issuer=None, doc=None)
    horcrux._jwks.update(at=0.0, url=None, keys={})
    horcrux._seen_jti.clear()
    return p


def fragment(res) -> dict:
    assert res.status_code == 302, res.text
    loc = urlparse(res.headers["location"])
    assert loc.path == "/app/login.html", res.headers["location"]
    return {k: v[0] for k, v in parse_qs(loc.fragment, keep_blank_values=True).items()}


def start(client, path="/api/auth/horcrux/start"):
    res = client.get(path, follow_redirects=False)
    assert res.status_code == 302, res.text
    return res.headers["location"]


def login_via_horcrux(client, platform, **override) -> dict:
    back = platform.login(start(client)) | override
    return fragment(client.get("/api/auth/horcrux/callback", params=back, follow_redirects=False))


def test_hidden_until_configured(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "horcrux_issuer", None)
    assert client.get("/api/auth/providers").json()["horcrux"] is False
    assert fragment(client.get("/api/auth/horcrux/start", follow_redirects=False))["error"] == "not_configured"
    assert fragment(client.get(f"/api/auth/horcrux/initiate?iss={ISS}", follow_redirects=False))["error"] == "not_configured"


def test_start_pushes_request_with_pkce(client, platform):
    assert client.get("/api/auth/providers").json()["horcrux"] is True
    url = urlparse(start(client))
    q = parse_qs(url.query)
    # 주소창에는 client_id 와 request_uri 만 — 요청 내용은 PAR 로 서버끼리 보냈다
    assert f"{url.scheme}://{url.netloc}{url.path}" == f"{ISS}/oauth/authorize" and set(q) == {"client_id", "request_uri"}
    sent = platform.par[q["request_uri"][0]]
    assert sent["code_challenge_method"] == "S256" and len(sent["code_challenge"]) == 43
    assert sent["scope"] == "openid profile email" and sent["redirect_uri"] == REDIRECT
    assert sent["nonce"] and sent["state"] in client.cookies.get("eureka_oauth_state", "")
    assert "code_verifier" not in sent


def test_without_par_sends_pkce_in_the_url(client, platform):
    platform.with_par = False
    q = parse_qs(urlparse(start(client)).query)
    assert q["code_challenge_method"] == ["S256"] and q["client_id"] == [CLIENT_ID] and "nonce" in q
    f = fragment(client.get("/api/auth/horcrux/callback", params=platform.login(start(client)), follow_redirects=False))
    assert "social_signup" in f


def test_new_user_signs_up_once_then_logs_in(client, platform, db):
    f = login_via_horcrux(client, platform)
    assert f["provider"] == "horcrux" and f["email"] == "teacher@horcrux.dev" and f["name"] == "신선생"
    r = client.post("/api/auth/social/complete", json={"signup_token": f["social_signup"], **CONSENT})
    assert r.status_code == 201, r.text
    user = db.scalar(select(m.User).where(m.User.email == "teacher@horcrux.dev"))
    assert user.email_verified is False  # 플랫폼은 이메일 주인을 확인하지 않았다
    acc = db.scalar(select(m.OAuthAccount).where(m.OAuthAccount.user_id == user.id))
    assert (acc.provider, acc.provider_user_id) == ("horcrux", "hx-user-1")

    again = login_via_horcrux(client, platform)
    token = client.post("/api/auth/social/exchange", json={"ticket": again["login_ticket"]})
    assert token.status_code == 200 and token.json()["user"]["email"] == "teacher@horcrux.dev"
    methods = db.scalars(select(m.LoginEvent.method).where(m.LoginEvent.user_id == user.id)).all()
    assert set(methods) == {"horcrux"} and len(methods) == 2


def test_platform_open_button_starts_login_only_for_our_issuer(client, platform):
    assert fragment(client.get("/api/auth/horcrux/initiate?iss=https://evil.test", follow_redirects=False))["error"] == "issuer"
    assert fragment(client.get("/api/auth/horcrux/initiate", follow_redirects=False))["error"] == "issuer"
    url = start(client, f"/api/auth/horcrux/initiate?iss={ISS}")
    assert url.startswith(f"{ISS}/oauth/authorize?") and "request_uri=" in url
    f = fragment(client.get("/api/auth/horcrux/callback", params=platform.login(url), follow_redirects=False))
    assert "social_signup" in f


def test_callback_checks_issuer_even_on_error(client, platform):
    assert login_via_horcrux(client, platform, iss="https://evil.test")["error"] == "issuer"
    st = parse_qs(urlparse(start(client)).query)
    no_iss = client.get("/api/auth/horcrux/callback?error=access_denied", follow_redirects=False)
    assert fragment(no_iss)["error"] == "issuer"
    cancelled = client.get(f"/api/auth/horcrux/callback?error=access_denied&iss={ISS}", follow_redirects=False)
    assert fragment(cancelled)["error"] == "cancelled" and st


@pytest.mark.parametrize("tamper", [
    {"claims": {"nonce": "other"}},                       # 다른 흐름의 ID 토큰
    {"claims": {"aud": "hxc_someone_else"}},              # 다른 앱에 준 토큰
    {"claims": {"iss": "https://evil.test"}},
    {"claims": {"exp": int(time.time()) - 120}},          # 만료
    {"typ": "at+jwt"},                                     # 접근 토큰을 ID 토큰 자리에
    {"key": ec.generate_private_key(ec.SECP256R1())},     # 같은 kid, 다른 키로 서명(위조)
    {"kid": "unknown"},
    {"userinfo": {"sub": "hx-user-2"}},                    # 사용자 정보가 다른 사람
])
def test_rejects_bad_tokens(client, platform, db, tamper):
    platform.tamper = tamper
    assert login_via_horcrux(client, platform)["error"] == "provider"
    assert db.scalar(select(m.OAuthAccount).where(m.OAuthAccount.provider == "horcrux")) is None


def test_code_without_matching_pkce_is_refused(client, platform, monkeypatch):
    back = platform.login(start(client))
    monkeypatch.setattr(horcrux, "code_verifier", lambda state: "x" * 43)
    assert fragment(client.get("/api/auth/horcrux/callback", params=back, follow_redirects=False))["error"] == "provider"


def test_discovery_issuer_mismatch_and_unreachable_platform(client, platform, monkeypatch):
    platform.meta_issuer = "https://other.test"
    assert fragment(client.get("/api/auth/horcrux/start", follow_redirects=False))["error"] == "provider"

    def down(req):
        raise httpx2.ConnectError("down", request=req)
    monkeypatch.setattr(horcrux, "_client", lambda: httpx2.Client(transport=httpx2.MockTransport(down)))
    horcrux._meta.update(at=0.0, doc=None)
    assert fragment(client.get("/api/auth/horcrux/start", follow_redirects=False))["error"] == "provider"


def test_signing_key_rotation_is_picked_up(client, platform):
    login_via_horcrux(client, platform)
    platform.key, platform.kid = ec.generate_private_key(ec.SECP256R1()), "k2"  # 플랫폼이 키를 교체
    assert "social_signup" in login_via_horcrux(client, platform)
    assert platform.calls.count("/oauth/jwks") == 2  # 처음 + 모르는 kid 를 만났을 때 한 번


def test_same_email_is_not_linked_without_password(client, platform, db):
    from conftest import signup
    headers = signup(client, email="teacher@horcrux.dev", password="abc12345")
    user = db.scalar(select(m.User).where(m.User.email == "teacher@horcrux.dev"))
    user.email_verified = True  # 기존 계정이 이메일 인증까지 했어도
    db.commit()

    f = login_via_horcrux(client, platform)
    assert "social_link" in f and f["email"] == "teacher@horcrux.dev"  # 자동 연결하지 않고 비밀번호를 묻는다
    assert db.scalar(select(m.OAuthAccount).where(m.OAuthAccount.provider == "horcrux")) is None
    wrong = client.post("/api/auth/social/link", json={"link_token": f["social_link"], "password": "nope1234"})
    assert wrong.status_code == 403
    ok = client.post("/api/auth/social/link", json={"link_token": f["social_link"], "password": "abc12345"})
    assert ok.status_code == 200
    assert "login_ticket" in login_via_horcrux(client, platform)
    headers = {"Authorization": f"Bearer {ok.json()['access_token']}"}  # 새로 로그인했으니 새 토큰 (한 계정 한 세션)
    assert client.get("/api/me/connections", headers=headers).json()["accounts"][0]["provider"] == "horcrux"


def test_connect_from_settings(client, platform, db):
    from conftest import signup
    headers = signup(client, email="student@example.com")
    assert client.get("/api/me/connections", headers=headers).json()["available"]["horcrux"] is True
    url = client.post("/api/me/connections/horcrux/start", headers=headers).json()["url"]
    res = client.get("/api/auth/horcrux/callback", params=platform.login(url), follow_redirects=False)
    assert res.status_code == 302 and res.headers["location"].endswith("?linked=horcrux")
    accounts = client.get("/api/me/connections", headers=headers).json()["accounts"]
    assert [(a["provider"], a["email"]) for a in accounts] == [("horcrux", "teacher@horcrux.dev")]

    platform.meta_issuer = "https://other.test"  # 플랫폼에 닿지 못하면 연결 시작이 502
    horcrux._meta.update(at=0.0, doc=None)
    assert client.post("/api/me/connections/horcrux/start", headers=headers).status_code == 502


# ---------- 플랫폼 → Eureka: 백채널 로그아웃 · 계정 이벤트 ----------
def signed_up(client, platform) -> dict:
    """Horcrux 로 가입하고 로그인한 상태 → Authorization 헤더"""
    f = login_via_horcrux(client, platform)
    r = client.post("/api/auth/social/complete", json={"signup_token": f["social_signup"], **CONSENT})
    assert r.status_code == 201, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def bc_logout(client, token: str):
    return client.post("/api/auth/horcrux/backchannel-logout", data={"logout_token": token})


def push_event(client, token: str, content_type="application/secevent+jwt"):
    return client.post("/api/auth/horcrux/events", content=token, headers={"content-type": content_type})


def test_platform_logout_ends_only_that_horcrux_login(client, platform, db):
    headers = signed_up(client, platform)
    user = db.scalar(select(m.User).where(m.User.email == "teacher@horcrux.dev"))
    assert user.sso_sid == "pub-sid-1"

    other = bc_logout(client, platform.logout_token(sid="pub-sid-other"))  # 다른 플랫폼 세션이 끝남 → 그대로
    assert other.status_code == 200 and other.headers["cache-control"] == "no-store"
    assert client.get("/api/me", headers=headers).status_code == 200

    assert bc_logout(client, platform.logout_token(sid="pub-sid-1")).status_code == 200
    res = client.get("/api/me", headers=headers)
    assert res.status_code == 401 and res.headers["x-session-replaced"] == "sso" and "Horcrux" in res.json()["detail"]
    db.refresh(user)
    assert user.sso_sid is None and user.session_id.startswith("h-")


def test_sid_only_logout_finds_the_login(client, platform):
    headers = signed_up(client, platform)
    assert bc_logout(client, platform.logout_token(sub=None, sid="pub-sid-1")).status_code == 200
    assert client.get("/api/me", headers=headers).status_code == 401


def test_password_login_is_not_ended_by_platform(client, platform, db):
    from conftest import signup
    signup(client, email="teacher@horcrux.dev", password="abc12345")
    f = login_via_horcrux(client, platform)
    assert client.post("/api/auth/social/link", json={"link_token": f["social_link"], "password": "abc12345"}).status_code == 200
    # 같은 계정에 이번에는 비밀번호로 로그인 → 플랫폼이 이 사람의 로그인을 모두 끝내라고 해도 그대로
    r = client.post("/api/auth/login", json={"email": "teacher@horcrux.dev", "password": "abc12345"})
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
    assert bc_logout(client, platform.logout_token()).status_code == 200
    assert push_event(client, platform.event_token("account.disabled")).status_code == 202
    assert client.get("/api/me", headers=headers).status_code == 200


def test_sub_only_logout_ends_horcrux_login(client, platform):
    headers = signed_up(client, platform)
    assert bc_logout(client, platform.logout_token(sub="hx-someone-else")).status_code == 200  # 모르는 사람 → 200, 그대로
    assert client.get("/api/me", headers=headers).status_code == 200
    assert bc_logout(client, platform.logout_token()).status_code == 200
    assert client.get("/api/me", headers=headers).status_code == 401


@pytest.mark.parametrize("bad", [
    {"typ": "JWT"},                                        # ID 토큰을 로그아웃 토큰 자리에
    {"aud": "hxc_someone_else"},                           # 다른 앱에 보낸 토큰
    {"iss": "https://evil.test"},
    {"exp": int(time.time()) - 120},                       # 만료
    {"events": {"urn:other": {}}},                         # 백채널 로그아웃 이벤트가 아님
    {"nonce": "n"},                                        # 로그아웃 토큰에는 nonce 가 없어야 한다
    {"sub": None, "sid": None},                            # 누구를 로그아웃할지 없음
    {"key": ec.generate_private_key(ec.SECP256R1())},     # 위조
    {"jti": None},
])
def test_rejects_bad_logout_tokens(client, platform, bad):
    headers = signed_up(client, platform)
    res = bc_logout(client, platform.logout_token(**({"sid": "pub-sid-1"} | bad)))
    assert res.status_code == 400 and res.json()["error"] == "invalid_request"
    assert client.get("/api/me", headers=headers).status_code == 200


def test_same_logout_token_is_used_once(client, platform):
    signed_up(client, platform)
    token = platform.logout_token(sub="hx-someone-else")
    assert bc_logout(client, token).status_code == 200
    assert bc_logout(client, token).status_code == 400  # 같은 jti 를 다시 받으면 거절
    assert bc_logout(client, "").status_code == 400


def test_garbage_kids_do_not_hammer_the_platform(client, platform):
    signed_up(client, platform)
    before = platform.calls.count("/oauth/jwks")
    for _ in range(5):
        assert bc_logout(client, platform.logout_token(kid=uuid.uuid4().hex)).status_code == 400
    assert platform.calls.count("/oauth/jwks") == before  # 방금 받은 키 목록이 있으니 다시 받지 않는다


def test_account_events(client, platform, db):
    headers = signed_up(client, platform)
    assert push_event(client, platform.event_token("account.enabled")).status_code == 202
    assert push_event(client, platform.event_token("account.something_new")).status_code == 202  # 모르는 이벤트는 받기만
    updated = platform.event_token("account.updated", {"changed": ["email"], "claims": {"email": "New@Horcrux.dev"}})
    assert push_event(client, updated).status_code == 202
    acc = db.scalar(select(m.OAuthAccount).where(m.OAuthAccount.provider == "horcrux"))
    db.refresh(acc)
    assert acc.email == "new@horcrux.dev"
    assert client.get("/api/me", headers=headers).json()["email"] == "teacher@horcrux.dev"  # Eureka 계정 이메일은 그대로

    assert push_event(client, platform.event_token("account.disabled"), content_type="application/json").status_code == 400
    assert push_event(client, platform.event_token("account.disabled", typ="logout+jwt")).status_code == 400
    assert client.get("/api/me", headers=headers).status_code == 200
    assert push_event(client, platform.event_token("access.revoked", {"reason": "revoked_by_user"})).status_code == 202
    assert client.get("/api/me", headers=headers).status_code == 401


def test_push_endpoints_need_configuration(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "horcrux_issuer", None)
    assert bc_logout(client, "x").status_code == 404
    assert push_event(client, "x").status_code == 404
