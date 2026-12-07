# 전국 농협·축협 하나로마트 정육매장 임대 전수 수집 & 축산 시세 모니터

유료 서버 없이 **GitHub Actions + GitHub Pages(무료)**로 전국 1,100+개 농협·축협 하나로마트 정육매장 임대 공고와 소·돼지 매입단가를 자동 수집해 휴대폰에서 확인하는 도구입니다.

## 전국 농협·축협 전수 수집 구조 (3중 엔진)
1. **전국 농·축협 홈페이지 자동 목록 확보 (`scripts/discover_all_coops.py`)**
   - 농협하나로마트 공식 `농축협 홈페이지` 디렉토리(`nhhanaro.co.kr`)의 17개 시·도 전체 목록을 자동 추출해 `config/all_coops.json`에 저장합니다.
   - **중요:** 기존 `www.nhhanaro.co.kr`은 **2026년 12월 31일 18:00 종료** 예정(신규 `www.nhhanaro.nonghyup.com` 이전)이므로, 저장소 업로드 직후 `Actions → Discover All Nationwide Nonghyup & Chukhyup Websites → Run workflow`를 1회 실행해 전국 조합 URL 목록을 미리 저장해 두세요.
2. **멀티스레드 전수 크롤링 + 중앙 입찰 (`scripts/scrape_rentals.py`)**
   - 매일 한국시간 **08:00 · 12:00 · 16:00** 자동 실행됩니다.
   - 전국 개별 농·축협 홈페이지(메인 + 공지/입찰 게시판 자동 탐색)와 중앙 통합 게시판(농협중앙회, 농협경제지주, 농협하나로유통)을 24스레드로 병렬 스캔합니다.
   - `(정육/식육/축산/수수료매장/특약매입/가공장/하나로마트)` + `(임대/임차/입점/입찰/모집)` 2단계 키워드로 정밀 필터링하고 **전남·전북·충남·충북**을 최우선으로 표시합니다.
3. **네이버 검색 OpenAPI 보완 수집 (무료, 선택 권장)**
   - 네이버 개발자센터(`developers.naver.com`)에서 무료 검색 API 키(`NAVER_CLIENT_ID`, `NAVER_CLIENT_SECRET`)를 발급해 GitHub Secrets에 넣으면, 개별 홈페이지 구조가 특이한 곳의 새 공고까지 놓치지 않고 보완 수집합니다.

## 5분 무료 배포 순서
1. GitHub 새 저장소(Repository)에 이 폴더의 모든 파일을 올립니다.
2. `Settings → Pages`에서 **main / root**를 선택하면 휴대폰에서 접속 가능한 무료 웹 주소가 생성됩니다.
3. `Settings → Secrets and variables → Actions`에 필요한 무료 키를 등록합니다:
   - `NAVER_CLIENT_ID`, `NAVER_CLIENT_SECRET` (전국 정육매장 임대 보완검색용, 강력 권장)
   - `EKAPE_API_KEY` (축산물품질평가원 1시간 단가 파싱용)
   - `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` (새 임대 공고 휴대폰 푸시 알림용, 선택)
4. `Actions` 탭에서 **Discover All Nationwide Nonghyup & Chukhyup Websites**를 1회 수동 실행하면 전국 조합 목록 확보가 끝나고, 이후 매일 08시·12시·16시 자동 수집이 돌아갑니다.
