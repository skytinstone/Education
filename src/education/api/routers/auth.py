import hashlib
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from uuid import UUID

from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile, status
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from education.api.deps import DB, SSO_PREFIX, CurrentUser, touch_seen
from education.api.dto import (
    AccountDeleteIn, ConnectionOut, ConnectionsOut, ForgotIn, LinkStartOut, LoginIn, PasswordIn, ResetIn, SignupIn, SocialLinkIn,
    SocialSignupIn, TicketIn, TokenOut, UserOut, UserPatch,
)
from education.config import get_settings
from education.db import models as m
from education.security import create_ticket, create_token, hash_password, read_ticket, verify_password
from education.services import accounts, audit, avatars, horcrux, mailer, oauth, schools
from education.services.oauth import OAuthError, Provider, SocialProfile

router = APIRouter(tags=["인증 · 사용자"])

LOGIN_PAGE = "/app/login.html"
SETTINGS_PAGE = "/app/index.html#/settings"
STATE_COOKIE = "eureka_oauth_state"
# 계정 설정에서 '연결하기'로 시작한 경우: 누가 시작했는지를 서명된 티켓으로 담아 둔다 (콜백은 브라우저 이동이라 로그인 토큰이 없다)
LINK_COOKIE = "eureka_oauth_link"
COOKIE_PATH = "/api/auth"


SUSPENDED = "이용이 정지된 계정이에요. 문의: horcruxtech.ai@gmail.com"


def _token(user: m.User) -> TokenOut:
    return TokenOut(access_token=create_token(user.id, user.session_id), user=UserOut.model_validate(user))


def _issue(db: Session, request: Request, user: m.User, method: str, kind: str = "login", sso_sid: str | None = None) -> TokenOut:
    """로그인 토큰을 내주고 기록을 남긴다. 정지된 계정은 막는다 (모든 로그인·가입 경로가 여기를 지난다).
    sso_sid: Horcrux 로 들어온 로그인이면 그 플랫폼 세션의 공개 sid — 플랫폼의 백채널 로그아웃이 이 로그인을 찾는 데 쓴다."""
    if audit.is_suspended(user):
        audit.record_login(db, request, method=method, kind=kind, ok=False, user=user, reason="suspended")
        db.commit()
        raise HTTPException(status.HTTP_403_FORBIDDEN, SUSPENDED)
    audit.record_login(db, request, method=method, kind=kind, ok=True, user=user)
    user.session_id = secrets.token_hex(16)  # 새 로그인 → 다른 곳에 있던 로그인은 끊긴다
    user.sso_sid = sso_sid[:64] if method == "horcrux" and sso_sid else None
    db.commit()
    return _token(user)


# ---------- 이메일 가입 · 로그인 ----------
@router.post("/auth/signup", status_code=status.HTTP_201_CREATED)
def signup(body: SignupIn, request: Request, db: DB) -> TokenOut:
    email = body.email.lower()
    if db.scalar(select(m.User.id).where(m.User.email == email)):
        raise HTTPException(status.HTTP_409_CONFLICT, "이미 가입된 이메일이에요")
    user = m.User(email=email, name=body.name.strip(), password_hash=hash_password(body.password),
                  agreed_marketing=body.agreed_marketing)
    db.add(user)
    db.flush()
    return _issue(db, request, user, "password", kind="signup")


# 무차별 대입 방지: 15분 안에 같은 이메일로 5번, 같은 IP 에서 30번 틀리면 잠시 막는다 (실패 기록은 login_events)
FAIL_WINDOW = timedelta(minutes=15)
EMAIL_FAIL_LIMIT = 5
IP_FAIL_LIMIT = 30
THROTTLED = "로그인에 여러 번 실패해서 잠시 막았어요. 15분 뒤에 다시 시도하거나 '비밀번호 찾기'를 이용해 주세요"


