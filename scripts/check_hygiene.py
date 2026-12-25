"""Check the links in the docs and lint the repository scripts."""

import os
import re
import subprocess
from pathlib import Path
from urllib.parse import unquote, urlsplit


def broken_links():
    markdown = subprocess.check_output(
        [
            "git",
            "ls-files",
            "-z",
            "--cached",
            "--others",
            "--exclude-standard",
            "--",
            "README.md",
            "AGENTS.md",
            "GLOSSARY.md",
            "backend/README.md",
            "frontend/README.md",
            "docs/*.md",
        ]
    )
    for name in markdown.split(b"\0")[:-1]:
        path = Path(os.fsdecode(name))
        if not path.is_file():
            continue
        for target in re.findall(r"\]\(([^()\s]+)\)", path.read_text()):
            url = urlsplit(target)
            if (
                not url.scheme
                and not url.netloc
                and url.path
                and not (path.parent / unquote(url.path)).exists()
            ):
                yield f"{path}: missing {target}"


if __name__ == "__main__":
    subprocess.run(
        ["ruff", "check", "--config", "backend/pyproject.toml", "scripts"], check=True
    )
    if problems := list(broken_links()):
        raise SystemExit("\n".join(problems))
