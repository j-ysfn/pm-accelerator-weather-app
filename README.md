# PM Accelerator Weather App

A terminal app by Javad Yousefian that uses Open-Meteo to look up current weather and daily forecasts in Celsius. You can save forecasts, view history, update or delete saved forecasts, and export them to CSV.

## Run the app

Use Python 3.11 or newer to run the app and tests. No third-party packages or API key are needed. Weather lookups need an internet connection.

Open a terminal in the project folder and run:

```sh
python3 weather.py
```

Follow the numbered menus. Type `0` at any prompt to return to the main menu, or choose `7. Exit` to close the app. Deleting a forecast requires typing exactly `y` at the confirmation prompt.

## Example: Vancouver forecast

1. Choose `1. Get weather` and enter `Vancouver`. If several places appear, choose Vancouver, British Columbia, Canada.
2. Choose `3. Forecast for one day` in the weather-type menu.
3. Enter today's date in `YYYY-MM-DD` format. If the API rejects the date, choose a new date from the allowed range shown. The app displays the city, date, low, and high, and saves the forecast. Note its saved request ID.
4. Back at the main menu, choose `2. View history`, then enter that ID to see the saved daily temperatures.
5. Choose `5. Export saved forecast to CSV`, then enter the same ID. The app prints the full path to the CSV file.

## Saved files

The SQLite database, `weather.db`, is created when needed beside `weather.py`. It keeps saved forecast requests and their daily temperatures between runs. Current weather lookups are not saved.

CSV exports are saved in the same folder as `forecast_<id>.csv`. Each contains one row per day, in date order, with columns `city`, `date`, `low`, `high`, `low_unit`, and `high_unit`. Exporting the same ID again replaces its CSV file. History and exports use saved data without fetching new weather.

## Run the tests

From the project folder, run:

```sh
python3 -m unittest -v
```

Tests use simulated API responses and temporary databases and CSV files. They check date retries, one-day saving, history and export, deletion and rollback, and returning to the main menu without changing saved data.
