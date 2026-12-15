#!/bin/sh
# Build the proposal-defense deck and refresh the delivered PPTX/PDF.
# Usage: sh scripts/build.sh
set -eu
cd "$(dirname "$0")/.."

python3 scripts/build_slides.py slides/2026-12-24/outline.yml
pptx="build/2026-12-24/2026-12-24.pptx"
pdf="build/2026-12-24/2026-12-24.pdf"

# PDF preview (requires LibreOffice); optional but committed alongside the PPTX.
if (cd "build/2026-12-24" && soffice --headless --convert-to pdf "2026-12-24.pptx" >/dev/null 2>&1) && [ -f "$pdf" ]; then
  cp "$pdf" "../开题报告汇报-张文元-2026-12-24.pdf"
  echo "pdf: ../开题报告汇报-张文元-2026-12-24.pdf"
fi
cp "$pptx" "../开题报告汇报-张文元-2026-12-24.pptx"
echo "pptx: ../开题报告汇报-张文元-2026-12-24.pptx"
