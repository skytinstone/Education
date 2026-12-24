# 운영 배포 — AWS EC2 (시드니) + eurekai.cloud

서버 한 대에 Docker Compose 로 세 가지를 띄운다. 내 PC 는 꺼도 된다.

```
사용자 ── https://eurekai.cloud ──▶ [EC2 t4g.small (시드니), 탄력적 IP]
                                     ├─ caddy  : HTTPS 인증서 자동 발급·갱신, 80·443 만 외부에 열림
                                     ├─ app    : FastAPI (/api + /app 화면), 시작할 때 마이그레이션·seed 자동 실행
                                     └─ db     : PostgreSQL 17 (외부에서 접속 불가)
                                   업로드 파일: 서버의 ~/Education/data/uploads
                                   백업: 매일 DB 덤프 + 업로드 → 서버 backups/ 와 S3 버킷
```

관련 파일: `Dockerfile` · `docker-compose.prod.yml` · `deploy/Caddyfile` · `.env.production.example` · `scripts/backup.sh`
같은 파일이 다른 클라우드(Oracle, Lightsail 등)의 우분투 서버에서도 그대로 동작한다.

비용(대략): EC2 t4g.small 약 $15 + 탄력적 IP 약 $3.6 + 디스크 20GB 약 $1.6 + S3 백업 몇 센트 ≈ **월 $20**.
Free plan 크레딧은 2027-04-28 까지 — 크레딧이 떨어지거나 기간이 끝나면 서비스가 멈추므로 그 전에 유료 전환 여부를 정한다.

---

## 1. 예산 알림
**Billing and Cost Management → Budgets → 예산 생성 → 템플릿: 제로 지출 예산**, 이메일 수신자에 내 이메일.

## 2. EC2 서버 만들기
오른쪽 위 리전을 **아시아 태평양(시드니) ap-southeast-2** 로 바꾼 뒤 (Free plan 계정은 배정된 리전 하나만 쓸 수 있다 — 서울은 플랜 업그레이드 후) **EC2 → 인스턴스 시작**

| 항목 | 값 |
|---|---|
| 이름 | `eureka-prod` |
| AMI | **Ubuntu Server 24.04 LTS**, 아키텍처 **64비트(Arm)** |
| 인스턴스 유형 | **t4g.small** (vCPU 2 · 메모리 2GB) — Arm 을 골라야 목록에 보인다 |
| 키 페어 | **새 키 페어 생성** → 이름 `eureka-prod`, RSA, `.pem` → 내려받은 파일을 잘 보관 (다시 받을 수 없음) |
| 네트워크 설정 | **SSH 트래픽 허용: 내 IP** · **인터넷에서 HTTPS 트래픽 허용** · **인터넷에서 HTTP 트래픽 허용** |
| 스토리지 | **20 GiB gp3** |

SSH 를 '내 IP' 로 막아 두면 집·회사 IP 가 바뀌었을 때 접속이 안 된다 → **EC2 → 보안 그룹 → 인바운드 규칙 편집** 에서 22번 규칙의 소스를 다시 '내 IP' 로 바꾼다.

### 탄력적 IP (고정 IP)
**EC2 → 탄력적 IP → 탄력적 IP 주소 할당 → 할당** → 방금 IP 선택 → **작업 → 탄력적 IP 주소 연결** → 인스턴스 `eureka-prod`.
서버를 지워도 IP 는 남아 요금이 나오므로, 서버를 정리할 때는 IP 도 **릴리스**한다.

## 3. 가비아 DNS
가비아 → DNS 관리 → `eurekai.cloud` → DNS 설정

| 타입 | 호스트 | 값/위치 | TTL |
|---|---|---|---|
| A | `@` | 탄력적 IP | 600 |
| A | `www` | 탄력적 IP | 600 |

내 PC 에서 `nslookup eurekai.cloud` 결과가 탄력적 IP 로 나오면 반영된 것이다 (보통 몇 분). **반영된 뒤에 6번을 해야** HTTPS 인증서가 발급된다.

