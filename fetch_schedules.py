
"""Independent CNATRA multi-squadron schedule downloader."""

import argparse
import hashlib
import io
import json
import re
import socket
import ssl
import tempfile
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlparse
from zoneinfo import ZoneInfo

from notification_schedule import current_assignments, schedule_assignments

import certifi
import pdfplumber
import requests
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.serialization import pkcs7
from cryptography.x509.oid import AuthorityInformationAccessOID

ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "schedules"
HOST = "www.cnatra.navy.mil"
TZ = ZoneInfo("America/Chicago")
UTC = ZoneInfo("UTC")

# External scheduler dispatches GitHub Actions every 10 minutes.
# Actual CNATRA requests are throttled by local Central time.
MONITOR_START = 13
MONITOR_END = 20

LOOKAHEAD_DAYS = 7
DISTANT_CHECK_MINUTE = 18


def automatic_check_allowed(now):
    """
    Weekdays 1 PM-8 PM Central: every dispatch (10 minutes).
    Other weekday hours: twice hourly.
    Weekends: hourly.

    These are approximate frequencies, based on the external
    scheduler running every ten minutes.
    """

    if now.weekday() >= 5:
        return now.minute < 10

    if MONITOR_START <= now.hour < MONITOR_END:
        return True

    return now.minute < 10 or 30 <= now.minute < 40


def monitoring_description(now):
    if now.weekday() >= 5:
        return "Weekend: hourly"

    if MONITOR_START <= now.hour < MONITOR_END:
        return "Weekday peak: every 10 minutes"

    return "Weekday off-peak: every 30 minutes"


def normalize(value):
    return re.sub(r"\s+", " ", str(value or "")).strip()


def issuer_certificate(cert):
    """Find a certificate that directly signed cert using its CA Issuers links."""
    try:
        aia = cert.extensions.get_extension_for_class(
            x509.AuthorityInformationAccess
        ).value
    except x509.ExtensionNotFound:
        return None

    for entry in aia:
        if entry.access_method != AuthorityInformationAccessOID.CA_ISSUERS:
            continue
        if not isinstance(entry.access_location, x509.UniformResourceIdentifier):
            continue

        url = entry.access_location.value
        if urlparse(url).scheme not in ("http", "https"):
            continue

        try:
            response = requests.get(url, timeout=10)
            response.raise_for_status()
            data = response.content
            try:
                candidates = [x509.load_der_x509_certificate(data)]
            except ValueError:
                try:
                    candidates = [x509.load_pem_x509_certificate(data)]
                except ValueError:
                    candidates = pkcs7.load_der_pkcs7_certificates(data)
        except (requests.RequestException, ValueError):
            continue

        for issuer in candidates:
            try:
                cert.verify_directly_issued_by(issuer)
            except (InvalidSignature, ValueError, TypeError):
                continue
            return issuer

    return None


def cnatra_intermediates():
    # This connection only reads the peer certificate for issuer discovery.
    # Schedule requests use a separate, fully verified connection.
    context = ssl._create_unverified_context()
    with socket.create_connection((HOST, 443), timeout=15) as sock:
        with context.wrap_socket(sock, server_hostname=HOST) as tls:
            cert = x509.load_der_x509_certificate(tls.getpeercert(binary_form=True))

    seen = {cert}
    for _ in range(8):
        issuer = issuer_certificate(cert)
        if issuer is None or issuer in seen or issuer.subject == issuer.issuer:
            return
        seen.add(issuer)
        yield issuer
        cert = issuer


def probe_cnatra(verify):
    # A response of any status means TLS and hostname authentication passed.
    with requests.get(f"https://{HOST}/", timeout=(15, 20), verify=verify,
                      stream=True, allow_redirects=False):
        pass


def trust_bundle(folder):
    """Find and verify a CNATRA trust chain before checking any schedules."""
    public_bundle = certifi.where()
    try:
        probe_cnatra(public_bundle)
        return public_bundle
    except requests.exceptions.SSLError:
        pass

    public_cas = Path(public_bundle).read_bytes()
    intermediates = b"".join(
        cert.public_bytes(serialization.Encoding.PEM)
        for cert in cnatra_intermediates()
    )
    path = Path(folder) / "cnatra-trust.pem"
    path.write_bytes(public_cas + b"\n" + intermediates)
    probe_cnatra(str(path))
    return str(path)


