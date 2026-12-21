import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // Bundle only what `next start` needs into .next/standalone -> small Docker image.
  output: "standalone",
  turbopack: {
    rules: {
      "*.css": {
        loaders: ["@tailwindcss/turbopack"],
        as: "*.css",
      },
    },
  },
};

export default nextConfig;
