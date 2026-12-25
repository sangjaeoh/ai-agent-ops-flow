import fs from "node:fs";
import path from "node:path";
import type { NextConfig } from "next";

function readAppVersionFromOpenApi(): string {
  const openApiPath = path.join(process.cwd(), "openapi.json");
  try {
    const parsed = JSON.parse(fs.readFileSync(openApiPath, "utf8")) as {
      info?: { version?: unknown };
    };
    const version = typeof parsed.info?.version === "string" ? parsed.info.version.trim() : "";
    if (version) {
      return version.startsWith("v") ? version : `v${version}`;
    }
  } catch {
    // Fallback if openapi.json is temporarily absent during bootstrap
  }
  return "v0.1.0";
}

const STATIC_SECURITY_HEADERS = [
  { key: "X-Content-Type-Options", value: "nosniff" },
  { key: "X-Frame-Options", value: "DENY" },
  { key: "Referrer-Policy", value: "no-referrer" },
  { key: "Permissions-Policy", value: "camera=(), geolocation=(), microphone=()" },
  { key: "Cross-Origin-Opener-Policy", value: "same-origin-allow-popups" },
  { key: "Cross-Origin-Resource-Policy", value: "same-origin" },
];

const nextConfig: NextConfig = {
  output: "standalone",
  compress: false,
  poweredByHeader: false,
  images: {
    unoptimized: true,
  },
  env: {
    NEXT_PUBLIC_APP_VERSION: readAppVersionFromOpenApi(),
  },
  async headers() {
    return [
      {
        // Apply global static security headers to all routes (including /docs* and 404 HTML)
        source: "/:path*",
        headers: STATIC_SECURITY_HEADERS,
      },
    ];
  },
};

export default nextConfig;
