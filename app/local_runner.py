"""Local supervisor entry point with an explicit graceful-stop handle."""
import os
import uvicorn
from .main import app


if __name__ == "__main__":
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=int(os.environ.get("AGENT_PORT", "18000")), timeout_graceful_shutdown=10))
    app.state.local_server = server
    server.run()
