import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  /* config options here */
  cacheComponents: true,
  partialPrefetching: true,
  experimental: {
    // Use the TypeScript API directly; the CLI spawns a child process that is
    // restricted in some build containers.
    useTypeScriptCli: false,
  },
};

export default nextConfig;
