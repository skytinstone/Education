"""Horcrux 계정으로 로그인 — 가짜 Horcrux 플랫폼(OIDC 공급자)을 띄워 흐름 전체를 검증한다.

가짜 플랫폼은 실제처럼 ES256 으로 ID 토큰에 서명하고, PAR · PKCE(S256) · Basic 인증을 확인한다.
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
                  "nonce": params.get("nonce"), "email": self.user["email"], "name": self.user["name"]}
        claims |= self.tamper.get("claims", {})
        key = self.tamper.get("key", self.key)
        return jwt.encode(claims, key, algorithm="ES256",
                          headers={"kid": self.tamper.get("kid", self.kid), "typ": self.tamper.get("typ", "JWT")})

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
