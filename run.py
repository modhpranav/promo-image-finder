#!/usr/bin/env python3
"""Convenience launcher so users don't need to remember `python -m`.

Usage:
    python run.py --url <product_url> --color <color>
"""
from promo_image_finder.cli import main
import sys

if __name__ == "__main__":
    sys.exit(main())
