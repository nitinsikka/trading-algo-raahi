import os
import sys
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import time
import yaml
import argparse
import warnings
from datetime import datetime, timedelta
import pandas as pd
from rich.console import Console
from rich.table import Table
from playsound import playsound

from logger import logger
from brokers.zerodha import ZerodhaBroker

warnings.filterwarnings("ignore")

class OITracker:
    def __init__(self, broker, config):
        """
        Initializes the OITracker.

        Args:
            broker: An instance of a broker class (e.g., ZerodhaBroker).
            config (dict): A dictionary containing the configuration parameters.
        """
        self.broker = broker
        self.config = config
        self.console = Console()

        # Load instruments
        self.broker.download_instruments()
        self.instruments = self.broker.instruments_df
        self.nifty_options = self.instruments[
            self.instruments['tradingsymbol'].str.startswith(self.config['symbol_initials']) &
            (self.instruments['segment'] == 'NFO-OPT')
        ]

        if self.nifty_options.empty:
            logger.error(f"No instruments found for {self.config['symbol_initials']}. Exiting.")
            sys.exit(1)

        self.strike_difference = self._get_strike_difference()
        logger.info(f"Strike difference for {self.config['symbol_initials']} is {self.strike_difference}")

        # Data storage
        self.history = {}  # To store OI and price data over time
        self.time_intervals = sorted(self.config['color_thresholds'].keys())

    def _get_strike_difference(self):
        """
        Calculates the difference between consecutive strikes for the NIFTY options.
        """
        ce_instruments = self.nifty_options[self.nifty_options['instrument_type'] == 'CE']
        if len(ce_instruments) < 2:
            logger.warning("Not enough CE instruments to determine strike difference. Assuming 50.")
            return 50

        # Sort by strike price and find the difference between the first two
        strikes = sorted(ce_instruments['strike'].unique())
        return strikes[1] - strikes[0]

    def run(self):
        """
        Starts the main loop of the OI tracker.
        """
        while True:
            self._update_data_and_display()
            time.sleep(self.config['update_interval'])

    def _update_data_and_display(self):
        """
        Fetches the latest data, calculates changes, and displays the tables.
        """
        now = datetime.now()

        # Get strikes to track
        atm_strike = self._get_atm_strike()
        strikes_to_track = self._get_strikes(atm_strike)

        # Update history with current data
        self._update_history(now, strikes_to_track)

        # Prune old data from history
        self._prune_history(now)

        # Calculate and display tables
        self._calculate_and_display_tables(now, strikes_to_track)

    def _calculate_and_display_tables(self, now, strikes):
        """
        Calculates the changes and displays the data in tables.
        """
        self.console.clear()

        red_cell_count_calls = 0
        red_cell_count_puts = 0
        total_cells = len(strikes) * len(self.time_intervals)

        # --- Call Options Table ---
        call_table = Table(title="[bold cyan]Call Options OI Change[/bold cyan]")
        call_table.add_column("Strike", justify="right", style="bold magenta")
        call_table.add_column("Current OI", justify="right")
        for interval in self.time_intervals:
            call_table.add_column(f"{interval} min", justify="right")

        for strike in sorted(strikes):
            row = [str(strike)]
            key = f"{strike}CE"

            current_oi = self._get_latest_oi(key)
            row.append(f"{current_oi:,}")

            for interval in self.time_intervals:
                change_pct, change_abs, is_significant = self._get_change(key, now, interval, 'oi')
                if is_significant:
                    red_cell_count_calls += 1
                    style = "on red"
                else:
                    style = ""
                row.append(f"[{style}]{change_pct:.2f}% ({change_abs:,})[/{style}]")
            call_table.add_row(*row)

        # --- Put Options Table ---
        put_table = Table(title="[bold cyan]Put Options OI Change[/bold cyan]")
        put_table.add_column("Strike", justify="right", style="bold magenta")
        put_table.add_column("Current OI", justify="right")
        for interval in self.time_intervals:
            put_table.add_column(f"{interval} min", justify="right")

        for strike in sorted(strikes):
            row = [str(strike)]
            key = f"{strike}PE"

            current_oi = self._get_latest_oi(key)
            row.append(f"{current_oi:,}")

            for interval in self.time_intervals:
                change_pct, change_abs, is_significant = self._get_change(key, now, interval, 'oi')
                if is_significant:
                    red_cell_count_puts += 1
                    style = "on red"
                else:
                    style = ""
                row.append(f"[{style}]{change_pct:.2f}% ({change_abs:,})[/{style}]")
            put_table.add_row(*row)

        # --- NIFTY Table ---
        nifty_table = Table(title="[bold cyan]NIFTY Price Change[/bold cyan]")
        nifty_table.add_column("Price", justify="right")
        for interval in self.time_intervals:
            nifty_table.add_column(f"{interval} min", justify="right")

        current_price = self.history.get('NIFTY', [])[-1]['price'] if self.history.get('NIFTY') else 0
        nifty_row = [f"{current_price:,.2f}"]
        for interval in self.time_intervals:
            change_pct, change_abs, _ = self._get_change('NIFTY', now, interval, 'price')
            nifty_row.append(f"{change_pct:.2f}% ({change_abs:,.2f})")
        nifty_table.add_row(*nifty_row)

        self.console.print(call_table)
        self.console.print(put_table)
        self.console.print(nifty_table)

        self._check_and_play_alert(red_cell_count_calls, red_cell_count_puts, total_cells)

    def _check_and_play_alert(self, red_cell_count_calls, red_cell_count_puts, total_cells):
        """
        Checks if the alert threshold is breached and plays a sound.
        """
        if total_cells == 0:
            return

        alert_threshold = self.config['alert_threshold_percentage']

        if (red_cell_count_calls / total_cells) * 100 > alert_threshold or \
           (red_cell_count_puts / total_cells) * 100 > alert_threshold:

            sound_file = self.config.get('alert_sound_file')
            if not sound_file or not os.path.exists(sound_file):
                logger.warning("Alert sound file not found. Creating a default one.")
                self._create_default_alert_sound()
                sound_file = "alert.wav"

            try:
                logger.info("Alert threshold breached! Playing sound...")
                playsound(sound_file)
            except Exception as e:
                logger.error(f"Could not play sound: {e}")

    def _create_default_alert_sound(self):
        """
        Creates a simple default alert sound file (alert.wav).
        """
        import wave
        import math

        sRate = 44100
        nSamples = sRate * 1  # 1 second
        frequency = 440.0 # A4 note

        wav_file = wave.open("alert.wav", "w")
        wav_file.setparams((1, 2, sRate, nSamples, "NONE", "uncompressed"))

        for i in range(nSamples):
            value = int(32767.0 * math.cos(frequency * math.pi * float(i) / float(sRate)))
            wav_file.writeframes(value.to_bytes(2, 'little', signed=True))

        wav_file.close()


    def _get_latest_oi(self, key):
        if key in self.history and self.history[key]:
            return self.history[key][-1]['oi']
        return 0

    def _get_change(self, key, now, interval_minutes, data_key):
        """
        Calculates the percentage and absolute change for a given key and interval.
        """
        if key not in self.history or not self.history[key]:
            return 0.0, 0, False

        history_data = self.history[key]
        current_record = history_data[-1]
        current_value = current_record[data_key]

        past_timestamp = now - timedelta(minutes=interval_minutes)

        # Find the record closest to the past_timestamp
        past_record = min(history_data, key=lambda x: abs(x['timestamp'] - past_timestamp))
        past_value = past_record[data_key]

        if past_value == 0:
            return 0.0, 0, False

        abs_change = current_value - past_value
        pct_change = (abs_change / past_value) * 100

        is_significant = False
        if data_key == 'oi':
            threshold = self.config['color_thresholds'].get(interval_minutes)
            if threshold and pct_change > threshold:
                is_significant = True

        return pct_change, abs_change, is_significant


    def _get_atm_strike(self):
        """
        Fetches the current NIFTY price and determines the ATM strike.
        """
        try:
            quote = self.broker.get_quote(self.config['index_symbol'])
            ltp = quote[self.config['index_symbol']]['last_price']
            # Round to the nearest strike difference (e.g., 50)
            atm_strike = round(ltp / self.strike_difference) * self.strike_difference
            return atm_strike
        except Exception as e:
            logger.error(f"Error getting NIFTY quote: {e}")
            return None

    def _get_strikes(self, atm_strike):
        """
        Generates the list of strikes to track based on the ATM strike.
        """
        if atm_strike is None:
            return []

        strikes = [atm_strike + i * self.strike_difference for i in range(-self.config['strikes_to_show'], self.config['strikes_to_show'] + 1)]
        return strikes

    def _get_instrument_token(self, strike, option_type):
        """
        Finds the instrument token for a given strike and option type.
        """
        symbol = f"{self.config['symbol_initials']}{int(strike)}{option_type}"
        instrument = self.nifty_options[self.nifty_options['tradingsymbol'] == symbol]
        if not instrument.empty:
            return instrument.iloc[0]['instrument_token']
        return None

    def _update_history(self, timestamp, strikes):
        """
        Fetches and stores the current OI and NIFTY price in the history dictionary.
        """
        # Store NIFTY price
        try:
            quote = self.broker.get_quote(self.config['index_symbol'])
            nifty_price = quote[self.config['index_symbol']]['last_price']
            if 'NIFTY' not in self.history:
                self.history['NIFTY'] = []
            self.history['NIFTY'].append({'timestamp': timestamp, 'price': nifty_price})
        except Exception as e:
            logger.error(f"Could not fetch NIFTY price: {e}")


        # Store OI for each strike
        for strike in strikes:
            for option_type in ['CE', 'PE']:
                instrument_token = self._get_instrument_token(strike, option_type)
                if instrument_token:
                    try:
                        # Fetch historical data for the last minute to get the latest OI
                        from_date = timestamp.date()
                        to_date = timestamp.date()
                        data = self.broker.kite.historical_data(instrument_token, from_date, to_date, "minute", oi=True)
                        if data:
                            latest_oi = data[-1]['oi']
                            key = f"{strike}{option_type}"
                            if key not in self.history:
                                self.history[key] = []
                            self.history[key].append({'timestamp': timestamp, 'oi': latest_oi})
                    except Exception as e:
                        logger.error(f"Error fetching OI for {strike}{option_type}: {e}")

    def _prune_history(self, now):
        """
        Removes data from history that is older than the longest time interval.
        """
        max_interval_minutes = max(self.time_intervals)
        cutoff = now - timedelta(minutes=max_interval_minutes)
        for key in self.history:
            self.history[key] = [d for d in self.history[key] if d['timestamp'] > cutoff]


if __name__ == "__main__":
    # Load default configuration from YAML file
    config_file = os.path.join(os.path.dirname(__file__), "configs/oi_tracker.yml")
    with open(config_file, 'r') as f:
        config = yaml.safe_load(f)['default']

    parser = argparse.ArgumentParser(description="OI Tracker")
    # Add arguments for all config options, similar to survivor.py
    parser.add_argument('--symbol-initials', type=str, help='Option series identifier')
    args = parser.parse_args()

    # Override config with command line arguments if provided
    if args.symbol_initials:
        config['symbol_initials'] = args.symbol_initials

    # Initialize broker
    if os.getenv("BROKER_TOTP_ENABLE") == "true":
        logger.info("Using TOTP login flow")
        broker = ZerodhaBroker(without_totp=False)
    else:
        logger.info("Using normal login flow")
        broker = ZerodhaBroker(without_totp=True)

    # Initialize and run the OI Tracker
    try:
        tracker = OITracker(broker, config)
        tracker.run()
    except KeyboardInterrupt:
        logger.info("OI Tracker stopped by user.")
    except Exception as e:
        logger.error(f"An unexpected error occurred: {e}", exc_info=True)