def _throttled(db: Session, request: Request, email: str) -> bool:
    since = datetime.now(timezone.utc) - FAIL_WINDOW
    fails = select(func.count()).select_from(m.LoginEvent).where(~m.LoginEvent.ok, m.LoginEvent.created_at >= since)
    if (db.scalar(fails.where(m.LoginEvent.email == email.lower())) or 0) >= EMAIL_FAIL_LIMIT:
        return True
    ip = audit.client_ip(request)
    return bool(ip and (db.scalar(fails.where(m.LoginEvent.ip == ip)) or 0) >= IP_FAIL_LIMIT)


@router.post("/auth/login")
def login(body: LoginIn, request: Request, db: DB) -> TokenOut:
    if _throttled(db, request, body.email):
        audit.record_login(db, request, method="password", ok=False, email=body.email, reason="throttled")
        db.commit()
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, THROTTLED)
    user = db.scalar(select(m.User).where(m.User.email == body.email.lower()))
    # 이메일이 없는 경우와 비밀번호가 틀린 경우를 구분하지 않는다 (계정 존재 여부 노출 방지)
    if not user or not verify_password(body.password, user.password_hash):
        audit.record_login(db, request, method="password", ok=False, user=user, email=body.email, reason="bad_credentials")
        db.commit()
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "이메일 또는 비밀번호를 확인해 주세요")
    return _issue(db, request, user, "password")


# ---------- 비밀번호 재설정 (메일 링크) ----------
RESET_TTL = timedelta(minutes=30)
_reset_sent: dict[str, float] = {}  # 같은 이메일로는 1분에 한 번만 보낸다 (메일 폭탄 방지)


def _fingerprint(user: m.User) -> str:
    """비밀번호가 바뀌면 달라지는 값 — 재설정 링크를 한 번만 쓸 수 있게 한다."""
    return hashlib.sha256(f"{user.id}|{user.password_hash or '-'}".encode()).hexdigest()[:16]


@router.post("/auth/password/forgot", status_code=status.HTTP_202_ACCEPTED)
def forgot_password(body: ForgotIn, db: DB) -> dict:
    """가입된 이메일이면 30분짜리 재설정 링크를 보낸다. 가입 여부는 알려 주지 않는다."""
    email = body.email.lower()
    now = time.monotonic()
    if now - _reset_sent.get(email, -1e9) >= 60:
        _reset_sent[email] = now
        user = db.scalar(select(m.User).where(m.User.email == email))
        if user and not audit.is_suspended(user):
            token = create_ticket("reset", {"sub": str(user.id), "fp": _fingerprint(user)}, RESET_TTL)
            link = f"{get_settings().public_base_url}/app/login.html#reset={token}"
            mailer.send_later(user.email, "[Eureka] 비밀번호 재설정 안내", (
                f"{user.name}님, 비밀번호를 새로 정하려면 30분 안에 아래 링크를 열어 주세요.\n\n{link}\n\n"
                "요청하지 않으셨다면 이 메일은 무시하셔도 돼요. 비밀번호는 바뀌지 않아요.\n\n— Eureka"))
    return {"mail": mailer.configured()}


@router.post("/auth/password/reset")
def reset_password(body: ResetIn, request: Request, db: DB) -> TokenOut:
    """메일 링크의 토큰으로 새 비밀번호를 정하고 바로 로그인한다. 링크는 한 번만 쓸 수 있다."""
    c = read_ticket(body.token, "reset")
    user = db.get(m.User, UUID(c["sub"])) if c else None
    if user is None or c.get("fp") != _fingerprint(user):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "링크가 만료됐거나 이미 사용했어요. 비밀번호 찾기를 다시 해 주세요")
    user.password_hash = hash_password(body.password)
    user.email_verified = True  # 메일을 받아 링크를 열었으니 이메일 주인이 확인됐다
    return _issue(db, request, user, "password")


# ---------- 간편 로그인 (Google · 카카오 · Horcrux) ----------
def _redirect(url: str) -> RedirectResponse:
    res = RedirectResponse(url, status_code=status.HTTP_302_FOUND)
    res.delete_cookie(STATE_COOKIE, path=COOKIE_PATH)
    res.delete_cookie(LINK_COOKIE, path=COOKIE_PATH)
    return res


