from __future__ import annotations
import logging
from dataclasses import dataclass
import pandas as pd
import seaborn as sns
import matplotlib.pyplot as plt

from src.utils.config import Config, build_component
from src.utils.logging import setup_logging
from src.utils.calendar import entry_days
from typing import Tuple
import json

log = logging.getLogger(__name__)


def split_data(df: pd.DataFrame, split_percentage: float) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """
    splits a DataFrame into in-sample and out-of-sample datasets based on time
    
    args`:
        df: The full DataFrame with a datetime index
        split_percentage: The fraction of data to use for the in-sample set (0.7 for 70%)

    returns:
        tuple containing the in-sample and out-of-sample DataFrames
    """


    if split_percentage < 0 or split_percentage > 1:
        raise ValueError("split_percentage must be between 0 and 1.")
    
    # get unique dates and determine the split point
    unique_dates = sorted(df.index.get_level_values('entry_time').unique())
    split_index = int(len(unique_dates) * split_percentage)
    split_date = unique_dates[split_index]

    # split the data chronologically
    in_sample_df = df.loc[pd.IndexSlice[:split_date - pd.Timedelta('1s'), :]]
    out_of_sample_df = df.loc[pd.IndexSlice[split_date:, :]]
    
    log.info("Data split at %s. In-sample days: %d, Out-of-sample days: %d", 
             split_date.date(), len(in_sample_df.index.get_level_values('entry_time').unique()), 
             len(out_of_sample_df.index.get_level_values('entry_time').unique()))

    return in_sample_df, out_of_sample_df


@dataclass
class BacktestEngine:
    cfg: Config

    def _run_single_backtest(self, data_partition: pd.DataFrame, run_name: str, model, policy, risk, broker, reporter):

        engine_cfg = self.cfg.raw.get("engine", {})
        start = pd.to_datetime(engine_cfg.get("start")) if engine_cfg.get("start") else data_partition.index.get_level_values(0).min()
        end = pd.to_datetime(engine_cfg.get("end")) if engine_cfg.get("end") else data_partition.index.get_level_values(0).max()
        
        days = [d for d in entry_days(data_partition) if (d >= start and d <= end)]
        log.info("Running %s backtest from %s to %s (%d days)", run_name, start.date(), end.date(), len(days))

        daily_pnl = {}
        for i, day in enumerate(days):
            past = data_partition.loc[pd.IndexSlice[: day - pd.Timedelta("1ns"), :]]
            today = data_partition.loc[(day, slice(None))]
            
            # skip if no data for the current day
            if today.empty:
                log.warning("Skipping day %s: no data found.", day)
                continue

            log.debug("Day %s: fit on %d rows, predict on 24", day, len(past))

            model.fit(past)
            preds = model.predict(today)

            lo, hi = tuple(self.cfg.raw.get("risk", {}).get("per_hour_bounds", [-10, 10]))
            targets = policy.target_positions(preds, (lo, hi))
            targets = risk.enforce(targets)

            res = broker.settle(today, targets)
            daily_pnl[day] = res["daily_pnl"]

        pnl_series = pd.Series(daily_pnl).sort_index()
        reporter.save(pnl_series, run_name)
        log.info("Done with %s run. Metrics and plot saved.", run_name)

        return pnl_series

    def run(self, split_percentage: float = 0.7) -> None:
        artifacts = self.cfg.artifacts_dir
        setup_logging(artifacts)
        log.info("Artifacts dir: %s", artifacts)
       

        # build components
        data_cfg = self.cfg.raw["data"]
        comp = self.cfg.raw["components"]
        ds = build_component(comp["datasource"], path=data_cfg["path"])
        model = build_component(comp["model"])
        optimizer = build_component(comp["optimizer"], **self.cfg.raw.get("optimizer",{}))
        optimizer.set_checkpoint_dir(artifacts)
        policy = build_component(comp["policy"])
        risk = build_component(comp["risk"], **self.cfg.raw.get("risk", {}))
        broker = build_component(comp["broker"], **self.cfg.raw.get("costs", {}))
        reporter = build_component(comp["reporter"], artifacts_dir=artifacts)

        # load data up to end_now
        engine_cfg = self.cfg.raw.get("engine", {})
        end_now = pd.to_datetime(engine_cfg.get("end_now")) if engine_cfg.get("end_now") else None
        full = ds.load(end_now=end_now)

        in_sample_data, out_of_sample_data = split_data(full, split_percentage)

        # do grid search optimization
        # suppress reporter output while doing grid search
        # all history is saved by the optimizer object
        reporter.write = False 
        while not optimizer.empty():
            # run backtest on in-sample data, set model_params to next group in search
            counter, new_params = optimizer.next()
            test_run = f"in_sample_{counter:02d}"
            log.info(f"Starting Backtest: {test_run}")
            model.set(new_params)
            pnl_series_is = self._run_single_backtest(in_sample_data, test_run, model, policy, risk, broker, reporter)

            # keep track of each metrics 'score' per model param set
            optimizer.capture(reporter._metrics, pnl_series=pnl_series_is)
            # save checkpoint after each run
            optimizer.save_checkpoint()

        # use best model parameters against oos testing
        best_params, best_pnl_insample = optimizer.best(metric="sharpe")
        log.info(f"Out-of-sample Setup: Using best model parameters:\n{json.dumps(best_params,indent=2)}")
        model.set(best_params)

        # run backtest on out-of-sample data
        reporter.write = True
        pnl_series_oos = self._run_single_backtest(out_of_sample_data, "out_of_sample", model, policy, risk, broker, reporter)

        # plot and save pnl charts
        self._plot_pnl(best_pnl_insample, pnl_series_oos, f"{artifacts}/pnl_curves.png")
        
        log.info("Finished both backtest runs and saved charts.")

    def _plot_pnl(self, pnl_series_is: pd.Series, pnl_series_oos: pd.Series, filename: str):

        fig, axes = plt.subplots(nrows=2, ncols=1, figsize=(10, 10), sharex=False)
        
        sns.lineplot(data=pnl_series_is.cumsum(), ax=axes[0], marker='o', markersize=4)
        axes[0].set_title("Best In-Sample Cumulative P&L")
        axes[0].set_xlabel("Date")
        axes[0].set_ylabel("Cumulative P&L ($)")
        axes[0].grid(True)
        
        sns.lineplot(data=pnl_series_oos.cumsum(), ax=axes[1], marker='o', markersize=4)
        axes[1].set_title("Out-of-Sample Cumulative P&L")
        axes[1].set_xlabel("Date")
        axes[1].set_ylabel("Cumulative P&L ($)")
        axes[1].grid(True)
        
        plt.tight_layout()
        plt.savefig(filename)
        plt.close()

