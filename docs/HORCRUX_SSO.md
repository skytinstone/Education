# Horcrux 계정으로 로그인 (SSO)

Eureka 사용자가 Horcrux 계정 하나로 Eureka를 쓸 수 있게 해요. Horcrux 계정은 회사 통합 인증 플랫폼의 계정이에요.

- 플랫폼은 표준 OpenID Connect 공급자예요.
- Eureka에서는 Google·카카오와 같은 '간편 로그인' 가운데 하나로 들어가요.
- `.env`의 `HORCRUX_*` 세 값이 비어 있으면 버튼이 보이지 않고, 아무것도 바뀌지 않아요.

## 들어오는 길 두 가지

1. **Eureka 로그인 화면의 'Horcrux로 로그인'**
   `/api/auth/horcrux/start`부터 시작해요. Google·카카오와 같은 흐름이에요.
2. **플랫폼 앱 목록의 'Eureka 열기'** (OIDC 제3자 시작 로그인)
   - 플랫폼이 브라우저를 `/api/auth/horcrux/initiate?iss=<플랫폼 주소>`로 보내요.
   - `iss`가 설정한 플랫폼 주소와 글자까지 같을 때만 1번과 같은 로그인을 시작해요.
   - 이미 앱을 설치(허용)했다면 동의 화면 없이 바로 Eureka에 로그인돼요.

로그인 뒤에는 기존 간편 로그인과 똑같이 처리해요.

| 경우 | 처리 |
|---|---|
| 처음 온 사람 | 약관 동의 화면에서 가입을 마쳐요 |
| 연결된 계정이 있는 사람 | 바로 로그인해요 |
| 같은 이메일로 이미 가입한 사람 | 아래 '계정 묶기' |

## 계정 묶기

- 계정은 플랫폼 사용자 번호(`sub`)로 묶어요. `oauth_accounts`에 `provider = 'horcrux'`로 저장해요.
- 플랫폼 계정의 이메일은 관리자가 입력한 값이라, 플랫폼은 `email_verified = false`로 보내요.
  - 그래서 이메일이 같아도 기존 Eureka 계정에 **자동으로 붙이지 않아요**.
  - 그 계정의 비밀번호를 한 번 확인해야 연결돼요.
  - 남의 이메일로 플랫폼 계정을 만들어 Eureka 계정을 가로채는 것을 막으려는 거예요.
- 로그인한 사용자는 계정 설정 › 로그인 방법에서 Horcrux를 연결하거나 해제할 수 있어요.
  - 이 행은 서버에 설정됐거나 이미 연결했을 때만 보여요.

## 보안 확인

`src/education/services/horcrux.py`에 있어요.

| 확인 | 내용 |
|---|---|
| 주소 | 설정 안내 문서(`{issuer}/.well-known/openid-configuration`)에서 읽어요. 문서의 `issuer`가 설정과 같아야 해요 |
| PKCE | `S256`. `code_verifier`·`nonce`는 `state`와 `JWT_SECRET`의 HMAC으로 만들어요. 쿠키를 늘리지 않아도 흐름마다 다르고, 비밀값 없이는 알 수 없어요 |
| PAR | 플랫폼이 PAR 주소를 알리면 인가 요청을 서버끼리 먼저 보내요. 주소창에는 `client_id`와 `request_uri`만 남아요 |
| 응답 | `state`(httpOnly 쿠키와 비교)와 `iss`(RFC 9207)를 확인해요. 오류 응답도 똑같이 확인해요 |
| 클라이언트 인증 | `client_secret_basic` |
| ID 토큰 | JWKS 공개키(ES256)로 서명을 확인하고, `iss`·`aud`·`exp`·`nonce`를 봐요. `typ`이 `at+jwt`이면 받지 않아요. 처음 보는 `kid`면 JWKS를 한 번 새로 받아요(키 교체) |
| 사용자 정보 | `/oauth/userinfo`의 `sub`가 ID 토큰과 같아야 해요 |

플랫폼 토큰은 로그인 확인에만 쓰고 저장하지 않아요. 로그인 뒤에는 Eureka가 자체 로그인 토큰을 내줘요.

## 플랫폼에서 로그아웃·정지하면

플랫폼이 Eureka 서버로 두 가지를 보내요. 둘 다 서명된 JWT이고, 로그인 때 쓰는 JWKS 공개키(ES256)로 검증해요.

| 받는 주소 | 무엇 | 언제 |
|---|---|---|
| `POST /api/auth/horcrux/backchannel-logout` | 백채널 로그아웃 토큰 (OIDC Back-Channel Logout 1.0, 헤더 `typ: logout+jwt`, 폼 `logout_token`) | 플랫폼 로그아웃, 기기 끊기, 비밀번호 변경, 강제 로그아웃, 계정 정지·삭제, 앱 접근 해제 |
| `POST /api/auth/horcrux/events` | 계정 이벤트 (Security Event Token RFC 8417, 헤더 `typ: secevent+jwt`, 본문 그대로) | `account.disabled`·`account.enabled`·`account.deleted`·`account.updated`·`access.revoked` |

