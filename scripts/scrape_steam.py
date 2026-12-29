import argparse
import csv
import json
import math
import re
import sys
import tempfile
import time
from pathlib import Path
from bs4 import BeautifulSoup
from curl_cffi import requests


ANALYSIS_DIR = Path(__file__).resolve().parents[1] / "analysis"
DEFAULT_DELAY_SECONDS = 1.5
DEFAULT_MINIMUM_DELAY_SECONDS = 0.1
MAX_DELAY_SECONDS = 10.0
RATE_LIMIT_COOLDOWN_SECONDS = 180.0
NON_RATE_LIMIT_MAX_ATTEMPTS = 3
NON_RATE_LIMIT_RETRY_DELAY_SECONDS = 10.0
SUCCESSFUL_REQUESTS_BEFORE_DELAY_REDUCTION = 100


def round_delay(seconds: float) -> float:
    return math.floor(seconds * 10 + 0.5) / 10


def rate_limit_state_path() -> Path:
    return ANALYSIS_DIR / "steam-rate-limit.json"


def load_rate_limit_state(state_path: Path) -> tuple[float | None, float | None]:
    if not state_path.exists():
        return None, None

    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError(f"Could not read rate-limit state at {state_path}: {error}") from error

    if not isinstance(state, dict):
        raise ValueError(f"Invalid rate-limit state at {state_path}")

    floor = state.get("rate_limit_floor_seconds", state.get("minimum_delay_seconds"))
    estimate = state.get("estimated_delay_seconds")
    values = (floor, estimate)
    if floor is None or any(
        value is not None
        and (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value < 0
        )
        for value in values
    ):
        raise ValueError(f"Invalid rate-limit state at {state_path}")
    if estimate is not None and estimate < floor:
        raise ValueError(f"Invalid rate-limit estimate at {state_path}")

    return float(floor), float(estimate) if estimate is not None else None


def save_rate_limit_state(state_path: Path, floor: float, estimate: float) -> None:
    existing_floor, _ = load_rate_limit_state(state_path)
    if existing_floor is not None:
        floor = max(floor, existing_floor)
    floor = round_delay(floor)
    estimate = round_delay(max(estimate, floor))

    state_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=state_path.parent,
            prefix=f".{state_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as state_file:
            temporary_path = Path(state_file.name)
            json.dump(
                {
                    "rate_limit_floor_seconds": floor,
                    "estimated_delay_seconds": estimate,
                },
                state_file,
            )
            state_file.write("\n")
        temporary_path.replace(state_path)
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()


class AdaptiveDelay:
    def __init__(
        self,
        initial: float = DEFAULT_DELAY_SECONDS,
        minimum: float = DEFAULT_MINIMUM_DELAY_SECONDS,
        maximum: float = MAX_DELAY_SECONDS,
    ) -> None:
        if minimum < 0:
            raise ValueError("Minimum delay cannot be negative.")
        if maximum < minimum:
            raise ValueError("Maximum delay must be greater than or equal to minimum delay.")
        self.minimum = minimum
        self.maximum = maximum
        self.current = min(max(round_delay(initial), minimum), maximum)
        self._successful_requests = 0

    def record(
        self,
        succeeded: bool,
        rate_limited: bool = False,
    ) -> None:
        if rate_limited:
            self.minimum = min(
                self.maximum,
                max(self.minimum, round_delay(self.current) + 0.1),
            )
            self.current = min(self.maximum, round_delay(self.current * 2))
        elif succeeded and self.current > self.minimum:
            self._successful_requests += 1
            if self._successful_requests == SUCCESSFUL_REQUESTS_BEFORE_DELAY_REDUCTION:
                self._successful_requests = 0
                maximum_next_delay = round_delay(self.current - 0.1)
                midpoint_delay = math.ceil((self.current + self.minimum) * 5) / 10
                self.current = max(
                    self.minimum,
                    min(midpoint_delay, maximum_next_delay),
                )

    def wait(self) -> None:
        if self.current > 0:
            time.sleep(self.current)


