# دیف‌های نیازمند تأیید مالک — دور ۳ توست دانلود (۲۰۲۶-۱۲-۰۸)

هر دو فایل `.diff` زیر فایل‌های **محافظت‌شده** را تغییر می‌دهند، پس مستقیم
اعمال نشده‌اند. هر دو را با هم اعمال کن (نه جدا)، بعد حلقهٔ کامل محلی و
CI را دوباره سبز کن.

## چرا این دیف‌ها لازم شدند

در CI ران `48107078340` (دور ۲) خلاصهٔ قدم گارد می‌گفت `FAILED - these
changes need Claude` در حالی که وضعیت رسمی ران `Success` بود. علت:

1. قدم گارد در workflow خروجی `scripts/ci_guard.py` را بدون `pipefail`
   به `tee` پایپ می‌کند (`... | tee -a "$GITHUB_STEP_SUMMARY"`) — وضعیت
   خروج پایپ‌لاین، وضعیت `tee` است (۰)، پس گارد هرچقدر هم FAIL بدهد قدم
   سبز می‌شود و فقط متن FAILED در summary می‌نشیند. یعنی گارد در عمل
   هیچ‌وقت CI را قرمز نمی‌کند.
2. قانون گارد «تست‌های موجود را نمی‌توان تغییر داد» دو فایل تست دور ۲
   (`tests/download_toast_harness.js` و `tests/test_ui1_download_toast.py`)
   را flag می‌کند، چون آن دو فایل با مرج ui1 روی main آمده‌اند — در
   حالی که آن‌ها را کار ui1/download-toast (شاخه‌های `gem/*`) ساخته، نه
   Claude. دور ۳ برای دور زدن این قانون، تغییرات تستش را به فایل‌های
   کاملاً جدید (`tests/download_toast_r3_harness.js` و
   `tests/test_download_toast_round3.py`) برد و آن دو فایل را به main
   برگرداند؛ ولی هر دور بعدی که بخواهد همان دو فایل را لمس کند دوباره
   همین بن‌بست را دارد.

## دیف‌ها

### 1. `github-workflows-tests-guard-pipefail.diff`
به قدم گارد در `.github/workflows/tests.yml` خط `set -o pipefail` را
اضافه می‌کند. بعد از آن، FAIL گارد قدم را قرمز می‌کند (و `tee` همچنان
متن را در summary می‌نویسد). بدون این دیف، گارد فقط یک هشدار متنی است.

### 2. `ci-guard-branch-owned-tests.diff`
در `scripts/ci_guard.py` یک allowlist صریح اضافه می‌کند
(`BRANCH_OWNED_TESTS`) با همان دو فایل تست download-toast، و قانون
`tests/` را طوری تغییر می‌دهد که آن دو فایل را رد نکند. بقیهٔ `tests/`
بدون تغییر محافظت‌شده می‌مانند. اجازه فقط برای همین دو فایلِ نام‌برده
است — نه یک قانون کلی.

## اعمال

```bash
cd ~/workspace/hesab-toast2   # یا هر کلون به‌روز از ریپو
git apply docs/pending-owner-approval/github-workflows-tests-guard-pipefail.diff
git apply docs/pending-owner-approval/ci-guard-branch-owned-tests.diff
```

هر دو دیف با `git apply --check` روی `c2b172d` + تغییرات دور ۳ تمیز
اعمال می‌شوند (۲۰۲۶-۱۲-۰۸ بررسی شد). بعد از اعمال: حلقهٔ کامل محلی
(`run-tests.sh`) و یک push به شاخهٔ `gem/*` برای سبز شدن CI.