def _to_login_page(**params: str) -> RedirectResponse:
    """결과를 로그인 화면의 주소 # 뒤에 담아 돌려보낸다 (# 뒤는 서버로 전송되지 않는다)."""
    return _redirect(f"{LOGIN_PAGE}#{urlencode(params)}")


def _to_settings(**params: str) -> RedirectResponse:
    """계정 설정에서 시작한 연결의 결과 — 설정 화면 주소의 ? 뒤에 담는다 (앱은 # 뒤를 경로로 쓴다)."""
    return _redirect(f"{SETTINGS_PAGE}?{urlencode(params)}")


def _set_cookie(res: Response, key: str, value: str) -> None:
    res.set_cookie(key, value, max_age=600, httponly=True, samesite="lax", path=COOKIE_PATH,
                   secure=get_settings().public_base_url.startswith("https"))


def _account(db: Session, provider: str, provider_user_id: str) -> m.OAuthAccount | None:
    return db.scalar(select(m.OAuthAccount).where(
        m.OAuthAccount.provider == provider, m.OAuthAccount.provider_user_id == provider_user_id))


def _connect(db: Session, user: m.User, provider: str, provider_user_id: str, email: str | None,
             email_verified: bool) -> None:
    """간편 로그인 계정을 user 에 붙인다. 제공자가 인증한 이메일이 계정 이메일과 같으면 계정 이메일도 인증된 것으로 본다."""
    db.add(m.OAuthAccount(user_id=user.id, provider=provider, provider_user_id=provider_user_id, email=email))
    if email_verified and email == user.email:
        user.email_verified = True
    db.commit()


def _find_user(db: Session, profile: SocialProfile) -> tuple[m.User | None, str]:
    """(사용자, 결과) — 결과: login(연결된 계정) · linked(같은 이메일 계정에 새로 연결) · new
    · email_taken(같은 이메일 계정이 있지만 자동 연결할 수 없음 — 그 계정을 함께 돌려준다)"""
    account = _account(db, profile.provider, profile.provider_user_id)
    if account:
        return db.get(m.User, account.user_id), "login"
    email = profile.email.lower() if profile.email else None
    existing = db.scalar(select(m.User).where(m.User.email == email)) if email else None
    if existing is None:
        return None, "new"
    # 양쪽 모두 이메일 주인이 확인된 경우에만 자동 연결 — 남의 이메일로 미리 가입해 둔 계정을 가로채는 것을 막는다
    if profile.email_verified and existing.email_verified:
        _connect(db, existing, profile.provider, profile.provider_user_id, email, True)
        return existing, "linked"
    return existing, "email_taken"


@router.get("/auth/providers")
def providers() -> dict[str, bool]:
    """설정된 간편 로그인 — 화면에서 버튼을 켜고 끄는 데 쓴다 (Horcrux 는 설정됐을 때만 버튼이 보인다)."""
    return {p: oauth.client_credentials(p) is not None for p in oauth.PROVIDERS}


@router.get("/auth/{provider}/start", include_in_schema=False)
def social_start(provider: Provider) -> RedirectResponse:
    if oauth.client_credentials(provider) is None:
        return _to_login_page(error="not_configured", provider=provider)
    state = secrets.token_urlsafe(32)  # 다른 사이트가 로그인 과정을 위조하지 못하게 (CSRF)
    try:
        url = oauth.authorize_url(provider, state)
    except OAuthError:  # Horcrux 플랫폼에 닿지 못함 (설정 안내 문서·PAR)
        return _to_login_page(error="provider", provider=provider)
    res = RedirectResponse(url, status_code=status.HTTP_302_FOUND)
    _set_cookie(res, STATE_COOKIE, state)
    res.delete_cookie(LINK_COOKIE, path=COOKIE_PATH)  # 예전에 시작하다 만 '연결하기'가 이번 로그인에 섞이지 않게
    return res


