# Loot (scrape) the valve (Steam) using SteamDB!
This is a Steam game scraper that uses SteamDB to filter games and the Steam API to retrieve data about those games.

## Installation
1. Install [Python 3.14 or later](https://www.python.org/downloads/) and [uv](https://docs.astral.sh/uv/getting-started/installation/).
2. Clone this repository and change into its directory.
3. Install the project and its dependencies:

   ```bash
   uv sync
   ```

The `loot` CLI is intended to be used from this repository checkout. Its command implementations are kept in `scripts/` and are not installed as package modules.

## How do I use this thing?
1. Open https://steamdb.info/instantsearch/ and search for the type of games you want to scrape using the filters. Keep the number of games below 100,000 to avoid long scrape times and potential blocking by SteamDB. This tool has not been tested with more than 100,000 games.
2. Inspect the page (right click -> Inspect or ctrl + shift + i) and open the network tab.  
3. Refresh the page to capture the traffic.  
4. Search for `algolia-agent` and right click the request that appears. Select "Copy" -> "Copy as cURL (bash or POSIX)".

![Browser network panel showing how to copy an Algolia request as cURL](figures/inspect.png)  

5. Run `uv run loot db` to read the cURL command from the clipboard, or pass a saved cURL file with `uv run loot db path/to/request.txt`.
   This writes the unique AppIDs to `analysis/appids.txt` by default.
6. Run `uv run loot steam` to retrieve game details from the Steam API for the AppIDs in `analysis/appids.txt`.
   This writes `analysis/steam_apps.jsonl` and `analysis/steam_apps_flat.csv` and skips AppIDs already present in those files. If the scrape is interrupted, rerun the same command to continue where it left off without starting over.
7. Review the data in the `analysis/` directory and create your own analysis scripts to extract the information you want.

### Optional: Validate the scraped data
Run `uv run loot validate` to check all generated data files. Add `--repair` to remove invalid or unmatched rows.

### Full command usage
```bash
uv run loot --help
uv run loot db [input_file] [-o OUTPUT | --output OUTPUT] [--verbose] [-h | --help]
uv run loot steam [appid_file] [--delay SECONDS] [--min-delay SECONDS] [--max-delay SECONDS] [--reset-learned-delay] [-h | --help]
uv run loot validate [--jsonl PATH] [--csv PATH] [--repair] [-h | --help]
```

- `loot --help` — Displays the available commands.
- `loot db` — Reads a copied SteamDB Algolia cURL request from the clipboard or a text file and writes AppIDs to `analysis/appids.txt`.
- `loot steam` — Retrieves Steam game data for AppIDs in a text file, defaulting to `analysis/appids.txt`.
- `loot validate` — Checks the generated JSONL and CSV data files. Add `--repair` to remove invalid or unmatched rows.

The Steam scraper has a delay between requests to avoid getting blocked. If you want to scrape a lot of games (10K+), it is recommended to run the scraper in the background or over night.

### SteamDB scraping warning
SteamDB's [FAQ](https://steamdb.info/faq/#can-i-use-auto-refreshing-plugins-or-automatically-scrape-crawl-steamdb) says that scraping and crawling SteamDB are not allowed and may result in an automatic ban. The `loot db` command sends automated requests to SteamDB's Algolia search service to collect AppIDs, so using it conflicts with SteamDB's stated policy.

This project is unofficial and is not affiliated with SteamDB or Valve. Use `loot db` at your own risk; the author accepts no responsibility for consequences resulting from use of this software.

### Saved data columns
The Steam scraper writes the following 40 columns to `analysis/steam_apps_flat.csv`, in this order:

| Field | Type |
|---|---|
| `appid` | integer |
| `name` | text |
| `type` | text |
| `developers` | pipe-separated text |
| `publishers` | pipe-separated text |
| `release_date` | text |
| `coming_soon` | true/false |
| `is_free` | true/false |
| `currency` | text |
| `price_initial_usd` | decimal |
| `price_final_usd` | decimal |
| `discount_percent` | integer |
| `win` | true/false |
| `mac` | true/false |
| `linux` | true/false |
| `required_age` | integer |
| `controller_support` | text |
| `genres` | pipe-separated text |
| `categories` | pipe-separated text |
| `user_tags` | pipe-separated text |
| `supported_languages` | pipe-separated text |
| `supported_languages_count` | integer |
| `metacritic_score` | integer |
| `achievements_total` | integer |
| `recommendations_total` | integer |
| `review_summary_desc` | text |
| `review_count` | integer |
| `positive_review_pct` | integer |
| `dlc_count` | integer |
| `dlc_ids` | pipe-separated integers |
| `packages` | pipe-separated integers |
| `website` | text |
| `content_descriptor_ids` | pipe-separated integers |
| `content_descriptor_notes` | text |
| `short_description` | text |
| `about_the_game_text` | text |
| `about_word_count` | integer |
| `has_ai_disclosure` | true/false |
| `ai_disclosure_text` | text |
| `ai_third_party_service` | text |

`analysis/steam_apps.jsonl` contains all of the CSV fields above plus `about_the_game_html`, which is excluded from the flat CSV.

List-valued fields in the CSV are separated with `|`. The JSONL file preserves lists and HTML as their native JSON values.

## Planned improvements
- Make setup easier by reviewing the dependencies, required tools, and Python version requirements.

## License
This project is licensed under the GNU Affero General Public License which means that you can use, modify, and distribute the software freely, but any derivative works must also be licensed under the same terms. See the LICENSE file for more details.
