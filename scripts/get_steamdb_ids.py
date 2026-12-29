from __future__ import annotations

import argparse
import copy
import json
import shlex
import sys
import urllib.error
import urllib.request
from decimal import Decimal, ROUND_FLOOR
from pathlib import Path
from typing import Any, Callable


ANALYSIS_DIR = Path(__file__).resolve().parents[1] / "analysis"
PAGE_SIZE = 1000
PAGINATION_LIMIT = 5000
SCORE_STEP = Decimal("0.001")
IGNORED_HEADERS = {"accept-encoding", "connection", "content-length", "host"}


def parse_posix_curl(raw: str) -> tuple[str, dict[str, str], dict[str, Any]]:
    try:
        tokens = shlex.split(raw.replace("\r\n", "\n"), posix=True)
    except ValueError as error:
        raise ValueError("Could not parse the POSIX cURL command.") from error

    url = None
    body = None
    headers: dict[str, str] = {}
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.startswith("https://") and "algolia.net" in token.lower():
            url = token
        elif token in ("-H", "--header", "--data-raw", "--data", "--data-binary", "-d"):
            index += 1
            if index == len(tokens):
                raise ValueError(f"Missing value after {token}.")
            value = tokens[index]
            if token in ("-H", "--header"):
                name, separator, header_value = value.partition(":")
                if separator and name.strip().lower() not in IGNORED_HEADERS:
                    headers[name.strip()] = header_value.strip()
            else:
                body = value
        index += 1

    if not url or body is None:
        raise ValueError("The cURL command must include an Algolia URL and a JSON body.")
    if not any(name.lower() == "content-type" for name in headers):
        headers["Content-Type"] = "application/json"
    return url, headers, json.loads(body)


def read_clipboard() -> str:
    try:
        import tkinter
    except ImportError as error:
        raise RuntimeError("Save the cURL command to a file; tkinter is unavailable.") from error

    try:
        root = tkinter.Tk()
    except tkinter.TclError as error:
        raise RuntimeError("Could not access the clipboard; pass a cURL file instead.") from error

    root.withdraw()
    try:
        return root.clipboard_get()
    except tkinter.TclError as error:
        raise RuntimeError("Clipboard is empty; pass a cURL file instead.") from error
    finally:
        root.destroy()


def search_page(
    url: str, headers: dict[str, str], request_data: dict[str, Any], page: int
) -> dict[str, Any]:
    request_data = copy.deepcopy(request_data)
    request_data["page"] = page
    body = json.dumps({"requests": [request_data]}, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read())["results"][0]
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Algolia returned HTTP {error.code}: {detail}") from None
    except urllib.error.URLError as error:
        raise RuntimeError(f"Could not reach Algolia: {error.reason}") from None