def regular_squadron(identifier):
    return bool(re.fullmatch(r"(VT|HT)-\d+", identifier))


def schedule_url(identifier, info, day):
    """Use configured URL or standard CNATRA URL pattern."""

    explicit = info.get("url_template")

    if explicit:
        return explicit.replace("{date}", day)

    if not regular_squadron(identifier):
        return None

    filename = f"!{day}!{identifier}!Frontpage.pdf"

    return (
        f"https://{HOST}/scheds/"
        f"{info['wing']}/SQ-{identifier}/"
        f"{quote(filename, safe='!')}"
    )


def extract_pdf(data, day=None, identifier=None):
    pages = []
    tables = []
    records = []
    text_parts = []

    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for number, page in enumerate(pdf.pages, 1):
            text = page.extract_text() or ""

            pages.append({
                "page": number,
                "text": text
            })

            text_parts.append(
                f"===== PAGE {number} =====\n{text}"
            )

            for line_number, line in enumerate(
                text.splitlines(), 1
            ):
                if normalize(line):
                    records.append({
                        "page": number,
                        "line_number": line_number,
                        "text": normalize(line)
                    })

            for table_number, table in enumerate(
                page.extract_tables(), 1
            ):
                rows = []

                for row in table:
                    if row:
                        cells = [normalize(c) for c in row]

                        if any(cells):
                            rows.append(cells)

                if rows:
                    tables.append({
                        "page": number,
                        "table_number": table_number,
                        "rows": rows
                    })

    return {
        "pages": pages,
        "tables": tables,
        "records": records,
        "assignments": schedule_assignments(data, day, identifier)
    }, "\n\n".join(text_parts)


def matches_person(text, name):
    if not name:
        return False

    parts = normalize(name).upper().split()

    if len(parts) < 2:
        return False

    first, last = parts[0], parts[-1]

    variants = [
        f"{first} {last}",
        f"{last} {first}",
        f"{last}, {first}",
        f"{last} {first[0]}",
        f"{last}, {first[0]}"
    ]

    text = normalize(text).upper()

    return any(
        re.search(
            r"(?<![A-Z])" + re.escape(v) + r"(?![A-Z])",
            text
        )
        for v in variants
    )


def search_records(parsed, name):
    matches = []

    if not name:
        return matches

    for record in parsed["records"]:
        if matches_person(record["text"], name):
            matches.append({
                "source": "text",
                **record
            })

    for table in parsed["tables"]:
        for index, row in enumerate(table["rows"], 1):
            if any(matches_person(c, name) for c in row):
                matches.append({
                    "source": "table",
                    "page": table["page"],
                    "table_number": table["table_number"],
                    "row_number": index,
                    "cells": row
                })

    return matches


def file_hash(data):
    return hashlib.sha256(data).hexdigest()


def write_json(path, data):
    path.write_text(
        json.dumps(data, indent=2),
        encoding="utf-8"
    )


def next_flying_day(today):
    """Return next weekday, skipping weekends."""

    day = today + timedelta(days=1)

    while day.weekday() >= 5:
        day += timedelta(days=1)

    return day


def target_dates(now, override):
    """Today plus seven days, or one explicitly selected date."""

    if override:
        return [
            datetime.strptime(
                override, "%Y-%m-%d"
            ).date().isoformat()
        ]

    return [
        (now.date() + timedelta(days=n)).isoformat()
        for n in range(LOOKAHEAD_DAYS + 1)
    ]


def should_check_date(now, day, override):
    """
    Check today, tomorrow, and the next flying day every run.
    Check more distant dates once per hour.

    The next flying day includes Monday when today is Friday.
    """

    if override:
        return True

    target = datetime.strptime(
        day, "%Y-%m-%d"
    ).date()

    distance = (target - now.date()).days

    if distance <= 1:
        return True

    if target == next_flying_day(now.date()):
        return True

    return now.minute < DISTANT_CHECK_MINUTE