@router.get("/auth/horcrux/initiate", include_in_schema=False)
def horcrux_initiate(iss: str | None = None) -> RedirectResponse:
    """Horcrux 플랫폼의 앱 목록에서 'Eureka 열기'를 누르면 오는 곳 (OIDC 제3자 시작 로그인).
    플랫폼은 iss 만 보낸다. 설정한 플랫폼 주소와 글자까지 같을 때만 평소처럼 로그인을 시작한다 —
    다른 사이트가 이 주소로 엉뚱한 곳의 로그인을 시작시키지 못하게."""
    if oauth.client_credentials("horcrux") is None:
        return _to_login_page(error="not_configured", provider="horcrux")
    if not iss or iss != horcrux.issuer():
        return _to_login_page(error="issuer", provider="horcrux")
    return social_start("horcrux")


# ---------- Horcrux 플랫폼이 보내는 것: 백채널 로그아웃 · 계정 이벤트 ----------
log = logging.getLogger("education.horcrux")
NO_STORE = {"Cache-Control": "no-store"}


def _horcrux_user(db: Session, sub: str) -> m.User | None:
    uid = db.scalar(select(m.OAuthAccount.user_id).where(m.OAuthAccount.provider == "horcrux", m.OAuthAccount.provider_user_id == sub))
    return db.get(m.User, uid) if uid else None


def _end_horcrux_login(user: m.User, sid: str | None = None) -> bool:
    """Horcrux 로 들어온 지금 로그인을 끝낸다 (sid 를 주면 그 플랫폼 세션에서 온 로그인만).
    비밀번호·구글·카카오로 들어온 로그인은 그대로 둔다 — Eureka 계정 자체의 로그인이라 플랫폼이 끊을 일이 아니다.
    화면은 다음 요청에서 'Horcrux에서 로그아웃해서…' 안내를 받는다(deps.SSO_PREFIX)."""
    if not user.sso_sid or (sid is not None and user.sso_sid != sid):
        return False
    user.session_id = SSO_PREFIX + secrets.token_hex(15)
    user.sso_sid = None
    return True


@router.post("/auth/horcrux/backchannel-logout", include_in_schema=False)
def horcrux_backchannel_logout(db: DB, logout_token: Annotated[str | None, Form(max_length=8192)] = None) -> Response:
    """플랫폼의 백채널 로그아웃 (OIDC Back-Channel Logout 1.0). 서명을 확인한 뒤
    - sid 가 있으면: 그 플랫폼 세션으로 들어온 로그인을 끝낸다
    - sub 만 있으면: 이 사람이 Horcrux 로 들어온 로그인을 끝낸다 (계정 정지·삭제, 앱 접근 해제, 강제 로그아웃)
    알맞은 로그인이 없어도 200 — 플랫폼은 끝난 것으로 본다."""
    if oauth.client_credentials("horcrux") is None:
        return JSONResponse({"error": "not_configured"}, status_code=404, headers=NO_STORE)
    try:
        claims = horcrux.verify_logout_token(logout_token or "")
    except horcrux.HorcruxError as e:
        log.warning("horcrux backchannel logout rejected: %s", e)
        return JSONResponse({"error": "invalid_request", "error_description": str(e)[:200]}, status_code=400, headers=NO_STORE)
    sub, sid = claims.get("sub"), claims.get("sid")
    sid = sid if isinstance(sid, str) else None
    if isinstance(sub, str):
        user = _horcrux_user(db, sub)
        users = [user] if user else []
    else:
        users = list(db.scalars(select(m.User).where(m.User.sso_sid == sid)))
    ended = sum(_end_horcrux_login(u, sid) for u in users)
    db.commit()
    log.info("horcrux backchannel logout: sid=%s ended=%d", "yes" if sid else "no", ended)
    return Response(status_code=status.HTTP_200_OK, headers=NO_STORE)


async def _raw_body(request: Request) -> bytes:
    return (await request.body())[:16384]


