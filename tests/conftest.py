"""Test-wide settings: the end-user app's hourly horizon job never runs in tests (tests call it directly)."""
import os

os.environ["APP_HORIZON"] = "off"
