from .server import _log, main

if __name__ == "__main__":
    import asyncio

    try:
        asyncio.run(main())
    except BaseException as exc:  # record why we died, then re-raise unchanged
        _log("ERROR", f"MCP server exiting: {type(exc).__name__}: {exc}")
        raise
