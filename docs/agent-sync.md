# Publishing Decky with an agent release

A stable Linux release tagged `agent-vX.Y.Z` starts the process. Only signed
release assets are inputs. A source commit, Windows release, prerelease or
incomplete asset upload cannot by itself advance the public Decky version.

1. The local worker polls GitHub. When a newer agent is ready it verifies the
   signed checksums, version, nine core files, the controller helper for agent
   2.9.154 or later and any Portal setup files, then sends the
   `agent-updated` repository event. The daily sync and manual workflow
   dispatch also check for changes. Leave **force** off for an ordinary retry.
2. Actions repeats the checks, runs the plugin tests and builds the next patch
   as a draft. The previous public download stays available.
3. The local worker checks the draft's commit, completed build, tag, archive
   paths, modes and contents. It compares every item with the previous signed
   plugin. The only permitted changes are one patch bump and the exact inputs
   from a newer, signed agent. The worker never runs downloaded plugin code.
4. It signs the archive checksum, uploads the detached signature, verifies
   the draft downloads, publishes and checks the public download. A retry
   after a successful upload verifies the existing signature. It never replaces
   a signature. The release check also runs after publication and daily.

## Controller management

Before publishing agent 2.9.154, merge the Decky installer update while
2.9.153 is still current. Manually review, reproduce, sign and publish that
plugin-only draft. Install reviewed copies of both pinned worker scripts
below. The next sync can then add the signed `controller_menu.py` file
automatically. Verify it in the published archive against the Linux manifest.

The helper uses the same signed Linux manifest and detached signature as
Portal setup. Keep their existing `portal-SHA256SUMS` names. No Portal
runtime or activation is required. A missing or damaged installed helper is
repaired on reload even when the daemon already has the right version.
Agent releases through 2.9.153 continue to work without the helper.

## Optional Portal setup

Releases without Portal remain valid for an older baseline. If a release
advertises any Portal setup asset, require all four in its signed checksums
and GitHub assets. The files are `portal_addon.py`, `portal_display.py`,
`portal_shortcut.py` and `portal-release.json`. Keep the original Linux
manifest and detached signature in the plugin as `portal-SHA256SUMS` and
`portal-SHA256SUMS.sig`. The catalog pins the runtime archive and its signing
key. The runtime lives outside the plugin and downloads only after approval.

The first release containing plugin code changes needs manual review and
signing. Update both pinned worker scripts after reviewing them. The signer
can accept the complete optional set on subsequent agent upgrades, including
its first appearance with a new agent version. Never silently drop an
existing set. Both embedded Linux public keys are accepted. The catalog
must match the key that actually signed the manifest.

The installer checks the agent and helpers against that manifest. The
unprivileged worker in `defaults/agent_refresh.py` checks for active sessions,
stages replacements together and publishes the catalog last. It keeps
private per-device registrations intact. A changed agent or repaired
companion set triggers one service restart. A normal plugin reload with
identical files leaves the running service alone.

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

Use the offline tests below when changing this process. They require no
GitHub credentials or release key.

```sh
python3 scripts/test-release-assets.py
python3 scripts/test-decky-signer.py
python3 scripts/test-portal-refresh.py
```
