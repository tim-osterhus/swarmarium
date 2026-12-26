"""Make the guide pages of the site from docs/, and check every link. Works offline and publishes nothing.

It knows only the Markdown that those three guides use, and stops at anything else.
"""

import argparse
import html
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PAGES, SOURCE = HERE / "pages", HERE.parent
DOCS = SOURCE / "docs"
GUIDES = {"quickstart": "Quickstart", "upgrade": "Moving from 0.4.0", "capabilities": "What it can do"}
ABOUT = {
    "quickstart": "Download, verify and install Swarmarium 0.5.0, place a first order and save the approved result.",
    "upgrade": "Run Swarmarium 0.5.0 beside 0.4.0 with an environment and records of its own, and go back safely.",
    "capabilities": "What the Swarmarium 0.5.0 Developer Preview does, what it leaves out and how far it is tested.",
}
VERSION = "0.5.0"
REPO = "https://github.com/tim-osterhus/swarmarium"
FILES = f"{REPO}/blob/v{VERSION}/"
CURRENT = ' aria-current="page"'
# The only addresses outside the site that a page may link to, besides files in the source under FILES.
OUTSIDE = {REPO, f"{REPO}/issues", f"{REPO}/releases", f"{REPO}/releases/tag/v{VERSION}", f"{REPO}/tree/v{VERSION}"} | {
    f"{REPO}/releases/download/v{VERSION}/{name}" for name in (
        f"swarmarium-{VERSION}-py3-none-any.whl", f"swarmarium-{VERSION}.tar.gz",
        f"swarmarium-{VERSION}-source.zip", "SHA256SUMS")}

PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="description" content="{about}">
<title>{title} | Swarmarium</title>
<link rel="icon" href="whorl.svg">
<link rel="stylesheet" href="style.css">
</head>
<body>
<a class="skip" href="#main">Skip to the guide</a>
<header class="bar">
<a class="brand" href="index.html"><img src="whorl.svg" alt="" width="34" height="34">Swarmarium</a>
<nav aria-label="Guides">
{nav}
<a href="{repo}">GitHub</a>
</nav>
</header>
<main id="main" class="guide">
{body}
</main>
{footer}
</body>
</html>
"""


FOOTER = f"""<footer class="foot">
<p>Swarmarium {VERSION} Developer Preview. <a href="{FILES}LICENSE">AGPL-3.0-only</a>.</p>
<ul>
<li><a href="{REPO}/releases/tag/v{VERSION}">Release</a></li>
<li><a href="{REPO}/tree/v{VERSION}">Source</a></li>
<li><a href="{REPO}/issues">Issues</a></li>
</ul>
</footer>"""


def slug(text):
    """The same anchors as on GitHub, so that links work in both places."""
    return re.sub(r"[^\w\- ]", "", text.lower()).replace(" ", "-")


def link(match):
    text, target = match[1], html.unescape(match[2])
    file, _, anchor = target.partition("#")
    name = file.removesuffix(".md")
    if target.startswith("https://"):
        href = target
    elif file and name not in GUIDES:  # a guide that only the source has
        href = f"{FILES}docs/{target}"
    else:
        href = (f"{name}.html" if file else "") + (f"#{anchor}" if anchor else "")
    return f'<a href="{html.escape(href)}">{text}</a>'


def inline(text):
    """Code first, so that nothing inside it is taken for formatting."""
    parts = re.split(r"`([^`]+)`", text)
    for i, part in enumerate(parts):
        parts[i] = html.escape(part, quote=False)
    kept = [f"<code>{code}</code>" for code in parts[1::2]]
    joined = "".join(part if i % 2 == 0 else f"\0{i // 2}\0" for i, part in enumerate(parts))
    joined = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", link, joined)
    joined = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", joined)
    joined = re.sub(r"\*([^*]+)\*", r"<em>\1</em>", joined)
    return re.sub(r"\0(\d+)\0", lambda m: kept[int(m[1])], joined)


def table(rows):
    cells = [[cell.strip() for cell in row.strip().strip("|").split("|")] for row in rows]
    if any(len(row) != len(cells[0]) for row in cells):
        raise SystemExit(f"Uneven table: {rows[0]}")
    head = "".join(f'<th scope="col">{inline(c)}</th>' if c else "<td></td>" for c in cells[0])
    body = "\n".join(
        "<tr>" + f'<th scope="row">{inline(row[0])}</th>'
        + "".join(f"<td>{inline(c)}</td>" for c in row[1:]) + "</tr>" for row in cells[2:])
    return (f'<div class="scroll" tabindex="0" role="group" aria-label="Table"><table>\n<thead><tr>{head}</tr></thead>\n'
            f"<tbody>\n{body}\n</tbody></table></div>")


def convert(text):
    lines, out, at = text.splitlines(), [], 0

    def take(more):
        nonlocal at
        start = at
        at += 1
        while at < len(lines) and more(lines[at]):
            at += 1
        return lines[start:at]

    while at < len(lines):
        line = lines[at]
        if not line:
            at += 1
        elif line.startswith("```"):
            block = take(lambda s: s != "```")[1:]
            if at == len(lines):
                raise SystemExit("A code block does not end.")
            at += 1
            out.append(f'<pre tabindex="0"><code>{html.escape(chr(10).join(block), quote=False)}</code></pre>')
        elif found := re.fullmatch(r"(#{1,3}) (.+)", line):
            level, title = len(found[1]), found[2]
            out.append(f'<h{level} id="{slug(title)}">{inline(title)}</h{level}>')
            at += 1
        elif line.startswith("> "):
            block = take(lambda s: s.startswith("> "))
            out.append(f'<p class="note">{inline(" ".join(s[2:] for s in block))}</p>')
        elif line.startswith("|"):
            out.append(table(take(lambda s: s.startswith("|"))))
        elif found := re.match(r"(- |\d+\. )", line):
            tag = "ul" if line[0] == "-" else "ol"
            items = []
            for s in take(lambda s: s.startswith("  ") or re.match(r"(- |\d+\. )", s)):
                if s.startswith("  "):
                    items[-1] += " " + s.strip()
                else:
                    items.append(re.sub(r"^(- |\d+\. )", "", s))
            out.append(f"<{tag}>\n" + "\n".join(f"<li>{inline(s)}</li>" for s in items) + f"\n</{tag}>")
        else:
            out.append(f"<p>{inline(' '.join(take(lambda s: s and not re.match(r'[|>#]|```|- ', s))))}</p>")
    return "\n".join(out)


def contents(body):
    """Links to the sections, after the introduction."""
    items = "\n".join(f'<li><a href="#{anchor}">{title}</a></li>'
                      for anchor, title in re.findall(r'<h2 id="([^"]+)">(.+?)</h2>', body))
    start = body.index("<h2 ")
    return (f'{body[:start]}<nav class="contents" aria-label="On this page">\n<p>On this page</p>\n'
            f"<ul>\n{items}\n</ul>\n</nav>\n{body[start:]}")


def pages():
    for name in GUIDES:
        text = (DOCS / f"{name}.md").read_text(encoding="utf-8")
        nav = "\n".join(
            f'<a href="{other}.html"{CURRENT if other == name else ""}>{label}</a>'
            for other, label in GUIDES.items())
        yield PAGES / f"{name}.html", PAGE.format(
            title=html.escape(text.splitlines()[0].removeprefix("# ")), nav=nav, body=contents(convert(text)),
            about=html.escape(ABOUT[name]), repo=REPO, footer=FOOTER)


def outside(url):
    """Whether a page may link to this address. A file must be in this source, with the heading that is named."""
    if not url.startswith(FILES):
        return url in OUTSIDE
    file, _, anchor = url.removeprefix(FILES).partition("#")
    path = SOURCE / file
    return path.is_file() and (not anchor or anchor in {
        slug(title) for title in re.findall(r"^#{1,6} (.+)$", path.read_text(encoding="utf-8"), re.M)})


def broken(texts):
    """Links that lead nowhere, and anything that a page would load from another site."""
    ids = {name: set(re.findall(r'\bid="([^"]+)"', text)) for name, text in texts.items()}
    for name, text in texts.items():
        for tag, target in re.findall(r'<(\w+)\b[^>]*?\b(?:href|src)="([^"]+)"', text):
            if "://" in target:
                if tag != "a" or not outside(html.unescape(target)):
                    yield f"{name}: {target}"
                continue
            file, _, anchor = target.partition("#")
            # A missing page can be served for any address, so 404.html links from the root.
            page = "index.html" if file == "/" else file.removeprefix("/") or name
            if page not in texts and not (PAGES / page).is_file() or (
                    anchor and anchor not in ids.get(page, ())):
                yield f"{name}: {target}"


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="write nothing, and fail if a page is out of date")
    args = parser.parse_args()
    made = dict(pages())
    texts = {name: (PAGES / name).read_text(encoding="utf-8") for name in ("index.html", "404.html")}
    texts |= {path.name: text for path, text in made.items()}
    problems = [f"Link leads nowhere, or to an address that is not allowed. {bad}" for bad in broken(texts)]
    if args.check:
        problems += [f"Out of date. {path.name}" for path, text in made.items()
                     if not path.is_file() or path.read_text(encoding="utf-8") != text]
    elif not problems:
        for path, text in made.items():
            path.write_text(text, encoding="utf-8", newline="\n")
    print("\n".join(problems) or ("Up to date." if args.check else f"Made {len(made)} pages."))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
