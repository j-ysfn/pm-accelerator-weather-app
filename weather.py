import csv
import json
import re
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import urlopen


# Look for weather.db beside this script, even if I run it from another folder.
DB_PATH = Path(__file__).with_name("weather.db")
CITY_CACHE_SIZE = 32
HISTORY_PAGE_SIZE = 10


class ReturnToMainMenu(Exception):
    pass


def read_input(prompt):
    value = input(f"{prompt.rstrip(': ')} (0 to return to the main menu): ")
    # Let 0 leave the whole flow, even when we're several prompts in.
    if value.strip() == "0":
        raise ReturnToMainMenu
    return value


def get_json(endpoint, params):
    # Build the part after the ? from the settings we picked. Spaces in "New York" work too.
    url = f"{endpoint}?{urlencode(params)}"
    with urlopen(url, timeout=15) as response:
        # This turns the JSON I saw in the browser into a Python dictionary.
        return json.load(response)


def place_label(place):
    # Open-Meteo calls the province or state "admin1".
    return ", ".join([
        place["name"],
        place.get("admin1") or "Unknown region",
        place.get("country") or place.get("country_code") or "Unknown country",
    ])


def read_date(prompt):
    while True:
        value = read_input(prompt).strip()
        try:
            parsed = date.fromisoformat(value)
            # Python accepts 20261209 too. The prompt asks for 2026-12-09.
            if value != parsed.isoformat():
                raise ValueError
            return parsed
        except ValueError:
            print("Invalid date. Enter a real calendar date in YYYY-MM-DD format.")


def read_date_range():
    while True:
        start = read_date("Start date (YYYY-MM-DD): ")
        end = read_date("End date (YYYY-MM-DD): ")
        if end >= start:
            return start.isoformat(), end.isoformat()
        print("The end date cannot come before the start date. Try the range again.")


def api_date_limits(reason, fields=("start_date", "end_date")):
    # Get the limits from the API since the forecast window moves.
    match = re.fullmatch(
        r"Parameter ['\"](start_date|end_date)['\"] is out of allowed range from "
        r"(\d{4}-\d{2}-\d{2}) to (\d{4}-\d{2}-\d{2})[.]?",
        reason.strip(),
    )
    if not match or match.group(1) not in fields:
        return None
    try:
        earliest, latest = map(date.fromisoformat, match.groups()[1:])
    except ValueError:
        return None
    if earliest <= latest:
        return earliest, latest
    return None


def end_date_limits(reason, start):
    """Only recover an end-date rejection with explicit, usable API bounds."""
    limits = api_date_limits(reason, fields=("end_date",))
    if limits is None:
        return None
    earliest, latest = limits
    try:
        first = date.fromisoformat(start)
    except ValueError:
        return None
    if earliest <= first <= latest:
        return first, latest
    return None


def read_end_date(earliest, latest):
    # Count both dates so December 9 through December 23 is 15 days.
    days = (latest - earliest).days + 1
    first_label = f"{earliest:%B} {earliest.day}"
    last_label = f"{latest:%B} {latest.day}"
    if earliest.year != latest.year:
        first_label += f", {earliest.year}"
        last_label += f", {latest.year}"
    while True:
        print(f"Choose an end date from {first_label} through {last_label} "
              f"(up to {days} days).")
        end = read_date("End date (YYYY-MM-DD): ")
        if earliest <= end <= latest:
            return end.isoformat()
        print("The end date must be within that range.")


def read_forecast_date(limits=None):
    while True:
        if limits is not None:
            earliest, latest = limits
            print(f"Choose a date from {earliest.isoformat()} through {latest.isoformat()}.")
        chosen = read_date("Forecast date (YYYY-MM-DD): ")
        if limits is None or earliest <= chosen <= latest:
            return chosen.isoformat()
        print("The date must be within that range.")


