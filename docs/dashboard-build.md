# Build the private owner dashboard

This page is for a project owner who runs the private dashboard in `owner/` and offers participant kits from it.
[operator.md](operator.md) explains the commands and settings. [guided-setup.md](guided-setup.md) explains the kits.

The build turns this source and one finished kit build into a single new folder. It is offline and inactive: it installs nothing,
starts nothing and contacts nobody. It contains no policy, credential, account or state.

## Prerequisites

| For | You need |
| --- | --- |
| Building | Python 3.11 or later, your site file and the pinned wheelhouse from [guided-setup.md](guided-setup.md) |
| The offline check | The owner extra: `python -m pip install -e ".[owner]"`. Node.js 22 or later also lets the page check the replies |
| The database module | Node.js, npm and the SpacetimeDB 2.17.0 CLI, as in [spacetime/README.md](../spacetime/README.md) |
| Serving | macOS or Linux, an unprivileged account and your own hostname behind Cloudflare Access. Records stay in local files, or in a local SpacetimeDB if you choose the database option |

Windows can build and check. The owner service refuses to run there.

## Build

Run these from the repository root. `site.json` here is your **kit** site file, `{"site": "https://YOUR-HOST/owner/v1/contributor"}`.

```
python guide/build.py --site ../site.json --wheelhouse ../wheelhouse --out ../kits
python checks/assemble.py --site ../site.json --kits ../kits --out ../owner-build
```

`--out` must be a new folder. Nothing is written until every check passes:

- Both kits are exactly what this source builds for this site, with only the wheels listed in `guide/requirements.txt`.
- `manifest.json` has the digest and size of both kits.
- `web.zip` is the current dashboard and pins both kits. A page from an earlier build is refused. So is `owner/public/`,
  which has empty pins on purpose.
- The database module has the `dashboard` procedure.

The same source, wheels and site give the same bytes on every system.

| Output | Content |
| --- | --- |
| `origin.pyz` | The owner service with its operator views, registration, final pages and the matching `swarmarium` runtime |
| `dist/` | Both kits, `web.zip` and `manifest.json` |
| `owned/`, `operator/`, `guide/`, `swarmarium/` | The owner's own tools from the same source |
| `spacetime/module/` | Source of the database module. It is not compiled here |
| `build.json` | The site and the SHA-256 of every file |

Check a folder again at any time, for example after copying it:

```
python checks/assemble.py --verify ../owner-build
```

This finds damage and mixed builds. It is not a signature, so keep the digest of `build.json` elsewhere if others can change the folder.

## Test

```
python checks/verify_origin.py --wheelhouse ../wheelhouse
python checks/verify_origin.py --assembled ../owner-build
```

The first command builds twice for a reserved example address, compares the results and tries stale and changed inputs.
Both commands then run the service code from `origin.pyz` with invented people, private loopback and a temporary folder.
They check the pages, both downloads, registration, pause, withdrawal and loss of access.

Sign-in and the database are scripted in this check. It does not test Cloudflare Access, a token signature, a real SpacetimeDB
or a participant's computer. `--without-jwt` runs without PyJWT and also skips the start of `origin.pyz`. A line that starts with
`NOT TESTED` names what a run left out.

## The database module

You need this only for the database option in [operator.md](operator.md). The dashboard then stores its rows through one procedure,
`dashboard`, in `spacetime/module/src/index.ts`. Only the identity that first published the database may use it. Everyone else gets
`denied`. Its tables are private, and a write from a stale revision is refused.

```
npm ci --prefix spacetime/module --ignore-scripts
npm --prefix spacetime/module run typecheck
```

Publish the module to your own local database with the 2.17.0 CLI. Then put that publisher's token in `spacetime.json`.
A database from an earlier release lacks the procedure and its tables until you publish this module to it. Back it up first:
that upgrade was not tested on a live database for this page.

## Use it

1. Verify the folder, then prepare the private state folder as in [operator.md](operator.md). Its own `site.json` has only the host
   and port, and the host must be the one in your kits.
2. Run `python origin.pyz /absolute/state COMMAND` with the owner extra installed. The commands are those of `python -m owner.owner_origin`.
   To show creator orders, install the `peer` extra too.
3. To offer the kits to one reviewer, copy both ZIP files from `dist/` into the state folder with mode `0600` and add `qa.json`:

```json
{
  "item": "ASSIGNMENT_LOCATOR",
  "review": "REVIEW_LOCATOR",
  "sha256": {"macos": "MACOS_SHA256", "windows": "WINDOWS_SHA256"},
  "project": "my-project"
}
```

`add` prints the assignment locator and `review-stage` prints the review locator. `build.json` lists both digests under `kits`.
The service refuses to start with any other file. Leave out `project` to offer the downloads without registration.
A registration is a record and never grants work.

After any change to the source, build the kits and this folder again. Replace the service, both ZIP files and `qa.json` together.
