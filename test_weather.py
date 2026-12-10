import csv
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import weather


class CitySearchTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch("weather.DB_PATH", Path(directory) / "weather.db"))

    def test_repeat_search_reuses_places_and_fetches_live_weather_for_each_choice(self):
        places = [
            {"name": "London", "country": country, "latitude": lat, "longitude": lon}
            for country, lat, lon in (("United Kingdom", 51.5, -0.1), ("Canada", 43, -81))
        ]

        def current(temperature, timezone):
            return {"current": {"temperature_2m": temperature, "time": "2026-12-09T11:15"},
                    "timezone": timezone,
                    "current_units": {"temperature_2m": "°C"}}

        with patch("builtins.input", side_effect=[
            "1", "London", "1", "1", "1", " LONDON ", "2", "1", "7"
        ]), patch("weather.get_json", side_effect=[
            {"results": places}, current(8, "Europe/London"), current(0, "America/Toronto")
        ]) as api, patch("sys.stdout", new_callable=io.StringIO) as output:
            weather.main()

        self.assertEqual(api.call_count, 3)
        self.assertEqual(api.call_args_list[0].args[1]["name"], "London")
        weather_params = [call.args[1] for call in api.call_args_list[1:]]
        self.assertEqual([(p["latitude"], p["longitude"]) for p in weather_params],
                         [(51.5, -0.1), (43, -81)])
        self.assertIn("United Kingdom: 8 °C", output.getvalue())
        self.assertIn("Canada: 0 °C", output.getvalue())

    def test_empty_and_failed_searches_can_be_retried(self):
        cache = {}
        places = [{"name": "London", "latitude": 43, "longitude": -81}]
        with patch("weather.get_json", side_effect=[
            {}, URLError("offline"), {"results": places}
        ]) as api:
            self.assertEqual(weather.search_places("London", cache), [])
            with self.assertRaises(URLError):
                weather.search_places("London", cache)
            self.assertEqual(weather.search_places("London", cache), places)
            self.assertEqual(weather.search_places("London", cache), places)
        self.assertEqual(api.call_count, 3)

    def test_oldest_city_is_fetched_again_after_eviction(self):
        cache = {}
        with patch("weather.CITY_CACHE_SIZE", 2), patch(
            "weather.get_json", return_value={"results": [{"name": "Example"}]}
        ) as api:
            for city in ("Burnaby", "Langley", "Surrey", "Langley", "Burnaby"):
                weather.search_places(city, cache)
        self.assertEqual([call.args[1]["name"] for call in api.call_args_list],
                         ["Burnaby", "Langley", "Surrey", "Burnaby"])


class CurrentWeatherHistoryTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.db_path = Path(directory) / "weather.db"
        self.enterContext(patch("weather.DB_PATH", self.db_path))
        self.place = {"name": "Langley", "admin1": "British Columbia", "country": "Canada",
                      "latitude": 49.1, "longitude": -122.66, "timezone": "America/Vancouver"}
        self.search = {"results": [self.place]}

    def reading(self, temperature, time="2026-12-09T08:15"):
        return {"timezone": self.place["timezone"],
                "current": {"time": time, "temperature_2m": temperature},
                "current_units": {"time": "iso8601", "temperature_2m": "°C"}}

    def menu(self, answers, responses=()):
        with patch("builtins.input", side_effect=[*answers, "7"]), \
             patch("weather.get_json", side_effect=list(responses)) as api, \
             patch("sys.stdout", new_callable=io.StringIO) as output:
            weather.main()
        self.assertEqual(api.call_count, len(responses))
        return output.getvalue()

    def rows(self, query):
        with closing(sqlite3.connect(self.db_path)) as connection:
            return connection.execute(query).fetchall()

    def test_zero_degree_reading_shares_history_with_an_existing_forecast(self):
        # This database predates both current readings and the fetched_at column.
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.executescript("""
                CREATE TABLE forecast_requests (
                    id INTEGER PRIMARY KEY, city TEXT NOT NULL, region TEXT, country TEXT,
                    latitude REAL NOT NULL, longitude REAL NOT NULL, timezone TEXT NOT NULL,
                    start_date TEXT NOT NULL, end_date TEXT NOT NULL
                );
                CREATE TABLE forecast_days (
                    request_id INTEGER NOT NULL REFERENCES forecast_requests(id), day TEXT NOT NULL,
                    low REAL, high REAL, low_unit TEXT NOT NULL, high_unit TEXT NOT NULL,
                    PRIMARY KEY (request_id, day)
                );
                INSERT INTO forecast_requests VALUES (
                    6, 'Banff', 'Alberta', 'Canada', 51, -115, 'America/Edmonton',
                    '2026-12-07', '2026-12-07'
                );
                INSERT INTO forecast_days VALUES (6, '2026-12-07', -9.0, 1.5, '°C', '°C');
            """)
        self.menu(["1", "Langley", "1"], [self.search, self.reading(0)])
        self.assertEqual(self.rows("SELECT id, city FROM forecast_requests ORDER BY id"),
                         [(6, "Banff"), (7, "Langley")])
        self.assertEqual(self.rows("SELECT request_id, observed_at, temperature, unit "
                                   "FROM current_readings"),
                         [(7, "2026-12-09T08:15", 0.0, "°C")])
        history = self.menu(["2", "7", "2", "6"])
        self.assertIn("Langley", history)
        self.assertIn("America/Vancouver", history)
        self.assertRegex(history, r"0(?:\.0)? °C")
        self.assertIn("08:15", history)
        self.assertIn("Banff", history)
        self.assertIn("2026-12-07: low -9.0 °C, high 1.5 °C", history)

    def test_refresh_exports_latest_reading_under_same_id_and_delete_removes_it(self):
        self.menu(["1", "Langley", "1"], [self.search, self.reading(2.0)])
        self.menu(["3", "1"], [URLError("offline")])
        self.assertEqual(self.rows("SELECT temperature FROM current_readings"), [(2.0,)])
        self.menu(["3", "1"], [self.reading(-1.5, "2026-12-10T13:30")])
        self.assertEqual(self.rows("SELECT request_id, observed_at, temperature, unit "
                                   "FROM current_readings"),
                         [(1, "2026-12-10T13:30", -1.5, "°C")])
        self.assertEqual(self.rows("SELECT id FROM forecast_requests"), [(1,)])
        self.assertEqual(self.rows("SELECT day FROM forecast_days"), [])
        self.menu(["5", "1"])
        with self.db_path.with_name("current_1.csv").open(newline="", encoding="utf-8") as file:
            header, row = csv.reader(file)
        self.assertEqual(len(header), len(row))
        for value in ("Langley", "2026-12-10T13:30", "-1.5", "°C"):
            self.assertIn(value, row)
        self.menu(["4", "1", "n"])
        self.assertEqual(self.rows("SELECT request_id FROM current_readings"), [(1,)])
        self.menu(["4", "1", "y"])
        self.assertEqual(self.rows("SELECT id FROM forecast_requests"), [])
        self.assertEqual(self.rows("SELECT request_id FROM current_readings"), [])

    def test_unavailable_temperature_creates_no_record_and_preserves_previous_reading(self):
        output = self.menu(["1", "Langley", "1", "2"], [self.search, self.reading(None)])
        self.assertIn("unavailable", output.lower())
        self.assertEqual(self.rows("SELECT id FROM forecast_requests"), [])
        self.menu(["1", "Langley", "1"], [self.search, self.reading(4.5)])
        before = self.rows("SELECT * FROM forecast_requests")
        self.menu(["3", "1"], [self.reading(None, "2026-12-09T23:45")])
        self.assertEqual(self.rows("SELECT * FROM forecast_requests"), before)
        self.assertEqual(self.rows("SELECT observed_at, temperature FROM current_readings"),
                         [("2026-12-09T08:15", 4.5)])


def rejection(latest="2026-12-23", field="end_date"):
    reason = (f"Parameter '{field}' is out of allowed range "
              f"from 2026-12-08 to {latest}")
    return HTTPError("https://api.open-meteo.com/v1/forecast", 400, "Bad Request",
                     {}, io.BytesIO(json.dumps({"reason": reason}).encode()))


