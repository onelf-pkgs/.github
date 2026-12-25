#!/usr/bin/env python3
"""Follow upstream releases for the sources a package repository builds.

Each package repository describes its sources in package.toml:

    [sources.mesa]
    version = "26.2.5"
    url = "https://archive.mesa3d.org/mesa-{version}.tar.xz"
    sha256 = "..."
    upstream = { gitlab = "gitlab.freedesktop.org/mesa/mesa", tag = "^mesa-(...)$" }

`upstream` names a GitHub repository (`github = "owner/repo"`, read from
its releases) or a GitLab project (`gitlab = "host/group/project"`, read
from its tags), and `tag`, a pattern whose first group is the version.

A package that pins the organization's GL build follows it the same way.
The BLAKE3 of each architecture comes from that release's notes:

    [gl-build]
    version = "26.3.0-1"
    url = "https://github.com/onelf-pkgs/mesa/releases/download/v{version}/gl-{arch}.onelf"
    upstream = { github = "onelf-pkgs/mesa", tag = "^v([0-9.]+-[0-9]+)$" }

    [gl-build.blake3]
    x86_64 = "..."

Usage:
    upstream.py latest <package.toml>   print `<source> <current> <latest>`
    upstream.py bump <package.toml>     move every source to its latest
                                        release, print what moved

A bump downloads each new source to hash it. It resets `release` to 1
when the package's own version moved, and raises it by one otherwise.
"""

import hashlib
import json
import os
import re
import sys
import tomllib
import urllib.parse
import urllib.request


def get(url, headers=None):
    request = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)


def version_key(version):
    return tuple(int(part) for part in re.split(r"[.-]", version))


def github(path):
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return get(f"https://api.github.com/repos/{path}", headers)


def github_tags(repo):
    releases = github(f"{repo}/releases?per_page=100")
    return [r["tag_name"] for r in releases if not r["draft"] and not r["prerelease"]]


def gitlab_tags(project, pattern):
    host, path = project.split("/", 1)
    quoted = urllib.parse.quote(path, safe="")
    # A project's tags include every old naming scheme it ever used, so
    # ask only for the ones starting with the pattern's literal prefix.
    prefix = re.match(r"\^?([\w-]*)", pattern).group(1)
    search = urllib.parse.quote("^" + prefix)
    tags = get(
        f"https://{host}/api/v4/projects/{quoted}/repository/tags"
        f"?order_by=version&sort=desc&per_page=100&search={search}"
    )
    return [t["name"] for t in tags]


def latest(upstream):
    if "github" in upstream:
        tags = github_tags(upstream["github"])
    elif "gitlab" in upstream:
        tags = gitlab_tags(upstream["gitlab"], upstream["tag"])
    else:
        raise SystemExit(f"unknown upstream: {upstream}")
    pattern = re.compile(upstream["tag"])
    versions = [m.group(1) for m in map(pattern.match, tags) if m]
    if not versions:
        raise SystemExit(f"no tag matches {upstream['tag']}")
    return max(versions, key=version_key)


def sha256_of(url):
    digest = hashlib.sha256()
    with urllib.request.urlopen(url, timeout=600) as response:
        while chunk := response.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def blake3_of(pin, version):
    """Yield each pinned architecture with the BLAKE3 the release notes
    of `version` list for its file."""
    notes = github(f"{pin['upstream']['github']}/releases/tags/v{version}")["body"]
    hashes = dict(re.findall(r"^\| `(.+?)` \| `([0-9a-f]{64})` \|", notes, re.M))
    for arch in pin["blake3"]:
        file = pin["url"].rsplit("/", 1)[1].replace("{arch}", arch)
        if file not in hashes:
            raise SystemExit(f"the notes of v{version} list no BLAKE3 for {file}")
        yield arch, hashes[file]


def followed(package):
    """Yield the section, table and latest version of everything in the
    package that names an upstream."""
    tables = {f"sources.{name}": source
              for name, source in package.get("sources", {}).items()}
    tables["gl-build"] = package.get("gl-build", {})
    for section, table in tables.items():
        if "upstream" in table:
            yield section, table, latest(table["upstream"])


def set_in_section(text, section, key, value):
    """Rewrite `key = ...` inside `[section]`, leaving the rest as written."""
    header = re.compile(rf"^\[{re.escape(section)}\]\s*$", re.M)
    start = header.search(text)
    if not start:
        raise SystemExit(f"no [{section}] in package.toml")
    end = re.compile(r"^\[", re.M).search(text, start.end())
    stop = end.start() if end else len(text)
    body = text[start.end():stop]
    line = re.compile(rf"^{re.escape(key)}\s*=.*$", re.M)
    if not line.search(body):
        raise SystemExit(f"no {key} in [{section}]")
    body = line.sub(lambda _: f"{key} = {value}", body, count=1)
    return text[: start.end()] + body + text[stop:]


def main():
    if len(sys.argv) != 3 or sys.argv[1] not in ("latest", "bump"):
        raise SystemExit(__doc__)
    command, path = sys.argv[1], sys.argv[2]

    with open(path) as f:
        text = f.read()
    package = tomllib.loads(text)

    if command == "latest":
        for section, table, newest in followed(package):
            print(section.removeprefix("sources."), table["version"], newest)
        return

    moved = set()
    for section, table, newest in followed(package):
        if version_key(newest) <= version_key(table["version"]):
            continue
        text = set_in_section(text, section, "version", f'"{newest}"')
        if "blake3" in table:
            for arch, digest in blake3_of(table, newest):
                text = set_in_section(text, f"{section}.blake3", arch, f'"{digest}"')
        else:
            url = table["url"].replace("{version}", newest)
            text = set_in_section(text, section, "sha256", f'"{sha256_of(url)}"')
        print(f"{section.removeprefix('sources.')} {table['version']} -> {newest}")
        moved.add(section)
    if moved:
        release = 1 if f"sources.{package['name']}" in moved else package["release"] + 1
        text = re.sub(r"^release\s*=.*$", f"release = {release}", text, count=1, flags=re.M)
        with open(path, "w") as f:
            f.write(text)


if __name__ == "__main__":
    main()