## 4. S3 백업 버킷 + 서버 권한
1. **S3 → 버킷 만들기** — 리전 시드니(서버와 같은 곳), 이름 예: `eurekai-backups-<아무숫자>` (전 세계에서 유일해야 함), **모든 퍼블릭 액세스 차단** 켜 둔 그대로
2. 만든 버킷 → **관리 → 수명 주기 규칙 생성** — 이름 `expire-90d`, 범위 '모든 객체', **객체의 현재 버전 만료: 90일** (오래된 백업 자동 삭제)
3. **IAM → 역할 → 역할 생성** — 신뢰할 엔터티 'AWS 서비스', 사용 사례 **EC2** → 권한 정책은 건너뛰고 이름 `eureka-prod-ec2` 로 생성
4. 만든 역할 → **권한 추가 → 인라인 정책 생성 → JSON** 에 붙여넣기 (버킷 이름 두 곳을 바꾼다), 이름 `eureka-backup-s3`:
   ```json
   {
     "Version": "2012-10-17",
     "Statement": [
       {"Effect": "Allow", "Action": ["s3:PutObject", "s3:GetObject"], "Resource": "arn:aws:s3:::버킷이름/*"},
       {"Effect": "Allow", "Action": "s3:ListBucket", "Resource": "arn:aws:s3:::버킷이름"}
     ]
   }
   ```
5. **EC2 → 인스턴스 `eureka-prod` → 작업 → 보안 → IAM 역할 수정** → `eureka-prod-ec2`

서버에 AWS 접근 키를 저장하지 않아도 이 역할로 S3 에 올릴 수 있다. 지우기 권한은 주지 않았다 (서버가 털려도 백업은 못 지움).

## 5. 서버 준비
내 PC (PowerShell) 에서 접속:
```bash
ssh -i C:\경로\eureka-prod.pem ubuntu@탄력적IP
```
`UNPROTECTED PRIVATE KEY FILE` 오류가 나면 .pem 파일 → 속성 → 보안 → 고급 → 상속 사용 안 함 → 내 계정만 '읽기' 남기기.

서버에서:
```bash
# Docker · AWS CLI 설치 후 다시 접속 (docker 명령을 sudo 없이 쓰기 위해)
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker ubuntu
sudo snap install aws-cli --classic

# 메모리 2GB 보완용 스왑 2GB
sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
exit
```

### 코드 내려받기 (비공개 저장소 → 읽기 전용 Deploy key)
```bash
ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519
cat ~/.ssh/id_ed25519.pub
```
출력된 한 줄을 GitHub → `skytinstone/Education` → **Settings → Deploy keys → Add deploy key** 에 붙여넣는다 (Allow write access 는 체크하지 않음). 그다음:
```bash
git clone git@github.com:skytinstone/Education.git
cd Education
```

### 설정 파일
```bash
cp .env.production.example .env
python3 -c "import secrets; print(secrets.token_urlsafe(32))"   # POSTGRES_PASSWORD 용
python3 -c "import secrets; print(secrets.token_urlsafe(48))"   # JWT_SECRET 용
nano .env     # 위 값, BACKUP_S3_BUCKET, OpenAI·Google·카카오 키를 채운다 (Ctrl+O 저장, Ctrl+X 종료)

# 업로드 폴더 — 컨테이너 안의 사용자(uid 10001)가 쓸 수 있게
mkdir -p data/uploads/avatars && sudo chown -R 10001:10001 data/uploads
```

## 6. 실행
```bash
docker compose -f docker-compose.prod.yml up -d --build
docker compose -f docker-compose.prod.yml logs -f      # Ctrl+C 로 빠져나옴 (서버는 계속 돈다)
```
- 처음 빌드는 몇 분 걸린다
- 확인: https://eurekai.cloud/api/health → `{"status":"ok"}`, https://eurekai.cloud → 로그인 화면

## 7. 간편 로그인 주소 바꾸기
| | 바꿀 곳 | 값 |
|---|---|---|
| Google Cloud Console | OAuth 클라이언트 → 승인된 리디렉션 URI 에 **추가** | `https://eurekai.cloud/api/auth/google/callback` |
| Kakao Developers | 플랫폼 → Web 사이트 도메인 **추가** | `https://eurekai.cloud` |
| | 카카오 로그인 → Redirect URI **추가** | `https://eurekai.cloud/api/auth/kakao/callback` |

