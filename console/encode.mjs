import { execFileSync } from "node:child_process";
import { readFileSync, writeFileSync } from "node:fs";
import { resolve } from "node:path";
const cwd = resolve("../.recording");
const captions = JSON.parse(readFileSync(cwd + "/cues.json", "utf8"));
const fmt = (t) => new Date(t * 1000).toISOString().slice(12, 22);
const lines = captions.map(
  ([t, s], i) =>
    "Dialogue: 0," +
    fmt(t) +
    "," +
    fmt(captions[i + 1]?.[0] ?? t + 6) +
    ",Default,,0,0,0,,‏" +
    s,
);
writeFileSync(
  cwd + "/captions.ass",
  `[Script Info]
ScriptType: v4.00+
PlayResX: 1536
PlayResY: 864
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Vazir,39,&H00F3FAFA,&H00FFFFFF,&H00101214,&H00000000,-1,0,0,0,100,100,0,0,1,0,0,2,20,20,13,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
` + lines.join("\n"),
);
execFileSync(
  "ffmpeg",
  [
    "-hide_banner",
    "-loglevel",
    "error",
    "-y",
    "-i",
    "capture.webm",
    "-vf",
    "pad=1536:864:0:0:color=0x101b22,drawbox=x=0:y=784:w=iw:h=2:color=0x4fd4b4:t=fill,ass=captions.ass",
    "-c:v",
    "libx264",
    "-preset",
    "fast",
    "-crf",
    "16",
    "-pix_fmt",
    "yuv420p",
    "-movflags",
    "+faststart",
    "-an",
    "../deliverables/ActionGate-v1-demo.mp4",
  ],
  { cwd, stdio: "inherit" },
);
