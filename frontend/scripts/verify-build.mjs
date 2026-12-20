import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const root = fileURLToPath(new URL("../dist/", import.meta.url));
const assets = readdirSync(join(root, "assets")).filter(name => name.endsWith(".js"));
const code = assets.map(name => readFileSync(join(root, "assets", name), "utf8")).join("\n");
assert.ok(code.includes("公开知识空间") && code.includes("客户注册") && code.includes("智能体接入"), "Build must contain the current workspace.");
assert.ok(!code.includes("TestIdentitySwitcher") && !code.includes("X-Dev-Subject"), "Production assets must not carry developer identity controls.");
assert.ok(!code.includes("/api/v1/research/tasks") && !code.includes("bge-m3-parent-384"), "Retired application assets were bundled.");
const version = JSON.parse(readFileSync(join(root, "version.json"), "utf8"));
assert.ok(version.bundle_sha256 && version.file_count > 0);
console.log("Current workspace bundle and production identity boundary verified.");
