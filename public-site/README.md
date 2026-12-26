# Public site

The static site for Swarmarium 0.5.0. `pages/` is everything a host needs to serve. It has no scripts,
fonts or trackers, and loads nothing from other sites. It links to the release, the source and the
issues on GitHub.

The three guides are made from `docs/quickstart.md`, `docs/upgrade.md` and `docs/capabilities.md`, so
edit them there and build again. Python 3.11 is enough, and nothing is downloaded:

```text
python -B public-site/build.py
python -B public-site/build.py --check
```

`--check` writes nothing. It fails if a guide is out of date, if a link in the site leads nowhere, or if
a page links to an address outside the list in `build.py`. A link to a file on GitHub must match a
file and heading in this source tree. The check works offline, so it cannot tell whether the release
files are up.

Edit `pages/index.html`, `pages/404.html` and `pages/style.css` by hand. To look at the site, open
`pages/index.html` from disk.

`404.html` and `robots.txt` expect the site at the root of its host. Under a subfolder, change the
links in `404.html` that start with `/`.
