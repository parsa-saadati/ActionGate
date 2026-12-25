# Chaos Upstream

مقصد آزمایشی داخلی برای `POST /api/refunds` است. در این سرویس هیچ پرداخت یا تماس خارجی انجام نمی‌شود. برنامهٔ خطا، شمارنده و کلیدهای هر محیط از محیط‌های دیگر جدا هستند. برای شروع، [محیط محلی](../README.md) را اجرا کنید.

در Compose، شبیه‌ساز هنگام شروع محیط مشخص‌شده با `CHAOS_DEMO_ID` را برای Worker می‌سازد. در آزمون مرحلهٔ ۲، `hold_response: true` پاسخ موفق را پس از ثبت عملیات نگه می‌دارد. با ارسال دوبارهٔ برنامه با `hold_response: false` پاسخ آزاد می‌شود. پس از ۲۰ ثانیه انتظار، شبیه‌ساز ۵۰۴ می‌دهد. مهلت Worker برای دریافت پاسخ ۱۵ ثانیه است. برای اجرای مستقل این سناریو از [آزمون مرحلهٔ ۲](../scripts/check_core.py) استفاده کنید.

## نمونهٔ PowerShell

با تنظیمات پیش‌فرض، این مثال یک محیط موقت می‌سازد. اولین تلاش با ۴۲۹ مواجه می‌شود. دومین تلاش یک بازپرداخت آزمایشی ثبت می‌کند. تماس سوم همان نتیجه را از حافظه می‌خواند. در پایان باید `calls=3` و `operations=1` دیده شود.

```powershell
$base = 'http://127.0.0.1:18000'
$environmentId = [guid]::NewGuid().ToString()
$control = "$base/_control/environments/$environmentId"
$auth = @{ 'X-Chaos-Token' = 'local-chaos-only' }
$headers = $auth.Clone()
$headers['X-Chaos-Environment'] = $environmentId
$headers['Idempotency-Key'] = 'demo-refund-1'
$plan = '{"outcomes":["rate_limit","success"],"supports_idempotency":true,"retry_after_seconds":1}'
$payload = '{"amount":80,"currency":"USD"}'

Invoke-RestMethod $control -Method Put -Headers $auth -ContentType application/json -Body $plan
try {
    1..3 | ForEach-Object {
        try {
            Invoke-RestMethod "$base/api/refunds" -Method Post -Headers $headers -ContentType application/json -Body $payload
        } catch {
            if ([int]$_.Exception.Response.StatusCode -ne 429) { throw }
            Start-Sleep -Seconds 1
        }
    }
    Invoke-RestMethod $control -Headers $auth | Select-Object calls,operations
} finally {
    Invoke-RestMethod $control -Method Delete -Headers $auth
}
```

## رابط داخلی

به جز سلامت و مستندات، همهٔ مسیرها هدر `X-Chaos-Token` با مقدار `CHAOS_TOKEN` می‌خواهند. هنگام اتصال به Gateway، سرور این هدر و شناسهٔ محیط را از تنظیمات معتبر خودش تعیین می‌کند. این دو مقدار نباید از بدنه یا هدرهای ارسالی ایجنت منتقل شوند. مسیرهای کنترل و خود شبیه‌ساز نباید در دسترس مستقیم بازدیدکنندگان دموی عمومی قرار بگیرند.

| مسیر | رفتار |
| --- | --- |
| `GET /health` | پاسخ `{"status":"ok"}` برای آمادگی کانتینر |
| `PUT /_control/environments/{uuid}` | ایجاد محیط با برنامهٔ کامل یا تغییر توالی خطاها در همان محیط |
| `GET /_control/environments/{uuid}` | نمایش `plan`، `calls` و `operations` |
| `DELETE /_control/environments/{uuid}` | حذف محیط همراه با حافظهٔ کلیدها و شمارنده‌ها. پاسخ ۲۰۴ است. |
| `POST /api/refunds` | نیازمند `X-Chaos-Environment`، مبلغ صحیح مثبت و کد سه‌حرفی ارز بزرگ. نتیجهٔ موفق نمونه `{"refunded":80}` است. |

