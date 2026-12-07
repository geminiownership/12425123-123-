#!/usr/bin/env bash
set -e

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
echo "=== [1/4] 파이썬 환경 및 패키지 설치 ==="
python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install --upgrade pip -q
"$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt" -q

echo "=== [2/4] 환경변수 파일 확인 ==="
if [ ! -f "$APP_DIR/.env" ]; then
  cp "$APP_DIR/.env.example" "$APP_DIR/.env"
  echo "-> .env 파일이 생성되었습니다. nano $APP_DIR/.env 로 API 키를 입력해 주세요."
fi

echo "=== [3/4] 자동 수집 스케줄(crontab, 한국시간 KST) 등록 ==="
# 서버 시간대를 한국시간(Asia/Seoul)으로 맞추거나 KST 기준 cron 실행
CRON_JOB_1="5 * * * * cd $APP_DIR && set -a && . ./.env && set +a && $APP_DIR/.venv/bin/python scripts/parse_prices.py >> $APP_DIR/prices.log 2>&1"
CRON_JOB_2="0 8,12,16 * * * cd $APP_DIR && set -a && . ./.env && set +a && $APP_DIR/.venv/bin/python scripts/scrape_rentals.py --workers 20 --history-pages 3 >> $APP_DIR/rentals.log 2>&1"
CRON_JOB_3="0 6 * * 1 cd $APP_DIR && set -a && . ./.env && set +a && $APP_DIR/.venv/bin/python scripts/resolve_notice_urls.py >> $APP_DIR/resolve.log 2>&1"

(crontab -l 2>/dev/null | grep -v "$APP_DIR" ; echo "$CRON_JOB_1" ; echo "$CRON_JOB_2" ; echo "$CRON_JOB_3") | crontab -

echo "=== [4/4] 24시간 웹서버 시작 (포트 8080) ==="
pkill -f "$APP_DIR/server.py" 2>/dev/null || true
nohup "$APP_DIR/.venv/bin/python" "$APP_DIR/server.py" > "$APP_DIR/web.log" 2>&1 &

echo ""
echo "설치 완료! 브라우저에서 http://<서버IP>:8080 으로 접속하세요. (비밀번호: 0817)"
echo "최초 1회 전체 공지사항 주소 변환 & 과거 공고 수집 명령:"
echo "  cd $APP_DIR && set -a && . ./.env && set +a && ./.venv/bin/python scripts/resolve_notice_urls.py && ./.venv/bin/python scripts/scrape_rentals.py --history-pages 10"