@router.post("/auth/horcrux/events", include_in_schema=False)
def horcrux_events(request: Request, db: DB, body: Annotated[bytes, Depends(_raw_body)]) -> Response:
    """플랫폼의 계정 이벤트 (Security Event Token RFC 8417, push 전달 RFC 8935 — 성공하면 202).
    - account.disabled · account.deleted · access.revoked: Horcrux 로 들어온 로그인을 끝낸다
    - account.updated: 연결 정보의 이메일을 맞춘다 (Eureka 이름·이메일은 사용자의 것이라 바꾸지 않는다)
    - account.enabled 와 모르는 이벤트는 받기만 한다"""
    if oauth.client_credentials("horcrux") is None:
        return JSONResponse({"err": "not_configured", "description": "Horcrux 로그인이 설정되지 않았어요"}, status_code=404)
    if not (request.headers.get("content-type") or "").lower().startswith("application/secevent+jwt"):
        return JSONResponse({"err": "invalid_request", "description": "Content-Type 은 application/secevent+jwt 여야 해요"}, status_code=400)
    try:
        sub, event, data = horcrux.verify_event_token(body.decode("ascii", "replace").strip())
    except horcrux.HorcruxError as e:
        log.warning("horcrux event rejected: %s", e)
        return JSONResponse({"err": "authentication_failed", "description": str(e)[:200]}, status_code=400)
    user = _horcrux_user(db, sub)
    if user and event in ("account.disabled", "account.deleted", "access.revoked"):
        _end_horcrux_login(user)
    elif user and event == "account.updated":
        email = (data.get("claims") or {}).get("email") if isinstance(data.get("claims"), dict) else None
        if isinstance(email, str) and email:
            account = _account(db, "horcrux", sub)
            if account:
                account.email = email.lower()[:320]
    db.commit()
    log.info("horcrux event %s (known user: %s)", event, bool(user))
    return Response(status_code=status.HTTP_202_ACCEPTED)


def _link_callback(db: Session, provider: Provider, user_id: UUID, profile: SocialProfile) -> RedirectResponse:
    """계정 설정에서 시작한 연결: 로그인한 사용자에게 이 간편 로그인 계정을 붙인다."""
    user = db.get(m.User, user_id)
    if user is None:
        return _to_login_page(error="state", provider=provider)
    account = _account(db, provider, profile.provider_user_id)
    if account:
        return _to_settings(linked=provider) if account.user_id == user.id else _to_settings(link_error="taken", provider=provider)
    if db.scalar(select(m.OAuthAccount.id).where(m.OAuthAccount.user_id == user.id, m.OAuthAccount.provider == provider)):
        return _to_settings(link_error="duplicate", provider=provider)  # 다른 Google 계정이 이미 연결돼 있음
    email = profile.email.lower() if profile.email else None
    _connect(db, user, provider, profile.provider_user_id, email, profile.email_verified)
    return _to_settings(linked=provider)


