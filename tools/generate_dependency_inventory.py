"""Generate a third-party dependency/license inventory from installed metadata."""
from __future__ import annotations

import argparse
from importlib import metadata
from pathlib import Path
import re


def _normalise(value: str) -> str:
    return re.sub(r"[-_.]+", "-", value or "").casefold()


def collect_inventory() -> tuple[list[dict[str, str]], int]:
    records: dict[str, dict[str, str]] = {}
    for distribution in metadata.distributions():
        name = distribution.metadata.get("Name") or "unknown"
        key = _normalise(name)
        if not key or key in records:
            continue
        license_value = (
            distribution.metadata.get("License-Expression")
            or distribution.metadata.get("License")
            or ""
        ).strip()
        if not license_value:
            classifiers = [
                item.removeprefix("License :: ").strip()
                for item in distribution.metadata.get_all("Classifier", [])
                if item.startswith("License :: ")
            ]
            license_value = "; ".join(classifiers) if classifiers else "UNKNOWN - verify upstream metadata"
        urls = distribution.metadata.get_all("Project-URL", [])
        home_page = distribution.metadata.get("Home-page") or ""
        records[key] = {
            "name": name,
            "version": distribution.version,
            "license": license_value.replace("|", "\\|").replace("\n", " "),
            "url": (home_page or (urls[0] if urls else "")).replace("|", "\\|"),
        }
    rows = sorted(records.values(), key=lambda item: item["name"].casefold())
    unknown = sum(row["license"].startswith("UNKNOWN") for row in rows)
    return rows, unknown


def render_inventory(rows: list[dict[str, str]], unknown: int) -> str:
    lines = [
        "# Third-party dependency inventory",
        "",
        "Generated from installed Python distribution metadata at release-build time.",
        "This inventory does not grant additional rights to redistribute dependencies.",
        "Verify each dependency's upstream license and notices before publishing a release.",
        "",
        f"Packages: {len(rows)}. Packages with missing license metadata: {unknown}.",
        "",
        "| Package | Version | Declared license metadata | Project URL |",
        "|---|---:|---|---|",
    ]
    for row in rows:
        lines.append(f"| {row['name']} | {row['version']} | {row['license']} | {row['url']} |")
    lines.extend([
        "",
        "## Release review",
        "",
        "- UNKNOWN entries require manual upstream license verification.",
        "- Preserve upstream copyright and license texts when required.",
        "- The Skyfall repository's own distribution license is separate from these dependencies.",
        "",
    ])
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default="THIRD_PARTY_NOTICES.md")
    args = parser.parse_args()
    rows, unknown = collect_inventory()
    output = Path(args.output).expanduser().absolute()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render_inventory(rows, unknown), encoding="utf-8", newline="\n")
    print(f"Wrote {len(rows)} package entries to {output}; {unknown} license entries need manual review.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
