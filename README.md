# PM Accelerator Weather App

By Javad Yousefian

I made this for PM Accelerator's AI Engineer internship assessment. My first goal was to print the temperature in Vancouver. Later, when I wanted to check tomorrow's weather in Langley, the app asked me for a start date and an end date. Typing the same date twice felt awkward, so I added a one-day option.

## Run it

I tested it on my Mac with Python 3.13.5. You'll need Python 3.11 or newer. Open a terminal in the project folder and run this command.

```sh
python3 weather.py
```

Weather lookups need internet access. The app uses Python's built-in libraries and can get data from Open-Meteo without an API key.

## Try it with Vancouver

1. Choose **1. Get weather**, type `Vancouver`, and pick **Vancouver, British Columbia, Canada** from the list.
2. Choose **3. Forecast for one day** and type tomorrow's date as `YYYY-MM-DD`. You'll get the low and high in Celsius and a forecast ID.
3. Use that ID in **2. View history** to see the forecast again. To get a file you can open in a spreadsheet, choose **5. Export history entry to CSV** and enter the same ID. The terminal prints the file path.

If you pick the wrong place, type `0` to get back to the main menu. Choose **7. Exit** to quit.

## Where the data goes

The app keeps current readings and forecasts in `weather.db`, a SQLite database beside `weather.py`. When you check the current temperature, the app saves the reading and prints its ID. Use that ID in history to see the temperature again, or choose **3. Update history entry** to fetch a fresh reading for the same place. Updating a forecast lets you change its dates.

If you've saved more than 10 entries, `n` shows older ones and `p` takes you back. If you already know the ID, you can type it on any page.

If you export forecast 6, look for `forecast_6.csv` in that same folder. There's one row per day. A current reading exports to `current_<id>.csv` with one temperature and timestamp. History and CSV exports both use the saved temperatures. Exporting the same ID again replaces the CSV.

## Tests

```sh
python3 -m unittest -v
```

The tests use sample weather data and a temporary database. One thing I checked by hand, too, was starting an update for Langley and typing `0` at the end-date prompt. When I opened history again, both original days were still there.