def is_rate_limited_error(error: Exception) -> bool:
    for candidate in (error, getattr(error, "response", None)):
        if getattr(candidate, "status_code", None) == 429:
            return True
    return bool(re.search(r"\b429\b", str(error)))


def create_session() -> requests.Session:
    session = requests.Session(impersonate="chrome")
    # Pre-set Steam age-gate cookies so mature-rated store pages do not redirect
    session.cookies.update({
        "birthtime": "568022401",
        "lastagecheckage": "1-0-1988",
        "wants_mature_content": "1",
    })
    session.headers.update({
        "Accept-Language": "en-US,en;q=0.9",
    })
    return session


# General parsing helpers
def clean_html_to_text(html_fragment: str) -> str:
    if not html_fragment:
        return ""
    soup = BeautifulSoup(html_fragment, "html.parser")
    for br in soup.find_all("br"):
        br.replace_with("\n")
    text = soup.get_text(separator="\n")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def parse_languages(raw_html: str) -> list[str]:
    if not raw_html:
        return []
    soup = BeautifulSoup(raw_html, "html.parser")
    for sup in soup.find_all("sup"):
        sup.decompose()
    cleaned = soup.get_text()
    cleaned = cleaned.replace("languages with full audio support", "")
    return [lang.strip(" *") for lang in cleaned.split(",") if lang.strip(" *")]


# Store page HTML parsing
def extract_ai_disclosure(soup: BeautifulSoup) -> dict:
    heading = soup.find(
        lambda tag: tag.name in ("h2", "h3")
        and "ai generated content disclosure" in tag.get_text(strip=True).lower()
    )
    if not heading:
        return {
            "has_ai_disclosure": False,
            "ai_disclosure_text": None,
            "ai_third_party_service": None,
        }

    container = heading.find_parent("div", class_="game_page_autocollapse") or heading.parent
    container_copy = BeautifulSoup(str(container), "html.parser")

    for tag in container_copy.find_all(["h2", "h3", "script", "style"]):
        tag.decompose()

    # Strip Steam's collapsible "READ MORE" UI control if present
    for read_more in container_copy.find_all(string=re.compile(r"^\s*READ MORE\s*$", re.I)):
        if read_more.parent:
            read_more.parent.decompose()

    raw_text = container_copy.get_text(separator="\n")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in raw_text.splitlines()]
    lines = [line for line in lines if line]

    third_party_service = None
    filtered_lines = []
    boilerplate = "the developers describe how their game uses ai generated content like this:"

    for line in lines:
        lower = line.lower()
        if lower == boilerplate:
            continue
        if lower.startswith("connects to 3rd-party service for ai content generation:"):
            third_party_service = line.split(":", 1)[1].strip()
            continue
        filtered_lines.append(line)

    disclosure_text = "\n".join(filtered_lines).strip() or None
    return {
        "has_ai_disclosure": True,
        "ai_disclosure_text": disclosure_text,
        "ai_third_party_service": third_party_service,
    }