**어떤 로그인을 끝내나요**
- Horcrux로 들어온 로그인만 끝내요. 로그인할 때 ID 토큰의 `sid`(플랫폼 세션의 공개 번호)를 `users.sso_sid`에 적어 둬요.
  - 로그아웃 토큰에 `sid`가 있으면: `sso_sid`가 같을 때만 끝내요. 다른 기기의 플랫폼 세션이 끝난 건 상관없어요.
  - `sub`만 있으면: 그 사람이 Horcrux로 들어온 로그인을 끝내요.
- 비밀번호·Google·카카오로 들어온 로그인은 그대로예요. Eureka 계정 자체의 로그인이라 플랫폼이 끊을 일이 아니에요.
- 끝난 화면은 다음 요청에서 'Horcrux에서 로그아웃해서 Eureka에서도 로그아웃했어요' 안내를 보고 로그인 화면으로 가요.

**계정 이벤트 처리**

| 이벤트 | 처리 |
|---|---|
| `account.disabled`·`account.deleted`·`access.revoked` | Horcrux로 들어온 로그인을 끝내요 |
| `account.updated` | 연결 정보(`oauth_accounts.email`)만 맞춰요. Eureka 이름·이메일은 사용자의 것이라 바꾸지 않아요 |
| `account.enabled`, 모르는 이벤트 | 받기만 해요 (202) |

**검증**
- `iss`·`aud`(우리 `client_id`)·`iat`·`exp`·`jti`가 있어야 하고, 헤더 `typ`이 맞아야 해요. ID 토큰을 로그아웃 토큰 자리에 넣는 것을 막아요.
- 로그아웃 토큰에는 백채널 로그아웃 이벤트가 있어야 하고 `nonce`가 없어야 해요.
- 같은 `jti`는 한 번만 받아요 (서버 메모리, 토큰 만료 때까지).
- 처음 보는 `kid`로는 JWKS를 1분에 한 번까지만 새로 받아요. 누구나 보낼 수 있는 주소라, 엉터리 토큰으로 플랫폼에 요청을 퍼붓게 만들지 못하게요.
- 응답: 로그아웃은 200(알맞은 로그인이 없어도), 이벤트는 202, 검증 실패는 400. 플랫폼은 400을 받으면 다시 보내지 않고, 5xx·연결 실패면 6시간까지 다시 보내요.

## 켜는 방법

1. **플랫폼 관리자가 앱을 등록해요** (설정 › 외부 애플리케이션 › 애플리케이션 등록).

   | 항목 | 값 |
   |---|---|
   | 앱 유형 | 비밀 클라이언트 |
   | 리디렉션 URI | `https://eurekai.cloud/api/auth/horcrux/callback` |
   | 백채널 로그아웃 주소 | `https://eurekai.cloud/api/auth/horcrux/backchannel-logout` |
   | 계정 이벤트 주소 | `https://eurekai.cloud/api/auth/horcrux/events` |
   | 권한 | `openid profile email` |
   | PAR 필수 | 켬 |

2. **같은 관리자가 앱 카탈로그에 올려요** (설정 › 앱 카탈로그).

   | 항목 | 값 |
   |---|---|
   | 앱 주소 이름 | `eureka` (플랫폼 앱 목록의 Eureka 항목을 대신하고 제품 로고를 그대로 써요) |
   | 앱을 여는 주소 | `https://eurekai.cloud/api/auth/horcrux/initiate` |

3. **Eureka 서버 `.env`에 넣고 다시 시작해요.**

   ```env
   HORCRUX_ISSUER=https://<플랫폼 주소>      # 끝에 / 없이, 설정 안내 문서의 issuer 와 같게
   HORCRUX_CLIENT_ID=hxc_…
   HORCRUX_CLIENT_SECRET=hxs_…               # 깃·채팅에 올리지 않기
   ```

4. **확인해요.**
   - `/api/auth/providers`에 `"horcrux": true`가 나와요.
   - 로그인 화면에 'Horcrux로 로그인' 버튼이 보여요.

플랫폼 주소가 https로 운영되기 전에는 켜지 않아요. localhost 개발은 http로 해도 돼요.

## 테스트

`tests/test_horcrux_sso.py`는 가짜 플랫폼을 띄워 흐름 전체를 검증해요.
- 가짜 플랫폼은 ES256 서명, PAR, PKCE, Basic 인증을 실제처럼 확인해요.
- 위조·만료·다른 앱용 토큰, `nonce`·`iss` 불일치, 키 교체를 시험해요.
- 같은 이메일 계정 연결과 설정에서 연결하기도 시험해요.
- 백채널 로그아웃(세션 하나·사람 전체, 비밀번호 로그인은 그대로), 잘못된 로그아웃 토큰 9가지, 같은 토큰 두 번, 엉터리 `kid`, 계정 이벤트를 시험해요.
