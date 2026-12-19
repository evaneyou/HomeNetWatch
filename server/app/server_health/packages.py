"""Installed software, newer versions and known security advisories for the server."""

from __future__ import annotations

import gzip
import logging
import math
import platform
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from importlib import metadata
from pathlib import Path
from typing import Any, Optional

import httpx
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.server_health.machine import (
    _read,
)

log = logging.getLogger("app.server_health")  # one logger name for the whole package, as before the split


RISK_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3}
PAYLOAD_VERSION = 3  # a cached check in an older shape is rebuilt on the next pass
MAX_DETAILS = 4000  # a kernel alone can list about 2,000 open advisories
MAX_PAGES = 20  # pages of one vulnerability answer; each page holds up to 1,000 ids


def _dpkg_order(char: str) -> int:
    if char == "~":
        return -1
    if not char or char.isdigit():
        return 0
    if char.isalpha():
        return ord(char)
    return ord(char) + 256


def _dpkg_part(left: str, right: str) -> int:
    """Compare one upstream or revision string the way dpkg does."""
    i = j = 0
    while i < len(left) or j < len(right):
        first_diff = 0
        while (i < len(left) and not left[i].isdigit()) or (j < len(right) and not right[j].isdigit()):
            a = _dpkg_order(left[i]) if i < len(left) else 0
            b = _dpkg_order(right[j]) if j < len(right) else 0
            if a != b:
                return -1 if a < b else 1
            i += 1
            j += 1
        while i < len(left) and left[i] == "0":
            i += 1
        while j < len(right) and right[j] == "0":
            j += 1
        while i < len(left) and left[i].isdigit() and j < len(right) and right[j].isdigit():
            if not first_diff:
                first_diff = ord(left[i]) - ord(right[j])
            i += 1
            j += 1
        if i < len(left) and left[i].isdigit():
            return 1
        if j < len(right) and right[j].isdigit():
            return -1
        if first_diff:
            return -1 if first_diff < 0 else 1
    return 0

def compare_versions(left: str, right: str) -> int:
    """-1, 0, or 1, in Debian version order: epoch, then upstream, then revision."""

    def split(value: str) -> tuple[int, str, str]:
        epoch = 0
        if ":" in value:
            head, value = value.split(":", 1)
            epoch = int(head) if head.isdigit() else 0
        upstream, _, revision = value.rpartition("-") if "-" in value else (value, "", "")
        return epoch, upstream, revision

    left_epoch, left_up, left_rev = split(left)
    right_epoch, right_up, right_rev = split(right)
    if left_epoch != right_epoch:
        return -1 if left_epoch < right_epoch else 1
    return _dpkg_part(left_up, right_up) or _dpkg_part(left_rev, right_rev)


def version_is_newer(latest: str, installed: str) -> bool:
    return compare_versions(latest, installed) > 0


def parse_dpkg(text: str) -> dict[str, str]:
    installed: dict[str, str] = {}
    name = version = status = ""

    def flush() -> None:
        if name and version and status == "install ok installed":
            installed[name] = version

    for line in text.splitlines():
        if line == "":
            flush()
            name = version = status = ""
        elif line.startswith("Package: "):
            name = line.split(": ", 1)[1].strip()
        elif line.startswith("Version: "):
            version = line.split(": ", 1)[1].strip()
        elif line.startswith("Status: "):
            status = line.split(": ", 1)[1].strip()
    flush()
    return installed


def parse_dpkg_sources(text: str) -> dict[str, tuple[str, str]]:
    """Source package of each binary package in a dpkg status file that names one, and its version when it differs."""
    sources: dict[str, tuple[str, str]] = {}
    name = ""
    for line in text.splitlines():
        if line == "":
            name = ""
        elif line.startswith("Package: "):
            name = line.split(": ", 1)[1].strip()
        elif line.startswith("Source: ") and name:
            source = line.split(": ", 1)[1].split()
            if source:
                sources[name] = (source[0], source[1].strip("()") if len(source) > 1 else "")
    return sources


KERNEL_META = "linux-meta"  # the packages that say which kernel a machine follows
KERNEL_WRAPPERS = (KERNEL_META, "linux-signed")  # packages that only point at or sign a kernel


