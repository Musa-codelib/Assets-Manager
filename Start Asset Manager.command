#!/bin/zsh
# Double-click to start Asset Manager (opens the search page in your browser).
cd "$(dirname "$0")"
exec /usr/bin/env python3 asset_manager.py serve
