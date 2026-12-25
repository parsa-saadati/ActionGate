import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
const cwd = resolve("../.recording");
const file = "../deliverables/ActionGate-v1-demo.mp4";
const length = Number(
  execFileSync(
    "ffprobe",
    ["-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", file],
    { cwd, encoding: "utf8" },
  ),
);
const cuts = JSON.parse(readFileSync(cwd + "/cues.json", "utf8"));
const tail = 16 + length;
const cues = [
  [0, 0],
  [0.54, 1],
  [1.97, 3],
  [3.86, 2],
  [5.3, 1],
  [7.92, 0],
  [8.65, 1],
  [9.33, 3],
  [15.74, 0],
  [17.45, 1],
  [20.58, 1],
  [25.92, 1],
  [27.37, 1],
  [27.61, 1],
  [27.85, 1],
  [29.27, 1],
  ...[3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14].map((i) => [
    16 + cuts[i][0] + (i === 4 ? 1 : 0),
    [0, 1, 1, 1, 3, 1, 1, 3, 1, 2, 1, 1, 3, 1, 1][i],
  ]),
  [tail - 0.16, 0],
  [tail + 1, 4],
  [tail + 4.4, 1],
  [tail + 7, 1],
  [tail + 11.7, 4],
  [tail + 13.2, 3],
  [tail + 16.9, 0],
  [tail + 17.6, 1],
  [tail + 18.96, 1],
  [tail + 20.27, 1],
  [tail + 21.4, 3],
  [tail + 25.8, 0],
  [tail + 26.5, 1],
  [tail + 27.1, 1],
  [tail + 27.8, 1],
  [tail + 28.6, 3],
  [tail + 32.2, 0],
];
const names = cues.map((_, i) => "[fx" + i + "]");
const filters = [
  "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]",
  "[3:a]asplit=" + names.length + names.join(""),
  ...cues.map(([time, k], i) => {
    let start = [0, 2.1, 4.1, 6.1, 8.0][k];
    return (
      names[i] +
      "atrim=start=" +
      start +
      ":end=" +
      (start + [1.7, 0.74, 0.72, 1.34, 1.95][k]) +
      ",asetpts=PTS-STARTPTS,volume=" +
      [1, 0.49, 0.59, 0.65, 1.4][k] +
      ",adelay=" +
      Math.round(time * 1000) +
      ":all=1[a" +
      i +
      "]"
    );
  }),
  cues.map((_, i) => "[a" + i + "]").join("") +
    "amix=inputs=" +
    cues.length +
    ":normalize=0,volume=10dB,alimiter=limit=0.76:level=0,apad[a]",
];
execFileSync(
  "ffmpeg",
  [
    "-loglevel",
    "error",
    "-y",
    "-i",
    "plate0.mp4",
    "-i",
    file,
    "-i",
    "plate1.mp4",
    "-i",
    process.env.AG_FX,
    "-filter_complex",
    filters.join(";"),
    "-map",
    "[v]",
    "-map",
    "[a]",
    "-c:v",
    "libx264",
    "-crf",
    "20",
    "-preset",
    "fast",
    "-pix_fmt",
    "yuv420p",
    "-c:a",
    "aac",
    "-b:a",
    "112k",
    "-shortest",
    "-movflags",
    "+faststart",
    "../deliverables/ActionGate.mp4",
  ],
  { cwd, stdio: "inherit" },
);
