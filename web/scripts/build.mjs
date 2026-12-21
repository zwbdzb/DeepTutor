#!/usr/bin/env node

import { spawnSync } from "node:child_process";
import {
  copyFileSync,
  cpSync,
  existsSync,
  mkdirSync,
  readFileSync,
  readdirSync,
  rmSync,
  statSync,
  writeFileSync,
} from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import { configureTypeIncludes } from "./next-type-includes.mjs";
import { copyPdfjsAssets } from "./copy-pdfjs-assets.mjs";
import { copyPptxAssets } from "./copy-pptx-assets.mjs";

const webRoot = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "..",
);
const nextBin = path.join(
  webRoot,
  "node_modules",
  "next",
  "dist",
  "bin",
  "next",
);

// Next 16 rewrites these checked-in generated inputs when it type-checks. The
// launcher used to repair them only after `npm run build` returned; moving the
// restore here also protects direct `npm run build` invocations.
const generatedPaths = [
  path.join(webRoot, "next-env.d.ts"),
  path.join(webRoot, "tsconfig.json"),
];

function snapshot(path) {
  return readFileSync(path, "utf8");
}

function restore(path, contents) {
  writeFileSync(path, contents, "utf8");
}

function restoreAll(snapshots) {
  for (const [path, contents] of snapshots) restore(path, contents);
}

function prepareBuildTsconfig(snapshots, distDir) {
  const tsconfigPath = path.join(webRoot, "tsconfig.json");
  const tsconfig = snapshots.find(([filePath]) => filePath === tsconfigPath);
  if (!tsconfig) return null;
  const buildTsconfigPath = path.join(
    webRoot,
    `tsconfig.deeptutor-build-${process.pid}.json`,
  );
  restore(buildTsconfigPath, configureTypeIncludes(tsconfig[1], distDir));
  return buildTsconfigPath;
}

export function mergeMissingTree(source, target) {
  // 把 source 里有、target 里没有的文件/目录补进 target（已存在的不覆盖）。
  if (!existsSync(source)) return;
  if (statSync(source).isDirectory()) {
    if (!existsSync(target)) {
      cpSync(source, target, { recursive: true });
      return;
    }
    for (const entry of readdirSync(source)) {
      mergeMissingTree(path.join(source, entry), path.join(target, entry));
    }
    return;
  }
  if (!existsSync(target)) {
    mkdirSync(path.dirname(target), { recursive: true });
    copyFileSync(source, target);
  }
}

export function collectMissingFiles(source, target, missing = []) {
  if (!existsSync(source)) return missing;
  if (statSync(source).isDirectory()) {
    if (!existsSync(target)) {
      missing.push(target);
      return missing;
    }
    for (const entry of readdirSync(source)) {
      collectMissingFiles(
        path.join(source, entry),
        path.join(target, entry),
        missing,
      );
    }
    return missing;
  }
  if (!existsSync(target)) missing.push(target);
  return missing;
}

export function packageStandaloneAssets(sourceRoot, distDir) {
  const distRoot = path.resolve(sourceRoot, distDir);
  const standaloneRoot = path.join(distRoot, "standalone");
  const server = path.join(standaloneRoot, "server.js");
  const staticAssets = path.join(distRoot, "static");
  if (!existsSync(server) || !existsSync(staticAssets)) {
    throw new Error(
      `Next build did not produce a complete standalone bundle in ${distRoot}`,
    );
  }

  // Next omits these runtime assets from standalone output (#1424). Keep the
  // active dist directory name so server.js can resolve its own client chunks.
  const standaloneStatic = path.join(standaloneRoot, distDir, "static");
  rmSync(standaloneStatic, { recursive: true, force: true });
  cpSync(staticAssets, standaloneStatic, { recursive: true });

  const publicAssets = path.join(sourceRoot, "public");
  if (existsSync(publicAssets)) {
    const standalonePublic = path.join(standaloneRoot, "public");
    rmSync(standalonePublic, { recursive: true, force: true });
    cpSync(publicAssets, standalonePublic, { recursive: true });
  }

  // Next 16.4 的 standalone 追踪会整片漏掉 next/dist/compiled 下的子包
  // （运行时经 require-hook 动态解析，静态追踪看不到；实测漏 30 个，缺
  // send 时 server.js 退出码 5、缺 semver 时退出码 1）。在仍有
  // node_modules 的构建阶段把缺的条目补齐，并断言补完仍不完整就直接失败。
  const nextCompiledSource = path.join(
    sourceRoot,
    "node_modules",
    "next",
    "dist",
    "compiled",
  );
  const nextCompiledStandalone = path.join(
    standaloneRoot,
    "node_modules",
    "next",
    "dist",
    "compiled",
  );
  if (existsSync(nextCompiledSource)) {
    mergeMissingTree(nextCompiledSource, nextCompiledStandalone);
    const missing = collectMissingFiles(
      nextCompiledSource,
      nextCompiledStandalone,
    );
    if (missing.length > 0) {
      throw new Error(
        `standalone bundle still misses ${missing.length} next/dist/compiled ` +
          `files after backfill, e.g. ${missing.slice(0, 5).join(", ")}`,
      );
    }
  }
}

const snapshots = generatedPaths
  .filter((path) => process.env.DEEPTUTOR_BUILD_SKIP_MISSING !== "1")
  .map((path) => [path, snapshot(path)]);

const isEntry =
  import.meta.url === pathToFileURL(process.argv[1] ?? "").href;

export { restoreAll };

if (isEntry) {
  const distDir = process.env.DEEPTUTOR_NEXT_DIST_DIR || ".next";
  const buildTsconfigPath = prepareBuildTsconfig(snapshots, distDir);
  const isVercel = process.env.VERCEL === "1";
  let result;
  try {
    copyPdfjsAssets();
    copyPptxAssets();
    // On Vercel (process.env.VERCEL === "1") do NOT force --webpack: the
    // post-build validator expects Turbopack's output layout and fails with
    // ENOENT routes-manifest-deterministic.json otherwise (see issue #1428).
    // Local and Docker builds use the Webpack standalone runtime; Vercel
    // packages its own deployment output.
    const args = isVercel
      ? [nextBin, "build", ...process.argv.slice(2)]
      : [nextBin, "build", "--webpack", ...process.argv.slice(2)];
    result = spawnSync(
      process.execPath,
      args,
      {
        cwd: webRoot,
        stdio: "inherit",
        env: {
          ...process.env,
          ...(buildTsconfigPath
            ? { DEEPTUTOR_NEXT_TSCONFIG: path.basename(buildTsconfigPath) }
            : {}),
        },
      },
    );
  } finally {
    if (buildTsconfigPath) rmSync(buildTsconfigPath, { force: true });
    restoreAll(snapshots);
  }
  if (result.error) {
    console.error(result.error);
    process.exit(1);
  }
  const status = result.status ?? 1;
  if (status === 0 && !isVercel) packageStandaloneAssets(webRoot, distDir);
  process.exit(status);
}