def advisory_names(installed: dict[str, str], sources: dict[str, tuple[str, str]]) -> dict[str, tuple[str, str]]:
    """The source package and version to ask the vulnerability database about, per installed package.

    The database files Ubuntu and Debian advisories under the source package (`openssl`, `linux-oracle-7.0`),
    not under the packages built from it (`libssl3t64`, `linux-oracle`). Asking by the installed name finds
    nothing, or for a kernel another kernel line that happens to share the name. So each source is asked about
    once, and the answer goes to one of its packages: the one named like the source, or else the shortest name.
    The other packages of that source are left out.

    A kernel is asked about only through its `linux-meta-*` package, the kernel the machine follows. An older
    kernel kept as a fallback, and tools built from a kernel source, would each add thousands of advisories
    that do not apply to what runs. This relies on the meta package carrying the kernel's own version, as it
    does from Ubuntu 24.04 on.
    """
    rows: list[tuple[str, str, str, bool]] = []
    kernels = {"linux"}
    for name, version in installed.items():
        source, source_version = sources.get(name, (name, ""))
        meta = False
        for wrapper in KERNEL_WRAPPERS:
            if source == wrapper or source.startswith(wrapper + "-"):
                source = "linux" + source[len(wrapper) :]
                kernels.add(source)
                meta = wrapper == KERNEL_META
                break
        rows.append((name, source, source_version or version, meta))

    chosen: dict[tuple[str, str], str] = {}

    def rank(name: str, source: str) -> tuple[bool, int, str]:
        return (name != source, len(name), name)

    for name, source, version, meta in rows:
        if source in kernels and not meta:
            continue
        held = chosen.get((source, version))
        if held is None or rank(name, source) < rank(held, source):
            chosen[(source, version)] = name
    return {name: key for key, name in chosen.items()}


def parse_packages(text: str) -> dict[str, str]:
    """Highest version of each package in an apt Packages file."""
    newest: dict[str, str] = {}
    name = version = ""

    def flush() -> None:
        if name and version and (name not in newest or version_is_newer(version, newest[name])):
            newest[name] = version

    for line in text.splitlines():
        if line == "":
            flush()
            name = version = ""
        elif line.startswith("Package: "):
            name = line.split(": ", 1)[1].strip()
        elif line.startswith("Version: "):
            version = line.split(": ", 1)[1].strip()
    flush()
    return newest


