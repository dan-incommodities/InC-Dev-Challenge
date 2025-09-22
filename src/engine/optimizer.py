import itertools
import json
import pandas as pd
from pathlib import Path
from typing import Optional, Tuple

class GridSearchOptimizer:
    
    def __init__(self, model_params: dict, search_grid: dict = None):
        """
        args:
            model_params: A dictionary of the default model parameters
            search_grid: An optional dictionary defining the search ranges for specific parameters
                         e.g., {'param_name': [start, stop, step]}
        """
        self._model_params = model_params.copy()
        self._search_grid = search_grid or {}
        self._last = None
        
        self._checkpoint_dir = None
        self._history_path = None
        self._pnl_path = None
        
        self._parameter_combinations = []
        self._iterator = iter([])
        self._history = []
        self._pnl_store = {}
        self._counter = 0


    def set_checkpoint_dir(self, artifacts_dir: Path):
        """
        sets the checkpoint directory, initializes all necessary data stores
        and loads existing history if available
        
        args:
            artifacts_dir: directory path for saving checkpoint files
        """
        self._checkpoint_dir = artifacts_dir
        self._history_path = self._checkpoint_dir / "optimizer_history.json"
        self._pnl_path = self._checkpoint_dir / "pnl_data.pkl"

        if self._history_path.exists():
            self.load_checkpoint()
            print("Checkpoint loaded. Resuming optimization.")
        else:
            self._parameter_combinations = self._generate_combinations()
            self._iterator = iter(self._parameter_combinations)
            self._counter = 0
            print("No checkpoint found. Starting new optimization run.")


    def _generate_combinations(self):

        # creates a list of all unique parameter dictionaries to be tested
        search_params = {k: range(v[0], v[1] + 1, v[2]) for k, v in self._search_grid.items()}
        
        all_param_names = list(set(self._model_params.keys()) | set(search_params.keys()))
        
        param_values = [
            list(search_params.get(name, [self._model_params.get(name)]))
            for name in all_param_names
        ]
        
        combinations = list(itertools.product(*param_values))
        param_dicts = [dict(zip(all_param_names, combo)) for combo in combinations]
        
        if self._model_params not in param_dicts:
            param_dicts.insert(0, self._model_params)
        
        return param_dicts


    def save_checkpoint(self):

        # saves the current optimization state to files
        if not self._checkpoint_dir:
            return

        self._checkpoint_dir.mkdir(parents=True, exist_ok=True)
        
        checkpoint_data = {
            'history': self._history,
            'parameter_combinations': self._parameter_combinations
        }
        with open(self._history_path, 'w') as f:
            json.dump(checkpoint_data, f, indent=2)
        
        if self._pnl_store:
            pnl_df = pd.DataFrame(self._pnl_store)
            pnl_df.to_pickle(self._pnl_path)


    def load_checkpoint(self):

        # loads state from a checkpoint and rebuilds the iterator to resume
        if self._history_path and self._history_path.exists():
            with open(self._history_path, 'r') as f:
                checkpoint_data = json.load(f)
                self._history = checkpoint_data.get('history', [])
                self._parameter_combinations = checkpoint_data.get('parameter_combinations', [])

            if self._pnl_path and self._pnl_path.exists():
                pnl_df = pd.read_pickle(self._pnl_path)
                self._pnl_store = {col: pnl_df[col] for col in pnl_df.columns}

            completed_params = {json.dumps(h['model_params'], sort_keys=True) for h in self._history}
            remaining_params = [
                p for p in self._parameter_combinations 
                if json.dumps(p, sort_keys=True) not in completed_params
            ]
            self._iterator = iter(remaining_params)
            self._counter = len(self._history)
            
            print(f"Resuming optimization from step {self._counter}.")


    def next(self) -> Tuple[int, dict]:

        # returns a tuple of the current counter and the next parameter combination
        # raises ValueError if a checkpoint directory has not been set

        if self._checkpoint_dir is None:
            raise ValueError("Checkpoint directory not set. Call set_checkpoint_dir() first.")

        try:
            next_params = next(self._iterator)
            self._last = next_params.copy()
            self._counter += 1
            return self._counter, next_params
        except StopIteration:
            raise StopIteration("No more parameter combinations to evaluate.")


    def empty(self) -> bool:
        # checks if the optimizer has any more parameter combinations to yield
        return self._counter >= len(self._parameter_combinations)


    def capture(self, metrics: dict, pnl_series: Optional[pd.Series] = None):

        # captures the metrics and optional PnL series of the last run and stores them in history

        history_item = metrics.copy()
        history_item['model_params'] = self._last
        history_item['run_id'] = self._counter
        self._history.append(history_item)
        
        if pnl_series is not None:
            self._pnl_store[self._counter] = pnl_series


    def best(self, metric: str) -> Tuple[dict, Optional[pd.Series]]:

        """
        finds the best model parameters based on a given metric and returns
        the parameters and the corresponding PnL series
        """

        if not self._history:
            return {}, None
        
        best_run = max(self._history, key=lambda x: x.get(metric, float('-inf')))
        best_params = best_run.get('model_params', {})
        pnl_series = self._pnl_store.get(best_run.get('run_id'))
        
        return best_params, pnl_series


    def worst(self, metric: str) -> Tuple[dict, Optional[pd.Series]]:

        """
        finds the worst model parameters based on a given metric and returns
        the parameters and the corresponding PnL series
        """

        if not self._history:
            return {}, None

        worst_run = min(self._history, key=lambda x: x.get(metric, float('inf')))
        worst_params = worst_run.get('model_params', {})
        pnl_series = self._pnl_store.get(worst_run.get('run_id'))
        
        return worst_params, pnl_series