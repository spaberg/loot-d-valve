import argparse
import bisect
import csv
import json
import os
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, IO


@dataclass
class JsonRecord:
    appid: str
    raw: str


@dataclass
class CsvRecord:
    appid: str
    values: list[str]


@dataclass
class DataFiles:
    json_records: list[JsonRecord]
    csv_header: list[str]
    csv_records: list[CsvRecord]
    invalid_json: int = 0
    invalid_csv: int = 0
    duplicate_json: int = 0
    duplicate_csv: int = 0


def canonical_appid(value: Any) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value) if value > 0 else None
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        try:
            number = int(value)
        except ValueError:
            return None
        if number > 0 and str(number) == value:
            return value
    return None


def read_data(jsonl_path: Path, csv_path: Path) -> DataFiles:
    json_records: list[JsonRecord] = []
    seen_json: set[str] = set()
    invalid_json = 0
    duplicate_json = 0

    with jsonl_path.open(encoding="utf-8") as source:
        for line in source:
            raw = line.rstrip("\r\n")
            try:
                record = json.loads(raw)
            except json.JSONDecodeError:
                invalid_json += 1
                continue
            if not isinstance(record, dict):
                invalid_json += 1
                continue
            appid = canonical_appid(record.get("appid"))
            if appid is None:
                invalid_json += 1
                continue
            if appid in seen_json:
                duplicate_json += 1
                continue
            seen_json.add(appid)
            json_records.append(JsonRecord(appid, raw))

    with csv_path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.reader(source, strict=True)
        try:
            header = next(reader)
        except StopIteration as error:
            raise ValueError(f"{csv_path} is empty; a CSV header is required.") from error
        except csv.Error as error:
            raise ValueError(f"Could not parse {csv_path} header: {error}") from error
        if (
            not header
            or any(not name for name in header)
            or len(set(header)) != len(header)
            or "appid" not in header
        ):
            raise ValueError(
                f"{csv_path} must have unique, non-empty column names including 'appid'."
            )

        appid_column = header.index("appid")
        csv_records: list[CsvRecord] = []
        seen_csv: set[str] = set()
        invalid_csv = 0
        duplicate_csv = 0
        try:
            for values in reader:
                if len(values) != len(header):
                    invalid_csv += 1
                    continue
                appid = canonical_appid(values[appid_column])
                if appid is None:
                    invalid_csv += 1
                    continue
                if appid in seen_csv:
                    duplicate_csv += 1
                    continue
                seen_csv.add(appid)
                csv_records.append(CsvRecord(appid, values))
        except csv.Error as error:
            raise ValueError(f"Could not parse {csv_path}: {error}") from error

    return DataFiles(
        json_records=json_records,
        csv_header=header,
        csv_records=csv_records,
        invalid_json=invalid_json,
        invalid_csv=invalid_csv,
        duplicate_json=duplicate_json,
        duplicate_csv=duplicate_csv,
    )


def longest_common_appids(
    json_records: list[JsonRecord],
    csv_records: list[CsvRecord],
) -> list[str]:
    json_positions = {record.appid: index for index, record in enumerate(json_records)}
    candidates = [
        (json_positions[record.appid], record.appid)
        for record in csv_records
        if record.appid in json_positions
    ]

    tails: list[int] = []
    tail_candidate_indexes: list[int] = []
    predecessors = [-1] * len(candidates)
    for candidate_index, (json_position, _) in enumerate(candidates):
        tail_index = bisect.bisect_left(tails, json_position)
        if tail_index == len(tails):
            tails.append(json_position)
            tail_candidate_indexes.append(candidate_index)
        else:
            tails[tail_index] = json_position
            tail_candidate_indexes[tail_index] = candidate_index
        if tail_index:
            predecessors[candidate_index] = tail_candidate_indexes[tail_index - 1]

    if not tail_candidate_indexes:
        return []

    selected: list[str] = []
    candidate_index = tail_candidate_indexes[-1]
    while candidate_index != -1:
        selected.append(candidates[candidate_index][1])
        candidate_index = predecessors[candidate_index]
    selected.reverse()
    return selected


def write_atomically(path: Path, write_content: Callable[[IO[str]], None]) -> None:
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as target:
            temporary_path = Path(target.name)
            write_content(target.file)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()


def validate_data(jsonl_path: Path, csv_path: Path, repair: bool = False) -> bool:
    data = read_data(jsonl_path, csv_path)
    common_appids = set(longest_common_appids(data.json_records, data.csv_records))
    kept_json = [record for record in data.json_records if record.appid in common_appids]
    kept_csv = [record for record in data.csv_records if record.appid in common_appids]

    removed_json_order = len(data.json_records) - len(kept_json)
    removed_csv_order = len(data.csv_records) - len(kept_csv)
    changed = any(
        (
            data.invalid_json,
            data.invalid_csv,
            data.duplicate_json,
            data.duplicate_csv,
            removed_json_order,
            removed_csv_order,
        )
    )

    print(
        "Data health: "
        f"JSONL rows={len(data.json_records)}, CSV rows={len(data.csv_records)}, "
        f"common in order={len(common_appids)}."
    )
    if not changed:
        print("Both files are healthy; AppIDs are unique and in the same order.")
        return True

    print(
        "Rows to remove: "
        f"JSONL invalid={data.invalid_json}, duplicate={data.duplicate_json}, "
        f"out of order/missing counterpart={removed_json_order}; "
        f"CSV invalid={data.invalid_csv}, duplicate={data.duplicate_csv}, "
        f"out of order/missing counterpart={removed_csv_order}."
    )
    if not repair:
        print("Check only: no files were changed.")
        return False

    csv_header = data.csv_header

    def write_json(target: IO[str]) -> None:
        for record in kept_json:
            target.write(record.raw + "\n")

    def write_csv(target: IO[str]) -> None:
        writer = csv.writer(target, lineterminator="\n")
        writer.writerow(csv_header)
        writer.writerows(record.values for record in kept_csv)

    write_atomically(jsonl_path, write_json)
    write_atomically(csv_path, write_csv)
    print(f"Removed invalid rows and retained {len(common_appids)} matching AppIDs.")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Check the Steam JSONL and CSV data files, or repair them."
    )
    data_dir = Path(__file__).resolve().parents[1] / "analysis"
    parser.add_argument(
        "--jsonl",
        type=Path,
        default=data_dir / "steam_apps.jsonl",
        help="JSONL file (default: analysis/steam_apps.jsonl)",
    )
    parser.add_argument(
        "--csv",
        type=Path,
        default=data_dir / "steam_apps_flat.csv",
        help="CSV file (default: analysis/steam_apps_flat.csv)",
    )
    parser.add_argument(
        "--repair",
        action="store_true",
        help="remove invalid rows and align both files to their largest shared AppID sequence",
    )
    args = parser.parse_args()

    try:
        if args.jsonl.resolve() == args.csv.resolve():
            raise ValueError("The JSONL and CSV paths must refer to different files.")
        healthy = validate_data(args.jsonl, args.csv, repair=args.repair)
    except (OSError, UnicodeError, ValueError) as error:
        print(f"Data validation failed: {error}", file=sys.stderr)
        return 2
    return 0 if healthy else 1


if __name__ == "__main__":
    raise SystemExit(main())