def parse_os_release(text: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for line in text.splitlines():
        if "=" not in line or line.startswith("#"):
            continue
        key, value = line.split("=", 1)
        found[key] = value.strip().strip('"')
    return found


WORD_RISK = {
    "critical": "critical",
    "high": "high",
    "important": "high",
    "medium": "medium",
    "moderate": "medium",
    "low": "low",
    "negligible": "low",
}

_CVSS3_WEIGHTS = {
    "AV": {"N": 0.85, "A": 0.62, "L": 0.55, "P": 0.2},
    "AC": {"L": 0.77, "H": 0.44},
    "UI": {"N": 0.85, "R": 0.62},
    "CIA": {"H": 0.56, "L": 0.22, "N": 0.0},
}


def cvss3_score(vector: str) -> Optional[float]:
    """Base score from a CVSS v3 vector string. None when the vector is incomplete."""
    metrics = dict(part.split(":", 1) for part in vector.split("/")[1:] if ":" in part)
    try:
        changed = metrics["S"] == "C"
        privileges = {"N": 0.85, "L": 0.68 if changed else 0.62, "H": 0.5 if changed else 0.27}[metrics["PR"]]
        exploit = (
            8.22
            * _CVSS3_WEIGHTS["AV"][metrics["AV"]]
            * _CVSS3_WEIGHTS["AC"][metrics["AC"]]
            * privileges
            * _CVSS3_WEIGHTS["UI"][metrics["UI"]]
        )
        iss = 1 - (
            (1 - _CVSS3_WEIGHTS["CIA"][metrics["C"]])
            * (1 - _CVSS3_WEIGHTS["CIA"][metrics["I"]])
            * (1 - _CVSS3_WEIGHTS["CIA"][metrics["A"]])
        )
    except KeyError:
        return None
    impact = 7.52 * (iss - 0.029) - 3.25 * (iss - 0.02) ** 15 if changed else 6.42 * iss
    if impact <= 0:
        return 0.0
    raw = min((impact + exploit) * (1.08 if changed else 1), 10)
    return math.ceil(raw * 10 - 1e-9) / 10


def risk_from_number(number: float) -> str:
    if number >= 9:
        return "critical"
    if number >= 7:
        return "high"
    if number >= 4:
        return "medium"
    return "low"


def risk_of(vuln: dict[str, Any]) -> str:
    """critical, high, medium, or low from an OSV record. Unscored records count as low."""
    severities = vuln.get("severity") or []
    # The distribution's own priority (Ubuntu, Debian) says more about this machine than a generic score.
    for severity in severities:
        word = str(severity.get("score") or "").strip().lower()
        if word in WORD_RISK:
            return WORD_RISK[word]
    for severity in severities:
        score = str(severity.get("score") or "").strip()
        number: Optional[float] = None
        if score.upper().startswith("CVSS:3"):
            number = cvss3_score(score)
        else:
            try:
                number = float(score)
            except ValueError:
                number = None
        if number is not None:
            return risk_from_number(number)
    word = str((vuln.get("database_specific") or {}).get("severity") or "").strip().lower()
    return WORD_RISK.get(word, "low")


# Every kernel advisory opens with this. It means fixed in upstream Linux, which reads as fixed here.
KERNEL_BOILERPLATE = re.compile(r"^In the Linux kernel, the following vulnerability has been resolved:\s*", re.IGNORECASE)


def advisory_summary(record: dict[str, Any]) -> str:
    text = str(record.get("summary") or record.get("details") or "").strip()
    return KERNEL_BOILERPLATE.sub("", text)[:240]


def advisories_from_osv(
    results: list[dict[str, Any]],
    names: list[str],
    details: Optional[dict[str, dict[str, Any]]] = None,
) -> dict[str, list[dict[str, str]]]:
    """Advisory rows per package. `details` holds the full record by id, because a batch answer has no score."""
    details = details or {}
    found: dict[str, list[dict[str, str]]] = {}
    for name, item in zip(names, results):
        rows = []
        for vuln in item.get("vulns") or []:
            full = details.get(str(vuln.get("id") or ""), vuln)
            rows.append(
                {
                    "id": str(vuln.get("id") or ""),
                    "risk": risk_of(full),
                    "summary": advisory_summary(full),
                }
            )
        if rows:
            rows.sort(key=lambda row: RISK_ORDER.get(row["risk"], 9))
            found[name] = rows
    return found


def package_rows(
    installed: dict[str, str],
    newest: dict[str, str],
    vulns: dict[str, list[dict[str, str]]],
) -> list[dict[str, Any]]:
    """Packages that are behind or have a known vulnerability, worst first."""
    packages = []
    for name, version in installed.items():
        latest = newest.get(name) or ""
        behind = bool(latest) and version_is_newer(latest, version)
        advisories = vulns.get(name) or []
        if not behind and not advisories:
            continue
        packages.append(
            {
                "name": name,
                "installed": version,
                "newest": latest or version,
                "behind": behind,
                "advisories": advisories,
                "risk": advisories[0]["risk"] if advisories else "low",
            }
        )
    packages.sort(key=lambda row: (RISK_ORDER.get(row["risk"], 9), row["name"]))
    return packages


def support_row(name: str, version: str, cycle: Optional[dict[str, Any]], today: date) -> tuple[Optional[dict[str, Any]], str]:
    """A row for a product with a support calendar (endoflife.date), and a one-line note."""
    if not cycle:
        return None, ""
    latest = str(cycle.get("latest") or "")
    eol_raw = cycle.get("eol")
    eol: Optional[date] = None
    if isinstance(eol_raw, str):
        try:
            eol = date.fromisoformat(eol_raw)
        except ValueError:
            eol = None
    expired = eol is not None and eol <= today
    behind = bool(latest) and version_is_newer(latest, version)
    note = ""
    if eol is not None:
        note = f"{name} support {'ended' if expired else 'runs until'} {eol.isoformat()}."
    if not behind and not expired:
        return None, note
    advisories = (
        [{"id": "End of life", "risk": "high", "summary": f"Support ended {eol.isoformat()}."}]
        if expired and eol is not None
        else []
    )
    return (
        {
            "name": name,
            "installed": version,
            "newest": latest or version,
            "behind": behind,
            "advisories": advisories,
            "risk": "high" if advisories else "low",
        },
        note,
    )


def build_advisory_payload(
    *,
    os_name: str,
    kernel: str,
    installed: dict[str, str],
    newest: dict[str, str],
    vulns: dict[str, list[dict[str, str]]],
    error: str = "",
    groups: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    return {
        "version": PAYLOAD_VERSION,
        "os": os_name,
        "kernel": kernel,
        "error": error,
        "packages": package_rows(installed, newest, vulns),
        "groups": groups or [],
    }


def kernel_version(proc: Path) -> str:
    text_value = _read(proc / "version")
    parts = text_value.split()
    if len(parts) >= 3 and parts[0] == "Linux":
        return parts[2]
    return parts[2] if len(parts) >= 3 else ""


def machine_arch() -> str:
    return "arm64" if platform.machine().lower() in {"aarch64", "arm64"} else "amd64"


def package_urls(distro: str, codename: str, arch: str) -> list[str]:
    """Package lists that name the newest version of each package in a release."""
    if distro == "debian":
        return [
            f"https://deb.debian.org/debian/dists/{codename}/main/binary-{arch}/Packages.gz",
            f"https://deb.debian.org/debian/dists/{codename}-updates/main/binary-{arch}/Packages.gz",
            f"https://security.debian.org/debian-security/dists/{codename}-security/main/binary-{arch}/Packages.gz",
        ]
    urls = []
    for pocket in (codename, f"{codename}-updates", f"{codename}-security"):
        for component in ("main", "universe"):
            if arch == "amd64":
                host = "https://security.ubuntu.com/ubuntu" if pocket.endswith("-security") else "https://archive.ubuntu.com/ubuntu"
            else:
                host = "https://ports.ubuntu.com/ubuntu-ports"
            urls.append(f"{host}/dists/{pocket}/{component}/binary-{arch}/Packages.gz")
    return urls


def fetch_newest(distro: str, codename: str, client: httpx.Client) -> dict[str, str]:
    newest: dict[str, str] = {}
    for url in package_urls(distro, codename, machine_arch()):
        try:
            response = client.get(url)
            response.raise_for_status()
            text_value = gzip.decompress(response.content).decode("utf-8", "replace")
        except (httpx.HTTPError, OSError, gzip.BadGzipFile) as exc:
            log.warning("package list unavailable: %s (%s)", url, exc)
            continue
        for name, version in parse_packages(text_value).items():
            if name not in newest or version_is_newer(version, newest[name]):
                newest[name] = version
    return newest


def fetch_details(ids: list[str], client: httpx.Client, cache: dict[str, dict[str, Any]]) -> None:
    """Full OSV records, which carry the score. A batch answer has only the id."""
    wanted = [item for item in dict.fromkeys(ids) if item and item not in cache][:MAX_DETAILS]

    def one(vuln_id: str) -> tuple[str, Optional[dict[str, Any]]]:
        try:
            response = client.get(f"https://api.osv.dev/v1/vulns/{vuln_id}")
            response.raise_for_status()
            return vuln_id, response.json()
        except (httpx.HTTPError, ValueError):
            return vuln_id, None

    with ThreadPoolExecutor(max_workers=8) as pool:
        for vuln_id, record in pool.map(one, wanted):
            if record is not None:
                cache[vuln_id] = record


def fetch_vulns(
    installed: dict[str, str],
    ecosystem: str,
    client: httpx.Client,
    cache: Optional[dict[str, dict[str, Any]]] = None,
    names: Optional[dict[str, tuple[str, str]]] = None,
) -> dict[str, list[dict[str, str]]]:
    """Advisories per installed package. `names` gives the name and version to ask about; a package it leaves out is not asked."""
    cache = cache if cache is not None else {}
    asked = names if names is not None else {name: (name, version) for name, version in installed.items()}
    pending = [
        (name, {"version": asked[name][1], "package": {"name": asked[name][0], "ecosystem": ecosystem}})
        for name in installed
        if name in asked
    ]
    vulns: dict[str, dict[str, dict[str, Any]]] = {}
    for _page in range(MAX_PAGES):
        if not pending:
            break
        more: list[tuple[str, dict[str, Any]]] = []
        for start in range(0, len(pending), 100):
            chunk = pending[start : start + 100]
            try:
                response = client.post("https://api.osv.dev/v1/querybatch", json={"queries": [query for _name, query in chunk]})
                response.raise_for_status()
                results = response.json().get("results") or []
            except (httpx.HTTPError, ValueError):
                log.warning("vulnerability lookup failed for %s packages", len(chunk))
                continue
            for (name, query), item in zip(chunk, results):
                for vuln in item.get("vulns") or []:
                    vulns.setdefault(name, {}).setdefault(str(vuln.get("id") or ""), vuln)
                token = item.get("next_page_token")
                if token:
                    more.append((name, {**query, "page_token": token}))
        pending = more
    if pending:
        log.warning("vulnerability lookup stopped after %s pages for %s packages", MAX_PAGES, len(pending))
    fetch_details([vuln_id for found in vulns.values() for vuln_id in found], client, cache)
    order = list(vulns)
    return advisories_from_osv([{"vulns": list(vulns[name].values())} for name in order], order, cache)


def fetch_support(product: str, client: httpx.Client) -> list[dict[str, Any]]:
    try:
        response = client.get(f"https://endoflife.date/api/{product}.json")
        response.raise_for_status()
        data = response.json()
        return data if isinstance(data, list) else []
    except (httpx.HTTPError, ValueError):
        log.warning("support calendar unavailable for %s", product)
        return []


def os_package_group(title: str, root: Path, client: httpx.Client, cache: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Packages of the operating system found under `root`, compared with that release's archive."""
    release = parse_os_release(_read(root / "etc" / "os-release"))
    status = _read(root / "var" / "lib" / "dpkg" / "status")
    installed = parse_dpkg(status)
    name = release.get("PRETTY_NAME") or release.get("NAME") or "Linux"
    if not installed:
        return {"title": title, "note": name, "error": "The package list could not be read.", "packages": []}
    distro = release.get("ID", "")
    version_id = release.get("VERSION_ID", "")
    newest = fetch_newest(distro, release.get("VERSION_CODENAME", ""), client) if release.get("VERSION_CODENAME") else {}
    ecosystem = ""
    if distro == "ubuntu" and version_id:
        ecosystem = f"Ubuntu:{version_id}:LTS" if "LTS" in name else f"Ubuntu:{version_id}"
    elif distro == "debian" and version_id:
        ecosystem = f"Debian:{version_id}"
    names = advisory_names(installed, parse_dpkg_sources(status))
    vulns = fetch_vulns(installed, ecosystem, client, cache, names) if ecosystem else {}
    return {"title": title, "note": name, "packages": package_rows(installed, newest, vulns)}


def python_requirements() -> dict[str, str]:
    """The server's own Python libraries and the versions it is running."""
    installed: dict[str, str] = {}
    try:
        requires = metadata.requires("hns-server") or []
    except metadata.PackageNotFoundError:
        requires = []
    for requirement in requires:
        if "extra ==" in requirement:
            continue
        name = re.split(r"[\s\[<>=!~;(]", requirement, maxsplit=1)[0]
        try:
            installed[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            continue
    return installed


def fetch_pypi_latest(names: list[str], client: httpx.Client) -> dict[str, str]:
    latest: dict[str, str] = {}
    for name in names:
        try:
            response = client.get(f"https://pypi.org/pypi/{name}/json")
            response.raise_for_status()
            latest[name] = str(response.json()["info"]["version"])
        except (httpx.HTTPError, ValueError, KeyError):
            log.warning("latest version unavailable for %s", name)
    return latest


def python_group(client: httpx.Client, cache: dict[str, dict[str, Any]], today: date) -> dict[str, Any]:
    installed = python_requirements()
    rows = package_rows(installed, fetch_pypi_latest(list(installed), client), fetch_vulns(installed, "PyPI", client, cache))
    version = platform.python_version()
    cycle_name = ".".join(version.split(".")[:2])
    cycles = fetch_support("python", client)
    cycle = next((item for item in cycles if str(item.get("cycle")) == cycle_name), None)
    row, note = support_row(f"Python {cycle_name}", version, cycle, today)
    if row is not None:
        rows.insert(0, row)
        rows.sort(key=lambda item: (RISK_ORDER.get(item["risk"], 9), item["name"]))
    return {"title": "Server application (Python)", "note": f"Python {version}. {note}".strip(), "packages": rows}


def postgres_group(db: Session, client: httpx.Client, today: date) -> dict[str, Any]:
    version = str(db.execute(text("SHOW server_version")).scalar() or "").split()[0]
    major = version.split(".")[0]
    cycle = next((item for item in fetch_support("postgresql", client) if str(item.get("cycle")) == major), None)
    row, note = support_row(f"PostgreSQL {major}", version, cycle, today)
    return {
        "title": "PostgreSQL",
        "note": f"Version {version}. {note}".strip(),
        "packages": [row] if row is not None else [],
    }
