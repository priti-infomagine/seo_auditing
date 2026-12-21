#!/usr/bin/env python3
"""
Standalone test for the Claude SEO audit module.
Runs without starting the FastAPI server.
"""
import json
import sys
from pathlib import Path

# Make the new module importable
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.modules.claude_seo_audit.service import run_full_audit  # noqa: E402


if __name__ == "__main__":
    result = run_full_audit(
        url="https://kanhahometutions.com",
        max_pages=50,
        render_mode="always",
        timeout_ms=30000,
    )
    print(json.dumps(result, indent=2, default=str))