`calls` تماس‌های معتبر ورودی به منطق بازپرداخت را می‌شمارد، از جمله خطاهای تزریقی و تکرارها. `operations` فقط با ثبت اثر جدید زیاد می‌شود. رد احراز هویت، ورودی نامعتبر، کلید الزامی مفقود و محیط ناشناخته در این شمارنده‌ها نمی‌آیند.

## تنظیم برنامهٔ خطا

`outcomes` فهرست ترتیبی ۱ تا ۱۰۰ نتیجه است. پیش‌فرض یک موفقیت است. بعد از انتهای فهرست، عملیات موفق می‌شود مگر اینکه `repeat: true` باشد. مثلاً برای نرخ خطای ۲۰ درصد، یک خطا و چهار موفقیت را تکرار کنید. نتایج حافظهٔ تکرار، گزینه‌ای از توالی را مصرف نمی‌کنند. ارسال همان تنظیمات تغییری در موقعیت فعلی نمی‌دهد. تغییر برنامه، توالی را از ابتدا شروع می‌کند و سابقهٔ کلیدها و شمارنده‌ها حفظ می‌شوند.

| نتیجه | رفتار |
| --- | --- |
| `success` | ثبت اثر و پاسخ ۲۰۰ |
| `rate_limit` | پاسخ ۴۲۹ بدون اثر با هدر Retry-After بر حسب ثانیه، پیش‌فرض ۲ و قابل تنظیم با `retry_after_seconds` |
| `unavailable` | پاسخ ۵۰۳ با `confirmed_unavailable` بدون ثبت اثر |
| `invalid` | پاسخ ۴۲۲ بدون ثبت اثر |
| `timeout` | تأخیر پیش از ثبت، پیش‌فرض ۲۰۰۰ میلی‌ثانیه با `timeout_ms` و سپس ۵۰۴ بدون اثر. برای مشاهدهٔ timeout مهلت خواندن کلاینت را کمتر از تأخیر بگذارید. |
| `lost_response` | اثر ثبت می‌شود و اتصال در میانهٔ انتقال JSON بسته می‌شود. خواندن کامل پاسخ در httpx خطای RemoteProtocolError می‌دهد. |

در حالت آخر، پایان عمدی پاسخ ناقص در لاگ Uvicorn با پیام `ASGI callable returned without completing response` دیده می‌شود. از کد ۲۰۰ در هدر به‌تنهایی نتیجهٔ موفق استنباط نکنید. برای تولید پنج شکست پیاپی مدارشکن، برنامهٔ `{"outcomes":["unavailable"],"repeat":true}` کافی است. رفتار خود مدارشکن در مرحلهٔ 3B ساخته می‌شود.

## دو سناریوی مرحلهٔ صفر

| سناریو | تنظیمات PUT | نتیجهٔ مورد انتظار |
| --- | --- | --- |
| `unconfirmed` | `{"outcomes":["lost_response"]}` | با یک بار ارسال، هر دو شمارنده ۱ می‌شوند. کلاینت نباید خودکار تکرار کند. |
| `retry_with_key` | `{"supports_idempotency":true,"outcomes":["lost_response"]}` | با ارسال دوم همراه همان کلید، نتیجهٔ ذخیره‌شده بازمی‌گردد. دو تماس و یک اثر ثبت می‌شوند. |

در حالت پشتیبانی از کلید، هدر `Idempotency-Key` الزامی است. یک کلید و بدنهٔ یکسان پاسخ قبلی را با `X-Chaos-Deduplicated: true` برمی‌گرداند. محتوای متفاوت با کلید معتبر قبلی ۴۰۹ می‌گیرد. مهلت `retention_seconds` از ثبت اثر شروع می‌شود و به‌صورت پیش‌فرض ۸۶۴۰۰ ثانیه است. بدون پشتیبانی، هدر تکرار نادیده گرفته می‌شود. برای تغییر پشتیبانی یا مهلت آن، محیط جدید بسازید.

این شبیه‌ساز در یک فرایند با یک Worker اجرا می‌شود. داده‌ها با راه‌اندازی دوباره از بین می‌روند. سقف ظرفیت ۲۵۶ محیط و ۱۰ هزار کلید فعال در هر محیط است. محیط‌های آزمایشی را پس از استفاده حذف کنید. انقضای خودکار نشست و اتصال آن به پاک‌سازی شبیه‌ساز مربوط به 1F و 3C است.
