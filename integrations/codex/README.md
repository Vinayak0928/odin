# Odin Codex Integration

This directory contains the Codex plugin/skill bundle for Odin.

## User Flow

1. Open Odin Settings > Integrations.
2. Add a Codex Agent.
3. Copy the full setup commands shown after the generated token.
4. Toggle the tools Codex is allowed to use.
5. Configure the terminal Codex session:

```bash
export ODIN_URL=http://your-odin-host:7000
export ODIN_API_TOKEN=ody_generated_token
mkdir -p ~/plugins
curl -fsSL -H "Authorization: Bearer $ODIN_API_TOKEN" "$ODIN_URL/api/codex/plugin.zip" -o /tmp/odin-codex-plugin.zip
python3 -m zipfile -e /tmp/odin-codex-plugin.zip ~/plugins
python3 - <<'PY'
import json
from pathlib import Path

p = Path.home() / ".agents" / "plugins" / "marketplace.json"
p.parent.mkdir(parents=True, exist_ok=True)
if p.exists():
    data = json.loads(p.read_text())
else:
    data = {"name": "personal", "interface": {"displayName": "Personal"}, "plugins": []}

data.setdefault("name", "personal")
data.setdefault("interface", {}).setdefault("displayName", "Personal")
plugins = data.setdefault("plugins", [])
entry = {
    "name": "odin",
    "source": {"source": "local", "path": "./plugins/odin"},
    "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
    "category": "Productivity",
}
data["plugins"] = [item for item in plugins if item.get("name") != "odin"] + [entry]
p.write_text(json.dumps(data, indent=2) + "\n")
PY
codex plugin add odin@personal
```

6. Verify:

```bash
python3 ~/plugins/odin/scripts/odin_api.py capabilities
```

Codex must use `/api/codex/*` endpoints. SSH, Docker, direct Python imports, database queries, and MCP internals bypass Odin Settings and must not be used for user data access.