@router.get("/auth/{provider}/callback", include_in_schema=False)
def social_callback(provider: Provider, request: Request, db: DB, code: str | None = None,
                    state: str | None = None, error: str | None = None, iss: str | None = None) -> RedirectResponse:
    link = read_ticket(request.cookies.get(LINK_COOKIE, ""), "link_start")
    fail = (lambda e: _to_settings(link_error=e, provider=provider)) if link else (lambda e: _to_login_page(error=e, provider=provider))
    if provider == "horcrux" and (not iss or iss != horcrux.issuer()):  # RFC 9207 — 다른 공급자의 응답이 섞이지 않게 (오류 응답도)
        return fail("issuer")
    if error:  # 사용자가 동의 화면에서 취소
        return fail("cancelled")
    expected = request.cookies.get(STATE_COOKIE)
    if not (code and state and expected and secrets.compare_digest(state, expected)):
        return _to_login_page(error="state", provider=provider)
    if link and link.get("state") != state:
        return _to_login_page(error="state", provider=provider)
    if oauth.client_credentials(provider) is None:
        return fail("not_configured")
    try:
        profile = oauth.fetch_profile(provider, code, state)
    except OAuthError:
        return fail("provider")
    if link:
        return _link_callback(db, provider, UUID(link["sub"]), profile)

    user, outcome = _find_user(db, profile)
    if outcome == "email_taken":
        if user.password_hash is None:  # 다른 간편 로그인으로만 가입한 계정 — 그쪽으로 로그인한 뒤 설정에서 연결
            via = db.scalars(select(m.OAuthAccount.provider).where(m.OAuthAccount.user_id == user.id))
            return _to_login_page(error="email_taken_social", provider=provider, via=",".join(sorted(set(via))))
        # 이메일로 가입한 계정 — 그 계정의 비밀번호를 한 번 확인하고 연결한다 (프로필은 서명된 티켓에 담아 둔다)
        ticket = create_ticket("link", {"sub": str(user.id), "provider": provider, "pid": profile.provider_user_id,
                                        "email": user.email, "ev": profile.email_verified, "sid": profile.sid}, timedelta(minutes=10))
        return _to_login_page(social_link=ticket, provider=provider, email=user.email)
    if user:
        return _to_login_page(login_ticket=create_ticket("login", {"sub": str(user.id), "p": provider, "sid": profile.sid}, timedelta(minutes=2)))
    # 처음 온 사용자 → 약관 동의 화면으로 (프로필은 서명된 티켓에 담아 둔다)
    email = profile.email.lower() if profile.email else None
    ticket = create_ticket("signup", {"provider": profile.provider, "pid": profile.provider_user_id, "email": email,
                                      "ev": profile.email_verified, "name": profile.name, "sid": profile.sid}, timedelta(minutes=15))
    return _to_login_page(social_signup=ticket, provider=provider, name=profile.name or "", email=email or "")


@router.post("/auth/social/exchange")
def social_exchange(body: TicketIn, request: Request, db: DB) -> TokenOut:
    """간편 로그인 직후 받은 짧은 티켓을 로그인 토큰으로 바꾼다."""
    claims = read_ticket(body.ticket, "login")
    user = db.get(m.User, UUID(claims["sub"])) if claims else None
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "로그인 시간이 지났어요. 다시 시도해 주세요")
    return _issue(db, request, user, claims.get("p") if claims.get("p") in oauth.PROVIDERS else "google", sso_sid=claims.get("sid"))


@router.post("/auth/social/link")
def social_link(body: SocialLinkIn, request: Request, db: DB) -> TokenOut:
    """같은 이메일로 이미 가입한 계정에 간편 로그인을 연결한다 — 그 계정의 비밀번호로 본인 확인."""
    c = read_ticket(body.link_token, "link")
    user = db.get(m.User, UUID(c["sub"])) if c else None
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "연결 시간이 지났어요. 간편 로그인을 다시 시도해 주세요")
    if not verify_password(body.password, user.password_hash):
        audit.record_login(db, request, method=c["provider"], ok=False, user=user, reason="bad_credentials")
        db.commit()
        raise HTTPException(status.HTTP_403_FORBIDDEN, "비밀번호가 맞지 않아요")
    if audit.is_suspended(user):  # 정지된 계정에는 새 로그인 방법을 붙이지 않는다
        return _issue(db, request, user, c["provider"], sso_sid=c.get("sid"))
    account = _account(db, c["provider"], c["pid"])
    if account and account.user_id != user.id:
        raise HTTPException(status.HTTP_409_CONFLICT, "이 간편 로그인 계정은 이미 다른 Eureka 계정에 연결돼 있어요")
    if account is None:
        try:
            _connect(db, user, c["provider"], c["pid"], c["email"], c["ev"])
        except IntegrityError:  # 버튼을 두 번 누른 경우 등
            db.rollback()
            if _account(db, c["provider"], c["pid"]) is None:
                raise
    return _issue(db, request, user, c["provider"], sso_sid=c.get("sid"))


