# Agent Toolkit

collection of AI agent plugins, MCP servers, and reusable skills. They install in Claude Code and GitHub Copilot CLI, and work with other agents too.

| Plugin | What it does |
|---|---|
| [screen-recorder](plugins/screen-recorder) | Records your screen, microphone and computer sound to MP4 with ffmpeg |
| [usb-imager](plugins/usb-imager) | Saves and restores whole USB disk images on Windows and Linux |

Each plugin's README lists its requirements.

## Install

### Claude Code

```
/plugin marketplace add eugenekim/agent-toolkit
/plugin install screen-recorder@agent-toolkit
/plugin install usb-imager@agent-toolkit
```

### GitHub Copilot CLI

```
copilot plugin marketplace add eugenekim/agent-toolkit
copilot plugin install screen-recorder@agent-toolkit
copilot plugin install usb-imager@agent-toolkit
```

### Other agents

Clone this repository, then either:

- **Agents that support Agent Plugins:** point the agent at the plugin's folder, for example `plugins/screen-recorder`.
- **Any MCP client** (VS Code Copilot, Codex, Cursor and others): add the plugin's server to the client's MCP settings, using the full path to the script. Each client keeps these settings in its own file and format; most look like this:

  ```json
  {
    "mcpServers": {
      "screen-recorder": {
        "command": "uv",
        "args": ["run", "--script", "<path-to-repo>/plugins/screen-recorder/server/screen_recorder.py"]
      }
    }
  }
  ```

  For the agent to know when and how to use it, copy the plugin's skill folder (for example `plugins/screen-recorder/skills/screen-recording`) into the agent's skills folder, if it supports skills.

## License

[MIT](LICENSE)
