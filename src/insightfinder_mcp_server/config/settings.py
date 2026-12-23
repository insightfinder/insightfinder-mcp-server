import os
from dotenv import load_dotenv

# Load environment variables from a .env file if it exists
load_dotenv()

class Settings:
    """
    Application settings loaded from environment variables.
    """
    # InsightFinder API Configuration (will be provided via HTTP headers)
    INSIGHTFINDER_API_URL: str = "https://app.insightfinder.com"

    # AI WatchTower (AW) backend base URL, used by the aw_* tools. Optional override: when empty it is
    # derived from the InsightFinder URL in use (see api_client/aw_client.py resolve_aw_url).
    AW_API_URL: str = os.getenv("AW_API_URL", "").rstrip("/")
    # In-cluster InfrastructureCore URL for the slow capacity read, which a public proxy cuts at
    # about 60 s. Empty: the read uses the same URL as every other call.
    INSIGHTFINDER_INTERNAL_API_URL: str = os.getenv("INSIGHTFINDER_INTERNAL_API_URL", "").rstrip("/")
    # INSIGHTFINDER_LICENSE_KEY: str = os.getenv("INSIGHTFINDER_LICENSE_KEY")
    # INSIGHTFINDER_SYSTEM_NAME: str = os.getenv("INSIGHTFINDER_SYSTEM_NAME")  # Not required for now
    # INSIGHTFINDER_USER_NAME: str = os.getenv("INSIGHTFINDER_USER_NAME")

    # MCP Server Configuration
    SERVER_NAME: str = "InsightFinderMCPServer"
    SERVER_VERSION: str = "1.2.0"
    
    # HTTP Server Configuration
    SERVER_HOST: str = os.getenv("SERVER_HOST", "0.0.0.0")
    SERVER_PORT: int = int(os.getenv("SERVER_PORT", "8000"))
    
    # Proxy Configuration
    BEHIND_PROXY: bool = os.getenv("BEHIND_PROXY", "false").lower() == "true"
    TRUST_PROXY_HEADERS: bool = os.getenv("TRUST_PROXY_HEADERS", "false").lower() == "true"
    ALLOWED_HOSTS: str = os.getenv("ALLOWED_HOSTS", "localhost,127.0.0.1")
    
    # Transport Configuration
    TRANSPORT_TYPE: str = os.getenv("TRANSPORT_TYPE", "http")  # stdio, http
    
    # How many days before an incident get_servicenow_ticket_timeline searches for a ticket when
    # the caller gives no lookback_days. UIE takes the window from the tool and has no default.
    SERVICENOW_TICKET_LOOKBACK_DAYS: int = int(os.getenv("SERVICENOW_TICKET_LOOKBACK_DAYS", "30"))

    # RCA evidence tools (II-26508). Default look-back before an incident when the caller gives
    # none: the RCA verification window (240 minutes).
    RCA_EVIDENCE_LOOKBACK_MINUTES: int = int(os.getenv("RCA_EVIDENCE_LOOKBACK_MINUTES", "240"))
    # What counts as a restart in an event's text or pattern (get_restart_events), one regular
    # expression per comma-separated item, case ignored: Kubernetes event reasons and the start
    # lines of the services. Override per deployment with RCA_RESTART_SIGNALS.
    RCA_RESTART_SIGNALS: str = os.getenv(
        "RCA_RESTART_SIGNALS",
        "Killing,OOMKilled,BackOff,Startup probe failed,FailedMount,MountVolume,"
        "FailedAttachVolume,FailedScheduling,FailedPreStopHook,Pulling image,"
        "Created container,Started container,workerdrain,opentelemetry-javaagent,"
        "Started oejs?\\.,jetty-\\d,Starting .* threads")

    # Logging Configuration
    ENABLE_DEBUG_MESSAGES: bool = os.getenv("ENABLE_DEBUG_MESSAGES", "false").lower() == "true"
    
    # Basic Security Configuration
    MAX_REQUESTS_PER_MINUTE: int = int(os.getenv("MAX_REQUESTS_PER_MINUTE", "60"))
    MAX_PAYLOAD_SIZE: int = int(os.getenv("MAX_PAYLOAD_SIZE", str(1024 * 1024)))  # 1MB default

    # Authentication Configuration
    HTTP_AUTH_ENABLED: bool = os.getenv("HTTP_AUTH_ENABLED", "true").lower() == "true"
    HTTP_AUTH_METHOD: str = os.getenv("HTTP_AUTH_METHOD", "api_key")  # api_key, bearer, basic
    HTTP_API_KEY: str = os.getenv("HTTP_API_KEY", "")
    HTTP_BEARER_TOKEN: str = os.getenv("HTTP_BEARER_TOKEN", "")
    HTTP_BASIC_USERNAME: str = os.getenv("HTTP_BASIC_USERNAME", "admin")
    HTTP_BASIC_PASSWORD: str = os.getenv("HTTP_BASIC_PASSWORD", "")
    
    # CORS Configuration
    HTTP_CORS_ENABLED: bool = os.getenv("HTTP_CORS_ENABLED", "false").lower() == "true"
    HTTP_CORS_ORIGINS: str = os.getenv("HTTP_CORS_ORIGINS", "*")
    
    # IP Whitelist Configuration
    HTTP_IP_WHITELIST: str = os.getenv("HTTP_IP_WHITELIST", "")  # Comma-separated IPs
    
    # Rate Limiting Configuration
    HTTP_RATE_LIMIT_ENABLED: bool = os.getenv("HTTP_RATE_LIMIT_ENABLED", "true").lower() == "true"
    
    # SSE Configuration
    SSE_ENABLED: bool = os.getenv("SSE_ENABLED", "true").lower() == "true"
    SSE_PING_INTERVAL: int = int(os.getenv("SSE_PING_INTERVAL", "30"))
    SSE_MAX_CONNECTIONS: int = int(os.getenv("SSE_MAX_CONNECTIONS", "100"))
    SSE_CORS_HEADERS: str = os.getenv("SSE_CORS_HEADERS", "Cache-Control,Content-Type")
    SSE_HEARTBEAT_ENABLED: bool = os.getenv("SSE_HEARTBEAT_ENABLED", "true").lower() == "true"
    # Seconds between heartbeat events while a tool is executing on /tools/{name}/stream.
    TOOL_HEARTBEAT_INTERVAL: float = float(os.getenv("TOOL_HEARTBEAT_INTERVAL", "10"))

# Create a singleton instance of the settings
settings = Settings()

# Note: InsightFinder credentials will be provided via HTTP headers
# No validation needed for environment variables as they come from client requests