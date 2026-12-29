# Publishing Decky with an agent release

A stable Linux release tagged `agent-vX.Y.Z` starts the process. Only signed
release assets are inputs. A source commit, Windows release, prerelease or
incomplete asset upload cannot by itself advance the public Decky version.

1. The local worker polls GitHub. When a newer agent is ready it verifies the
   signed checksums, version and nine bundled files, then sends the
   `agent-updated` repository event. The daily sync and manual workflow
   dispatch also check for changes. Leave **force** off for an ordinary retry.
2. Actions repeats the checks, runs the plugin tests and builds the next patch
   as a draft. The previous public download stays available.
3. The local worker checks the draft's commit, completed build, tag, archive
   paths, modes and contents. It compares every item with the previous signed
   plugin. The only permitted changes are one patch bump and the nine files
   from a newer, signed agent. The worker never runs downloaded plugin code.
4. It signs the archive checksum, uploads the detached signature, verifies
   the draft downloads, publishes and checks the public download. A retry
   after a successful upload verifies the existing signature. It never replaces
   a signature. The release check also runs after publication and daily.

## Local worker

Use a separate service identity with no interactive login. Install **reviewed,
pinned copies** of `scripts/decky_signer.py` and `scripts/release_assets.py`
in a directory the service cannot modify. Keep the scripts independent of
automatic Git updates. Use Python 3.9 or newer, GitHub CLI and OpenSSL 3 or
newer on a trusted PATH. Use a private writable state directory and a separate
read-only credentials directory. Keep both outside the checkout.

- `github` contains a fine-grained token for this repository only. It needs
  Contents read/write for release assets and repository dispatch, and Actions
  read for verifying the build. Renew the token before it expires.
- `release.key` is the existing Ed25519 release key matching the public key
  pinned by the plugin. Restrict it to the service and its administrator.
  Never put the signing key in Actions, a repository or a workflow runner.

For a read-only audit use the worker without `--apply`. For unattended operation
use a system scheduler to run this command every five minutes, also at boot.
Set the paths in the service configuration.

```sh
python3 -I -B "$WORKER/decky_signer.py" --credentials "$CREDENTIALS" --state "$STATE" --apply
```

Check `status.json` in the state directory and the service's error log. A
healthy current result is cached against release asset IDs and digests, with
a full recheck daily. The worker rate-limits repeat build requests, checks
again on the next poll and resumes interrupted signature uploads when the
asset is complete. If successive agents ship while the signer is unavailable,
it can finish an existing verified draft and catch up to the latest release.

## When a draft needs review

Changes to the plugin itself, bundled metadata, or build output require manual
review and signing. This includes forced builds with an unchanged agent.
Inspect the exact draft and independently reproduce its contents before
signing. Keep the draft private until the uploaded signature and archive have
been verified with the pinned key. A partial asset, conflicting tag, extra
draft, unexpected commit or failed build blocks publication. Inspect it before
retrying. Do not bypass the guard by forcing another version. A newly approved
signed plugin becomes the baseline for subsequent automatic agent updates.

Use the two offline tests below when changing this process. They require no
GitHub credentials or release key.

```sh
python3 scripts/test-release-assets.py
python3 scripts/test-decky-signer.py
```