localhost 주소는 지우지 않고 남겨 두면 로컬 개발도 계속 된다. Google 앱이 '테스트' 상태면 테스트 사용자로 등록된 계정만 로그인된다.

**Horcrux 계정으로 로그인 (선택)**: Horcrux 플랫폼이 https 주소로 운영되기 시작하면 켤 수 있다. 등록 값과 순서는 [HORCRUX_SSO.md](HORCRUX_SSO.md).
`.env` 의 `HORCRUX_*` 세 값이 비어 있으면 버튼이 보이지 않고 아무것도 바뀌지 않는다.

## 8. 백업 (매일 자동)
```bash
sh scripts/backup.sh          # 한 번 돌려서 S3 에 올라가는지 확인
crontab -e
# 맨 아래에 추가:
0 4 * * * cd ~/Education && sh scripts/backup.sh >> backups/backup.log 2>&1
```
서버 `backups/` 에 14일치, S3 버킷에 90일치가 남는다.

## 9. 자동 배포
서버가 2분마다 GitHub `main` 을 확인해서 새 커밋을 스스로 배포한다. GitHub 가 서버에 접속하는 방식이 아니라서 SSH 포트를 '내 IP' 로 막아 둔 채로 쓸 수 있다.
```bash
cd ~/Education && sh scripts/install_auto_deploy.sh     # 한 번만 (cron 등록, 매일 백업도 없으면 함께)
```
이후로는 내 PC 에서 `git push` 만 하면 된다. 서버가 하는 일:
1. GitHub Actions 테스트(`test`)가 **통과할 때까지 기다린다** — 실패한 커밋은 배포하지 않는다
2. 배포 직전 **백업** (`scripts/backup.sh`)
3. 받아서 빌드·실행 (마이그레이션은 컨테이너가 시작할 때 자동)
4. `/api/health` 로 **상태 확인** — 3분 안에 응답이 없으면 **이전 버전으로 되돌린다**

확인 방법
- 저장소 **Actions** 탭의 '운영 반영 확인' 이 초록색이면 운영 서버에 새 버전이 떠 있는 것 (보통 push 후 3~6분)
- 서버 기록: `tail -f ~/Education/backups/deploy.log`
- 지금 운영 버전: `curl https://도메인/api/health` 의 `version`
- 테스트를 기다리지 않고 바로: `FORCE=1 sh scripts/auto_deploy.sh`
- 배포 결과를 Slack·Discord 로 받으려면 `.env` 에 `DEPLOY_WEBHOOK_URL=웹훅주소`
- 끄기: `crontab -l | grep -v auto_deploy.sh | crontab -`

## 10. 서버 보안 기본 설정 (한 번만)
```bash
sudo sh scripts/harden_server.sh
```
보안 업데이트 자동 설치, SSH 무차별 대입 차단(fail2ban), SSH 비밀번호 로그인 금지, Docker 로그 크기 제한.

## 11. 학습 알림 (매일 자동)
복습(틀린 지 1·3·7일), 시험 D-day(30·7·1·당일), 암기 카드(주 1회)는 아침에, 연속 학습 알림은 저녁에 만든다.
서버 시간은 UTC 라서 한국 시간 08:00 = UTC 23:00, 20:00 = UTC 11:00.
```bash
crontab -e
# 맨 아래에 추가:
0 23 * * * cd ~/Education && docker compose -f docker-compose.prod.yml exec -T app python -m education.reminders >> backups/reminders.log 2>&1
0 11 * * * cd ~/Education && docker compose -f docker-compose.prod.yml exec -T app python -m education.reminders --evening >> backups/reminders.log 2>&1
```
같은 날 여러 번 돌아도 알림은 한 번만 생긴다. 바로 한 번 돌려 보려면 위 명령의 `cd` 뒤부터 실행.

