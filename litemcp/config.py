from dataclasses import dataclass
from typing import Dict, List, Optional
from urllib.parse import urlsplit

import commentjson


@dataclass
class ServerConfig:
    """Configuration for an MCP server."""

    command: Optional[str] = None
    args: Optional[List[str]] = None
    env: Optional[Dict[str, str]] = None
    enabled: bool = True
    exclude_tools: Optional[List[str]] = None
    requires_confirmation: Optional[List[str]] = None
    url: Optional[str] = None

    def __post_init__(self):
        if (self.command is None) == (self.url is None):
            raise ValueError("Specify exactly one of 'command' (stdio) or 'url' (SSE)")
        key, value = (
            ("url", self.url) if self.command is None else ("command", self.command)
        )
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"'{key}' must be a non-empty string")
        if key == "url":
            try:
                endpoint = urlsplit(value)
                valid = endpoint.scheme in {"http", "https"} and endpoint.hostname
            except ValueError:
                valid = False
            if not valid:
                raise ValueError("'url' must be an absolute HTTP(S) SSE endpoint")

    @classmethod
    def from_dict(cls, config: dict) -> "ServerConfig":
        """Create ServerConfig from dictionary."""
        if not isinstance(config, dict):
            raise ValueError("Expected a server configuration object")
        for key in ("args", "exclude_tools", "requires_confirmation"):
            if key in config and (
                not isinstance(config[key], list)
                or not all(isinstance(item, str) for item in config[key])
            ):
                raise ValueError(f"'{key}' must be a list of strings")
        if "env" in config and (
            not isinstance(config["env"], dict)
            or not all(isinstance(value, str) for value in config["env"].values())
        ):
            raise ValueError("'env' must be an object with string values")
        if "enabled" in config and not isinstance(config["enabled"], bool):
            raise ValueError("'enabled' must be a boolean")
        return cls(
            command=config.get("command"),
            url=config.get("url"),
            args=config.get("args", []),
            env=config.get("env", {}),
            enabled=config.get("enabled", True),
            exclude_tools=config.get("exclude_tools", []),
            requires_confirmation=config.get("requires_confirmation", []),
        )


@dataclass
class AppConfig:
    """Main application configuration."""

    mcp_servers: Dict[str, ServerConfig]
    tools_requires_confirmation: List[str]

    @classmethod
    def load(cls, config_path) -> "AppConfig":
        """Load configuration from file."""
        if config_path is None:
            raise ValueError("Server config path is required")

        with open(config_path, encoding="utf-8") as f:
            config = commentjson.load(f)

        if not isinstance(config, dict) or not isinstance(config.get("mcpServers"), dict):
            raise ValueError("MCP configuration must contain an 'mcpServers' object")

        mcp_servers = {}
        tools_requires_confirmation = []
        for name, server_config in config["mcpServers"].items():
            try:
                server = ServerConfig.from_dict(server_config)
            except ValueError as exc:
                raise ValueError(
                    f"Invalid configuration for MCP server {name!r}: {exc}"
                ) from exc
            mcp_servers[name] = server
            tools_requires_confirmation.extend(server.requires_confirmation or [])

        return cls(
            mcp_servers=mcp_servers,
            tools_requires_confirmation=tools_requires_confirmation,
        )

    def get_enabled_servers(self) -> Dict[str, ServerConfig]:
        return {
            name: config for name, config in self.mcp_servers.items() if config.enabled
        }
