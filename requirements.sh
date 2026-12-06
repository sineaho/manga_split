#!/usr/bin/env bash
set -euo pipefail

# 만화 2면 분할 & ZIP 압축 GUI(manga_splitter_gui.py) 환경 설정 스크립트
# - 필수: Python 3.9+ 및 Pillow (GUI 이미지 처리/미리보기)
# - 선택: pytesseract 및 시스템 Tesseract OCR (페이지 번호 기반 RTL/LTR 자동 판별 고도화)

INSTALL_OCR=false

for arg in "$@"; do
  case "$arg" in
    --with-ocr)
      INSTALL_OCR=true
      ;;
    -h|--help)
      cat <<'EOF'
사용법: ./requirements.sh [--with-ocr]

옵션:
  --with-ocr   페이지 번호 OCR 자동 판별을 위해 pytesseract 및 시스템 Tesseract 설치를 시도합니다.
  -h, --help   도움말을 출력합니다.
EOF
      exit 0
      ;;
    *)
      echo "[오류] 알 수 없는 옵션입니다: $arg" >&2
      echo "도움말을 보려면 './requirements.sh --help'를 실행하세요." >&2
      exit 1
      ;;
  esac
done

# 1. Python 실행기 탐색
PYTHON_BIN=""
if command -v python3 >/dev/null 2>&1; then
  PYTHON_BIN="python3"
elif command -v python >/dev/null 2>&1; then
  PYTHON_BIN="python"
else
  echo "[오류] Python이 설치되어 있지 않습니다. Python 3.9 이상을 먼저 설치해 주세요." >&2
  exit 1
fi

echo "[정보] 사용 중인 Python: $($PYTHON_BIN --version)"

# 2. Tkinter 가용성 확인 (Linux 환경 대비 안내)
if ! "$PYTHON_BIN" -c "import tkinter" >/dev/null 2>&1; then
  echo "[경고] tkinter 모듈을 불러올 수 없습니다." >&2
  if command -v apt-get >/dev/null 2>&1; then
    echo "       Ubuntu/Debian 계열이라면 'sudo apt-get update && sudo apt-get install -y python3-tk'로 설치해 주세요." >&2
  elif command -v dnf >/dev/null 2>&1; then
    echo "       Fedora/RHEL 계열이라면 'sudo dnf install -y python3-tkinter'로 설치해 주세요." >&2
  fi
fi

# 3. pip 업그레이드 및 필수 패키지(Pillow) 설치
echo "[1/2] pip 및 필수 Python 패키지(Pillow) 설치 중..."
"$PYTHON_BIN" -m pip install --upgrade pip
"$PYTHON_BIN" -m pip install --upgrade "pillow>=10.0.0"

# 4. 선택 사항: OCR 패키지 및 시스템 Tesseract 설치
if [ "$INSTALL_OCR" = true ]; then
  echo "[2/2] 선택 패키지(pytesseract) 및 시스템 Tesseract OCR 설치 중..."
  "$PYTHON_BIN" -m pip install --upgrade "pytesseract>=0.3.10"

  if ! command -v tesseract >/dev/null 2>&1; then
    OS_NAME="$(uname -s)"
    case "$OS_NAME" in
      Darwin)
        if command -v brew >/dev/null 2>&1; then
          brew install tesseract
        else
          echo "[경고] Homebrew가 없어 tesseract 바이너리를 자동 설치하지 못했습니다. 'brew install tesseract'를 직접 실행해 주세요." >&2
        fi
        ;;
      Linux)
        if command -v apt-get >/dev/null 2>&1; then
          sudo apt-get update && sudo apt-get install -y tesseract-ocr tesseract-ocr-eng
        elif command -v dnf >/dev/null 2>&1; then
          sudo dnf install -y tesseract
        else
          echo "[경고] 패키지 매니저를 자동으로 판별할 수 없습니다. 시스템에 tesseract-ocr을 직접 설치해 주세요." >&2
        fi
        ;;
      *)
        echo "[경고] 현재 OS($OS_NAME)에서는 tesseract 바이너리 자동 설치를 건너뜁니다. Windows의 경우 UB-Mannheim Tesseract 설치 후 PATH에 추가해 주세요." >&2
        ;;
    esac
  else
    echo "[정보] 시스템 tesseract 바이너리가 이미 설치되어 있습니다: $(tesseract --version | head -n 1)"
  fi
else
  echo "[2/2] OCR(--with-ocr) 옵션이 지정되지 않아 pytesseract 설치를 건너뜁니다. (시각특징 및 기본값 폴백으로 정상 동작)"
fi

# 5. 설치 검증
echo "[검증] 필수 모듈 임포트 확인 중..."
"$PYTHON_BIN" -c "from PIL import Image, ImageOps, ImageTk; print('Pillow import OK')"
if [ "$INSTALL_OCR" = true ]; then
  "$PYTHON_BIN" -c "import pytesseract; print('pytesseract import OK')"
fi

echo ""
echo "[완료] 환경 준비가 끝났습니다. 아래 명령으로 앱을 실행하세요:"
echo "       $PYTHON_BIN manga_splitter_gui.py"