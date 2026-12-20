"""Run prepare.py once before running these tests, as the APK build does."""
import sys
from pathlib import Path

ANDROID = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ANDROID / "app/build/mobile/python"), str(ANDROID / "app/src/main/python")]
