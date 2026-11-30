// Prints the version a release of HEAD (local branch main) would publish, or nothing.
// Dry run against this clone, not GitHub: no token or push access needed.
// A case or PCB feat alone does not release an identical binary; it waits for a firmware change.
import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import semanticRelease from "semantic-release";

const RELEASE_INPUTS = ["Firmware", "tools/build_release_assets.sh"];

const cwd = process.cwd();
const config = JSON.parse(readFileSync(".releaserc.json", "utf8"));
const analyzer = config.plugins.filter(
  (plugin) => (Array.isArray(plugin) ? plugin[0] : plugin) === "@semantic-release/commit-analyzer",
);

// Without CI variables env-ci reads the branch from git, not from the
// pull_request event.
const env = { ...process.env };
for (const key of ["CI", "GITHUB_ACTIONS", "GITHUB_REF", "GITHUB_EVENT_NAME", "GITHUB_EVENT_PATH"]) {
  delete env[key];
}

const result = await semanticRelease(
  {
    ...config,
    dryRun: true,
    ci: false,
    repositoryUrl: pathToFileURL(cwd).href,
    plugins: analyzer,
  },
  { cwd, env, stdout: process.stderr, stderr: process.stderr },
);

if (!result) {
  process.exit(0);
}

const version = result.nextRelease.version;
const lastTag = result.lastRelease.gitTag;
if (lastTag) {
  const changed = execFileSync("git", ["diff", "--name-only", lastTag, "HEAD", "--", ...RELEASE_INPUTS], {
    encoding: "utf8",
  }).trim();
  if (!changed) {
    console.error(`Commits since ${lastTag} would release v${version}, but no firmware change; no release.`);
    process.exit(0);
  }
}

console.log(version);
