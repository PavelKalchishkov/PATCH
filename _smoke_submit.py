"""Compatibility entry point for the local submission smoke check."""
from runpy import run_module


if __name__ == "__main__":
    run_module("qa.automated.smoke_submit", run_name="__main__")
