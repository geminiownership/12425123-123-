@echo off
chcp 65001 > nul
cd /d "%~dp0"

echo ==============================================
echo [1/4] .env API 키 불러오는 중...
echo ==============================================
if exist ".env" (
  for /f "usebackq tokens=1,* delims==" %%A in (".env") do (
    if not "%%A"=="" if not "%%A:~0,1%"=="#" set "%%A=%%B"
  )
)

echo ==============================================
echo [2/4] 전국 950개 농협 정육·축산 임대 공고 수집 중...
echo ==============================================
python scripts/scrape_rentals.py --workers 20 --history-pages 3

echo ==============================================
echo [3/4] 축산유통정보 소·돼지 시세 수집 중...
echo ==============================================
python scripts/parse_prices.py

echo ==============================================
echo [4/4] GitHub Pages로 최신 데이터 자동 업로드 중...
echo ==============================================
git add data/latest.json data/price_history.json config/all_coops.json
git commit -m "chore: update meat prices & rental notices" 2>nul
git push

echo.
echo 완료! 1분 뒤 아버님 휴대폰 웹 주소에서 최신 내용이 보입니다.
timeout /t 5 > nul