def check_schedule(
    session,
    verify,
    identifier,
    info,
    day,
    name,
    force
):
    url = schedule_url(identifier, info, day)

    if url is None:
        return "endpoint_unconfigured"

    parsed_url = urlparse(url)

    if (
        parsed_url.scheme != "https"
        or parsed_url.hostname != HOST
    ):
        return "invalid_endpoint"

    folder = OUTPUT / identifier / day
    pdf_path = folder / "original_schedule.pdf"
    json_path = folder / "full_schedule.json"
    status_path = folder / "status.json"

    # Always recheck the selected CNATRA schedule.
    # A previously saved PDF may have been revised.

    try:
        response = session.get(
            url,
            timeout=(15, 45),
            verify=verify
        )

        if response.status_code in (404, 410):
            return "not_published"

        response.raise_for_status()

        data = response.content

        if not data.startswith(b"%PDF-"):
            return "invalid_pdf_response"

    except requests.RequestException as exc:
        print(
            f"ERROR {identifier} {day}: "
            f"{type(exc).__name__}: {exc}"
        )
        return "retry_needed"

    new_hash = file_hash(data)

    # Unchanged PDFs require no parsing or repository commit.
    if not force and pdf_path.exists() and json_path.exists():
        try:
            old_hash = file_hash(pdf_path.read_bytes())

            if old_hash == new_hash and current_assignments(json.loads(json_path.read_text()), identifier):
                return "unchanged"

        except (OSError, ValueError):
            pass

    previous_exists = pdf_path.exists()

    try:
        parsed, full_text = extract_pdf(data, day, identifier)

    except Exception as exc:
        print(
            f"ERROR parsing {identifier} {day}: "
            f"{type(exc).__name__}: {exc}"
        )
        return "retry_needed"

    metadata = {
        "schedule_id": identifier,
        "schedule_name": info.get("name", identifier),
        "wing": info["wing"],
        "schedule_date": day,
        "source_url": url,
        "retrieved_at": datetime.now(UTC).isoformat(),
        "pages_read": len(parsed["pages"]),
        "table_count": len(parsed["tables"]),
        "text_record_count": len(parsed["records"]),
        "pdf_sha256": new_hash
    }

    folder.mkdir(parents=True, exist_ok=True)

    pdf_path.write_bytes(data)

    write_json(
        json_path,
        {"metadata": metadata, **parsed}
    )

    (folder / "full_schedule.txt").write_text(
        full_text,
        encoding="utf-8"
    )

    if name:
        matches = search_records(parsed, name)

        write_json(
            folder / "schedule_results.json",
            {
                "metadata": metadata,
                "search_name": name,
                "match_count": len(matches),
                "matches": matches
            }
        )

    write_json(
        status_path,
        {
            "status": "downloaded",
            **metadata
        }
    )

    if previous_exists:
        return "revised"

    return "downloaded"


