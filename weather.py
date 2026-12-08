import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import urlopen


DB_PATH = Path(__file__).with_name("weather.db")


def get_json(endpoint, params):
    url = f"{endpoint}?{urlencode(params)}"
    with urlopen(url, timeout=15) as response:
        return json.load(response)


def place_label(place):
    return ", ".join([
        place["name"],
        place.get("admin1") or "Unknown region",
        place.get("country") or place.get("country_code") or "Unknown country",
    ])


def read_date(prompt):
    while True:
        value = input(prompt).strip()
        try:
            parsed = date.fromisoformat(value)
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


def fetch_date_range_forecast(params):
    while True:
        start, end = read_date_range()
        try:
            weather = get_json("https://api.open-meteo.com/v1/forecast", {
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
            print("Please try the dates again.")
            continue
        return start, end, weather


def initialize_database(connection):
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
        columns = {row[1] for row in connection.execute("PRAGMA table_info(forecast_requests)")}
        if "fetched_at" not in columns:
            connection.execute("ALTER TABLE forecast_requests ADD COLUMN fetched_at TEXT")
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


def save_forecast(place, start, end, weather, fetched_at, request_id=None):
    daily = weather["daily"]
    units = weather["daily_units"]
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    expected_days = [
        (first + timedelta(days=offset)).isoformat()
        for offset in range((last - first).days + 1)
    ]
    if (daily["time"] != expected_days
            or len(daily["temperature_2m_min"]) != len(expected_days)
            or len(daily["temperature_2m_max"]) != len(expected_days)):
        raise ValueError("Incomplete forecast response")

    with closing(sqlite3.connect(DB_PATH)) as connection:
        initialize_database(connection)
        with connection:
            if request_id is None:
                cursor = connection.execute("""
                    INSERT INTO forecast_requests
                        (city, region, country, latitude, longitude, timezone,
                         start_date, end_date, fetched_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    place["name"], place.get("admin1"),
                    place.get("country") or place.get("country_code"),
                    place["latitude"], place["longitude"], weather["timezone"], start, end,
                    fetched_at,
                ))
                request_id = cursor.lastrowid
            else:
                cursor = connection.execute("""
                    UPDATE forecast_requests
                    SET start_date = ?, end_date = ?, fetched_at = ?, timezone = ?
                    WHERE id = ?
                """, (start, end, fetched_at, weather["timezone"], request_id))
                if cursor.rowcount != 1:
                    raise ValueError("Saved forecast no longer exists")
                connection.execute(
                    "DELETE FROM forecast_days WHERE request_id = ?", (request_id,)
                )
            connection.executemany("""
                INSERT INTO forecast_days
                    (request_id, day, low, high, low_unit, high_unit)
                VALUES (?, ?, ?, ?, ?, ?)
            """, [
                (request_id, day, low, high,
                 units["temperature_2m_min"], units["temperature_2m_max"])
                for day, low, high in zip(
                    daily["time"], daily["temperature_2m_min"],
                    daily["temperature_2m_max"]
                )
            ])
    return request_id


def print_day(day, low, high, low_unit, high_unit):
    low_text = "unavailable" if low is None else f"{low} {low_unit}"
    high_text = "unavailable" if high is None else f"{high} {high_unit}"
    print(f"{day}: low {low_text}, high {high_text}")


def choose_saved_request(connection, action):
    connection.row_factory = sqlite3.Row
    requests = connection.execute("""
        SELECT * FROM forecast_requests ORDER BY id DESC
    """).fetchall()
    if not requests:
        print("No saved forecasts yet.")
        return None

    saved = {row["id"]: row for row in requests}
    for row in requests:
        location = place_label({
            "name": row["city"], "admin1": row["region"], "country": row["country"],
        })
        print(f"ID {row['id']}: {location} | {row['start_date']} to {row['end_date']}"
              f" | Fetched (UTC): {row['fetched_at'] or 'Unknown'}")

    while True:
        choice = input(f"Enter a forecast ID to {action} (or 0 to return): ").strip()
        if choice == "0":
            return None
        try:
            request_id = int(choice)
        except ValueError:
            request_id = None
        if request_id in saved:
            return saved[request_id]
        print("Please enter one of the saved forecast IDs, or 0 to return.")


def view_history():
    with closing(sqlite3.connect(DB_PATH)) as connection:
        initialize_database(connection)
        saved = choose_saved_request(connection, "view")
        if saved is None:
            return
        request_id = saved["id"]
        print(f"Saved forecast ID {request_id} ({saved['timezone']}):")
        for row in connection.execute("""
            SELECT day, low, high, low_unit, high_unit
            FROM forecast_days WHERE request_id = ? ORDER BY day
        """, (request_id,)):
            print_day(*row)


def update_saved_forecast():
    with closing(sqlite3.connect(DB_PATH)) as connection:
        initialize_database(connection)
        saved = choose_saved_request(connection, "update")
    if saved is None:
        return

    try:
        start, end, weather = fetch_date_range_forecast({
            "latitude": saved["latitude"],
            "longitude": saved["longitude"],
            "timezone": saved["timezone"],
            "temperature_unit": "celsius",
        })
        fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        save_forecast(saved, start, end, weather, fetched_at, request_id=saved["id"])
    except (URLError, TimeoutError, OSError) as error:
        print(f"Could not fetch the revised forecast: {error}. Original forecast kept.")
        return
    except (ValueError, KeyError, TypeError):
        print("The revised forecast data was invalid or incomplete. Original forecast kept.")
        return
    except sqlite3.Error as error:
        print(f"Could not save the update: {error}. Original forecast kept.")
        return
    print(f"Updated saved forecast ID: {saved['id']}")


def get_weather():
    city = input("Enter a city name: ").strip()
    if not city:
        print("Please enter a city name.")
        return

    search = get_json("https://geocoding-api.open-meteo.com/v1/search", {
        "name": city,
        "count": 5,
        "language": "en",
    })
    places = search.get("results", [])[:5]
    if not places:
        print(f"No places found for '{city}'.")
        return

    place = places[0]
    if len(places) > 1:
        for number, match in enumerate(places, start=1):
            print(f"{number}. {place_label(match)}")
        while True:
            choice = input(f"Choose a place (1-{len(places)}): ").strip()
            try:
                number = int(choice)
            except ValueError:
                number = 0
            if 1 <= number <= len(places):
                place = places[number - 1]
                break
            print(f"Please enter a number from 1 to {len(places)}.")

    print("1. Current weather")
    print("2. Date-range forecast")
    while True:
        mode = input("Choose weather type (1-2): ").strip()
        if mode in ("1", "2"):
            break
        print("Please enter 1 for current weather or 2 for a forecast.")

    params = {
        "latitude": place["latitude"],
        "longitude": place["longitude"],
        "temperature_unit": "celsius",
        "timezone": place.get("timezone") or "auto",
    }
    if mode == "2":
        start, end, weather = fetch_date_range_forecast(params)
    else:
        params["current"] = "temperature_2m"
        weather = get_json("https://api.open-meteo.com/v1/forecast", params)

    if mode == "2":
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

    temperature = weather["current"]["temperature_2m"]
    if temperature is None:
        print(f"Temperature is unavailable for {place_label(place)}.")
        return
    unit = weather["current_units"]["temperature_2m"]
    print(f"Current temperature in {place_label(place)}: {temperature} {unit}")


def main():
    while True:
        print("1. Get weather")
        print("2. View history")
        print("3. Update saved forecast")
        print("4. Exit")
        choice = input("Choose an option (1-4): ").strip()
        if choice == "1":
            get_weather()
        elif choice == "2":
            view_history()
        elif choice == "3":
            update_saved_forecast()
        elif choice == "4":
            return
        else:
            print("Please enter 1, 2, 3, or 4.")


if __name__ == "__main__":
    try:
        main()
    except sqlite3.Error as error:
        print(f"Could not access the forecast database: {error}")
    except (URLError, TimeoutError, OSError) as error:
        print(f"Could not fetch weather data: {error}")
    except (ValueError, KeyError, TypeError):
        print("Open-Meteo returned unexpected data. Please try again later.")
