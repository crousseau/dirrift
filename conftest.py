# Copyright (c) 2026 Charly Rousseau <charly.rousseau@icm-institute.org>
# SPDX-License-Identifier: GPL-3.0-or-later
"""Put the repo root on sys.path so `dirrift` and `tools` import in tests."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
