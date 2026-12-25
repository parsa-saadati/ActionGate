# راهنمای عملیات و دسترسی اپراتور

از ریشهٔ مخزن `docker compose up --build --wait` را اجرا کنید. Compose محلی با فعال بودن دمو بالا می‌آید و سرویس `gateway-init` مهاجرت `0002` را پیش از شروع API و Worker اعمال می‌کند. [مستندات محلی API](http://127.0.0.1:18080/docs) مسیرها را نشان می‌دهد. مرجع شکل پاسخ و خطا [قرارداد OpenAPI](../contracts/openapi.yaml) است.

## یک بازپرداخت با تأیید انسانی

نمونهٔ زیر را در PowerShell 7 با تنظیمات پیش‌فرض محلی اجرا کنید. این نمونه در یک محیط تازه بازپرداخت آزمایشی ۱۵۰ واحدی را ثبت و تأیید می‌کند و در پایان نشست را می‌بندد. وضعیت نهایی در شرایط عادی `succeeded` با نسخهٔ ۴ است. هدر کوکی فقط برای کلاینت آزمایشی روی loopback به‌صورت دستی تنظیم می‌شود.

```powershell
$base = "http://127.0.0.1:18080"
$headers = @{ Origin = $base }
$session = Invoke-WebRequest "$base/v1/sandbox/session" -Method Post -Headers $headers
$headers.Cookie = ($session.Headers["Set-Cookie"] -join "").Split(";")[0]
try {
    $request = Invoke-RestMethod "$base/v1/chaos/run-scenario" -Method Post -Headers $headers -ContentType "application/json" -Body '{"scenario":"high_refund"}'
    $id = $request.action_ids[0]
    $tasks = Invoke-RestMethod "$base/v1/approvals" -Headers $headers
    $task = $tasks | Where-Object { $_.action_id -eq $id }
    Invoke-RestMethod "$base/v1/approvals/$($task.id)/approve" -Method Post -Headers $headers
    for ($i = 0; $i -lt 20; $i++) {
        $action = Invoke-RestMethod "$base/v1/actions/$id" -Headers $headers
        if ($action.status -notin @("queued","executing")) { break }
        Start-Sleep -Milliseconds 250
    }
    $action | Select-Object action_id, status, version, response_body
} finally {
    Invoke-RestMethod "$base/v1/sandbox/session" -Method Delete -Headers $headers
    $headers.Clear()
    Remove-Variable session
}
```

## قوانین و تأیید

- نشست اپراتور محیط پایدار را از پوستهٔ مورد اعتماد میزبان صادر کنید. دستور زیر اعتبار موقت را در متغیر فرایند نگه می‌دارد. توکن را در خروجی عمومی، فایل تنظیمات یا آدرس URL قرار ندهید. نشست پس از دو ساعت منقضی می‌شود.

```powershell
$base = "http://127.0.0.1:18080"
$token = docker compose exec -T gateway python -m app.operator
$operator = @{ Origin = $base; Cookie = "ag_session=$token" }
Invoke-RestMethod "$base/v1/approvals" -Headers $operator
```

- فهرست و ایجاد قوانین با `GET` و `POST /v1/policies` انجام می‌شود. `PATCH /v1/policies/{id}` نسخهٔ جدید می‌سازد. برای غیرفعال‌سازی از `{"is_active": false}` استفاده کنید. ویرایش هم‌زمان در هر محیط سری می‌شود و تصمیم تاریخی عملیات تغییر نمی‌کند.
- `POST /v1/policies/dry-run` یک درخواست مقصد می‌پذیرد. خروجی شامل تصمیم و در صورت انطباق، شناسهٔ قانون است. آزمون قانون کلید رزرو نمی‌کند و هیچ تماسی با مقصد ندارد.
- برای `POST /v1/approvals/{id}/approve` یا `reject` از شناسهٔ وظیفه استفاده کنید. بدنهٔ اختیاری `{"note":"Reviewed"}` است. نام بازبین از نشست به دست می‌آید. فقط یک تصمیم برنده می‌شود. مهلت قانون نمونه ۶۰ دقیقه است. در لحظهٔ پایان مهلت، انقضا اولویت دارد.
- فهرست `GET /v1/actions` فیلترهای `status`، `agent_id`، `policy_decision` و صفحه‌بندی با `limit` و `cursor` دارد. شمارنده‌ها را از `GET /v1/metrics` بخوانید.

## مدیریت خطا

| تنظیم Worker | پیش‌فرض | کاربرد |
| --- | --- | --- |
| `AG_MAX_ATTEMPTS` | ۳ | تعداد کل تلاش‌ها با احتساب بار اول |
| `AG_BACKOFF_MS` | ۵۰۰ | سقف اولین فاصلهٔ تصادفی |
| `AG_BACKOFF_CAP_MS` | ۱۰۰۰۰ | سقف رشد نمایی فاصله |
| `AG_HOSTED_RETENTION_SECONDS` | ۰ | اعتبار تأییدشدهٔ کلید مقصد برای بازپرداخت محیط پایدار، صفر یعنی بدون مجوز تکرار نتیجهٔ نامشخص |

برای خطای موقت قطعی، فاصله با Full Jitter تعیین می‌شود. `Retry-After` حداقل زمان انتظار برای ۴۲۹ است. زمان تلاش بعدی در PostgreSQL ثبت می‌شود. ۴۲۲ به `failed_fast` می‌رسد و با پایان بودجهٔ خطای قطعی، عملیات در `GET /v1/dlq` دیده می‌شود. برای بازپخش، `POST /v1/dlq/{letter_id}/replay` را با هدر `Idempotency-Key` تازه و بدنهٔ `{}` یا `{"body":{"amount":150,"currency":"USD"}}` بفرستید. درخواست جدید با سیاست فعلی ارزیابی می‌شود و به عملیات اصلی پیوند دارد. پس از موفقیت، خطا از فهرست موارد باز خارج می‌شود.

مجوز بازتلاش پس از نتیجهٔ نامشخص فقط برای `POST http://chaos-upstream:8000/api/refunds` و با اعتبار باقی‌مانده از اولین ارسال بررسی می‌شود. شبیه‌ساز برای محیط موقت کلید را تا ۸۶۴۰۰ ثانیه حفظ می‌کند. برای بازیابی پاسخ گم‌شده فقط دریافت نتیجه با همان کلید و همان بدنه مجاز است. اگر حافظهٔ شبیه‌ساز از دست رفته باشد، بازیابی، بازپرداخت جدید نمی‌سازد. پایان اعتبار یا نبود مدرک کافی برای نتیجه، عملیات را در `outcome_unknown` نگه می‌دارد.

مدارشکن Redis برای هر محیط و میزبان جداست. پنج خطای متوالی 5xx یا قطع ارتباط در ۶۰ ثانیه مدار را ۳۰ ثانیه باز می‌کند. در وضعیت نیمه‌باز یک Worker اجازهٔ آزمایش دارد. تعویق کار تلاشی ثبت نمی‌کند. وضعیت از `GET /v1/circuits` و بازنشانی دستی از `POST /v1/circuits/chaos-upstream/reset` در دسترس است.

## دمو و جریان زنده

- `SANDBOX_ENABLED` در Compose توسعه فعال و در برنامهٔ مستقل به‌صورت پیش‌فرض غیرفعال است. برای نصب شخصی آن را `false` کنید. `AG_ORIGIN` باید دقیقاً با مبدأ مرورگر برابر باشد. مرورگر در استقرار عمومی به HTTPS هم‌مبدأ برای کوکی `HttpOnly; Secure; SameSite=Lax` نیاز دارد.
- ایجاد، مشاهده و لغو نشست به‌ترتیب با `POST`، `GET` و `DELETE` روی `/v1/sandbox/session` انجام می‌شود. تنظیمات نمونه `SANDBOX_SECONDS=7200` و `SANDBOX_RPM=100` هستند. ایجاد نشست به پنج بار در دقیقه برای هر نشانی اتصال محدود است.
- فقط بازدیدکنندهٔ دمو می‌تواند به `POST /v1/chaos/run-scenario` بدنه‌ای مثل `{"scenario":"lost_response"}` بدهد. نام‌های مجاز `success`، `high_refund`، `rate_limit`، `unavailable`، `timeout`، `lost_response` و `circuit_trip` هستند. سناریوی آخر پنج عملیات می‌سازد. در بقیهٔ سناریوها هدر اختیاری `Idempotency-Key` برای آزمون تکرار در همان نشست قابل استفاده است.
- `GET /v1/actions/stream` رویدادهای `action.changed` همان محیط را می‌فرستد. رویدادها پس از ثبت تراکنش، از صف پایدار به Redis Pub/Sub می‌رسند. بعد از اتصال دوباره وضعیت‌ها را با API همگام کنید. مصرف‌کننده باید نسخه‌های تکراری یا قدیمی را نادیده بگیرد.
- با پایان اعتبار یا لغو، دسترسی قطع و کارهای معوق متوقف می‌شوند. پاک‌سازی داده‌های شبیه‌ساز، Redis و PostgreSQL پس از تعیین تکلیف کارهای جاری انجام می‌شود. محیطی که نتیجهٔ نامشخص دارد تا روشن شدن نتیجه حفظ می‌شود و دسترسی نشست به آن بسته می‌ماند.

## آزمون

```powershell
uv run --project gateway --locked pytest -q gateway/tests
uv run --project gateway --locked python -m scripts.check_core
```

دستور دوم از یک پروژهٔ موقت Compose استفاده می‌کند. [آزمون یکپارچهٔ مدیریت](../scripts/check_phase3.py) از دو کلاینت HTTP مستقل، دو Worker، یک اپراتور و سناریوهای کنترل‌شده استفاده می‌کند. جلو انداختن مهلت‌ها و پاک‌سازی فقط در همان پروژهٔ موقت انجام می‌شود.