def extract_store_html_fields(
    html: str,
    include_about_fallback: bool = False,
) -> dict:
    soup = BeautifulSoup(html, "html.parser")

    tags = [
        tag.get_text(strip=True)
        for tag in soup.select(".popular_tags a.app_tag")
        if tag.get_text(strip=True)
    ]

    about_fallback_html = ""
    if include_about_fallback:
        about_div = soup.find("div", id="game_area_description")
        about_fallback_html = str(about_div) if about_div else ""

    review_summary_desc = None
    review_count = None
    positive_pct = None

    review_rows = soup.select(".user_reviews_summary_row")
    review_row = next(
        (
            row for row in review_rows
            if (subtitle := row.select_one(".subtitle"))
            and "english reviews" in subtitle.get_text(strip=True).lower()
        ),
        None,
    )
    if review_row is None:
        review_row = next(
            (
                row for row in review_rows
                if (subtitle := row.select_one(".subtitle"))
                and "all reviews" in subtitle.get_text(strip=True).lower()
            ),
            None,
        )

    if review_row is not None:
        summary_span = review_row.select_one(".game_review_summary")
        if summary_span:
            review_summary_desc = summary_span.get_text(strip=True)

        count_meta = review_row.select_one('meta[itemprop="reviewCount"]')
        count_text = count_meta.get("content") if count_meta else None
        if isinstance(count_text, str) and count_text.isdecimal():
            review_count = int(count_text)

        review_text = review_row.get("data-tooltip-html", "")
        if not isinstance(review_text, str) or not review_text:
            review_text = review_row.get_text(" ", strip=True)
        review_match = re.search(
            r"(\d+)%\s+of\s+(?:the\s+)?([\d,]+)",
            review_text,
        )
        if review_match:
            positive_pct = int(review_match.group(1))
            if review_count is None:
                review_count = int(review_match.group(2).replace(",", ""))

    ai_info = extract_ai_disclosure(soup)

    return {
        "user_tags": tags,
        "about_fallback_html": about_fallback_html,
        "review_summary_desc": review_summary_desc,
        "review_count": review_count,
        "positive_review_pct": positive_pct,
        **ai_info,
    }


# Appdetails API and Store page record assembly
def fetch_game_record(session: requests.Session, appid: int, cc: str = "us") -> dict:
    # Appdetails API response
    api_url = f"https://store.steampowered.com/api/appdetails?appids={appid}&cc={cc}&l=english"
    api_resp = session.get(api_url, timeout=20)
    api_resp.raise_for_status()
    api_payload = api_resp.json().get(str(appid), {})

    if not api_payload.get("success"):
        raise ValueError(f"Steam appdetails returned success=False for AppID {appid}")

    api_data = api_payload["data"]
    api_about_html = api_data.get("about_the_game")

    # Store page HTML response
    store_url = f"https://store.steampowered.com/app/{appid}/?cc={cc}&l=english"
    store_resp = session.get(store_url, timeout=20)
    store_resp.raise_for_status()
    store_data = extract_store_html_fields(
        store_resp.text,
        include_about_fallback=not api_about_html,
    )

    about_the_game_html = api_about_html or store_data["about_fallback_html"]
    about_the_game_text = clean_html_to_text(about_the_game_html)

    price_info = api_data.get("price_overview") or {}
    platforms = api_data.get("platforms") or {}
    release_info = api_data.get("release_date") or {}
    content_desc = api_data.get("content_descriptors") or {}
    languages = parse_languages(api_data.get("supported_languages", ""))

    return {
        "appid": appid,
        "name": api_data.get("name"),
        "type": api_data.get("type"),
        "developers": api_data.get("developers", []),
        "publishers": api_data.get("publishers", []),
        "release_date": release_info.get("date"),
        "coming_soon": release_info.get("coming_soon"),
        "is_free": api_data.get("is_free"),
        "currency": price_info.get("currency", "USD" if api_data.get("is_free") else None),
        "price_initial_usd": round(price_info["initial"] / 100, 2) if "initial" in price_info else (0.0 if api_data.get("is_free") else None),
        "price_final_usd": round(price_info["final"] / 100, 2) if "final" in price_info else (0.0 if api_data.get("is_free") else None),
        "discount_percent": price_info.get("discount_percent", 0),
        "win": platforms.get("windows", False),
        "mac": platforms.get("mac", False),
        "linux": platforms.get("linux", False),
        "required_age": api_data.get("required_age"),
        "controller_support": api_data.get("controller_support"),
        "genres": [g["description"] for g in api_data.get("genres", [])],
        "categories": [c["description"] for c in api_data.get("categories", [])],
        "user_tags": store_data["user_tags"],
        "supported_languages": languages,
        "supported_languages_count": len(languages),
        "metacritic_score": (api_data.get("metacritic") or {}).get("score"),
        "achievements_total": (api_data.get("achievements") or {}).get("total", 0),
        "recommendations_total": (api_data.get("recommendations") or {}).get("total", 0),
        "review_summary_desc": store_data["review_summary_desc"],
        "review_count": store_data["review_count"],
        "positive_review_pct": store_data["positive_review_pct"],
        "dlc_count": len(api_data.get("dlc", [])),
        "dlc_ids": api_data.get("dlc", []),
        "packages": api_data.get("packages", []),
        "website": api_data.get("website"),
        "content_descriptor_ids": content_desc.get("ids", []),
        "content_descriptor_notes": content_desc.get("notes"),
        "short_description": api_data.get("short_description"),
        "about_the_game_text": about_the_game_text,
        "about_the_game_html": about_the_game_html,
        "about_word_count": len(about_the_game_text.split()),
        "has_ai_disclosure": store_data["has_ai_disclosure"],
        "ai_disclosure_text": store_data["ai_disclosure_text"],
        "ai_third_party_service": store_data["ai_third_party_service"],
    }


