// semantic-release plugin: refuse to tag unless the release is the build release.yml verified.
export function verifyRelease(_config, { nextRelease, options }) {
  const version = process.env.EXPECTED_VERSION;
  const sha = process.env.EXPECTED_SHA;
  if (!version || !sha) {
    if (options.dryRun) return;
    throw new Error("EXPECTED_VERSION and EXPECTED_SHA must be set to publish");
  }
  if (nextRelease.version !== version || nextRelease.gitHead !== sha) {
    throw new Error(
      `Release ${nextRelease.version} at ${nextRelease.gitHead} is not the verified build ${version} at ${sha}`,
    );
  }
}
