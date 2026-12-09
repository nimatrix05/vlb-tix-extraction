"""api_service: all HTTP endpoints of the Bild workflow.

    runs          start the workflow for one book and get its facts as JSON (calls bild_service)
                  python -m api_service runs [--port 8001]
    featurestore  shared fact store (PostgreSQL, test tool until the central database exists)
                  python -m api_service featurestore serve-local [--port 8000]

The workflow itself lives in bild_service and has no HTTP code. Nothing is imported here, so the fact store image
needs only this package (see deploy/featurestore/Dockerfile).
"""