# General input, output, and CLI
def load_existing_appids(jsonl_path: Path, csv_path: Path) -> set[str]:
    existing_appids: set[str] = set()
    if jsonl_path.exists():
        with jsonl_path.open(encoding="utf-8") as jf:
            for line in jf:
                try:
                    record = json.loads(line)
                    appid = record.get("appid") if isinstance(record, dict) else None
                except json.JSONDecodeError:
                    continue
                if appid is not None:
                    existing_appids.add(str(appid))

    if csv_path.exists():
        with csv_path.open(newline="", encoding="utf-8") as cf:
            existing_appids.update(
                row["appid"] for row in csv.DictReader(cf) if row.get("appid")
            )

    return existing_appids


def save_outputs(
    records: list[dict],
    jsonl_path: Path,
    csv_path: Path,
    existing_appids: set[str] | None = None,
) -> None:
    if existing_appids is None:
        existing_appids = load_existing_appids(jsonl_path, csv_path)

    new_records = []
    for rec in records:
        appid = str(rec["appid"])
        if appid not in existing_appids:
            existing_appids.add(appid)
            new_records.append(rec)

    if not new_records:
        return

    # Append new records to the JSONL file
    with jsonl_path.open("a", encoding="utf-8") as jf:
        for rec in new_records:
            jf.write(json.dumps(rec, ensure_ascii=False) + "\n")

    flat_rows = []
    for rec in new_records:
        row = {k: v for k, v in rec.items() if k != "about_the_game_html"}
        for key, val in row.items():
            if isinstance(val, list):
                row[key] = "|".join(str(x) for x in val)
            elif isinstance(val, str):
                row[key] = re.sub(r"[ \t]*(?:\r\n|\r|\n)+[ \t]*", " ", val)
        flat_rows.append(row)

    file_exists = csv_path.exists()
    with csv_path.open("a", newline="", encoding="utf-8") as cf:
        writer = csv.DictWriter(cf, fieldnames=list(flat_rows[0].keys()))
        if not file_exists:
            writer.writeheader()
        writer.writerows(flat_rows)


def load_appids(appid_file: Path) -> list[int]:
    appids: list[int] = []
    seen_appids: set[int] = set()

    lines = appid_file.read_text(encoding="utf-8").splitlines()
    for line_number, line in enumerate(lines, 1):
        value = line.strip()
        if not value:
            continue
        if not value.isdecimal() or int(value) <= 0:
            raise ValueError(
                f"{appid_file}:{line_number}: expected a positive numeric AppID, got {value!r}"
            )

        appid = int(value)
        if appid not in seen_appids:
            seen_appids.add(appid)
            appids.append(appid)

    if not appids:
        raise ValueError(f"No AppIDs found in {appid_file}")

    return appids