## 12. 운영 콘솔·피드백 메일
`.env` 에 `ADMIN_EMAILS=내이메일` (여러 명이면 쉼표로) 을 넣고 앱을 다시 시작한다 (`docker compose -f docker-compose.prod.yml up -d --force-recreate app` — `.env` 만 바꾸면 자동 배포로는 반영되지 않는다).
그 이메일 계정으로 **https://도메인/admin** 에 로그인하면 관리자 페이지가 열린다 (Google·카카오·이메일 로그인 모두 가능, 운영자가 아니면 '권한 없음').
- 개요: 전체·신규 가입자, 활성 사용자(오늘·7일·30일), 일별 가입자, 로그인 방법, AI 비용, 처리할 VOC
- AI 사용량: 기간별 비용·호출·토큰, 용도·모델별, 비용이 많은 사용자, 최근 실패
- 로그인 기록: 성공·실패, IP, 기기 (90일 보관 후 자동 삭제)
- 회원: 검색·정렬, 상세(학습 현황·AI 사용·로그인 기록·문의), 이용 정지·해제, 계정 삭제
- VOC: 의견·문제 신고 확인·답변·복구, 전체 공지
새 피드백을 메일로 받으려면 `SMTP_USER`·`SMTP_PASSWORD` (Gmail 앱 비밀번호) 를 넣는다. 바꾼 뒤 `docker compose -f docker-compose.prod.yml up -d`.

## 13. 월 구독 결제 (PortOne V2 · 선택)
값이 없으면 결제 화면이 숨겨진다 (베타 무료 운영). 켜는 순서:
1. https://admin.portone.io 가입 → **결제 연동 → 채널 관리**에서 **테스트** 환경으로 토스페이먼츠 **카드 정기결제(빌링키)** 채널을 추가한다
2. **결제 연동 → 연동 정보**에서 상점 ID, 채널 키, **V2 API 시크릿**을 복사한다
3. **결제 연동 → 웹훅**에서 버전 2024-04-25, 주소 `https://도메인/api/billing/webhook` 을 등록하고 웹훅 시크릿을 복사한다
4. `.env` 에 `PORTONE_STORE_ID`·`PORTONE_CHANNEL_KEY`·`PORTONE_API_SECRET`·`PORTONE_WEBHOOK_SECRET` 을 넣고 앱을 다시 시작한다
5. 설정 화면의 **요금제와 결제**에서 테스트 카드로 구독 → 해지 → 해지 취소를 해 본다 (테스트 결제는 실제로 청구되지 않는다)
6. 사업자등록 · 통신판매업 신고 · 결제 회사 심사가 끝나면 **실연동** 채널 키·API 시크릿·웹훅 시크릿으로 바꾼다

요금·하루 AI 한도는 `services/billing.py` 의 `PLANS`. 금액은 서버에서만 정하고, 웹훅이 와도 PortOne 에서 결제를 다시 조회해 금액까지 맞을 때만 반영한다.

---

## 새 버전 배포
9번 자동 배포를 켜 두었으면 `git push` 만 하면 된다. 바로 반영하고 싶으면 서버에서:
```bash
cd ~/Education && sh scripts/auto_deploy.sh
```
마이그레이션과 개념·문제 은행 갱신은 컨테이너가 시작할 때 자동으로 된다.

## 자주 쓰는 명령
```bash
alias dc='docker compose -f docker-compose.prod.yml'   # ~/.bashrc 에 넣어 두면 편하다
dc ps                                     # 상태
dc logs -f app                            # API 로그
dc restart app                            # API 만 재시작
dc exec db psql -U eureka                 # DB 직접 보기
dc exec app python -m education.generate --help   # 문제 은행 채우기
```

## 백업에서 되살리기 / 다른 서버로 옮기기
1. 새 서버를 5번까지 준비 (`.env` 는 기존 것을 복사)
2. 최신 백업 받기: `aws s3 cp s3://버킷이름/<날짜>/ . --recursive` (또는 기존 서버 `backups/` 에서 복사)
3. 새 서버에서:
   ```bash
   tar -xzf uploads-*.tar.gz -C data && sudo chown -R 10001:10001 data/uploads
   dc up -d db
   dc exec -T db pg_restore -U eureka -d eureka --clean --if-exists < db-*.dump
   dc up -d --build
   ```
4. 가비아 A 레코드를 새 서버 IP 로 바꾼다 → 반영되면 Caddy 가 인증서를 새로 받는다

## 주의
- `.env`, `.pem` 키 파일은 git·채팅에 올리지 않는다
- 서버를 멈춰도(중지) 탄력적 IP·디스크 요금은 계속 나온다
