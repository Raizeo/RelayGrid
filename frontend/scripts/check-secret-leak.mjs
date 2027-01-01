import { readdirSync, readFileSync, statSync } from "node:fs";
import path from "node:path";

const secret = process.env.RELAYGRID_API_KEY?.trim() ?? "";
if (!secret) {
  console.error("ERROR: RELAYGRID_API_KEY must be set to a unique fake canary value when running check-secret-leak.");
  process.exit(1);
}

const staticDir = path.resolve(process.cwd(), ".next", "static");

function walk(dir) {
  const results = [];
  for (const entry of readdirSync(dir)) {
    const full = path.join(dir, entry);
    const info = statSync(full);
    if (info.isDirectory()) {
      results.push(...walk(full));
    } else if (info.isFile()) {
      results.push(full);
    }
  }
  return results;
}

let files;
try {
  files = walk(staticDir);
} catch {
  console.error(`ERROR: Could not read ${staticDir}. Run next build before checking for leaks.`);
  process.exit(1);
}

const leaked = [];
for (const file of files) {
  const content = readFileSync(file, "utf8");
  if (content.includes(secret)) {
    leaked.push(path.relative(process.cwd(), file));
  }
}

if (leaked.length > 0) {
  console.error("ERROR: RELAYGRID_API_KEY canary leaked into client static assets:");
  for (const file of leaked) {
    console.error(`  - ${file}`);
  }
  process.exit(1);
}

console.log(`OK: Scanned ${files.length} files in .next/static — no secret leak found.`);
