"""Parse every JavaScript asset used by the active Control Plane page."""

from __future__ import annotations

from html.parser import HTMLParser
from pathlib import Path
import subprocess
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1] / "apps" / "web"


class Scripts(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.external: list[str] = []
        self.inline: list[str] = []
        self._active = False
        self._body: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "script":
            values = dict(attrs)
            source = values.get("src")
            self._active = source is None
            self._body = []
            if source is not None:
                self.external.append(source)

    def handle_data(self, data: str) -> None:
        if self._active:
            self._body.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._active:
            self.inline.append("".join(self._body))
            self._active = False


def main() -> int:
    parser = Scripts()
    parser.feed((ROOT / "index.html").read_text(encoding="utf-8"))
    if not parser.inline:
        raise RuntimeError("active panel inline script is missing")
    for source in parser.external:
        url = urlsplit(source)
        if url.scheme or url.netloc or url.query or url.fragment:
            raise RuntimeError("panel scripts must be local assets")
        path = (ROOT / url.path.lstrip("/")).resolve()
        if not path.is_relative_to(ROOT.resolve()) or not path.is_file():
            raise RuntimeError("active panel script is missing or outside web root")
        subprocess.run(["node", "--check", str(path)], check=True)
    for script in parser.inline:
        subprocess.run(["node", "--check"], input=script, text=True, check=True)
    print(f"PANEL_SCRIPTS=PASS ({len(parser.external)} external and {len(parser.inline)} inline)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
