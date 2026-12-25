import { defineConfig } from "vite";
import { existsSync } from "node:fs";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
export default defineConfig({
  plugins: [
    react(),
    tailwindcss(),
    {
      name: "optional-morabba",
      transformIndexHtml(html) {
        const source = existsSync("public/fonts/MorabbaVF.woff2")
          ? ',url("/fonts/MorabbaVF.woff2") format("woff2")'
          : "";
        return html.replace(
          "</head>",
          `<style>@font-face{font-family:Morabba;font-weight:100 900;font-display:swap;src:local("Morabba")${source}}</style></head>`,
        );
      },
    },
  ],
  server: {
    proxy: {
      "/v1": {
        target: "http://127.0.0.1:18080",
        configure(proxy) {
          proxy.on("proxyReq", (out, req) => {
            if (
              ["http://127.0.0.1:5183", "http://127.0.0.1:5184"].includes(
                req.headers.origin ?? "",
              )
            ) {
              out.setHeader("Origin", "http://127.0.0.1:18080");
            }
          });
        },
      },
    },
  },
});
