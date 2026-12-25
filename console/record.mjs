// Record only the disposable sandbox tab. FFmpeg burns the Persian captions into the lower margin.
import { chromium, expect } from "@playwright/test";
import { mkdirSync, writeFileSync, renameSync } from "node:fs";
import { execFileSync } from "node:child_process";
import { resolve } from "node:path";
const out = resolve("../deliverables");
const work = resolve("../.recording");
mkdirSync(work, { recursive: true });
mkdirSync(out, { recursive: true });
const browser = await chromium.launch({
  channel: process.env.CI ? undefined : "chrome",
});
const size = { width: 1536, height: 784 };
const ctx = await browser.newContext({
  viewport: size,
  recordVideo: { dir: work, size },
  reducedMotion: "no-preference",
});
const page = await ctx.newPage();
const captions = [];
const wait = (ms) => page.waitForTimeout(ms);
let origin = performance.now(),
  x = 750,
  y = 340;
const elapsed = () => (performance.now() - origin) / 1000;
const cue = (text) => {
  captions.push([elapsed(), text]);
  console.log(Math.round(elapsed()), text);
};
const btn = (name) => page.getByRole("button", { name, exact: true });
const scenario = (name) =>
  page.locator(".scenarios button").filter({ hasText: name });
const status = (text) =>
  expect(page.getByRole("dialog").locator(".badge")).toHaveText(text, {
    timeout: 12000,
  });
async function move(to) {
  await to.scrollIntoViewIfNeeded();
  const b = await to.boundingBox();
  const tx = b.x + b.width * 0.56,
    ty = b.y + b.height * 0.53;
  for (let i = 1; i <= 21; i++) {
    const t = (1 - Math.cos((Math.PI * i) / 21)) / 2;
    await page.mouse.move(x + (tx - x) * t, y + (ty - y) * t);
  }
  x = tx;
  y = ty;
  await wait(250);
}
async function hit(to) {
  if (typeof to === "string") to = btn(to);
  await expect(to).toBeEnabled();
  await move(to);
  await page.mouse.down();
  await wait(130);
  await page.mouse.up();
  await wait(500);
}
try {
  await page.goto(process.env.AG_URL || "http://127.0.0.1:18080");
  await expect(page.locator("button.live")).toHaveText("Live", {
    timeout: 9000,
  });
  await page.evaluate(() => {
    const dot = document.createElement("div");
    dot.style.cssText =
      "position:fixed;left:0;top:0;width:25px;height:25px;border:2px solid #78f5d6;border-radius:50%;background:#32edbd44;pointer-events:none;z-index:2147483647;box-shadow:0 0 0 5px #1ed0ae1c;transition:scale .16s";
    document.body.append(dot);
    document.addEventListener("mousemove", (e) => {
      dot.style.transform =
        "translate(" + (e.clientX - 12) + "px," + (e.clientY - 12) + "px)";
    });
    document.addEventListener("mousedown", () => {
      dot.style.background = "#cbfff5";
      dot.style.boxShadow = "0 0 0 12px #61fcd942";
    });
    document.addEventListener("mouseup", () => {
      dot.style.background = "#32edbd44";
      dot.style.boxShadow = "0 0 0 5px #1ed0ae1c";
    });
  });
  await page.mouse.move(x, y);
  cue("اول، قاعدهٔ تیم مالی را در محیط آزمایشی بررسی کنیم.");
  await hit("فارسی");
  await wait(2000);
  await hit("قوانین");
  cue("طبق قانون فعلی، بازپرداخت بالای ۱۰۰ دلار به تأیید انسان نیاز دارد.");
  await expect(page.locator("output")).toHaveText("نیاز به تأیید");
  await move(page.locator("output"));
  await wait(3200);
  cue("فرض کنیم مشتری برای سفارش لغوشده ۱۷۶ دلار طلبکار است.");
  await hit("آزمایشگاه خطا");
  const amount = page.locator(".labAmount input");
  await hit(amount);
  await page.keyboard.press("Control+a");
  await page.keyboard.type("176", { delay: 210 });
  await wait(1300);
  await hit("اجرای سناریو");
  await status("منتظر تأیید");
  cue("درخواست در انتظار تأیید است و هنوز به مقصد ارسال نشده.");
  await wait(2600);
  await hit("بستن");
  await hit("بستن");
  await wait(1900);
  cue("با تأیید اپراتور، درخواست از صف به اجرا می‌رود.");
  await hit("تأیید");
  await expect(page.locator("button.tr .badge").first()).toHaveText("موفق");
  await wait(1250);
  await hit(page.locator("button.tr").first());
  cue("زمان هر مرحله و پاسخ موفق شبیه‌ساز در سابقه ثبت شده است.");
  await wait(3700);
  await hit("بستن");
  await hit("اجرای سناریو");
  cue("این بار مقصد پس از ثبت بازپرداخت، ارتباط را قطع می‌کند.");
  await hit(scenario("قطع ارتباط پس از ثبت"));
  await wait(1250);
  await hit("اجرای سناریو");
  await status("موفق");
  cue("نتیجه با همان کلید بازیابی شد و بازپرداخت دوباره انجام نشد.");
  await wait(3600);
  await hit("بستن");
  cue("اگر سرویس تأیید کند که کاری انجام نشده، تلاش دوباره مجاز است.");
  await hit(scenario("سرویس خارج از دسترس"));
  await wait(900);
  await hit("اجرای سناریو");
  await status("در صف خطا");
  cue("پس از سه تلاش ناموفق، عملیات وارد صف خطا شد.");
  await wait(2700);
  await hit("بستن");
  await hit(page.getByRole("button", { name: "صف خطا", exact: true }));
  await wait(1600);
  await hit(page.locator(".item").first());
  cue("تیم مالی مبلغ سفارش را اصلاح می‌کند. آیا ۱۵۰ دلار مستقیم اجرا می‌شود؟");
  const input = page.getByLabel("بدنهٔ بازپخش");
  await hit(input);
  await input.evaluate((e) => {
    const i = e.value.indexOf("80");
    e.setSelectionRange(i, i + 2);
  });
  await wait(650);
  await page.keyboard.type("150", { delay: 200 });
  await wait(1600);
  cue("درخواست جدید دوباره از قوانین می‌گذرد و به تأیید نیاز دارد.");
  await hit("بازپخش با بررسی قوانین");
  await status("منتظر تأیید");
  await page
    .locator(".drawer")
    .evaluate((d) => d.scrollTo({ top: 0, behavior: "smooth" }));
  await wait(2500);
  await hit("تأیید");
  await status("موفق");
  cue("بازپخش موفق شد. سابقهٔ عملیات اصلی همچنان در دسترس است.");
  await wait(3500);
  await hit("بستن");
  await wait(950);
  cue("صف خطا خالی است. در گزارش، هر دو درخواست را جداگانه می‌بینیم.");
  await hit("گزارش عملیات");
  await wait(2400);
  await hit("بستن");
  cue("اینجا پولی جابه‌جا نشد. اگر هزاران درخواست با هم برسد، چه می‌شود؟");
  await wait(1500);
  await page.screenshot({ path: out + "/preview-fa.png" });
  await wait(3300);
} finally {
  await page
    .evaluate(() => fetch("/v1/sandbox/session", { method: "DELETE" }))
    .catch(() => {});
  await ctx.close();
  await browser.close();
}
renameSync(await page.video().path(), work + "/capture.webm");
writeFileSync(work + "/cues.json", JSON.stringify(captions));
execFileSync(process.execPath, ["encode.mjs"], { stdio: "inherit" });
