import { createHash } from "node:crypto";
import { readdirSync, readFileSync, statSync, writeFileSync } from "node:fs";
import { join, relative } from "node:path";
import { fileURLToPath } from "node:url";

const root = join(fileURLToPath(new URL("..", import.meta.url)), "dist");

function listFiles(current = root) {
  return readdirSync(current, { withFileTypes: true }).flatMap((entry) => {
    const path = join(current, entry.name);
    if (entry.isDirectory()) {
      return listFiles(path);
    }
    if (!entry.isFile() || entry.name === "version.json") {
      return [];
    }
    return [path];
  });
}

const files = listFiles().sort((left, right) =>
  relative(root, left).localeCompare(relative(root, right)),
);
const hash = createHash("sha256");
for (const file of files) {
  hash.update(relative(root, file).replace(/\\/g, "/"));
  hash.update("\0");
  hash.update(readFileSync(file));
  hash.update("\0");
}

const manifest = {
  schema_version: "rag-frontend-version-v1",
  git_sha: process.env.VITE_BUILD_GIT_SHA ?? "unknown",
  build_time: process.env.VITE_BUILD_TIME ?? new Date().toISOString(),
  bundle_sha256: hash.digest("hex"),
  file_count: files.length,
  total_bytes: files.reduce((total, file) => total + statSync(file).size, 0),
};

writeFileSync(join(root, "version.json"), `${JSON.stringify(manifest, null, 2)}\n`);