@router.post("/auth/social/complete", status_code=status.HTTP_201_CREATED)
def social_complete(body: SocialSignupIn, request: Request, db: DB) -> TokenOut:
    """처음 온 간편 로그인 사용자의 약관 동의를 받고 계정을 만든다."""
    c = read_ticket(body.signup_token, "signup")
    if c is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "가입 시간이 지났어요. 다시 시도해 주세요")
    linked = db.scalar(select(m.OAuthAccount.user_id).where(
        m.OAuthAccount.provider == c["provider"], m.OAuthAccount.provider_user_id == c["pid"]))
    if linked:  # 가입 버튼을 두 번 누른 경우 등 — 이미 만들어진 계정으로 로그인
        return _issue(db, request, db.get(m.User, linked), c["provider"], sso_sid=c.get("sid"))

    # 제공자가 준 이메일이 있으면 그것을, 없으면(카카오 이메일 미동의) 사용자가 입력한 것을 쓴다
    email = (c["email"] or body.email or "").lower() or None
    if not email:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "이메일을 입력해 주세요")
    if db.scalar(select(m.User.id).where(m.User.email == email)):
        raise HTTPException(status.HTTP_409_CONFLICT, "이미 가입된 이메일이에요. 처음 가입한 방법으로 로그인해 주세요")

    user = m.User(email=email, email_verified=bool(c["email"] and c["ev"]),
                  name=(c["name"] or email.split("@")[0])[:40], agreed_marketing=body.agreed_marketing)
    db.add(user)
    try:
        db.flush()
        db.add(m.OAuthAccount(user_id=user.id, provider=c["provider"], provider_user_id=c["pid"], email=c["email"]))
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "이미 처리된 가입이에요. 다시 로그인해 주세요") from None
    return _issue(db, request, user, c["provider"], kind="signup", sso_sid=c.get("sid"))


# ---------- 접속 상태 (1분마다) ----------
class PingIn(BaseModel):
    page: str | None = Field(default=None, max_length=24, pattern=r"^[a-z-]*$")


@router.post("/me/ping", status_code=status.HTTP_204_NO_CONTENT)
def ping(body: PingIn, request: Request, user: CurrentUser, db: DB) -> Response:
    """로그인된 화면이 열려 있는 동안 1분마다 부른다 — 운영 콘솔의 '지금 접속 중'."""
    touch_seen(db, user, request, page=body.page or None, force=True)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------- 내 정보 ----------
@router.get("/me")
def me(user: CurrentUser) -> UserOut:
    return UserOut.model_validate(user)


@router.patch("/me")
def update_me(body: UserPatch, user: CurrentUser, db: DB) -> UserOut:
    changes = body.model_dump(exclude_unset=True)
    for k in ("name", "daily_goal"):
        if changes.get(k) is not None:
            setattr(user, k, changes[k].strip() if isinstance(changes[k], str) else changes[k])
    for k in ("birth_date", "school", "major", "address"):  # 선택 항목: 빈 값이면 지운다
        if k in changes:
            v = changes[k]
            setattr(user, k, (v.strip() or None) if isinstance(v, str) else v)
    if "avatar" in changes:
        avatar = changes["avatar"]
        if avatar == "initial":
            avatars.delete_photo(user.id)
            user.avatar_type, user.avatar_preset = "initial", None
        elif avatar in avatars.PRESETS:
            avatars.delete_photo(user.id)
            user.avatar_type, user.avatar_preset = "preset", avatar
        else:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "없는 캐릭터예요")
    db.commit()
    return UserOut.model_validate(user)


@router.delete("/me", status_code=status.HTTP_204_NO_CONTENT)
def delete_me(body: AccountDeleteIn, user: CurrentUser, db: DB) -> Response:
    """회원 탈퇴 — 계정과 학습 기록(DB 에서 함께 지워짐), 올린 기출 파일, 프로필 사진을 지운다.
    백업에는 최대 90일 남았다가 자동 삭제된다 (개인정보처리방침 4번)."""
    if body.confirm_email.strip().lower() != user.email:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "이메일이 맞지 않아요")
    accounts.delete_account(db, user)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------- 로그인 방법 (계정 설정) ----------