def render_progress(
    completed: int,
    total: int,
    delay_seconds: float,
    cooldown_seconds: int | None = None,
) -> str:
    width = 80
    percent = completed / total if total else 1.0
    displayed_percent = completed * 100 // total if total else 100
    filled = int(width * percent)
    bar = "#" * filled + "-" * (width - filled)
    progress = (
        f"\r{completed}/{total} [{bar}] {displayed_percent:3d}% "
        f"delay: {delay_seconds:.1f}s"
    )
    if cooldown_seconds is not None:
        progress += f" | retry in {cooldown_seconds}s"
    return progress


def wait_with_countdown(
    seconds: int,
    completed: int,
    total: int,
    delay_seconds: float,
) -> str:
    progress = render_progress(completed, total, delay_seconds)
    longest_line = len(progress) - 1
    for remaining in range(seconds, 0, -1):
        progress = render_progress(completed, total, delay_seconds, remaining)
        line = progress[1:]
        longest_line = max(longest_line, len(line))
        sys.stderr.write("\r" + line + " " * (longest_line - len(line)))
        sys.stderr.flush()
        time.sleep(1)

    progress = render_progress(completed, total, delay_seconds)
    line = progress[1:]
    sys.stderr.write("\r" + line + " " * (longest_line - len(line)))
    sys.stderr.write(progress)
    sys.stderr.flush()
    return progress


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Scrape Steam app details for AppIDs in a text file."
    )
    parser.add_argument(
        "appid_file",
        nargs="?",
        type=Path,
        default=ANALYSIS_DIR / "appids.txt",
        help="text file containing one AppID per line (default: analysis/appids.txt)",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=None,
        help="initial delay between requests in seconds (default: 1.5)",
    )
    parser.add_argument(
        "--min-delay",
        type=float,
        default=DEFAULT_MINIMUM_DELAY_SECONDS,
        help="minimum adaptive delay in seconds (default: 0.1)",
    )
    parser.add_argument(
        "--max-delay",
        type=float,
        default=MAX_DELAY_SECONDS,
        help="maximum adaptive delay in seconds (default: 10)",
    )
    parser.add_argument(
        "--reset-learned-delay",
        action="store_true",
        help="clear the locally saved minimum delay learned from 429 responses",
    )
    args = parser.parse_args()

    state_path = rate_limit_state_path()
    if args.reset_learned_delay:
        try:
            state_path.unlink(missing_ok=True)
        except OSError as error:
            parser.error(f"Could not clear learned delay at {state_path}: {error}")

    try:
        learned_minimum, estimated_delay = load_rate_limit_state(state_path)
    except ValueError as error:
        parser.error(str(error))

    minimum_delay = max(
        args.min_delay,
        learned_minimum if learned_minimum is not None else args.min_delay,
    )
    initial_delay = (
        estimated_delay if estimated_delay is not None else DEFAULT_DELAY_SECONDS
    )
    if args.delay is not None:
        initial_delay = args.delay
    if args.max_delay < minimum_delay:
        parser.error(
            f"--max-delay ({args.max_delay:g}) must be greater than or equal to "
            f"--min-delay ({minimum_delay:g})."
        )
    if (
        args.delay is None
        and estimated_delay is not None
        and args.max_delay < estimated_delay
    ):
        parser.error(
            f"--max-delay ({args.max_delay:g}) is below the saved estimate "
            f"({estimated_delay:g}) from {state_path}; increase --max-delay or "
            "use --reset-learned-delay."
        )
    if (
        args.delay is not None
        and learned_minimum is not None
        and learned_minimum >= args.min_delay
        and args.delay < learned_minimum
    ):
        print(
            f"Requested --delay {args.delay:g}s is below the saved rate-limit "
            f"floor ({learned_minimum:g}s); using {minimum_delay:g}s. Use "
            "--reset-learned-delay to clear it.",
            file=sys.stderr,
        )

    try:
        adaptive_delay = AdaptiveDelay(
            initial=initial_delay,
            minimum=minimum_delay,
            maximum=args.max_delay,
        )
    except ValueError as error:
        parser.error(str(error))

    appids = load_appids(args.appid_file)
    ANALYSIS_DIR.mkdir(parents=True, exist_ok=True)
    jsonl_path = ANALYSIS_DIR / "steam_apps.jsonl"
    csv_path = ANALYSIS_DIR / "steam_apps_flat.csv"
    existing_appids = load_existing_appids(jsonl_path, csv_path)
    pending_appids = [appid for appid in appids if str(appid) not in existing_appids]
    if not pending_appids:
        print("All AppIDs in the input file have already been scraped.")
        return

    session = create_session()
    total = len(appids)
    completed = total - len(pending_appids)
    progress = render_progress(completed, total, adaptive_delay.current)
    sys.stderr.write(progress)
    sys.stderr.flush()

    for appid in pending_appids:
        record = None
        attempt = 0
        non_rate_limit_failures = 0
        while record is None:
            try:
                record = fetch_game_record(session, appid=appid)
            except Exception as error:
                rate_limited = is_rate_limited_error(error)
                if rate_limited:
                    adaptive_delay.record(succeeded=False, rate_limited=True)
                    cooldown_seconds = int(RATE_LIMIT_COOLDOWN_SECONDS)
                    learned_minimum = adaptive_delay.minimum
                    save_rate_limit_state(
                        state_path,
                        adaptive_delay.minimum,
                        adaptive_delay.current,
                    )
                message = str(error).replace("\r", " ").replace("\n", " ")
                sys.stderr.write("\r" + " " * (len(progress) - 1) + "\r")
                if rate_limited:
                    outcome = f"waiting {cooldown_seconds} seconds, then retrying"
                else:
                    non_rate_limit_failures += 1
                    outcome = (
                        f"retrying after {NON_RATE_LIMIT_RETRY_DELAY_SECONDS:g} seconds"
                        if non_rate_limit_failures < NON_RATE_LIMIT_MAX_ATTEMPTS
                        else "skipping"
                    )
                print(
                    f"Error for AppID {appid} (attempt {attempt + 1}): "
                    f"{type(error).__name__}: {message}; {outcome}.",
                    file=sys.stderr,
                )
                progress = render_progress(completed, total, adaptive_delay.current)
                sys.stderr.write(progress)
                sys.stderr.flush()

                if rate_limited:
                    progress = wait_with_countdown(
                        cooldown_seconds,
                        completed,
                        total,
                        adaptive_delay.current,
                    )
                    attempt += 1
                    continue
                if non_rate_limit_failures < NON_RATE_LIMIT_MAX_ATTEMPTS:
                    time.sleep(NON_RATE_LIMIT_RETRY_DELAY_SECONDS)
                    attempt += 1
                    continue
                break
            else:
                adaptive_delay.record(succeeded=True)
                if learned_minimum is not None:
                    save_rate_limit_state(
                        state_path,
                        adaptive_delay.minimum,
                        adaptive_delay.current,
                    )

        if record is not None:
            try:
                save_outputs([record], jsonl_path, csv_path, existing_appids)
            except Exception as error:
                message = str(error).replace("\r", " ").replace("\n", " ")
                sys.stderr.write("\r" + " " * (len(progress) - 1) + "\r")
                print(
                    f"Error saving AppID {appid}: {type(error).__name__}: {message}.",
                    file=sys.stderr,
                )

        completed += 1
        progress = render_progress(completed, total, adaptive_delay.current)
        sys.stderr.write(progress)
        sys.stderr.flush()
        adaptive_delay.wait()
    sys.stderr.write("\n")
    sys.stderr.flush()


if __name__ == "__main__":
    main()