def render_progress(completed: int, total: int) -> str:
    width = 80
    percent = min(completed / total, 1.0) if total else 1.0
    displayed_percent = min(completed * 100 // total, 100) if total else 100
    filled = int(width * percent)
    bar = "#" * filled + "-" * (width - filled)
    return f"\r{completed}/{total} [{bar}] {displayed_percent:3d}%"


def collect_pages(
    url: str,
    headers: dict[str, str],
    request_data: dict[str, Any],
    first_page: dict[str, Any],
    report_progress: Callable[[int], None],
) -> list[str]:
    ids = [str(hit["objectID"]) for hit in first_page["hits"]]
    report_progress(len(first_page["hits"]))
    for page in range(1, first_page["nbPages"]):
        result = search_page(url, headers, request_data, page)
        ids.extend(str(hit["objectID"]) for hit in result["hits"])
        report_progress(len(result["hits"]))
    return ids


def collect_score_range(
    url: str,
    headers: dict[str, str],
    request_data: dict[str, Any],
    low: Decimal,
    high: Decimal,
    verbose: bool,
    report_progress: Callable[[int], None],
) -> tuple[list[str], int]:
    base_request = copy.deepcopy(request_data)
    range_request = copy.deepcopy(base_request)
    numeric_filters = range_request.get("numericFilters")
    if not isinstance(numeric_filters, list):
        raise ValueError("The Algolia request has no numericFilters array.")
    numeric_filters.extend(
        [
            f"userScore>={format(low.normalize(), 'f')}",
            f"userScore<={format(high.normalize(), 'f')}",
        ]
    )

    first_page = search_page(url, headers, range_request, 0)
    hits = first_page["nbHits"]
    if hits > PAGINATION_LIMIT:
        if high - low <= SCORE_STEP:
            raise RuntimeError(
                f"userScore {low}-{high} still has {hits} hits and cannot be split further."
            )
        middle = ((low + high) / 2).quantize(SCORE_STEP, rounding=ROUND_FLOOR)
        right_low = middle + SCORE_STEP
        if middle < low or right_low > high:
            raise RuntimeError(f"Cannot split userScore range {low}-{high} without overlap.")
        if verbose:
            sys.stderr.write("\n")
            print(f"Splitting userScore {low}-{high}: {hits} hits", file=sys.stderr)
            report_progress(0)
        left_ids, left_hits = collect_score_range(
            url, headers, base_request, low, middle, verbose, report_progress
        )
        right_ids, right_hits = collect_score_range(
            url, headers, base_request, right_low, high, verbose, report_progress
        )
        return left_ids + right_ids, left_hits + right_hits

    ids = collect_pages(url, headers, range_request, first_page, report_progress)
    if verbose:
        sys.stderr.write("\n")
        print(
            f"userScore {low}-{high}: Algolia reports {hits}; "
            f"fetched {len(ids)} hits over {first_page['nbPages']} pages",
            file=sys.stderr,
        )
        report_progress(0)
    return ids, hits


def fetch_all_ids(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    verbose: bool = False,
) -> tuple[list[str], int]:
    request_data = copy.deepcopy(payload["requests"][0])
    request_data["attributesToRetrieve"] = ["objectID"]
    request_data["attributesToHighlight"] = []
    request_data["hitsPerPage"] = PAGE_SIZE
    request_data["facets"] = ["userScore"]
    request_data["maxValuesPerFacet"] = 1
    request_data["page"] = 0

    first_page = search_page(url, headers, request_data, 0)
    total_hits = first_page["nbHits"]
    fetched_hits = 0

    def report_progress(count: int) -> None:
        nonlocal fetched_hits
        fetched_hits += count
        sys.stderr.write(render_progress(fetched_hits, total_hits))
        sys.stderr.flush()

    report_progress(0)
    try:
        if total_hits <= PAGINATION_LIMIT:
            return collect_pages(
                url, headers, request_data, first_page, report_progress
            ), total_hits

        stats = first_page.get("facets_stats", {}).get("userScore")
        if not stats or stats.get("min") is None or stats.get("max") is None:
            raise RuntimeError("Algolia did not return numeric userScore min/max statistics.")
        low, high = Decimal(str(stats["min"])), Decimal(str(stats["max"]))
        if low >= high:
            raise RuntimeError(f"Algolia returned an unusable userScore range: {low}-{high}.")

        request_data.pop("facets", None)
        request_data.pop("maxValuesPerFacet", None)
        ids, covered_hits = collect_score_range(
            url, headers, request_data, low, high, verbose, report_progress
        )
        if covered_hits != total_hits:
            raise RuntimeError(
                f"userScore ranges cover {covered_hits} of {total_hits} hits; "
                "no output file was written."
            )
        return ids, total_hits
    finally:
        sys.stderr.write("\n")
        sys.stderr.flush()


def deduplicate_ids(ids: list[str]) -> list[str]:
    return list(dict.fromkeys(ids))


def main() -> int:
    parser = argparse.ArgumentParser(description="Export SteamDB Instant Search App IDs.")
    parser.add_argument("input_file", nargs="?", type=Path, help="File containing copied POSIX cURL.")
    parser.add_argument("-o", "--output", type=Path, default=ANALYSIS_DIR / "appids.txt")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    try:
        raw = args.input_file.read_text(encoding="utf-8-sig") if args.input_file else read_clipboard()
        url, headers, payload = parse_posix_curl(raw)
        raw_ids, total_hits = fetch_all_ids(url, headers, payload, args.verbose)
        ids = deduplicate_ids(raw_ids)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text("\n".join(ids) + ("\n" if ids else ""), encoding="utf-8")
    except (OSError, ValueError, RuntimeError, KeyError, IndexError, TypeError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1

    print(f"Saved {len(ids)} unique App IDs from {total_hits} Algolia hits to {args.output}.")
    duplicates = len(raw_ids) - len(ids)
    if duplicates:
        print(f"Removed {duplicates} duplicate IDs from overlapping ranges.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