def backfill_assignments(squadrons, today):
    start = (today - timedelta(days=29)).isoformat()
    end = (today + timedelta(days=LOOKAHEAD_DAYS)).isoformat()
    errors = []
    processed = 0
    for identifier in squadrons:
        for archive in sorted((OUTPUT / identifier).glob("*/full_schedule.json")):
            if not start <= archive.parent.name <= end:
                continue
            try:
                data = json.loads(archive.read_text())
                if current_assignments(data, identifier):
                    continue
                data["assignments"] = schedule_assignments(archive.with_name("original_schedule.pdf").read_bytes(), archive.parent.name, identifier)
                write_json(archive, data)
                processed += 1
            except Exception as error:
                errors.append(f"{identifier}/{archive.parent.name}: {error}")
    print(f"Backfilled {processed} schedules")
    if errors:
        print("\n".join(errors))
        return 1
    return 0


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--squadron",
        default="all"
    )

    parser.add_argument(
        "--date",
        default=""
    )

    parser.add_argument(
        "--scheduled-poll", action="store_true",
        help="Run the half-hour GitHub fallback independently of runner start-minute delays."
    )

    parser.add_argument(
        "--name",
        default=""
    )

    parser.add_argument(
        "--force",
        action="store_true"
    )

    parser.add_argument("--backfill-assignments", action="store_true")
    args = parser.parse_args()

    config = json.loads(
        (ROOT / "squadrons.json").read_text(
            encoding="utf-8"
        )
    )

    squadrons = config["squadrons"]

    if args.squadron != "all":
        if args.squadron not in squadrons:
            parser.error("Unknown schedule identifier")

        selected = {
            args.squadron: squadrons[args.squadron]
        }
    else:
        selected = squadrons

    now = datetime.now(TZ)
    if args.backfill_assignments:
        raise SystemExit(backfill_assignments(selected, now.date()))

    print("=" * 60)
    print("FLIGHTLINE CNATRA SCHEDULE CHECK")
    print("=" * 60)
    print(f"Central time: {now.isoformat()}")
    print(f"UTC time: {datetime.now(UTC).isoformat()}")
    print(f"Squadrons selected: {len(selected)}")
    print(f"Manual date: {args.date or 'automatic'}")
    print(f"Force reprocess: {args.force}")
    print(f"Monitoring mode: {monitoring_description(now)}")

    allowed = (MONITOR_START <= now.hour <= MONITOR_END if args.scheduled_poll
               else automatic_check_allowed(now))
    if not args.date and not allowed:
        print("CHECK SKIPPED: outside monitoring interval")
        print("Total checked: 0")
        print("New schedules: 0")
        print("Revised schedules: 0")
        print("Unchanged schedules: 0")
        print("Not published: 0")
        print("Retries needed: 0")
        return

    dates = target_dates(now, args.date)

    selected_dates = [
        day for day in dates
        if args.scheduled_poll or should_check_date(now, day, args.date)
    ]

    print(f"Dates in lookahead: {', '.join(dates)}")
    print(f"Dates checked this run: {', '.join(selected_dates)}")

    if not args.date:
        print(
            "Next flying day: "
            f"{next_flying_day(now.date()).isoformat()}"
        )

    print(
        "Maximum squadron-date checks: "
        f"{len(selected) * len(selected_dates)}"
    )

    outcomes = {}
    counts = Counter()

    with tempfile.TemporaryDirectory() as temp:
        try:
            verify = trust_bundle(temp)

        except Exception as exc:
            print(
                "HTTPS trust setup failed: "
                f"{type(exc).__name__}: {exc}"
            )
            raise SystemExit(1)

        with requests.Session() as session:
            session.headers.update({
                "User-Agent": "FlightLine-CNATRA-Schedule-Checker/1.0",
                "Cache-Control": "no-cache"
            })

            for identifier, info in selected.items():
                for day in selected_dates:
                    key = f"{identifier}/{day}"

                    try:
                        result = check_schedule(
                            session,
                            verify,
                            identifier,
                            info,
                            day,
                            args.name,
                            args.force
                        )

                    except Exception as exc:
                        print(
                            f"ERROR {key}: "
                            f"{type(exc).__name__}: {exc}"
                        )
                        result = "retry_needed"

                    outcomes[key] = result
                    counts[result] += 1

                    print(f"{key}: {result}")


    (ROOT / "flightline_notification_events.json").write_text(
        json.dumps({
            key: status for key, status in outcomes.items()
            if status in ("downloaded", "revised")
        }, indent=2),
        encoding="utf-8"
    )

    print("\n" + "=" * 60)
    print("SCHEDULE CHECK SUMMARY")
    print("=" * 60)

    for status, count in sorted(counts.items()):
        print(f"{status}: {count}")

    print(f"Total checked: {len(outcomes)}")
    print(f"New schedules: {counts['downloaded']}")
    print(f"Revised schedules: {counts['revised']}")
    print(f"Unchanged schedules: {counts['unchanged']}")
    print(f"Not published: {counts['not_published']}")
    print(f"Retries needed: {counts['retry_needed']}")

    print("\nDetailed results:")
    print(json.dumps(outcomes, indent=2))


if __name__ == "__main__":
    main()