class ForecastDateRetryTests(unittest.TestCase):
    def test_new_and_updated_forecasts_keep_start(self):
        place = {"name": "Vancouver", "latitude": 49, "longitude": -123,
                 "timezone": "America/Vancouver", "id": 1}
        forecast = {"timezone": "America/Vancouver", "daily": {
            "time": [], "temperature_2m_min": [], "temperature_2m_max": []},
            "daily_units": {"temperature_2m_min": "°C", "temperature_2m_max": "°C"}}
        for update in (False, True):
            with self.subTest(update=update):
                answers = ["2026-12-09", "2026-12-30", "2026-12-23"]
                responses = [rejection(), forecast]
                if not update:
                    answers = ["Vancouver", "2"] + answers
                    responses.insert(0, {"results": [place]})
                with patch("builtins.input", side_effect=answers) as prompt, \
                     patch("weather.get_json", side_effect=responses) as api, \
                     patch("weather.save_forecast", return_value=1) as save, \
                     patch("weather.initialize_database"), \
                     patch("weather.choose_saved_request", return_value={**place, "temperature": None}), \
                     patch("weather.sqlite3.connect"), \
                     patch("sys.stdout", new_callable=io.StringIO) as output:
                    (weather.update_saved_forecast if update else weather.get_weather)()
                self.assertIn("Choose an end date from December 9 through December 23 "
                              "(up to 15 days).", output.getvalue())
                self.assertEqual(sum(c.args[0].startswith("Start date")
                                     for c in prompt.call_args_list), 1)
                for call in api.call_args_list[-2:]:
                    self.assertEqual(call.args[1]["start_date"], "2026-12-09")
                self.assertEqual(save.call_args.args[1:3], ("2026-12-09", "2026-12-23"))

    def test_repeated_rejection_uses_new_api_bounds_and_validates_end(self):
        with patch("builtins.input", side_effect=[
            "2026-12-09", "2026-12-30", "2026-12-08", "2026-12-23", "2026-12-22"
        ]) as prompt, patch("weather.get_json", side_effect=[
            rejection(), rejection("2026-12-22"), {}
        ]), patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(weather.fetch_date_range_forecast({})[:2],
                             ("2026-12-09", "2026-12-22"))
        self.assertIn("December 22 (up to 14 days)", output.getvalue())
        self.assertEqual(sum(c.args[0].startswith("Start date")
                             for c in prompt.call_args_list), 1)

    def test_other_errors_restart_entire_range(self):
        for error in (rejection(field="start_date"), rejection("2026-12-08"),
                      HTTPError("url", 422, "Bad Request", {}, io.BytesIO(b"not json"))):
            with self.subTest(error=error), patch("builtins.input", side_effect=[
                "2026-12-09", "2026-12-30", "2026-12-08", "2026-12-08"
            ]) as prompt, patch("weather.get_json", side_effect=[error, {}]), \
                 patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(weather.fetch_date_range_forecast({})[:2],
                                 ("2026-12-08", "2026-12-08"))
                self.assertEqual(sum(c.args[0].startswith("Start date")
                                     for c in prompt.call_args_list), 2)


class SingleDayForecastTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.db_path = Path(directory) / "weather.db"
        self.enterContext(patch("weather.DB_PATH", self.db_path))
        self.place = {"name": "Vancouver", "admin1": "British Columbia",
                      "country": "Canada", "latitude": 49, "longitude": -123,
                      "timezone": "America/Vancouver"}
        self.forecast = {
            "timezone": "America/Vancouver",
            "daily": {"time": ["2026-12-09"], "temperature_2m_min": [-2.0],
                      "temperature_2m_max": [5.0]},
            "daily_units": {"temperature_2m_min": "°C", "temperature_2m_max": "°C"},
        }

    def test_one_date_saves_one_daily_row_and_supports_history_and_export(self):
        with patch("builtins.input", side_effect=[
            "1", "Vancouver", "3", "2026-12-09", "2", "1", "5", "1", "7"
        ]), patch("weather.get_json", side_effect=[
            {"results": [self.place]}, self.forecast
        ]) as api, patch("sys.stdout", new_callable=io.StringIO) as output:
            weather.main()
        params = api.call_args.args[1]
        self.assertEqual(params["start_date"], "2026-12-09")
        self.assertEqual(params["end_date"], "2026-12-09")
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute("""
                SELECT city, start_date, end_date FROM forecast_requests
            """).fetchall(), [("Vancouver", "2026-12-09", "2026-12-09")])
            self.assertEqual(connection.execute("""
                SELECT request_id, day, low, high, low_unit, high_unit FROM forecast_days
            """).fetchall(), [(1, "2026-12-09", -2.0, 5.0, "°C", "°C")])
        self.assertIn("Forecast for Vancouver, British Columbia, Canada", output.getvalue())
        self.assertIn("Saved forecast ID 1", output.getvalue())
        self.assertEqual(output.getvalue().count("2026-12-09: low -2.0 °C, high 5.0 °C"), 2)
        with self.db_path.with_name("forecast_1.csv").open(
            newline="", encoding="utf-8"
        ) as exported:
            self.assertEqual(list(csv.reader(exported)), [
                ["city", "date", "low", "high", "low_unit", "high_unit"],
                ["Vancouver", "2026-12-09", "-2.0", "5.0", "°C", "°C"],
            ])

    def test_date_rejection_shows_api_limits_and_only_reprompts_one_date(self):
        for field in ("start_date", "end_date"):
            with self.subTest(field=field), patch("builtins.input", side_effect=[
                "2026-02-30", "2026-12-30", "2026-12-24", "2026-12-09"
            ]) as prompt, patch("weather.get_json", side_effect=[
                rejection(field=field), self.forecast
            ]) as api, patch("sys.stdout", new_callable=io.StringIO) as output:
                start, end, forecast = weather.fetch_date_range_forecast({}, single_day=True)
                self.assertEqual((start, end), ("2026-12-09", "2026-12-09"))
                self.assertEqual(forecast, self.forecast)
                self.assertIn("Choose a date from 2026-12-08 through 2026-12-23.",
                              output.getvalue())
                self.assertIn("Invalid date.", output.getvalue())
                self.assertIn("The date must be within that range.", output.getvalue())
                self.assertTrue(all(call.args[0] == "Forecast date (YYYY-MM-DD) "
                                    "(0 to return to the main menu): "
                                    for call in prompt.call_args_list))
                self.assertEqual(api.call_count, 2)
                for call, chosen in zip(api.call_args_list, ("2026-12-30", "2026-12-09")):
                    self.assertEqual(call.args[1]["start_date"], chosen)
                    self.assertEqual(call.args[1]["end_date"], chosen)


class SavedForecastPickerTests(unittest.TestCase):
    def setUp(self):
        self.connection = self.enterContext(closing(sqlite3.connect(":memory:")))
        weather.initialize_database(self.connection)
        self.ids = list(range(45, 0, -2))
        self.connection.executemany("""
            INSERT INTO forecast_requests
                (id, city, latitude, longitude, timezone, start_date, end_date)
            VALUES (?, 'Vancouver', 49, -123, 'auto', '2026-12-09', '2026-12-09')
        """, [(request_id,) for request_id in self.ids])

    def pick(self, answers):
        with patch("builtins.input", side_effect=answers), \
             patch("sys.stdout", new_callable=io.StringIO) as output:
            saved = weather.choose_saved_request(self.connection, "view")
        displayed_ids = [
            int(line.split(":")[0][3:]) for line in output.getvalue().splitlines()
            if line.startswith("ID ")
        ]
        return saved, displayed_ids

    def test_first_page_accepts_an_off_page_id_after_invalid_entries(self):
        saved, displayed = self.pick(["bad", "9" * 30, "2", "1"])
        self.assertEqual(displayed, self.ids[:10])
        self.assertEqual(saved["id"], 1)
        self.assertEqual(saved["latitude"], 49)

    def test_pages_move_both_ways_across_id_gaps(self):
        saved, displayed = self.pick(["n", "n", "p", "p", "45"])
        self.assertEqual(displayed, self.ids + self.ids[10:20] + self.ids[:10])
        self.assertEqual(saved["id"], 45)

    def test_zero_returns_from_an_older_page(self):
        with self.assertRaises(weather.ReturnToMainMenu):
            self.pick(["n", "0"])


class DeleteForecastTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.db_path = Path(directory) / "weather.db"
        self.enterContext(patch("weather.DB_PATH", self.db_path))
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            weather.initialize_database(connection)
            for request_id, city in ((7, "Vancouver"), (12, "Toronto")):
                connection.execute("""
                    INSERT INTO forecast_requests
                        (id, city, latitude, longitude, timezone, start_date, end_date)
                    VALUES (?, ?, 49, -123, 'auto', '2026-12-09', '2026-12-10')
                """, (request_id, city))
                connection.executemany("""
                    INSERT INTO forecast_days
                        (request_id, day, low, high, low_unit, high_unit)
                    VALUES (?, ?, 1, 5, '°C', '°C')
                """, [(request_id, day) for day in ("2026-12-09", "2026-12-10")])
        self.original = self.snapshot()

    def snapshot(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            return (
                connection.execute("SELECT * FROM forecast_requests ORDER BY id").fetchall(),
                connection.execute(
                    "SELECT * FROM forecast_days ORDER BY request_id, day"
                ).fetchall(),
            )

    def test_cancel_keeps_request_and_daily_rows(self):
        for answer in ("n", "Y", "yes", "", " y "):
            with self.subTest(answer=answer), \
                 patch("builtins.input", side_effect=["7", answer]) as prompt, \
                 patch("sys.stdout", new_callable=io.StringIO) as output:
                weather.delete_saved_forecast()
                self.assertEqual(self.snapshot(), self.original)
                self.assertIn("Vancouver | 2026-12-09 to 2026-12-10", output.getvalue())
                prompt.assert_called_with("Delete this forecast? (y/n) "
                                          "(0 to return to the main menu): ")
                self.assertIn("Deletion canceled", output.getvalue())

    def test_confirm_from_main_menu_deletes_only_selected_forecast(self):
        with patch("builtins.input", side_effect=["4", "7", "y", "7"]), \
             patch("sys.stdout", new_callable=io.StringIO) as output:
            weather.main()
        requests, days = self.snapshot()
        self.assertEqual(requests, [row for row in self.original[0] if row[0] == 12])
        self.assertEqual(days, [row for row in self.original[1] if row[0] == 12])
        self.assertIn("4. Delete history entry", output.getvalue())
        self.assertIn("Deleted saved forecast ID: 7", output.getvalue())

    def test_failed_request_delete_rolls_back_daily_delete(self):
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.execute("""
                CREATE TRIGGER prevent_request_delete BEFORE DELETE ON forecast_requests
                BEGIN
                    SELECT RAISE(ABORT, 'simulated delete failure');
                END
            """)
        with patch("builtins.input", side_effect=["7", "y"]), \
             patch("sys.stdout", new_callable=io.StringIO) as output:
            weather.delete_saved_forecast()
        self.assertEqual(self.snapshot(), self.original)
        self.assertIn("Could not delete the forecast", output.getvalue())
        self.assertNotIn("Deleted saved forecast ID", output.getvalue())

    def test_return_from_picker_skips_confirmation(self):
        with patch("builtins.input", side_effect=["4", "0", "7"]) as prompt, \
             patch("sys.stdout", new_callable=io.StringIO):
            weather.main()
        self.assertFalse(any("Delete this forecast?" in call.args[0]
                             for call in prompt.call_args_list))
        self.assertEqual(self.snapshot(), self.original)


class ExportForecastTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.db_path = Path(directory) / "weather.db"
        self.enterContext(patch("weather.DB_PATH", self.db_path))
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            weather.initialize_database(connection)
            connection.executemany("""
                INSERT INTO forecast_requests
                    (id, city, latitude, longitude, timezone, start_date, end_date)
                VALUES (?, ?, 49, -123, 'auto', '2026-12-09', '2026-12-10')
            """, [(7, 'Montréal, "Québec"'), (12, "Toronto")])
            connection.executemany("""
                INSERT INTO forecast_days
                    (request_id, day, low, high, low_unit, high_unit)
                VALUES (?, ?, ?, ?, ?, ?)
            """, [
                (7, "2026-12-10", None, 5.5, "°C", "°C"),
                (7, "2026-12-09", -2, 0, "°C", "°F"),
                (12, "2026-12-09", 10, 20, "°C", "°C"),
            ])

    def test_export_from_menu_writes_selected_saved_days_in_order(self):
        with patch("builtins.input", side_effect=["5", "7", "7"]), \
             patch("weather.get_json", side_effect=AssertionError("No API calls")), \
             patch("sys.stdout", new_callable=io.StringIO) as output:
            weather.main()
        path = self.db_path.with_name("forecast_7.csv")
        with path.open(newline="", encoding="utf-8") as exported:
            self.assertEqual(list(csv.reader(exported)), [
                ["city", "date", "low", "high", "low_unit", "high_unit"],
                ['Montréal, "Québec"', "2026-12-09", "-2.0", "0.0", "°C", "°F"],
                ['Montréal, "Québec"', "2026-12-10", "", "5.5", "°C", "°C"],
            ])
        self.assertIn(f"Saved forecast CSV to: {path.resolve()}", output.getvalue())
        self.assertFalse(self.db_path.with_name("forecast_12.csv").exists())

    def test_return_from_picker_creates_no_csv(self):
        with patch("builtins.input", side_effect=["5", "0", "7"]), \
             patch("sys.stdout", new_callable=io.StringIO):
            weather.main()
        self.assertEqual(list(self.db_path.parent.glob("*.csv")), [])

    def test_interrupted_export_preserves_previous_csv(self):
        path = self.db_path.with_name("forecast_7.csv")
        path.write_bytes(b"previous export\n")

        def interrupted_days(connection, request_id):
            yield ("2026-12-09", -2, 0, "°C", "°F")
            raise sqlite3.OperationalError("simulated read failure")

        with patch("builtins.input", return_value="7"), \
             patch("weather.saved_days", interrupted_days), \
             patch("sys.stdout", new_callable=io.StringIO) as output:
            weather.export_saved_forecast()
        self.assertEqual(path.read_bytes(), b"previous export\n")
        self.assertEqual(set(path.parent.iterdir()), {self.db_path, path})
        self.assertIn("Could not export the forecast", output.getvalue())

    def test_empty_history_creates_no_csv(self):
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.execute("DELETE FROM forecast_days")
            connection.execute("DELETE FROM forecast_requests")
        with patch("builtins.input") as prompt, \
             patch("sys.stdout", new_callable=io.StringIO) as output:
            weather.export_saved_forecast()
        prompt.assert_not_called()
        self.assertIn("No saved weather yet.", output.getvalue())
        self.assertEqual(list(self.db_path.parent.glob("*.csv")), [])


class ReturnToMainMenuTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.db_path = Path(directory) / "weather.db"
        self.enterContext(patch("weather.DB_PATH", self.db_path))
        self.place = {"name": "Vancouver", "latitude": 49, "longitude": -123,
                      "timezone": "America/Vancouver"}
        forecast = {
            "timezone": "America/Vancouver",
            "daily": {"time": ["2026-12-09"], "temperature_2m_min": [1],
                      "temperature_2m_max": [5]},
            "daily_units": {"temperature_2m_min": "°C", "temperature_2m_max": "°C"},
        }
        weather.save_forecast(self.place, "2026-12-09", "2026-12-09", forecast,
                              "2026-12-08T00:00:00+00:00")
        self.original = self.snapshot()

    def test_incomplete_update_preserves_saved_forecast(self):
        for dates, lows, end in [
            (["2026-12-09"], [1], "2026-12-10"),
            (["2026-12-09", "2026-12-09"], [1, 2], "2026-12-10"),
            (["2026-12-09", "2026-12-10"], [1], "2026-12-10"),
            ({"2026-12-09": 1}, [1], "2026-12-09"),
            ([], [], "2026-12-08"),
        ]:
            with self.subTest(dates=dates, lows=lows, end=end):
                response = {
                    "timezone": "America/Vancouver",
                    "daily": {"time": dates, "temperature_2m_min": lows,
                              "temperature_2m_max": [5] * len(dates)},
                    "daily_units": {"temperature_2m_min": "°C", "temperature_2m_max": "°C"},
                }
                with self.assertRaisesRegex(ValueError, "Incomplete forecast response"):
                    weather.save_forecast(self.place, "2026-12-09", end, response,
                                          "2026-12-09T00:00:00+00:00", request_id=1)
                self.assertEqual(self.snapshot(), self.original)

    def snapshot(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            return (
                connection.execute("SELECT * FROM forecast_requests ORDER BY id").fetchall(),
                connection.execute(
                    "SELECT * FROM forecast_days ORDER BY request_id, day"
                ).fetchall(),
            )

    def assert_returns_to_menu(self, answers, responses=()):
        with patch("builtins.input", side_effect=[*answers, "7"]) as prompt, \
             patch("weather.get_json", side_effect=list(responses)) as api, \
             patch("sys.stdout", new_callable=io.StringIO) as output:
            weather.main()
        self.assertEqual(output.getvalue().count("1. Get weather"), 2)
        self.assertEqual(api.call_count, len(responses))
        self.assertTrue(prompt.call_args.args[0].startswith("Choose an option"))
        for call in prompt.call_args_list:
            self.assertIn("0 to return to the main menu", call.args[0])
        self.assertEqual(self.snapshot(), self.original)
        self.assertEqual(list(self.db_path.parent.glob("*.csv")), [])

    def test_zero_returns_from_each_prompt_without_changing_saved_data(self):
        search = {"results": [self.place]}
        ambiguous_search = {"results": [self.place, {**self.place, "name": "Other city"}]}
        cases = [
            ("main menu", ["0"], []),
            ("city search", ["1", "0"], []),
            ("place selection", ["1", "Vancouver", "0"], [ambiguous_search]),
            ("weather type", ["1", "Vancouver", "0"], [search]),
            ("start date", ["1", "Vancouver", "2", "0"], [search]),
            ("end date", ["1", "Vancouver", "2", "2026-12-09", "0"], [search]),
            ("one date", ["1", "Vancouver", "3", "0"], [search]),
            ("history ID", ["2", "0"], []),
            ("update ID", ["3", "0"], []),
            ("update start date", ["3", "1", "0"], []),
            ("update end date", ["3", "1", "2026-12-09", "0"], []),
            ("delete ID", ["4", "0"], []),
            ("delete confirmation", ["4", "1", "0"], []),
            ("export ID", ["5", "0"], []),
        ]
        for stage, answers, responses in cases:
            with self.subTest(stage=stage):
                self.assert_returns_to_menu(answers, responses)

    def test_zero_works_after_invalid_input(self):
        search = {"results": [self.place]}
        cases = [
            (["1", "Vancouver", "bad", "0"], [search]),
            (["1", "Vancouver", "3", "bad", "0"], [search]),
            (["1", "Vancouver", "2", "2026-12-10", "2026-12-09", "0"], [search]),
            (["2", "bad", "999", "0"], []),
        ]
        for answers, responses in cases:
            with self.subTest(answers=answers):
                self.assert_returns_to_menu(answers, responses)

    def test_zero_works_during_new_and_updated_forecast_api_retries(self):
        for update in (False, True):
            for field in ("start_date", "end_date"):
                with self.subTest(update=update, field=field):
                    prefix = ["3", "1"] if update else ["1", "Vancouver", "2"]
                    responses = [] if update else [{"results": [self.place]}]
                    self.assert_returns_to_menu(
                        prefix + ["2026-12-09", "2026-12-30", "0"],
                        responses + [rejection(field=field)],
                    )

    def test_zero_works_during_one_day_api_retry(self):
        for field in ("start_date", "end_date"):
            with self.subTest(field=field):
                self.assert_returns_to_menu(
                    ["1", "Vancouver", "3", "2026-12-30", "0"],
                    [{"results": [self.place]}, rejection(field=field)],
                )


if __name__ == "__main__":
    unittest.main()
