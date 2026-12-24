# Guided participant setup

A project owner can invite someone to register their own computer through a small kit. The participant downloads it from the owner's workspace, signs in, reads the facts and agrees once. Registration is a record. It never runs or accepts a task. Work is a separate offer with its own approval.

[guide/GUIDE.md](../guide/GUIDE.md) is the participant's own guide and is included in every kit. This page is for the owner who builds and serves the kits.

## What the kits support

| | |
| --- | --- |
| Computers | Apple silicon Mac, 64-bit x64 Windows PC |
| Python | Standard 64-bit CPython 3.11 to 3.15 |
| Participant installs | Python, `cloudflared` and Codex, signed in with their own account |
| Workspace | Your own HTTPS address behind Cloudflare Access, with the owner service at `/owner/v1/contributor` |

The kits contain no key, invitation, account or project name. The workspace address is their only owner setting.

## Build the kits

Building is offline and needs three explicit inputs. None has a default.

**1. A site file**, kept outside the repository. Copy [guide/site.example.json](../guide/site.example.json) and put in your own host:

```json
{"site": "https://YOUR-HOST/owner/v1/contributor"}
```

The builder refuses any other path and reserved example names.

**2. A wheelhouse** with exactly the wheels pinned by hash in [guide/requirements.txt](../guide/requirements.txt). Do not commit it. This is the only step that uses the network. Run it from the repository root with Python 3.11 or later.

macOS or Linux:

```sh
for system in macosx_11_0_arm64 win_amd64; do
  for version in 3.11 3.12 3.13 3.14 3.15; do
    python3 -m pip download --no-deps --only-binary=:all: --require-hashes -r guide/requirements.txt \
      --implementation cp --python-version $version --platform $system -d ../wheelhouse || exit 1
  done
done
```

Windows PowerShell:

```powershell
foreach ($system in 'macosx_11_0_arm64', 'win_amd64') {
  foreach ($version in '3.11', '3.12', '3.13', '3.14', '3.15') {
    py -3 -m pip download --no-deps --only-binary=:all: --require-hashes -r guide/requirements.txt `
      --implementation cp --python-version $version --platform $system -d ../wheelhouse
    if ($LASTEXITCODE) { throw 'Download failed' }
  }
}
```

The builder matches wheels by hash. It stops if one is missing and ignores files that are not listed.

**3. The source tree** you want to ship, at a revision you reviewed.

Then build:

```text
python guide/build.py --site ../site.json --wheelhouse ../wheelhouse --out ../kits
```

The output folder holds `swarmarium-macos.zip`, `swarmarium-windows.zip`, `web.zip` and `manifest.json` with sizes and SHA-256 digests. `web.zip` is the owner web app with these exact kit digests in it. Serve the web files and kits from the same build. A page from another build refuses the kits.

Release 0.4.0 has kit version 8. Stop offering version 7 when you serve it.

## Verify before you serve them

```text
python checks/verify-kit.py ../kits --rebuild ../site.json ../wheelhouse
```

This inspects both archives and checks every pinned file. It confirms that a changed file stops the kit. It also installs the kit for the system you run it on, offline and in a temporary folder, and confirms that the other system's kit is refused. `--rebuild` builds twice more, from copies with LF and with CRLF line endings, and compares every byte.

Run it on an Apple silicon Mac and on a Windows PC. One system cannot prove the other's installation.

With the `owner` and `peer` extras installed, exercise the registration and work offer with a fake Codex and a disposable authority:

```text
python checks/managed.py ../kits windows pause
python checks/managed.py ../kits windows withdraw
python checks/managed.py ../kits windows withdraw project
```

Use `macos` for the Mac kit. The check covers declining, registering once, recovery after a restart at every step, a declined offer, two synthetic project jobs under one consent, pause, withdrawal and reset. It makes no outside connection and proves nothing about a real sign-in, account, model or second computer. On Windows it uses a stand-in for a file lock of the owner service, which does not support Windows.

For a test build without a real workspace, pass `guide/site.example.json` with `--synthetic`. Never hand out such a kit.

## What the participant decides

1. **Setup** verifies the kit, installs into a private folder and opens the normal browser sign-in.
2. It shows this computer, the project, what is allowed, the usage choices, what is shared and the end date. Before the participant agrees, nothing about them or the computer is sent.
3. The participant agrees with `included-only` or `existing-credits`. When an agent runs setup, `--agree` works only for facts that were already shown on that computer. If they changed, setup shows them again and registers nothing.
4. Codex is checked without running a task. The computer is then registered and available.

A work offer needs another decision in a terminal window. A setup test takes `ALLOW ONE`. Project work takes `ALLOW PROJECT` and a separate project environment that the participant has already prepared. Enter declines.

`pause` and `withdraw` take effect on the participant's computer first. If the workspace cannot be reached, `status` reports the stop later. Withdrawal is final. A task that may have started is never sent again. Old records are kept.

## Limits

- Building or serving a kit gives nobody access. Invite people through your own sign-in policy and project assignment.
- Registration does not prove that a computer can do a particular task, and it does not authorize spending, launches or publication.
- The kits are not code signed. macOS or Windows may ask before opening a launcher. The participant should compare the SHA-256 digest with the signed-in workspace page.
- The kit for a release must match the owner service of that release. Rebuild, verify and serve them together. An older kit is told to update.

## Repair a damaged installation

**Do not repair version 8 with an old version 7 kit.** An older kit steps aside only while the newer installation is intact. If the installed version 8
is damaged and someone opens Start from an extracted version 7 kit, that kit can install version 7 and make it the one in use.

1. Close every Swarmarium window on that computer.
2. Get the latest kit from the signed-in workspace page and compare its SHA-256 digest.
3. Extract it to a new folder and run Start with `setup`. It rebuilds the program files and becomes the version in use, also after such a downgrade.
4. Run Start with `status`, then delete the extracted version 7 folder.

Keep the private installation folder. The registration, keys and records in it are not part of the program files and stay as they are. Do not delete
it, restore an older copy over it or register the computer again.