def fetch_date_range_forecast(params, single_day=False):
    if single_day:
        # Keep both dates the same so this uses the usual forecast and saving code.
        start = end = read_forecast_date()
    else:
        start, end = read_date_range()
    while True:
        try:
            weather = get_json("https://api.open-meteo.com/v1/forecast", {
                # Bring over the city's coordinates, unit and time zone from params.
                **params,
                "daily": "temperature_2m_min,temperature_2m_max",
                "start_date": start,
                "end_date": end,
            })
        except HTTPError as error:
            if error.code not in (400, 422):
                raise
            reason = None
            with error:
                try:
                    # A 400 tells us the request failed. The reason can tell us which date to fix.
                    details = json.load(error)
                    if isinstance(details, dict):
                        reason = details.get("reason")
                except (ValueError, TypeError):
                    pass
            if not isinstance(reason, str) or not reason.strip():
                reason = (
                    "The weather service rejected the forecast input. "
                    "Try dates within its supported forecast range."
                )
            print(f"Could not fetch that date range: {reason}")
            if single_day:
                limits = api_date_limits(reason)
                if limits is None:
                    print("Please try the date again.")
                start = end = read_forecast_date(limits)
                continue
            limits = end_date_limits(reason, start)
            if limits is not None:
                # Keep the start date so the user only has to fix the end date.
                end = read_end_date(*limits)
            else:
                print("Please try the dates again.")
                start, end = read_date_range()
            continue
        return start, end, weather


def initialize_database(connection):
    # Every daily forecast row needs an ID that exists in forecast_requests.
    connection.execute("PRAGMA foreign_keys = ON")
    with connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS forecast_requests (
                id INTEGER PRIMARY KEY,
                city TEXT NOT NULL,
                region TEXT,
                country TEXT,
                latitude REAL NOT NULL,
                longitude REAL NOT NULL,
                timezone TEXT NOT NULL,
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                fetched_at TEXT
            )
        """)
        # Older copies of weather.db didn't track when a forecast was fetched.
        columns = {row[1] for row in connection.execute("PRAGMA table_info(forecast_requests)")}
        if "fetched_at" not in columns:
            connection.execute("ALTER TABLE forecast_requests ADD COLUMN fetched_at TEXT")
        # A 15-day forecast gets one request row and 15 rows in this table.
        connection.execute("""
            CREATE TABLE IF NOT EXISTS forecast_days (
                request_id INTEGER NOT NULL REFERENCES forecast_requests(id),
                day TEXT NOT NULL,
                low REAL,
                high REAL,
                low_unit TEXT NOT NULL,
                high_unit TEXT NOT NULL,
                PRIMARY KEY (request_id, day)
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS current_readings (
                request_id INTEGER PRIMARY KEY REFERENCES forecast_requests(id) ON DELETE CASCADE,
                observed_at TEXT,
                temperature REAL NOT NULL,
                unit TEXT NOT NULL
            )
        """)


def insert_saved_request(connection, place, timezone_name, start, end, fetched_at):
    cursor = connection.execute("""
        INSERT INTO forecast_requests
            (city, region, country, latitude, longitude, timezone, start_date, end_date, fetched_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        place["name"], place.get("admin1"), place.get("country") or place.get("country_code"),
        place["latitude"], place["longitude"], timezone_name, start, end, fetched_at,
    ))
    return cursor.lastrowid


