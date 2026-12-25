// Run from console after record.mjs, with AG_FX pointing to the local UI effects reel.
import { chromium } from "@playwright/test";
import { readFileSync, existsSync } from "node:fs";
import { execFileSync, spawn } from "node:child_process";
import { once } from "node:events";
import { resolve } from "node:path";
const json = (p) => JSON.parse(readFileSync(p, "utf8"));
const read = (p) => readFileSync(p).toString("base64");
const data = ["5000", "duplicates", "limit"].map((k) =>
  json("../docs/burst-" + k + ".json"),
);
const wd = resolve("../.recording");
const b = await chromium.launch({
  channel: process.env.CI ? undefined : "chrome",
});
const page = await b.newPage({ viewport: { width: 1536, height: 864 } });
await page.setContent('<canvas width="1536" height="864"></canvas>');
await page.evaluate(
  async ({ data, v, m }) => {
    for (const [family, bytes] of [
      ["Vazir", v],
      ["Morabba", m],
    ]) {
      const f = new FontFace(
        family,
        "url(data:font/woff2;base64," + bytes + ")",
        { weight: "100 900" },
      );
      document.fonts.add(await f.load());
    }
    const [main, dup, limit] = data;
    const c = document.querySelector("canvas"),
      g = c.getContext("2d");
    const mint = "#69ebcc",
      white = "#f4f8ff",
      dim = "#9aafbf",
      red = "#ff8d83",
      gold = "#ffcf7e",
      blue = "#86adff",
      bg = "#0c1016";
    const fa = (n) => n.toLocaleString("fa-IR");
    const txt = (
      s,
      x,
      y,
      sz = 29,
      col = white,
      align = "center",
      font = "Vazir",
      w = 500,
    ) => {
      g.font = w + " " + sz + "px " + font;
      g.fillStyle = col;
      g.textAlign = align;
      g.direction = /[\u0600-\u06ff]/.test(s) ? "rtl" : "ltr";
      g.fillText(s, x, y);
    };
    const rect = (x, y, w, h, r = 20, col = "#17202a", edge = "#293946") => {
      g.beginPath();
      g.roundRect(x, y, w, h, r);
      g.fillStyle = col;
      g.fill();
      if (edge) {
        g.lineWidth = 1.5;
        g.strokeStyle = edge;
        g.stroke();
      }
    };
    const path = (p, col, w = 3) => {
      g.beginPath();
      p.forEach(([x, y], i) => (i ? g.lineTo(x, y) : g.moveTo(x, y)));
      g.strokeStyle = col;
      g.lineWidth = w;
      g.stroke();
    };
    const dot = (x, y, r, col) => {
      g.beginPath();
      g.arc(x, y, r, 0, Math.PI * 2);
      g.fillStyle = col;
      g.fill();
    };
    const pct = (t) => Math.max(0, Math.min(1, t));
    const appear = (t, draw) => {
      const a = 1 - (1 - pct(t * 1.65)) ** 3;
      g.save();
      g.globalAlpha *= a;
      g.translate(0, (1 - a) * 22);
      draw();
      g.restore();
    };
    const title = (s, t) =>
      appear(t, () => txt(s, 768, 210, 63, white, "center", "Morabba", 790));
    const sub = (s) => {
      rect(0, 784, 1536, 80, 0, "#101b22", null);
      path(
        [
          [0, 785],
          [1536, 785],
        ],
        mint,
        2,
      );
      txt(s, 768, 836, 32, white);
    };
    const card = (x, y, k, v, col, foot, w = 406) => {
      rect(x, y, w, 242, 22, "#141d26");
      rect(x + 25, y + 28, 7, 23, 3, col, null);
      txt(k, x + w - 26, y + 54, 29, dim, "right", "Vazir");
      txt(v, x + w / 2, y + 139, 56, col, "center", "Morabba", 770);
      txt(foot, x + w / 2, y + 206, 24, white, "center", "Vazir");
    };
    window.draw = (part, t) => {
      g.fillStyle = bg;
      g.fillRect(0, 0, 1536, 864);
      const grad = g.createRadialGradient(940, 320, 0, 940, 320, 910);
      grad.addColorStop(0, "#142b32");
      grad.addColorStop(1, "#0b0e14");
      g.fillStyle = grad;
      g.fillRect(0, 0, 1536, 864);
      for (let i = 0; i < 1536; i += 32)
        for (let y = 0; y < 780; y += 32) dot(i, y, 1, "#25353e");
      path(
        [
          [68, 95],
          [1468, 95],
        ],
        "#31434d",
        1,
      );
      path(
        [
          [76, 65],
          [76, 43],
          [93, 34],
          [110, 43],
          [110, 65],
        ],
        mint,
        8,
      );
      path(
        [
          [94, 70],
          [94, 48],
        ],
        mint,
        7,
      );
      txt("ActionGate", 132, 65, 35, white, "left", "Arial", 700);
      txt(
        part === 0
          ? t < 8
            ? "01    /    THE RETRY PROBLEM"
            : "02    /    IDEMPOTENCY"
          : t < 17
            ? "03    /    BURST TEST"
            : t < 26
              ? "04    /    RECONCILIATION"
              : "05    /    HTTPS DELIVERY",
        1462,
        62,
        21,
        mint,
        "right",
        "monospace",
      );
      if (part === 0) {
        const rescue = t >= 8;
        title(
          rescue ? "یک کلید برای هر عملیات" : "یک سفارش، دو بازپرداخت؟",
          rescue ? t - 8 : t,
        );
        txt(
          "ORDER   /   8042                   REFUND   /   $80",
          768,
          272,
          23,
          dim,
          "center",
          "monospace",
        );
        const labels = rescue
          ? ["ایجنت پشتیبانی", "اکشن‌گیت", "سرویس بازپرداخت"]
          : ["ایجنت پشتیبانی", "قطع ارتباط", "سرویس بازپرداخت"];
        const values = rescue
          ? ["ارسال دوباره", "همان شناسه", "یک پرداخت"]
          : ["ارسال درخواست", "پاسخ نرسید", "ثبت موفق"];
        for (const i of [0, 2, 1]) {
          const show = rescue ? t - 8 - 0.6 * i : t - [0.45, 3.8, 1.9][i];
          appear(show, () =>
            card(
              80 + i * 483,
              350,
              labels[i],
              values[i],
              i === 1 && !rescue ? red : i === 0 ? blue : mint,
              (rescue
                ? ["key  /  refund-8042", "بررسی وضعیت قبلی", "نتیجهٔ ذخیره‌شده"]
                : ["POST   /api/refunds", "وضعیت نامشخص", "HTTP 200"])[i],
            ),
          );
        }
        for (let i = 0; i < 2; i++) {
          const x = 486 + i * 483;
          path(
            [
              [x, 476],
              [x + 77, 476],
            ],
            "#425865",
            2,
          );
          let q = rescue ? (t - 8) * 0.72 - i * 0.31 : t * 0.52;
          if (q > 0) dot(x + 77 * (q % 1), 476, 6, rescue ? mint : red);
        }
        if (t > 5 && t < 8)
          appear(t - 5, () =>
            txt(
              "ارسال با کلید تازه، خطر پرداخت دوباره دارد.",
              768,
              693,
              34,
              red,
            ),
          );
        if (t >= 10)
          appear(t - 10, () =>
            txt(
              "اگر نتیجه قابل اثبات نباشد، اجرای دوباره متوقف می‌شود.",
              768,
              693,
              34,
              mint,
            ),
          );
        sub(
          t < 4
            ? "مشتری سفارش را لغو کرده و سرویس، بازپرداخت را ثبت کرده است."
            : t < 8
              ? "ارتباط قبل از رسیدن پاسخ قطع می‌شود. ایجنت باید دوباره تلاش کند؟"
              : t < 12
                ? "اکشن‌گیت درخواست تکراری را به همان عملیات قبلی وصل می‌کند."
                : "اگر مقصد پشتیبانی کند، فقط نتیجهٔ ذخیره‌شده را می‌خوانیم.",
        );
      } else if (t < 17) {
        title("وقتی " + fa(main.requests) + " درخواست با هم می‌رسند", t);
        const time = pct((t - 1) / 12) * main.queue_drained_s;
        const samples = main.samples.filter((s) => s.seconds <= time + 0.001);
        const current = samples.at(-1) ?? {
          stored: 0,
          succeeded: 0,
          queued: 0,
        };
        [
          ["پذیرش", current.stored, blue],
          ["تکمیل", current.succeeded, mint],
          ["در صف", current.queued, gold],
        ].forEach(([name, n, col], i) => {
          const x = 295 + i * 480;
          txt(name, x + 70, 307, 28, dim);
          txt(fa(n), x - 44, 312, 43, col, "center", "Morabba", 750);
        });
        rect(95, 348, 1346, 380, 22, "#0d161e");
        for (let i = 0; i <= 5; i++) {
          const y = 658 - i * 53;
          path(
            [
              [220, y],
              [1384, y],
            ],
            "#283842",
            1,
          );
          txt(String(i * 1000), 185, y + 7, 20, dim, "right", "monospace");
        }
        for (let i = 0; i < main.queue_drained_s * 0.79; i += 5)
          txt(
            i + "s",
            220 + (1164 * i) / main.queue_drained_s,
            700,
            22,
            dim,
            "center",
            "monospace",
          );
        for (const [k, col] of [
          ["stored", blue],
          ["queued", gold],
          ["succeeded", mint],
        ]) {
          let ps = [
            [220, 658],
            ...samples.map((s) => [
              220 + (1164 * s.seconds) / main.queue_drained_s,
              658 - (265 * s[k]) / main.requests,
            ]),
          ];
          path(ps, col, 5);
          dot(...ps.at(-1), 7, col);
        }
        txt(
          "×" +
            (main.queue_drained_s / 12).toFixed(2) +
            "   /   " +
            time.toFixed(2) +
            " s",
          1388,
          700,
          21,
          white,
          "right",
          "monospace",
        );
        sub(
          t < 5
            ? "روی پنج هزار اتصال آماده، همهٔ درخواست‌ها طی " +
                fa(Math.round(main.write_window_ms)) +
                " میلی‌ثانیه ارسال شدند."
            : t < 10
              ? "خط آبی ثبت درخواست‌هاست. فاصله تا خط سبز، کار باقی‌مانده را نشان می‌دهد."
              : t < 13
                ? "زمان آخرین پاسخ پذیرش " +
                  fa(+main.last_response_s.toFixed(1)) +
                  " ثانیه بود. اجرا در پس‌زمینه ادامه داشت."
                : "هر " +
                  fa(main.actions) +
                  " عملیات آزمایشی طی " +
                  fa(+main.queue_drained_s.toFixed(1)) +
                  " ثانیه کامل شد. این نتیجه مربوط به یک موج است.",
        );
      } else if (t < 26) {
        title("پنج هزار درخواست، چند اجرا در مقصد؟", t - 17);
        const names = ["کلیدهای مستقل", "هزار درخواست تکراری", "اعمال سهمیه"];
        [main, dup, limit].forEach((d, i) =>
          appear(t - 17.35 - i * 1.35, () =>
            card(
              80 + i * 483,
              320,
              names[i],
              fa(d.upstream_operations) + " اجرا",
              [mint, blue, gold][i],
              [
                fa(d.receipt_mismatches) + " مغایرت در شناسه‌ها",
                fa(d.requests - d.actions) + " تکرار مهار شد",
                fa(d.http["429"] || 0) + " پاسخ ۴۲۹",
              ][i],
            ),
          ),
        );
        appear(t - 21.4, () =>
          txt(
            "تطبیق شناسهٔ هر رسید با رکورد دیتابیس، مبلغ و تعداد عملیات مقصد",
            768,
            673,
            30,
            dim,
          ),
        );
        sub(
          t < 21
            ? "این‌ها سه آزمایش مستقل با یک شبیه‌ساز محلی هستند."
            : "با تغییر کلیدها و سهمیه، تعداد عملیات مجاز هم تغییر می‌کند.",
        );
      } else {
        title("از آزمایش تا اتصال سرویس خودتان", t - 26);
        appear(t - 26.35, () => {
          rect(166, 284, 1204, 332, 20, "#0b121a");
          [
            ["POST     /v1/execute", mint],
            ['{  "method": "POST", "idempotency_key": "shipment-8042",', white],
            ['   "target_url": "https://receiver.example/events",', white],
            [
              '   "body": { "order_id": "ORD-8042", "event": "shipment.ready" }  }',
              white,
            ],
            ["→   REQUIRE_APPROVAL     →    APPROVED     →    HTTP 202", gold],
          ].forEach(([s, col], i) =>
            appear(t - 26.4 - i * 0.64, () =>
              txt(s, 220, 341 + 54 * i, 25, col, "left", "monospace"),
            ),
          );
        });
        txt(
          "github.com/parsa-saadati/ActionGate",
          768,
          702,
          28,
          mint,
          "center",
          "monospace",
        );
        sub(
          t < 30
            ? "برای نمونه، رویداد آماده‌شدن سفارش را به وب‌هوک انتخابی تیم بفرستید."
            : "در تست محلی، گیرندهٔ امن پس از تأیید اپراتور فقط یک پیام دریافت کرد.",
        );
      }
      return c.toDataURL("image/png").split(",")[1];
    };
  },
  {
    data,
    v: read("node_modules/vazir-font/dist/Vazir-Variable.woff2"),
    m: read(
      existsSync("public/fonts/MorabbaVF.woff2")
        ? "public/fonts/MorabbaVF.woff2"
        : "node_modules/vazir-font/dist/Vazir-Variable.woff2",
    ),
  },
);
for (const [part, length] of [
  [0, 16],
  [1, 34],
]) {
  const ff = spawn(
    "ffmpeg",
    [
      "-v",
      "error",
      "-y",
      "-f",
      "image2pipe",
      "-framerate",
      "12",
      "-i",
      "-",
      "-pix_fmt",
      "yuv420p",
      "-c:v",
      "libx264",
      "-preset",
      "fast",
      "-crf",
      "17",
      "-r",
      "25",
      "plate" + part + ".mp4",
    ],
    { cwd: wd, stdio: ["pipe", "ignore", "inherit"] },
  );
  for (let i = 0; i < length * 12; i++) {
    const buf = Buffer.from(
      await page.evaluate(([p, t]) => window.draw(p, t), [part, i / 12]),
      "base64",
    );
    if (!ff.stdin.write(buf)) await once(ff.stdin, "drain");
  }
  ff.stdin.end();
  if ((await once(ff, "exit"))[0])
    throw Error("Motion graphics encoding failed");
}
await b.close();
execFileSync(process.execPath, ["mix.mjs"], { stdio: "inherit" });
