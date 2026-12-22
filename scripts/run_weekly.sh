#!/usr/bin/env bash
# 週次更新をローカルで実行する（weekly.yml と同じ内容）。
#   scripts/run_weekly.sh                 全館を更新（コミットしない）
#   scripts/run_weekly.sh narahaku tnm    指定した館だけ更新
#   --commit  更新があれば data/ をコミットする（push はしない）
#   --issues  最後に特別展チェックを実行し、未収録を GitHub issue にする（gh 認証と issues 権限が必要）
# 館: tnm narahaku kyohaku kyuhaku fujita tokugawa ccma
set -u
cd "$(dirname "$0")/.."

declare -A CMD=(
  [tnm]="python3 scripts/tnm/discover_weekly.py"
  [narahaku]="python3 scripts/narahaku/scrape_narahaku_usual.py"
  [kyohaku]="python3 scripts/kyohaku/scrape_kyohaku_gallery.py"
  [kyuhaku]="python3 scripts/kyuhaku/scrape_kyuhaku_bunka.py"
  [fujita]="python3 scripts/fujita/scrape_fujita.py"
  [tokugawa]="python3 scripts/tokugawa/scrape_tokugawa_collection.py"
  [ccma]="python3 scripts/ccma/scrape_ccma_collection.py"
)
ALL=(tnm narahaku kyohaku kyuhaku fujita tokugawa ccma)

commit=0; issues=0; museums=()
for a in "$@"; do
  case "$a" in
    --commit) commit=1 ;;
    --issues) issues=1 ;;
    -h|--help) sed -n 2,7p "$0"; exit 0 ;;
    *) [[ -n "${CMD[$a]:-}" ]] || { echo "不明な館: $a" >&2; exit 2; }; museums+=("$a") ;;
  esac
done
[[ ${#museums[@]} -gt 0 ]] || museums=("${ALL[@]}")

command -v pdftotext >/dev/null || echo "注意: pdftotext が無い（sudo apt install poppler-utils）。奈良博・九博で必要" >&2

failed=()
for m in "${museums[@]}"; do
  echo "=== $m ==="
  if ${CMD[$m]} && python3 scripts/holdings/apply_ids.py; then
    if (( commit )); then
      git add -A data
      git diff --cached --quiet || git commit -q -m "Update ${m} exhibition data (local)

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
    fi
  else
    echo "!! $m 失敗" >&2; failed+=("$m")
  fi
done

if (( issues )); then
  for m in tnm narahaku kyohaku kyuhaku shozokan nezu tokugawa seikado eisei yamato senoku moa okura bunpaku hosomi ryukoku osakashibi ishikawa; do
    echo "=== check_special $m ==="
    python3 scripts/special/check_missing.py --museum "$m" --issues || failed+=("check:$m")
  done
fi

echo
git status --short data | head -20
((${#failed[@]})) && { echo "失敗: ${failed[*]}" >&2; exit 1; }
echo "完了。push は手動で（git push origin <branch>）。サイトは main への push で公開される。"