def save_current_weather(place, weather, request_id=None):
    current = weather["current"]
    temperature = current["temperature_2m"]
    unit = weather["current_units"]["temperature_2m"]
    if type(temperature) not in (int, float) or not isinstance(unit, str) or not unit.strip():
        raise ValueError("Invalid current temperature or unit")
    fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    observed_at = current.get("time") or None
    day = datetime.fromisoformat(observed_at or fetched_at).date().isoformat()
    timezone_name = weather.get("timezone") or place.get("timezone") or "UTC"

    with closing(sqlite3.connect(DB_PATH)) as connection:
        initialize_database(connection)
        with connection:
            if request_id is None:
                request_id = insert_saved_request(
                    connection, place, timezone_name, day, day, fetched_at
                )
                connection.execute("""
                    INSERT INTO current_readings (request_id, observed_at, temperature, unit)
                    VALUES (?, ?, ?, ?)
                """, (request_id, observed_at, temperature, unit))
            else:
                reading = connection.execute("""
                    UPDATE current_readings SET observed_at = ?, temperature = ?, unit = ?
                    WHERE request_id = ?
                """, (observed_at, temperature, unit, request_id))
                if reading.rowcount != 1:
                    raise ValueError("Saved current reading no longer exists")
                request = connection.execute("""
                    UPDATE forecast_requests
                    SET timezone = ?, start_date = ?, end_date = ?, fetched_at = ?
                    WHERE id = ? AND city = ? AND latitude = ? AND longitude = ?
                """, (timezone_name, day, day, fetched_at, request_id,
                      place["name"], place["latitude"], place["longitude"]))
                if request.rowcount != 1:
                    raise ValueError("Saved location changed")
    return request_id


