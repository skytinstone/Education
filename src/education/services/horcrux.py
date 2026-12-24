"""Horcrux 계정으로 로그인 — Horcrux 플랫폼(회사 통합 인증)과의 OpenID Connect 통신.

Google·카카오와 같은 '간편 로그인'으로 다루고(계정 만들기·연결은 api/routers/auth.py 가 맡는다), 여기서는 OIDC 규칙만 지킨다.

- 주소는 설정 안내 문서({issuer}/.well-known/openid-configuration)에서 읽는다. 문서의 issuer 가 설정과 글자까지 같아야 한다.
- 인가 코드 + PKCE(S256). 플랫폼이 PAR 를 알리면 요청을 서버끼리 먼저 보낸다(주소창에 요청 내용이 남지 않게).
- code_verifier 와 nonce 는 state 와 서버 비밀값(JWT_SECRET)으로 만든다(HMAC). state 는 이미 httpOnly 쿠키로 확인하므로
  쿠키를 더 늘리지 않고도 흐름마다 다른 값이 되고, 비밀값을 모르면 state 를 봐도 알 수 없다.
- ID 토큰은 JWKS 공개키(ES256)로 서명을 확인하고 iss · aud · exp · nonce 를 본다. 사용자 정보의 sub 가 ID 토큰과 같아야 한다.
- 플랫폼은 email_verified 를 false 로 보낸다(관리자가 입력한 이메일). 그래서 이메일이 같아도 기존 계정에 자동으로 붙지 않고,
  그 계정의 비밀번호를 확인한 뒤에만 연결된다(auth.py 의 email_taken 흐름).

플랫폼이 Eureka 서버로 보내는 것 (P3, 같은 JWKS 공개키로 검증)
- 백채널 로그아웃 토큰 (OIDC Back-Channel Logout 1.0, 헤더 typ logout+jwt): 플랫폼 세션이 끝났거나(sid) 이 사람의
  Horcrux 로그인을 모두 끝내라(sub 만)는 뜻. verify_logout_token.
- 계정 이벤트 (Security Event Token RFC 8417, 헤더 typ secevent+jwt): urn:horcrux:event:account.disabled 등. verify_event_token.
- 둘 다 iss · aud(우리 client_id) · iat · exp · jti 가 있어야 하고, 같은 jti 는 한 번만 받는다(서버 메모리, 만료까지).
  헤더 typ 가 다르면 받지 않는다 — ID 토큰을 로그아웃 토큰 자리에 넣거나 그 반대를 막는다.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
from urllib.parse import urlencode

import httpx2
import jwt

from education.config import get_settings

SCOPE = "openid profile email"
ALG = "ES256"
_META_TTL = 3600
_JWKS_TTL = 600
_meta: dict = {"at": 0.0, "issuer": None, "doc": None}
_jwks: dict = {"at": 0.0, "url": None, "keys": {}}
BACKCHANNEL_LOGOUT_EVENT = "http://schemas.openid.net/event/backchannel-logout"
EVENT_PREFIX = "urn:horcrux:event:"
_seen_jti: dict[str, float] = {}  # 받은 로그아웃·이벤트 토큰의 jti → 잊어도 되는 시각


class HorcruxError(Exception):
    pass


def issuer() -> str | None:
    v = get_settings().horcrux_issuer
    return v.rstrip("/") if v else None


def credentials() -> tuple[str, str] | None:
    s = get_settings()
    if issuer() and s.horcrux_client_id and s.horcrux_client_secret:
        return s.horcrux_client_id, s.horcrux_client_secret
    return None


def _client() -> httpx2.Client:
    """테스트가 가짜 플랫폼으로 바꿔 끼우는 곳."""
    return httpx2.Client(timeout=10)


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _derive(state: str, purpose: str) -> str:
    key = get_settings().jwt_secret.encode()
    return _b64(hmac.new(key, f"horcrux:{purpose}:{state}".encode(), hashlib.sha256).digest())


def code_verifier(state: str) -> str:
    return _derive(state, "pkce")  # 43자 — RFC 7636 의 43~128자 범위


def nonce(state: str) -> str:
    return _derive(state, "nonce")


def _get_json(http: httpx2.Client, url: str) -> dict:
    res = http.get(url)
    res.raise_for_status()
    return res.json()


def metadata(http: httpx2.Client) -> dict:
    """설정 안내 문서 (1시간 보관)."""
    iss = issuer()
    if _meta["doc"] and _meta["issuer"] == iss and time.monotonic() - _meta["at"] < _META_TTL:
        return _meta["doc"]
    doc = _get_json(http, f"{iss}/.well-known/openid-configuration")
    if doc.get("issuer") != iss:
        raise HorcruxError(f"설정 안내 문서의 issuer 가 달라요: {doc.get('issuer')!r}")
    for k in ("authorization_endpoint", "token_endpoint", "userinfo_endpoint", "jwks_uri"):
        if not isinstance(doc.get(k), str):
            raise HorcruxError(f"설정 안내 문서에 {k} 가 없어요")
    _meta.update(at=time.monotonic(), issuer=iss, doc=doc)
    return doc


def _signing_key(http: httpx2.Client, url: str, kid: str | None, min_refresh: float = 0) -> jwt.PyJWK:
    """JWKS 에서 kid 에 맞는 공개키. 처음 보는 kid 면(플랫폼이 키를 교체함) 한 번 새로 받는다.
    min_refresh: 마지막으로 받은 지 이만큼(초) 안 됐으면 다시 받지 않는다 — 누구나 보낼 수 있는 주소(백채널)에
    엉터리 kid 를 쏟아 우리 서버가 플랫폼에 JWKS 요청을 퍼붓게 만드는 것을 막는다."""
    for fresh in (False, True):
        stale = _jwks["url"] != url or time.monotonic() - _jwks["at"] >= _JWKS_TTL
        if fresh and time.monotonic() - _jwks["at"] < min_refresh:
            break
        if fresh or stale:
            keys = {}
            for k in _get_json(http, url).get("keys", []):
                if k.get("kty") == "EC" and k.get("kid"):
                    keys[k["kid"]] = k
            _jwks.update(at=time.monotonic(), url=url, keys=keys)
        if kid in _jwks["keys"]:
            return jwt.PyJWK(_jwks["keys"][kid], algorithm=ALG)
        if stale:  # 방금 받았는데도 없으면 다시 받을 필요 없다
            break
    raise HorcruxError("ID 토큰 서명 키를 찾지 못했어요")


def authorize_url(redirect_uri: str, state: str) -> str:
    creds = credentials()
    if creds is None:
        raise HorcruxError("설정되지 않았어요")
    client_id, secret = creds
    params = {
        "response_type": "code", "client_id": client_id, "redirect_uri": redirect_uri, "scope": SCOPE,
        "state": state, "nonce": nonce(state),
        "code_challenge": _b64(hashlib.sha256(code_verifier(state).encode()).digest()), "code_challenge_method": "S256",
    }
    try:
        with _client() as http:
            meta = metadata(http)
            par = meta.get("pushed_authorization_request_endpoint")
            if not par:
                return f"{meta['authorization_endpoint']}?{urlencode(params)}"
            res = http.post(par, data=params, auth=httpx2.BasicAuth(client_id, secret))
            res.raise_for_status()
            request_uri = res.json()["request_uri"]
    except (httpx2.HTTPError, KeyError, ValueError) as e:
        raise HorcruxError(f"로그인 시작 실패: {e}") from e
    return f"{meta['authorization_endpoint']}?{urlencode({'client_id': client_id, 'request_uri': request_uri})}"


def verify_id_token(http: httpx2.Client, meta: dict, token: str, state: str) -> dict:
    client_id, _ = credentials() or ("", "")
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as e:
        raise HorcruxError(f"ID 토큰 형식이 아니에요: {e}") from e
    if header.get("alg") != ALG or header.get("typ", "JWT") != "JWT":  # 접근 토큰(at+jwt)을 ID 토큰 자리에 넣는 것을 막는다
        raise HorcruxError("ID 토큰 헤더가 맞지 않아요")
    key = _signing_key(http, meta["jwks_uri"], header.get("kid"))
    try:
        claims = jwt.decode(token, key.key, algorithms=[ALG], audience=client_id, issuer=issuer(), leeway=30,
                            options={"require": ["iss", "aud", "exp", "iat", "sub"]})
    except jwt.PyJWTError as e:
        raise HorcruxError(f"ID 토큰 검증 실패: {e}") from e
    if not hmac.compare_digest(str(claims.get("nonce", "")), nonce(state)):
        raise HorcruxError("ID 토큰의 nonce 가 맞지 않아요")
    if isinstance(claims["aud"], list) and len(claims["aud"]) > 1 and claims.get("azp") != client_id:
        raise HorcruxError("ID 토큰의 azp 가 맞지 않아요")
    return claims


def fetch_user(redirect_uri: str, code: str, state: str) -> dict:
    """code → 토큰 → ID 토큰 검증 → 사용자 정보. 돌려주는 값: sub · email · email_verified · name"""
    creds = credentials()
    if creds is None:
        raise HorcruxError("설정되지 않았어요")
    client_id, secret = creds
    try:
        with _client() as http:
            meta = metadata(http)
            res = http.post(meta["token_endpoint"], auth=httpx2.BasicAuth(client_id, secret), data={
                "grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
                "code_verifier": code_verifier(state)})
            res.raise_for_status()
            tokens = res.json()
            claims = verify_id_token(http, meta, tokens["id_token"], state)
            info = http.get(meta["userinfo_endpoint"], headers={"Authorization": f"Bearer {tokens['access_token']}"})
            info.raise_for_status()
            user = info.json()
    except (httpx2.HTTPError, KeyError, ValueError) as e:
        raise HorcruxError(f"로그인 처리 실패: {e}") from e
    if user.get("sub") != claims["sub"]:  # OIDC Core 5.3.2: 사용자 정보는 ID 토큰과 같은 사람이어야 한다
        raise HorcruxError("사용자 정보의 sub 가 ID 토큰과 달라요")
    return {"sub": claims["sub"], "email": user.get("email") or claims.get("email"),
            "email_verified": bool(user.get("email_verified")), "name": user.get("name") or claims.get("name"),
            "sid": claims.get("sid") if isinstance(claims.get("sid"), str) else None}


# ---------- 플랫폼이 보내는 것: 백채널 로그아웃 · 계정 이벤트 ----------
def _verify_push(token: str, typ: str) -> dict:
    creds = credentials()
    if creds is None:
        raise HorcruxError("설정되지 않았어요")
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as e:
        raise HorcruxError(f"토큰 형식이 아니에요: {e}") from e
    if header.get("alg") != ALG or header.get("typ") != typ:
        raise HorcruxError("토큰 헤더가 맞지 않아요")
    try:
        with _client() as http:
            key = _signing_key(http, metadata(http)["jwks_uri"], header.get("kid"), min_refresh=60)
    except (httpx2.HTTPError, KeyError, ValueError) as e:
        raise HorcruxError(f"서명 키를 받지 못했어요: {e}") from e
    try:
        claims = jwt.decode(token, key.key, algorithms=[ALG], audience=creds[0], issuer=issuer(), leeway=30,
                            options={"require": ["iss", "aud", "iat", "exp", "jti"]})
    except jwt.PyJWTError as e:
        raise HorcruxError(f"토큰 검증 실패: {e}") from e
    if not isinstance(claims.get("events"), dict):
        raise HorcruxError("events 가 없어요")
    now = time.time()
    for k in [k for k, until in _seen_jti.items() if until < now]:
        del _seen_jti[k]
    jti = str(claims["jti"])
    if jti in _seen_jti:
        raise HorcruxError("이미 받은 토큰이에요")
    _seen_jti[jti] = float(claims["exp"]) + 60
    return claims


def verify_logout_token(token: str) -> dict:
    """백채널 로그아웃 토큰 → claims (sub · sid 중 하나 이상). OIDC Back-Channel Logout 1.0 2.6 의 검사."""
    claims = _verify_push(token, "logout+jwt")
    if not isinstance(claims["events"].get(BACKCHANNEL_LOGOUT_EVENT), dict):
        raise HorcruxError("백채널 로그아웃 이벤트가 아니에요")
    if "nonce" in claims:  # ID 토큰과 헷갈리지 않게 — 로그아웃 토큰에는 nonce 가 있으면 안 된다
        raise HorcruxError("로그아웃 토큰에 nonce 가 있어요")
    if not isinstance(claims.get("sub"), str) and not isinstance(claims.get("sid"), str):
        raise HorcruxError("sub 도 sid 도 없어요")
    return claims


def verify_event_token(token: str) -> tuple[str, str, dict]:
    """계정 이벤트 토큰 → (sub, 이벤트 이름, 내용). 이벤트는 하나만 담겨 온다."""
    claims = _verify_push(token, "secevent+jwt")
    events = {k[len(EVENT_PREFIX):]: v for k, v in claims["events"].items() if k.startswith(EVENT_PREFIX) and isinstance(v, dict)}
    if not isinstance(claims.get("sub"), str) or len(events) != 1:
        raise HorcruxError("계정 이벤트 형식이 맞지 않아요")
    (event, data), = events.items()
    return claims["sub"], event, data
