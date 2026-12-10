"""Install a negative-workspace fixture via local Docker execution, never an API."""
import importlib.util
import json
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("validation_sessions", ROOT / "runtime/api/validation_sessions.py")
sessions = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sessions)


def api_command(*arguments):
    result = subprocess.run([
        "docker", "compose", "--env-file", str(ROOT / "runtime/.env"),
        "-f", str(ROOT / "runtime/compose.yaml"), "exec", "-T", "api",
        "python", *arguments,
    ], check=True, capture_output=True, text=True)
    return result.stdout


def seed_beta(opener):
    sessions.install_cookies(opener, json.loads(api_command("validation_sessions.py")), "localhost.local")


def expire_session(session_id):
    from uuid import UUID
    api_command("-c", "import sys; from app import connect; "
                "connection = connect(); connection.execute("
                "\"UPDATE browser_sessions SET expires_at = now() - interval '1 second' WHERE session_id = %s\", "
                "(sys.argv[1],)); connection.commit()", str(UUID(session_id)))
