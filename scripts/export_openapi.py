"""
File: export_openapi.py
Description: Exports the FastAPI OpenAPI 3.1 schema to docs/openapi.json
             without starting the uvicorn server or connecting to NFC hardware.
Project: smart_locker/scripts
Notes: Usage: python -m scripts.export_openapi
"""

import json
from pathlib import Path

from smart_locker.api.server import create_app

OUTPUT_PATH = Path(__file__).resolve().parent.parent / "docs" / "openapi.json"


def export_openapi(output_path: Path = OUTPUT_PATH) -> Path:
    """Generate and write the FastAPI OpenAPI schema to a JSON file.

    Builds the FastAPI application via ``create_app()``, extracts its OpenAPI
    schema dictionary, and writes it formatted with 2-space indentation.

    Args:
        output_path: Destination file path for the generated OpenAPI JSON.

    Returns:
        Path: The resolved path to the written OpenAPI specification file.
    """
    app = create_app()
    schema = app.openapi()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(schema, indent=2) + "\n", encoding="utf-8")
    return output_path


def main() -> None:
    """CLI entry point to export the OpenAPI schema to docs/openapi.json.

    Returns:
        None. Prints the output file path to stdout.
    """
    written = export_openapi()
    print(f"OpenAPI schema exported to {written}")


if __name__ == "__main__":
    main()