def save_forecast(place, start, end, weather, fetched_at, request_id=None):
    daily = weather["daily"]
    units = weather["daily_units"]
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    dates = daily["time"]
    lows = daily["temperature_2m_min"]
    highs = daily["temperature_2m_max"]
    day_count = (last - first).days + 1
    if day_count < 1 or not all(
        isinstance(values, list) and len(values) == day_count for values in (dates, lows, highs)
    ):
        raise ValueError("Incomplete forecast response")
    # A response can have the right length and still skip or repeat a date.
    for offset, day in enumerate(dates):
        if day != (first + timedelta(days=offset)).isoformat():
            raise ValueError("Incomplete forecast response")
    low_unit = units["temperature_2m_min"]
    high_unit = units["temperature_2m_max"]

    with closing(sqlite3.connect(DB_PATH)) as connection:
        initialize_database(connection)
        # Save the request and its days together. If a write fails, SQLite rolls both back.
        with connection:
            if request_id is None:
                request_id = insert_saved_request(
                    connection, place, weather["timezone"], start, end, fetched_at
                )
            else:
                cursor = connection.execute("""
                    UPDATE forecast_requests
                    SET start_date = ?, end_date = ?, fetched_at = ?, timezone = ?
                    WHERE id = ? AND NOT EXISTS (
                        SELECT 1 FROM current_readings WHERE request_id = forecast_requests.id
                    )
                """, (start, end, fetched_at, weather["timezone"], request_id))
                if cursor.rowcount != 1:
                    raise ValueError("Saved forecast no longer exists")
                # If the new range is shorter, the extra days from the old one have to go.
                connection.execute(
                    "DELETE FROM forecast_days WHERE request_id = ?", (request_id,)
                )
            # The API sends three lists. zip pairs the first date with the first low and high.
            connection.executemany("""
                INSERT INTO forecast_days
                    (request_id, day, low, high, low_unit, high_unit)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (
                (request_id, day, low, high, low_unit, high_unit)
                for day, low, high in zip(dates, lows, highs)
            ))
    return request_id


def print_day(day, low, high, low_unit, high_unit):
    low_text = "unavailable" if low is None else f"{low} {low_unit}"
    high_text = "unavailable" if high is None else f"{high} {high_unit}"
    print(f"{day}: low {low_text}, high {high_text}")


def saved_request_page(connection, boundary, newer):
    # Start at the edge of the previous page. Deleted IDs can leave gaps.
    query = """
        SELECT id, city, region, country, start_date, end_date, fetched_at,
               timezone, observed_at, temperature, unit
        FROM forecast_requests
        LEFT JOIN current_readings ON current_readings.request_id = forecast_requests.id
    """
    params = []
    if boundary is not None:
        query += " WHERE id > ?" if newer else " WHERE id < ?"
        params.append(boundary)
    query += " ORDER BY id ASC LIMIT ?" if newer else " ORDER BY id DESC LIMIT ?"
    params.append(HISTORY_PAGE_SIZE + 1)
    rows = connection.execute(query, params).fetchall()
    more = len(rows) > HISTORY_PAGE_SIZE
    page = rows[:HISTORY_PAGE_SIZE]
    if newer:
        page.reverse()  # Display newest first in both directions.
        return page, True, more
    return page, more, boundary is not None


def current_reading_summary(saved):
    observed = saved["observed_at"] or "Unknown"
    return (f"Current weather | Temperature: {saved['temperature']} {saved['unit']}"
            f" | Observed: {observed}"
            f" | City timezone: {saved['timezone']}")


def choose_saved_request(connection, action):
    connection.row_factory = sqlite3.Row
    boundary = None
    newer = False
    while True:
        page, has_older, has_newer = saved_request_page(connection, boundary, newer)
        if not page:
            if boundary is None:
                print("No saved weather yet.")
                return None
            # Another session may have deleted this page since it was listed.
            boundary = None
            newer = False
            continue
        for row in page:
            location = place_label({
                "name": row["city"], "admin1": row["region"], "country": row["country"],
            })
            if row["temperature"] is not None:
                summary = current_reading_summary(row)
            else:
                summary = f"{row['start_date']} to {row['end_date']}"
            print(f"ID {row['id']}: {location} | {summary}"
                  f" | Fetched (UTC): {row['fetched_at'] or 'Unknown'}")
        if has_older:
            print("n. Next page (older records)")
        if has_newer:
            print("p. Previous page (newer records)")

        while True:
            choice = read_input(f"Enter a saved ID to {action}: ").strip().lower()
            if choice == "n" and has_older:
                boundary, newer = page[-1]["id"], False
                break
            if choice == "p" and has_newer:
                boundary, newer = page[0]["id"], True
                break
            try:
                saved = connection.execute("""
                    SELECT forecast_requests.*, observed_at, temperature, unit
                    FROM forecast_requests
                    LEFT JOIN current_readings ON current_readings.request_id = forecast_requests.id
                    WHERE id = ?
                """, (int(choice),)).fetchone()
            except (ValueError, OverflowError):
                saved = None
            if saved is not None:
                return saved
            print("Please enter a saved ID, or 0 to return to the main menu.")


def saved_days(connection, request_id):
    return connection.execute("""
        SELECT day, low, high, low_unit, high_unit
        FROM forecast_days WHERE request_id = ? ORDER BY day
    """, (request_id,))


def view_history():
    with closing(sqlite3.connect(DB_PATH)) as connection:
        initialize_database(connection)
        saved = choose_saved_request(connection, "view")
        if saved is None:
            return
        request_id = saved["id"]
        if saved["temperature"] is not None:
            print(f"Saved current weather ID {request_id} for {saved['city']}")
            print(current_reading_summary(saved))
            return
        print(f"Saved forecast ID {request_id} ({saved['timezone']}):")
        # Show the temperatures that were saved for this forecast.
        for row in saved_days(connection, request_id):
            print_day(*row)


def fetch_and_save_current_weather(place, params, request_id=None):
    weather = get_json("https://api.open-meteo.com/v1/forecast", {
        **params, "current": "temperature_2m",
    })
    temperature = weather["current"]["temperature_2m"]
    location = place_label(place)
    if temperature is None:
        print(f"Temperature is unavailable for {location}.")
        if request_id is not None:
            print("Original reading kept.")
        return

    unit = weather["current_units"]["temperature_2m"]
    try:
        saved_id = save_current_weather(place, weather, request_id=request_id)
    except sqlite3.Error as error:
        status = f"Could not save the current reading: {error}"
    else:
        action = "Saved" if request_id is None else "Updated"
        status = f"{action} current weather ID: {saved_id}"
    print(f"Current temperature in {location}: {temperature} {unit}")
    print(status)


def update_saved_forecast():
    with closing(sqlite3.connect(DB_PATH)) as connection:
        initialize_database(connection)
        saved = choose_saved_request(connection, "update")
    if saved is None:
        return

    is_current = saved["temperature"] is not None
    kind = "reading" if is_current else "forecast"
    try:
        # Reuse the saved coordinates so an update goes back to the same London.
        params = {
            "latitude": saved["latitude"],
            "longitude": saved["longitude"],
            "timezone": saved["timezone"],
            "temperature_unit": "celsius",
        }
        if is_current:
            place = {**params, "name": saved["city"], "admin1": saved["region"],
                     "country": saved["country"]}
            fetch_and_save_current_weather(place, params, request_id=saved["id"])
            return

        start, end, weather = fetch_date_range_forecast(params)
        fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        save_forecast(saved, start, end, weather, fetched_at, request_id=saved["id"])
    except (URLError, TimeoutError, OSError) as error:
        print(f"Could not fetch the revised {kind}: {error}. Original {kind} kept.")
        return
    except (ValueError, KeyError, TypeError):
        print(f"The revised {kind} data was invalid or incomplete. Original {kind} kept.")
        return
    except sqlite3.Error as error:
        print(f"Could not save the update: {error}. Original forecast kept.")
        return
    print(f"Updated saved forecast ID: {saved['id']}")


def delete_saved_forecast():
    kind = "forecast"
    try:
        with closing(sqlite3.connect(DB_PATH)) as connection:
            initialize_database(connection)
            saved = choose_saved_request(connection, "delete")
            if saved is None:
                return

            if saved["temperature"] is not None:
                kind = "current reading"
                print(f"{saved['city']} | {current_reading_summary(saved)}")
            else:
                print(f"{saved['city']} | {saved['start_date']} to {saved['end_date']}")
            if read_input(f"Delete this {kind}? (y/n) ") != "y":
                print(f"Deletion canceled. {kind.capitalize()} kept.")
                return

            # Delete the days first, and keep both deletes in the same transaction.
            with connection:
                connection.execute(
                    "DELETE FROM forecast_days WHERE request_id = ?", (saved["id"],)
                )
                connection.execute(
                    "DELETE FROM forecast_requests WHERE id = ?", (saved["id"],)
                )
    except sqlite3.Error as error:
        print(f"Could not delete the {kind}: {error}")
        return
    print(f"Deleted saved {kind} ID: {saved['id']}")


def export_saved_forecast():
    kind = "forecast"
    try:
        with closing(sqlite3.connect(DB_PATH)) as connection:
            initialize_database(connection)
            saved = choose_saved_request(connection, "export")
            if saved is None:
                return
            is_current = saved["temperature"] is not None
            if is_current:
                kind = "current weather"
            prefix = "current" if is_current else "forecast"
            path = DB_PATH.with_name(f"{prefix}_{saved['id']}.csv").resolve()
            # Finish writing before replacing a previous export.
            with TemporaryDirectory(dir=path.parent) as directory:
                draft = Path(directory) / path.name
                with draft.open("w", newline="", encoding="utf-8") as output:
                    writer = csv.writer(output)
                    if is_current:
                        columns = ["city", "observed_at", "timezone", "temperature", "unit"]
                        writer.writerow(columns)
                        writer.writerow([saved[column] for column in columns])
                    else:
                        writer.writerow(["city", "date", "low", "high", "low_unit", "high_unit"])
                        days = saved_days(connection, saved["id"])
                        writer.writerows((saved["city"], *day) for day in days)
                draft.replace(path)
    except (sqlite3.Error, OSError) as error:
        print(f"Could not export the {kind}: {error}")
        return
    print(f"Saved {kind} CSV to: {path}")


def search_places(city, city_cache):
    key = city.lower()
    if key in city_cache:
        return city_cache[key]

    search = get_json("https://geocoding-api.open-meteo.com/v1/search", {
        "name": city,
        "count": 5,
        "language": "en",
    })
    places = search.get("results", [])[:5]
    if places:
        if len(city_cache) >= CITY_CACHE_SIZE:
            del city_cache[next(iter(city_cache))]  # Drop the oldest search.
        city_cache[key] = places
    return places


def get_weather(city_cache=None):
    city = read_input("Enter a city name: ").strip()
    if not city:
        print("Please enter a city name.")
        return

    if city_cache is None:
        city_cache = {}
    places = search_places(city, city_cache)
    if not places:
        print(f"No places found for '{city}'.")
        return

    place = places[0]
    # London could mean Ontario or England, so let the user pick the place.
    if len(places) > 1:
        for number, match in enumerate(places, start=1):
            print(f"{number}. {place_label(match)}")
        while True:
            choice = read_input(f"Choose a place (1-{len(places)}): ").strip()
            try:
                number = int(choice)
            except ValueError:
                number = 0
            if 1 <= number <= len(places):
                # The menu starts at 1, so choice 2 is places[1].
                place = places[number - 1]
                break
            print(f"Please enter a number from 1 to {len(places)}.")

    print("1. Current weather")
    print("2. Date-range forecast")
    print("3. Forecast for one day")
    while True:
        mode = read_input("Choose weather type (1-3): ").strip()
        if mode in ("1", "2", "3"):
            break
        print("Please enter 1 for current weather, 2 for a date range, or 3 for one day.")

    params = {
        "latitude": place["latitude"],
        "longitude": place["longitude"],
        "temperature_unit": "celsius",
        # Use the city's time zone so the highs and lows line up with its local dates.
        "timezone": place.get("timezone") or "auto",
    }
    if mode in ("2", "3"):
        start, end, weather = fetch_date_range_forecast(params, single_day=(mode == "3"))
        # History shows when the user asked for the forecast. Its daily dates can be in the future.
        fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        daily = weather["daily"]
        units = weather["daily_units"]
        request_id = save_forecast(place, start, end, weather, fetched_at)
        print(f"Saved forecast request ID: {request_id}")
        print(f"Forecast for {place_label(place)} ({weather['timezone']}):")
        for day, low, high in zip(
            daily["time"], daily["temperature_2m_min"], daily["temperature_2m_max"]
        ):
            print_day(day, low, high, units["temperature_2m_min"], units["temperature_2m_max"])
        return

    fetch_and_save_current_weather(place, params)


def show_about():
    print("Created by Javad Yousefian")
    print("PM Accelerator is an online product management training and interview coaching program led by Dr. Nancy Li.")


def main():
    city_cache = {}
    while True:
        print("1. Get weather")
        print("2. View history")
        print("3. Update history entry")
        print("4. Delete history entry")
        print("5. Export history entry to CSV")
        print("6. About")
        print("7. Exit")
        try:
            choice = read_input("Choose an option (1-7): ").strip()
            if choice == "1":
                get_weather(city_cache)
            elif choice == "2":
                view_history()
            elif choice == "3":
                update_saved_forecast()
            elif choice == "4":
                delete_saved_forecast()
            elif choice == "5":
                export_saved_forecast()
            elif choice == "6":
                show_about()
            elif choice == "7":
                return
            else:
                print("Please enter 0, 1, 2, 3, 4, 5, 6, or 7.")
        except ReturnToMainMenu:
            continue


if __name__ == "__main__":
    try:
        main()
    except sqlite3.Error as error:
        print(f"Could not access the forecast database: {error}")
    except (URLError, TimeoutError, OSError) as error:
        print(f"Could not fetch weather data: {error}")
    except (ValueError, KeyError, TypeError):
        print("Open-Meteo returned unexpected data. Please try again later.")