def _connections(db: Session, user: m.User) -> ConnectionsOut:
    rows = db.scalars(select(m.OAuthAccount).where(m.OAuthAccount.user_id == user.id).order_by(m.OAuthAccount.created_at))
    return ConnectionsOut(has_password=user.password_hash is not None,
                          accounts=[ConnectionOut.model_validate(a) for a in rows], available=providers())


@router.get("/me/connections")
def list_connections(user: CurrentUser, db: DB) -> ConnectionsOut:
    return _connections(db, user)


@router.post("/me/connections/{provider}/start")
def start_connection(provider: Provider, user: CurrentUser, response: Response) -> LinkStartOut:
    """연결 시작 — 화면은 돌려받은 url 로 이동한다. 콜백이 누구에게 붙일지 알 수 있게 서명된 쿠키를 함께 심는다."""
    if oauth.client_credentials(provider) is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "이 간편 로그인은 아직 준비 중이에요")
    state = secrets.token_urlsafe(32)
    try:
        url = oauth.authorize_url(provider, state)
    except OAuthError:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "로그인 서버와 연결하지 못했어요. 잠시 후 다시 시도해 주세요") from None
    _set_cookie(response, STATE_COOKIE, state)
    _set_cookie(response, LINK_COOKIE, create_ticket("link_start", {"sub": str(user.id), "state": state}, timedelta(minutes=10)))
    return LinkStartOut(url=url)


@router.delete("/me/connections/{provider}")
def remove_connection(provider: Provider, user: CurrentUser, db: DB) -> ConnectionsOut:
    count = db.scalar(select(func.count()).where(m.OAuthAccount.user_id == user.id))
    if user.password_hash is None and count <= 1:
        raise HTTPException(status.HTTP_409_CONFLICT, "로그인 방법이 하나뿐이라 해제할 수 없어요. 비밀번호를 먼저 만들어 주세요")
    db.execute(delete(m.OAuthAccount).where(m.OAuthAccount.user_id == user.id, m.OAuthAccount.provider == provider))
    db.commit()
    return _connections(db, user)


@router.put("/me/password")
def set_password(body: PasswordIn, user: CurrentUser, db: DB) -> ConnectionsOut:
    """간편 로그인으로만 가입했으면 새로 만들고, 이미 있으면 현재 비밀번호를 확인하고 바꾼다."""
    if user.password_hash is not None and not verify_password(body.current_password or "", user.password_hash):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "현재 비밀번호가 맞지 않아요")
    user.password_hash = hash_password(body.new_password)
    db.commit()
    return _connections(db, user)


@router.post("/me/avatar")
def upload_avatar(user: CurrentUser, db: DB, file: Annotated[UploadFile, File()]) -> UserOut:
    """프로필 사진 — 256px 정사각형으로 다시 만들어 저장 (위치 정보 등 메타데이터 제거)."""
    try:
        avatars.save_photo(user.id, file.file.read(avatars.MAX_BYTES + 1))
    except avatars.AvatarError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e)) from None
    user.avatar_type, user.avatar_preset = "photo", None
    user.avatar_version += 1
    db.commit()
    return UserOut.model_validate(user)


@router.get("/search/schools", tags=["인증 · 사용자"])
def search_schools(q: str, user: CurrentUser) -> list[schools.School]:
    """계정 설정의 학교 검색 (초·중·고, 나이스). 두 글자 이상."""
    q = q.strip()
    if len(q) < 2:
        return []
    try:
        return list(schools.search(q[:30]))
    except schools.SchoolSearchError:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "학교 검색이 잠시 안 돼요. 직접 입력해 주세요") from None


@router.get("/users/{user_id}/avatar", include_in_schema=False)
def get_avatar(user_id: UUID, db: DB) -> FileResponse:
    """<img> 로 불러오므로 로그인 없이 열린다 (주소에 추측할 수 없는 사용자 id 가 들어감)."""
    user = db.get(m.User, user_id)
    path = avatars.path_for(user_id)
    if user is None or user.avatar_type != "photo" or not path.exists():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "사진이 없어요")
    return FileResponse(path, media_type="image/webp", headers={"Cache-Control": "public, max-age=31536000, immutable"})
